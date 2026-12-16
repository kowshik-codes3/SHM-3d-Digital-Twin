"""CI Security Gate: runs secrets scan, bandit, and pip-audit; fails on HIGH/CRITICAL un-dispositioned issues."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DISPOSITIONS_PATH = ROOT / "docs" / "SECURITY_DISPOSITIONS.json"

SECRET_PATTERNS = [
    ("Private Key Header", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----")),
    ("AWS Access Key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub Token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b")),
    ("Slack Live Webhook", re.compile(r"https://hooks\.slack\.com/services/T[A-Z0-9]+/B[A-Z0-9]+/[A-Za-z0-9]{16,}")),
    ("Fernet Key Literal in Workflow/App", re.compile(r"(?:SHM_SECRETS_KEYS|FERNET)[=:]\s*['\"]?[A-Za-z0-9_-]{43}=")),
    ("Database Password Literal", re.compile(r"postgresql(?:\+\w+)?://[^:\s]+:(?!ci_ephemeral|\$\{\{|\$\{|\{)[^@\s{}\$]{6,}@")),
]

SCAN_DIRS = [
    ROOT / ".github" / "workflows",
    ROOT / "backend" / "app",
    ROOT / "frontend" / "shm-dashboard" / "src",
    ROOT / "configs",
    ROOT / "scripts",
]


def run_secrets_scan() -> list[str]:
    hits: list[str] = []
    for base in SCAN_DIRS:
        if not base.exists():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file() or p.suffix.lower() in {".png", ".jpg", ".pdf", ".glb", ".h5", ".npz", ".pt", ".joblib", ".pyc"}:
                continue
            rel = p.relative_to(ROOT).as_posix()
            if "__pycache__" in rel or "node_modules" in rel:
                continue
            txt = p.read_text(encoding="utf-8", errors="replace")
            for idx, line in enumerate(txt.splitlines(), 1):
                for label, rx in SECRET_PATTERNS:
                    if rx.search(line):
                        # Ignore doc examples or explicit test mock placeholder hooks
                        if "00000" in line or "T000/B000" in line or "<" in line:
                            continue
                        # Local Docker Compose dev fallback in Python source only (forbidden in workflows/docs)
                        if "shm_secret_pass" in line and not rel.startswith(".github/workflows/"):
                            continue
                        hits.append(f"{rel}:{idx} [{label}]")
    return hits


def fetch_osv_severity(vuln_id: str, cache: dict[str, str]) -> str:
    if vuln_id in cache:
        return cache[vuln_id]
    sev = "UNKNOWN"
    try:
        req = urllib.request.Request(f"https://api.osv.dev/v1/vulns/{vuln_id}")
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        db_sev = data.get("database_specific", {}).get("severity")
        if db_sev:
            sev = str(db_sev).upper()
        elif data.get("severity"):
            vec = str(data["severity"][0].get("score", ""))
            # Heuristic on CVSS 3/4 Impact metrics when numeric score isn't pre-computed
            if any(k in vec for k in ("C:H/I:H", "VC:H", "I:H/A:H", "/A:H")):
                sev = "HIGH"
            elif any(k in vec for k in ("C:L", "I:L", "A:L")):
                sev = "MEDIUM"
    except Exception:
        pass
    cache[vuln_id] = sev
    return sev


def main() -> int:
    dispositions = json.loads(DISPOSITIONS_PATH.read_text(encoding="utf-8")) if DISPOSITIONS_PATH.is_file() else {}
    bandit_disp = dispositions.get("bandit_rules", {})
    cve_disp = dispositions.get("pip_audit_cves", {})

    # 1. Secrets Scan
    secret_hits = run_secrets_scan()

    # 2. Bandit Scan
    b_proc = subprocess.run(
        [sys.executable, "-m", "bandit", "-r", "backend/app", "-f", "json", "-q"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    if b_proc.returncode not in (0, 1):
        print(f"Bandit crashed (rc={b_proc.returncode}): {b_proc.stderr}", file=sys.stderr)
        return 2
    b_json = json.loads(b_proc.stdout or "{}")
    b_results = b_json.get("results", [])
    b_counts = {"HIGH": 0, "MEDIUM": 0, "LOW": 0}
    b_high: list[dict] = []
    b_med_rules: dict[str, int] = {}
    for item in b_results:
        sev = str(item.get("issue_severity", "LOW")).upper()
        b_counts[sev] = b_counts.get(sev, 0) + 1
        if sev == "HIGH":
            b_high.append(item)
        elif sev == "MEDIUM":
            rid = item.get("test_id", "UNKNOWN")
            b_med_rules[rid] = b_med_rules.get(rid, 0) + 1

    # 3. pip-audit Scan
    p_proc = subprocess.run(
        [sys.executable, "-m", "pip_audit", "-r", "backend/requirements.txt", "-f", "json", "--progress-spinner=off"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    if p_proc.returncode not in (0, 1):
        print(f"pip-audit crashed (rc={p_proc.returncode}): {p_proc.stderr}", file=sys.stderr)
        return 2
    p_json = json.loads(p_proc.stdout or "{}")
    sev_cache: dict[str, str] = {}
    vulns_rows: list[dict] = []
    unhandled_high: list[dict] = []

    for dep in p_json.get("dependencies", []):
        pkg = f"{dep.get('name')}=={dep.get('version')}"
        for v in dep.get("vulns", []):
            vid = v["id"]
            disp_info = cve_disp.get(vid)
            sev = (disp_info or {}).get("severity") or fetch_osv_severity(vid, sev_cache)
            disp_label = (disp_info or {}).get("disposition") or "UNREVIEWED"
            vulns_rows.append(
                {
                    "pkg": pkg,
                    "id": vid,
                    "severity": sev,
                    "fix": ",".join(v.get("fix_versions") or []) or "none",
                    "disposition": disp_label,
                }
            )
            if sev in ("HIGH", "CRITICAL", "UNKNOWN") and disp_label == "UNREVIEWED":
                unhandled_high.append({"pkg": pkg, "id": vid, "severity": sev})

    # Render clean Markdown Summary
    lines = [
        "### Security Scans Summary (`secrets`, `bandit`, `pip-audit`)",
        "",
        "| Check | Outcome | Details |",
        "|---|---|---|",
        f"| **Secrets Scan** | {'FAIL' if secret_hits else 'PASS'} | `{len(secret_hits)}` hits across code, configs, workflows |",
        f"| **Bandit SAST** | {'FAIL' if b_high else 'PASS'} | High: `{b_counts['HIGH']}`, Medium: `{b_counts['MEDIUM']}`, Low: `{b_counts['LOW']}` |",
        f"| **pip-audit SCA** | {'FAIL' if unhandled_high else 'PASS'} | Total advisories: `{len(vulns_rows)}`, Unreviewed HIGH/CRIT: `{len(unhandled_high)}` |",
        "",
    ]
    if b_med_rules:
        lines.append("**Bandit Medium Dispositions:**\n")
        for rid, cnt in sorted(b_med_rules.items()):
            info = bandit_disp.get(rid, {"disposition": "UNREVIEWED"})
            lines.append(f"- `{rid}` (`{cnt}` hits): **{info['disposition']}** — {info.get('rationale', '')}")
        lines.append("")
    if vulns_rows:
        lines.append("**pip-audit Findings & Dispositions:**\n")
        lines.append("| Package | Advisory | Severity | Fix | Disposition |")
        lines.append("|---|---|---|---|---|")
        for row in vulns_rows:
            lines.append(f"| `{row['pkg']}` | `{row['id']}` | `{row['severity']}` | `{row['fix']}` | {row['disposition']} |")
        lines.append("")
    if secret_hits:
        lines.append("**Secret Hits:**\n" + "\n".join(f"- `{h}`" for h in secret_hits) + "\n")
    if b_high:
        lines.append("**Bandit HIGH Findings:**\n" + "\n".join(f"- `{x['test_id']} {x['filename']}:{x['line_number']}`" for x in b_high) + "\n")
    if unhandled_high:
        lines.append("**Unreviewed HIGH/CRITICAL CVEs:**\n" + "\n".join(f"- `{u['pkg']} {u['id']} ({u['severity']})`" for u in unhandled_high) + "\n")

    out = "\n".join(lines)
    print(out)
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as fh:
            fh.write(out + "\n")

    if secret_hits or b_high or unhandled_high:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
