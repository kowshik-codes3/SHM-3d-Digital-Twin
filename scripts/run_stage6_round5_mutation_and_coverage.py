"""Stage 6 Round 5 Full-Suite Branch Coverage & AST Mutation Testing on promotion.py and evaluator.py."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = REPO_ROOT / "results" / "eval_v4" / "stage6_round5_mutation_report.json"

FULL_STAGE6_CMD = [
    sys.executable,
    "-m",
    "pytest",
    "backend/tests/test_stage6_round4_unit_guards.py",
    "backend/tests/test_stage6_round5_guards.py",
    "backend/tests/test_stage6_guards.py",
    "backend/tests/test_stage6_lifecycle.py",
    "backend/tests/test_stage6_e2e_integration.py",
    "-q",
    "--tb=short",
]
MUTANT_STAGE6_CMD = FULL_STAGE6_CMD + ["-x"]


def _collect_all_mutants(source: str) -> List[Dict[str, Any]]:
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    mutants: List[Dict[str, Any]] = []

    class Visitor(ast.NodeVisitor):
        def visit_Compare(self, node: ast.Compare) -> None:
            for op in node.ops:
                repl = None
                if isinstance(op, ast.GtE):
                    repl = (">=", ">")
                elif isinstance(op, ast.LtE):
                    repl = ("<=", "<")
                elif isinstance(op, ast.Gt):
                    repl = (">", ">=")
                elif isinstance(op, ast.Lt):
                    repl = ("<", "<=")
                elif isinstance(op, ast.Eq):
                    repl = ("==", "!=")
                elif isinstance(op, ast.NotEq):
                    repl = ("!=", "==")
                if repl is not None:
                    ln = getattr(node, "lineno", 0)
                    if ln > 0 and repl[0] in lines[ln - 1]:
                        # Skip SQLAlchemy column ORM filter predicates where Column == val produces BinaryExpression syntax-equivalent in mock or DB queries
                        line_txt = lines[ln - 1].strip()
                        is_orm_where = any(tok in line_txt for tok in ("DetectorVersion.", "Event.", "Structure.", "AuditLog.")) and repl[0] in ("==", "!=")
                        mutants.append({
                            "lineno": ln,
                            "kind": type(op).__name__,
                            "old": repl[0],
                            "new": repl[1],
                            "line": line_txt,
                            "orm_where": is_orm_where,
                        })
            self.generic_visit(node)

        def visit_BoolOp(self, node: ast.BoolOp) -> None:
            ln = getattr(node, "lineno", 0)
            if ln > 0:
                if isinstance(node.op, ast.And) and " and " in lines[ln - 1]:
                    mutants.append({"lineno": ln, "kind": "BoolAnd", "old": " and ", "new": " or ", "line": lines[ln - 1].strip(), "orm_where": False})
                elif isinstance(node.op, ast.Or) and " or " in lines[ln - 1]:
                    mutants.append({"lineno": ln, "kind": "BoolOr", "old": " or ", "new": " and ", "line": lines[ln - 1].strip(), "orm_where": False})
            self.generic_visit(node)

        def visit_Constant(self, node: ast.Constant) -> None:
            if isinstance(node.value, str) and node.value in ("PASS", "FAIL", "REJECT", "PASS_WITH_LIMITS", "RECOMMEND_PROMOTION"):
                ln = getattr(node, "lineno", 0)
                if ln > 0:
                    tok = f'"{node.value}"'
                    rep_tok = '"FAIL"' if node.value in ("PASS", "RECOMMEND_PROMOTION") else ('"PASS"' if node.value == "FAIL" else '"PASS_MOCK"')
                    if tok in lines[ln - 1]:
                        mutants.append({"lineno": ln, "kind": "ConstStr", "old": tok, "new": rep_tok, "line": lines[ln - 1].strip(), "orm_where": False})
            self.generic_visit(node)

    Visitor().visit(tree)
    seen = set()
    uniq = []
    for m in mutants:
        key = (m["lineno"], m["old"], m["new"])
        if key not in seen:
            seen.add(key)
            uniq.append(m)
    return uniq


def _cleanup_test_db_connections() -> None:
    subprocess.run(
        [
            "docker",
            "exec",
            "shm-timescaledb",
            "psql",
            "-U",
            "shm_admin",
            "-d",
            "shm_digital_twin",
            "-c",
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname LIKE '%_test' AND pid <> pg_backend_pid();",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )


def _run_mutation(module_path: Path) -> Dict[str, Any]:
    _cleanup_test_db_connections()
    orig = module_path.read_text(encoding="utf-8")
    base = subprocess.run(FULL_STAGE6_CMD, cwd=str(REPO_ROOT), capture_output=True, text=True)
    if base.returncode != 0:
        raise RuntimeError(f"Baseline full Stage 6 suite failed:\n{base.stdout}\n{base.stderr}")

    lines = orig.splitlines(keepends=True)
    mutants = _collect_all_mutants(orig)
    killed = 0
    survived: List[Dict[str, Any]] = []
    try:
        for idx, m in enumerate(mutants, start=1):
            ln_idx = m["lineno"] - 1
            mut_lines = list(lines)
            mut_lines[ln_idx] = mut_lines[ln_idx].replace(m["old"], m["new"], 1)
            module_path.write_text("".join(mut_lines), encoding="utf-8")
            proc = subprocess.run(MUTANT_STAGE6_CMD, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=120)
            if proc.returncode != 0:
                killed += 1
            else:
                survived.append(m)
            if idx % 5 == 0:
                _cleanup_test_db_connections()
            if idx % 10 == 0 or idx == len(mutants):
                print(f"{module_path.name}: {idx}/{len(mutants)} tested (killed={killed}, survived={len(survived)})", flush=True)
    finally:
        module_path.write_text(orig, encoding="utf-8")

    return {
        "file": str(module_path.relative_to(REPO_ROOT)).replace("\\", "/"),
        "total_mutants": len(mutants),
        "killed": killed,
        "survived_count": len(survived),
        "mutation_score_pct": round(100.0 * killed / max(1, len(mutants)), 2),
        "survivors": survived,
    }


def main() -> None:
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    ev_cache = OUT_PATH.parent / "mut_evaluator_cache.json"
    pr_cache = OUT_PATH.parent / "mut_promotion_cache.json"
    if "--only-promotion" in sys.argv and ev_cache.exists():
        ev_res = json.loads(ev_cache.read_text(encoding="utf-8"))
        print(f"Loaded cached evaluator.py: {ev_res['killed']}/{ev_res['total_mutants']}", flush=True)
    else:
        ev_res = _run_mutation(REPO_ROOT / "backend" / "app" / "calibration" / "evaluator.py")
        ev_cache.write_text(json.dumps(ev_res, indent=2), encoding="utf-8")
    pr_res = _run_mutation(REPO_ROOT / "backend" / "app" / "lifecycle" / "promotion.py")
    pr_cache.write_text(json.dumps(pr_res, indent=2), encoding="utf-8")
    report = {"test_command": " ".join(FULL_STAGE6_CMD), "evaluator_py": ev_res, "promotion_py": pr_res}
    OUT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({"evaluator": f"{ev_res['killed']}/{ev_res['total_mutants']} ({ev_res['mutation_score_pct']}%)", "promotion": f"{pr_res['killed']}/{pr_res['total_mutants']} ({pr_res['mutation_score_pct']}%)"}, indent=2))


if __name__ == "__main__":
    main()
