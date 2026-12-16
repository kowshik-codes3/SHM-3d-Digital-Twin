"""Stage 6 Round 6 AST Mutation Testing on spectral_tracking.py & registry.py Runtime Paths -> results/eval_v5/."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = REPO_ROOT / "results" / "eval_v5" / "stage6_round6_mutation_report.json"

TEST_CMD = [
    sys.executable,
    "-m",
    "pytest",
    "backend/tests/test_stage6_round6_runtime_unit.py",
    "backend/tests/test_stage3a_core.py",
    "backend/tests/test_stage6_round6_guards.py",
    "-q",
    "--tb=short",
]
MUTANT_CMD = TEST_CMD + ["-x"]

# Focus runtime paths in spectral_tracking.py (Mahalanobis, reset_state, temperature bounds, fault/missing guard, EWMA, persistence)
# and registry.py (apply_active_detector_version status check, _should_clear_detector_persistence, _emit_detector_alert_event, _process_evaluated_pair detector execution/gap)
SPEC_RANGES = [(340, 360), (458, 625)]
REG_RANGES = [(304, 330), (549, 635), (715, 755), (1158, 1216)]


def _in_ranges(ln: int, ranges: List[tuple[int, int]]) -> bool:
    return any(lo <= ln <= hi for lo, hi in ranges)


def _cleanup_db() -> None:
    try:
        subprocess.run(
            [
                "docker", "exec", "shm-timescaledb", "psql", "-U", "shm_admin", "-d", "shm_digital_twin",
                "-c", "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname LIKE '%_test' AND pid <> pg_backend_pid();",
            ],
            capture_output=True, text=True, timeout=45,
        )
    except Exception:
        pass


def _collect_mutants(source: str, line_ranges: List[tuple[int, int]]) -> List[Dict[str, Any]]:
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    mutants: List[Dict[str, Any]] = []

    class V(ast.NodeVisitor):
        def visit_Compare(self, node: ast.Compare) -> None:
            ln = getattr(node, "lineno", 0)
            if _in_ranges(ln, line_ranges):
                line_txt = lines[ln - 1]
                for op in node.ops:
                    repl = None
                    if isinstance(op, ast.GtE) and ">=" in line_txt:
                        repl = (">=", ">")
                    elif isinstance(op, ast.LtE) and "<=" in line_txt:
                        repl = ("<=", "<")
                    elif isinstance(op, ast.Gt) and ">" in line_txt and ">=" not in line_txt:
                        repl = (">", ">=")
                    elif isinstance(op, ast.Lt) and "<" in line_txt and "<=" not in line_txt:
                        repl = ("<", "<=")
                    elif isinstance(op, ast.Eq) and "==" in line_txt:
                        repl = ("==", "!=")
                    elif isinstance(op, ast.NotEq) and "!=" in line_txt:
                        repl = ("!=", "==")
                    if repl is not None and not any(tok in line_txt for tok in ("DetectorVersion.", "Structure.", "Alert.", "logger.")):
                        mutants.append({"lineno": ln, "kind": type(op).__name__, "old": repl[0], "new": repl[1], "line": line_txt.strip()})
            self.generic_visit(node)

        def visit_BoolOp(self, node: ast.BoolOp) -> None:
            ln = getattr(node, "lineno", 0)
            if _in_ranges(ln, line_ranges):
                line_txt = lines[ln - 1]
                if isinstance(node.op, ast.And) and " and " in line_txt and not line_txt.strip().startswith("logger."):
                    mutants.append({"lineno": ln, "kind": "BoolAnd", "old": " and ", "new": " or ", "line": line_txt.strip()})
                elif isinstance(node.op, ast.Or) and " or " in line_txt and not any(tok in line_txt for tok in ("getattr(", "logger.", "prov.get(")):
                    mutants.append({"lineno": ln, "kind": "BoolOr", "old": " or ", "new": " and ", "line": line_txt.strip()})
            self.generic_visit(node)

    V().visit(tree)
    seen = set()
    uniq = []
    for m in mutants:
        key = (m["lineno"], m["old"], m["new"])
        if key not in seen:
            seen.add(key)
            uniq.append(m)
    return uniq


def _run_module(path: Path, line_ranges: List[tuple[int, int]]) -> Dict[str, Any]:
    _cleanup_db()
    orig = path.read_text(encoding="utf-8")
    base = subprocess.run(TEST_CMD, cwd=str(REPO_ROOT), capture_output=True, text=True)
    if base.returncode != 0:
        raise RuntimeError(f"Baseline failed for {path.name}:\n{base.stdout}\n{base.stderr}")
    mutants = _collect_mutants(orig, line_ranges)
    lines = orig.splitlines(keepends=True)
    killed = 0
    survived: List[Dict[str, Any]] = []
    try:
        for i, m in enumerate(mutants, start=1):
            ln_idx = m["lineno"] - 1
            mut_lines = list(lines)
            mut_lines[ln_idx] = mut_lines[ln_idx].replace(m["old"], m["new"], 1)
            path.write_text("".join(mut_lines), encoding="utf-8")
            proc = subprocess.run(MUTANT_CMD, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=180)
            if proc.returncode != 0:
                killed += 1
            else:
                survived.append(m)
            if i % 8 == 0:
                _cleanup_db()
            if i % 10 == 0 or i == len(mutants):
                print(f"{path.name}: {i}/{len(mutants)} tested (killed={killed}, survived={len(survived)})", flush=True)
    finally:
        path.write_text(orig, encoding="utf-8")
    return {
        "file": str(path.relative_to(REPO_ROOT)).replace("\\", "/"),
        "line_ranges": line_ranges,
        "total_mutants": len(mutants),
        "killed": killed,
        "survived_count": len(survived),
        "mutation_score_pct": round(100.0 * killed / max(1, len(mutants)), 2),
        "survivors": survived,
    }


def main() -> None:
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    spec_cache = OUT_PATH.parent / "mut_spec_cache.json"
    reg_cache = OUT_PATH.parent / "mut_reg_cache.json"
    if "--only-registry" in sys.argv and spec_cache.exists():
        spec_res = json.loads(spec_cache.read_text(encoding="utf-8"))
    else:
        spec_res = _run_module(REPO_ROOT / "backend" / "app" / "detectors" / "spectral_tracking.py", SPEC_RANGES)
        spec_cache.write_text(json.dumps(spec_res, indent=2), encoding="utf-8")
    reg_res = _run_module(REPO_ROOT / "backend" / "app" / "detectors" / "registry.py", REG_RANGES)
    reg_cache.write_text(json.dumps(reg_res, indent=2), encoding="utf-8")
    report = {
        "test_command": " ".join(TEST_CMD),
        "spectral_tracking_py": spec_res,
        "registry_py_runtime_paths": reg_res,
    }
    OUT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({
        "spectral_tracking": f"{spec_res['killed']}/{spec_res['total_mutants']} ({spec_res['mutation_score_pct']}%)",
        "registry_runtime": f"{reg_res['killed']}/{reg_res['total_mutants']} ({reg_res['mutation_score_pct']}%)",
    }, indent=2))


if __name__ == "__main__":
    main()
