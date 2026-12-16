"""Summarize pytest JUnit XML results (collected, passed, failed, skipped with exact reasons, deselected)."""

from __future__ import annotations

import collections
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: ci_test_summary.py <junit.xml> [label] [deselected_note]", file=sys.stderr)
        return 2
    xml_path = Path(sys.argv[1])
    label = sys.argv[2] if len(sys.argv) > 2 else "PyTest Run"
    deselected_note = sys.argv[3] if len(sys.argv) > 3 else ""

    if not xml_path.is_file():
        print(f"Missing JUnit XML report: {xml_path}", file=sys.stderr)
        return 1

    root = ET.parse(xml_path).getroot()
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    total = failures = errors = skipped = 0
    skip_reasons: dict[str, list[str]] = collections.defaultdict(list)
    fail_cases: list[str] = []

    for s in suites:
        total += int(s.attrib.get("tests", 0))
        failures += int(s.attrib.get("failures", 0))
        errors += int(s.attrib.get("errors", 0))
        skipped += int(s.attrib.get("skipped", 0))
        for tc in s.findall("testcase"):
            node = f"{tc.attrib.get('classname', '')}::{tc.attrib.get('name', '')}"
            sk = tc.find("skipped")
            if sk is not None:
                reason = (sk.attrib.get("message") or sk.text or "unspecified skip reason").strip()
                skip_reasons[reason].append(node)
            for tag in ("failure", "error"):
                el = tc.find(tag)
                if el is not None:
                    fail_cases.append(f"{node} ({tag}: {(el.attrib.get('message') or '').strip()})")

    passed = total - failures - errors - skipped
    lines = [
        f"### {label}",
        "",
        "| Metric | Count |",
        "|---|---:|",
        f"| Total Executed / Reported | {total} |",
        f"| Passed | {passed} |",
        f"| Failed + Errors | {failures + errors} |",
        f"| Skipped (Labelled Below) | {skipped} |",
        "",
    ]
    if deselected_note:
        lines.append(f"- **Deselected Markers Note:** {deselected_note}\n")
    # Print dynamically collected marker counts when CI passes marker list via env CI_REPORT_MARKERS
    extra_markers = [m.strip() for m in os.environ.get("CI_REPORT_MARKERS", "").split(",") if m.strip()]
    if extra_markers:
        import subprocess
        for mk in extra_markers:
            cp = subprocess.run(
                [sys.executable, "-m", "pytest", "backend/tests", "-m", mk, "--collect-only", "-q"],
                capture_output=True,
                text=True,
            )
            nodes = [ln.strip() for ln in cp.stdout.splitlines() if "::" in ln]
            lines.append(f"- **Marker `{mk}` (`{len(nodes)}` tests):** {', '.join(f'`{n}`' for n in nodes)}")
        lines.append("")
    if skip_reasons:
        lines.append("**Skipped Tests Breakdown (Every Skip Labelled):**\n")
        for reason, nodes in sorted(skip_reasons.items()):
            lines.append(f"- `{len(nodes)}x` — **{reason}**: {', '.join(f'`{n}`' for n in nodes)}")
        lines.append("")
    if fail_cases:
        lines.append("**Failures / Errors:**\n")
        for fc in fail_cases:
            lines.append(f"- `{fc}`")
        lines.append("")

    report = "\n".join(lines)
    print(report)
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as fh:
            fh.write(report + "\n")

    # Enforce rule: zero unlabelled skips
    if "" in skip_reasons or "unspecified skip reason" in skip_reasons:
        print("ERROR: Found unlabelled pytest skip!", file=sys.stderr)
        return 1
    return 0 if (failures + errors) == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
