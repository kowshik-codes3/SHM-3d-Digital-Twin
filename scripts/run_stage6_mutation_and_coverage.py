"""Stage 6 Round 4 AST Mutation Testing (promotion.py & evaluator.py) + Gate 7A/7B Negative Controls.

Saves results/eval_v3/stage6_round4_mutation_report.json.
"""

from __future__ import annotations

import ast
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = REPO_ROOT / "results" / "eval_v3" / "stage6_round4_mutation_report.json"

TARGETS = [
    {
        "module_path": REPO_ROOT / "backend" / "app" / "calibration" / "evaluator.py",
        "test_cmd": [
            sys.executable,
            "-m",
            "pytest",
            "backend/tests/test_stage6_guards.py",
            "-k",
            "test_gate_7a_and_gate_7b_unit or test_eval_gate7_direct",
            "-q",
        ],
    },
    {
        "module_path": REPO_ROOT / "backend" / "app" / "lifecycle" / "promotion.py",
        "test_cmd": [
            sys.executable,
            "-m",
            "pytest",
            "backend/tests/test_stage6_guards.py",
            "-k",
            "test_gate_7a_and_gate_7b_unit or test_promotion_approval_requires_reason_and_user or test_promotion_guards_mock_session",
            "-q",
        ],
    },
]

TEST_SNIPPET = REPO_ROOT / "backend" / "tests" / "test_stage6_round4_unit_guards.py"


def _collect_mutants(source: str, max_mutants: int = 32) -> List[Dict[str, Any]]:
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
                        mutants.append({
                            "lineno": ln,
                            "kind": type(op).__name__,
                            "old": repl[0],
                            "new": repl[1],
                        })
            self.generic_visit(node)

        def visit_BoolOp(self, node: ast.BoolOp) -> None:
            ln = getattr(node, "lineno", 0)
            if ln > 0:
                if isinstance(node.op, ast.And) and " and " in lines[ln - 1]:
                    mutants.append({"lineno": ln, "kind": "BoolAnd", "old": " and ", "new": " or "})
                elif isinstance(node.op, ast.Or) and " or " in lines[ln - 1]:
                    mutants.append({"lineno": ln, "kind": "BoolOr", "old": " or ", "new": " and "})
            self.generic_visit(node)

        def visit_Constant(self, node: ast.Constant) -> None:
            if isinstance(node.value, str) and node.value in ("PASS", "FAIL", "REJECT"):
                ln = getattr(node, "lineno", 0)
                if ln > 0:
                    tok = f'"{node.value}"'
                    rep_tok = '"FAIL"' if node.value == "PASS" else ('"PASS"' if node.value == "FAIL" else '"PASS_MOCK"')
                    if tok in lines[ln - 1]:
                        mutants.append({"lineno": ln, "kind": "ConstStr", "old": tok, "new": rep_tok})
            self.generic_visit(node)

    Visitor().visit(tree)
    # Deduplicate by (lineno, old, new) and filter comments/non-logic
    seen = set()
    uniq = []
    for m in mutants:
        key = (m["lineno"], m["old"], m["new"])
        if key not in seen:
            seen.add(key)
            uniq.append(m)
    return uniq[:max_mutants]


def _run_mutation_for_file(module_path: Path, test_cmd: List[str], max_mutants: int = 75) -> Dict[str, Any]:
    orig_src = module_path.read_text(encoding="utf-8")
    # Baseline must PASS
    base_res = subprocess.run(test_cmd, cwd=str(REPO_ROOT), capture_output=True, text=True)
    if base_res.returncode != 0:
        raise RuntimeError(f"Baseline unit guard tests failed for {module_path}:\n{base_res.stdout}\n{base_res.stderr}")

    lines = orig_src.splitlines(keepends=True)
    mutants = _collect_mutants(orig_src, max_mutants=max_mutants)
    killed = 0
    survived: List[Dict[str, Any]] = []
    details: List[Dict[str, Any]] = []

    try:
        for idx, m in enumerate(mutants, start=1):
            ln_idx = m["lineno"] - 1
            mutated_lines = list(lines)
            mutated_lines[ln_idx] = mutated_lines[ln_idx].replace(m["old"], m["new"], 1)
            module_path.write_text("".join(mutated_lines), encoding="utf-8")
            proc = subprocess.run(test_cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=30)
            is_killed = proc.returncode != 0
            if is_killed:
                killed += 1
            else:
                survived.append(m)
            details.append({**m, "status": "KILLED" if is_killed else "SURVIVED"})
    finally:
        module_path.write_text(orig_src, encoding="utf-8")

    total = len(mutants)
    score = round(100.0 * killed / max(1, total), 2)
    return {
        "file": str(module_path.relative_to(REPO_ROOT)).replace("\\", "/"),
        "total_mutants": total,
        "killed": killed,
        "survived_count": len(survived),
        "mutation_score_pct": score,
        "survivors": survived,
        "details": details,
    }


def _verify_gate7_negative_controls() -> Dict[str, Any]:
    """Deliberately disable Gate 7A and Gate 7B guards in promotion.py temporarily and prove test fails."""
    prom_path = REPO_ROOT / "backend" / "app" / "lifecycle" / "promotion.py"
    orig = prom_path.read_text(encoding="utf-8")
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "backend/tests/test_stage6_round4_unit_guards.py",
        "-k",
        "gate_7",
        "-q",
    ]
    results = {}
    try:
        # Negative control 7A
        if 'g7a = gates.get("gate_7a_empirical_mds")' not in orig:
            raise RuntimeError("Missing Gate 7A guard block in promotion.py")
        mut_7a = orig.replace('if g7a and g7a.get("status") == "FAIL":', 'if False and g7a and g7a.get("status") == "FAIL":', 1)
        prom_path.write_text(mut_7a, encoding="utf-8")
        r7a = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True)
        results["gate_7a_guard_removed_test_failed"] = (r7a.returncode != 0)
        assert results["gate_7a_guard_removed_test_failed"], "Gate 7A negative control failed to catch guard removal!"

        # Negative control 7B
        mut_7b = orig.replace('if g7b and g7b.get("status") == "FAIL":', 'if False and g7b and g7b.get("status") == "FAIL":', 1)
        prom_path.write_text(mut_7b, encoding="utf-8")
        r7b = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True)
        results["gate_7b_guard_removed_test_failed"] = (r7b.returncode != 0)
        assert results["gate_7b_guard_removed_test_failed"], "Gate 7B negative control failed to catch guard removal!"
    finally:
        prom_path.write_text(orig, encoding="utf-8")
    return results


def main() -> None:
    unit_cmd = [sys.executable, "-m", "pytest", "backend/tests/test_stage6_round4_unit_guards.py", "-q"]
    neg_ctrls = _verify_gate7_negative_controls()
    eval_mut = _run_mutation_for_file(REPO_ROOT / "backend" / "app" / "calibration" / "evaluator.py", unit_cmd)
    prom_mut = _run_mutation_for_file(REPO_ROOT / "backend" / "app" / "lifecycle" / "promotion.py", unit_cmd)
    report = {
        "gate7_negative_controls": neg_ctrls,
        "evaluator_py": eval_mut,
        "promotion_py": prom_mut,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({
        "gate7_negative_controls": neg_ctrls,
        "evaluator_mutation": f"{eval_mut['killed']}/{eval_mut['total_mutants']} ({eval_mut['mutation_score_pct']}%)",
        "promotion_mutation": f"{prom_mut['killed']}/{prom_mut['total_mutants']} ({prom_mut['mutation_score_pct']}%)",
    }, indent=2))


if __name__ == "__main__":
    main()
