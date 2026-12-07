"""Stage 7 Round 2 AST Mutation Testing Harness.

Runs isolated subprocess pytest checks over AST mutants in a temporary sandbox copy
of backend/app + backend/tests (never mutating repo files in place) targeting:
- backend/app/alerts/state_machine.py
- backend/app/notifications/ssrf.py
- backend/app/notifications/signing.py
- backend/app/alerts/service.py (routing, dedup, escalation, cooldown, storm, maintenance, sweeper)
- backend/app/notifications/worker.py (reclaim, claim, source_mode isolation, circuit breaker, retries)

Saves detailed killed/survived report to results/alerts/stage7_mutation_report.json.
"""

from __future__ import annotations

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Tuple

import psutil

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_SRC = REPO_ROOT / "backend" / "app"
TESTS_SRC = REPO_ROOT / "backend" / "tests"
OUT_PATH = REPO_ROOT / "results" / "alerts" / "stage7_mutation_report.json"

TARGETS = [
    {
        "name": "state_machine.py",
        "rel_path": "alerts/state_machine.py",
        "line_range": (1, 120),
        "tests": ["tests/test_stage7_core_units.py::test_state_machine_full_branch_coverage"],
        "max_mutants": 40,
        "workers": 4,
    },
    {
        "name": "signing.py",
        "rel_path": "notifications/signing.py",
        "line_range": (1, 100),
        "tests": ["tests/test_stage7_core_units.py::test_webhook_signing_full_branch_coverage"],
        "max_mutants": 40,
        "workers": 4,
    },
    {
        "name": "ssrf.py",
        "rel_path": "notifications/ssrf.py",
        "line_range": (1, 180),
        "tests": ["tests/test_stage7_core_units.py::test_ssrf_full_branch_coverage"],
        "max_mutants": 40,
        "workers": 4,
    },
    {
        "name": "worker_claim_retry",
        "rel_path": "notifications/worker.py",
        "line_range": (66, 295),
        "tests": [
            "tests/test_stage7_negative_controls_and_gaps.py::test_worker_and_service_remaining_branches",
            "tests/test_stage7_delivery_and_crash.py::test_j8_j9_mailpit_real_and_webhook_failures_ssrf_circuit_breaker",
        ],
        "max_mutants": 20,
        "workers": 1,
    },
    {
        "name": "service_core_guards",
        "rel_path": "alerts/service.py",
        "line_range": (95, 290),
        "tests": [
            "tests/test_stage7_negative_controls_and_gaps.py::test_negative_control_critical_first_bypass_fails_when_guard_removed",
            "tests/test_stage7_negative_controls_and_gaps.py::test_negative_control_structural_maintenance_optin_fails_when_guard_removed",
            "tests/test_stage7_negative_controls_and_gaps.py::test_negative_control_non_live_external_block_fails_when_guard_removed",
            "tests/test_stage7_negative_controls_and_gaps.py::test_negative_control_cooldown_fails_when_guard_removed",
            "tests/test_stage7_negative_controls_and_gaps.py::test_negative_control_escalation_fails_when_guard_removed",
            "tests/test_stage7_negative_controls_and_gaps.py::test_worker_and_service_remaining_branches",
            "tests/test_stage7_lifecycle_db.py::test_j4_j5_timers_critical_bypass_flapping_storm_and_dst_digest",
        ],
        "max_mutants": 20,
        "workers": 1,
    },
]


def _collect_mutants(source: str, line_lo: int, line_hi: int, max_mutants: int) -> List[Dict[str, Any]]:
    tree = ast.parse(source)
    candidates: List[Tuple[int, str, Any]] = []

    class _Visitor(ast.NodeVisitor):
        def visit_Compare(self, node: ast.Compare) -> Any:
            ln = getattr(node, "lineno", 0)
            if line_lo <= ln <= line_hi and len(node.ops) == 1:
                op = node.ops[0]
                swap = {
                    ast.Eq: ast.NotEq(),
                    ast.NotEq: ast.Eq(),
                    ast.Lt: ast.GtE(),
                    ast.LtE: ast.Gt(),
                    ast.Gt: ast.LtE(),
                    ast.GtE: ast.Lt(),
                    ast.In: ast.NotIn(),
                    ast.NotIn: ast.In(),
                }.get(type(op))
                if swap is not None:
                    candidates.append((ln, f"Compare {type(op).__name__}->{type(swap).__name__}", ("cmp", node, swap)))
            self.generic_visit(node)

        def visit_BoolOp(self, node: ast.BoolOp) -> Any:
            ln = getattr(node, "lineno", 0)
            if line_lo <= ln <= line_hi:
                swap = ast.Or() if isinstance(node.op, ast.And) else ast.And()
                candidates.append((ln, f"BoolOp {type(node.op).__name__}->{type(swap).__name__}", ("boolop", node, swap)))
            self.generic_visit(node)

        def visit_UnaryOp(self, node: ast.UnaryOp) -> Any:
            ln = getattr(node, "lineno", 0)
            if line_lo <= ln <= line_hi and isinstance(node.op, ast.Not):
                candidates.append((ln, "UnaryOp drop Not", ("drop_not", node, None)))
            self.generic_visit(node)

        def visit_Constant(self, node: ast.Constant) -> Any:
            ln = getattr(node, "lineno", 0)
            if line_lo <= ln <= line_hi and isinstance(node.value, bool):
                candidates.append((ln, f"BoolConst {node.value}->{not node.value}", ("boolconst", node, not node.value)))

    _Visitor().visit(tree)

    mutants: List[Dict[str, Any]] = []
    seen = set()
    filtered = []
    for item in candidates:
        key = (item[0], item[1])
        if key not in seen:
            seen.add(key)
            filtered.append(item)

    if len(filtered) > max_mutants:
        step = len(filtered) / max_mutants
        filtered = [filtered[int(i * step)] for i in range(max_mutants)]

    for idx, (ln, desc, spec) in enumerate(filtered):
        t_copy = copy.deepcopy(tree)
        kind = spec[0]
        target_ln = ln

        class _Patcher(ast.NodeTransformer):
            def __init__(self) -> None:
                self.done = False

            def visit_Compare(self, node: ast.Compare) -> Any:
                self.generic_visit(node)
                if not self.done and kind == "cmp" and getattr(node, "lineno", 0) == target_ln and len(node.ops) == 1:
                    if type(node.ops[0]) is type(spec[1].ops[0]):
                        node.ops[0] = copy.deepcopy(spec[2])
                        self.done = True
                return node

            def visit_BoolOp(self, node: ast.BoolOp) -> Any:
                self.generic_visit(node)
                if not self.done and kind == "boolop" and getattr(node, "lineno", 0) == target_ln:
                    if type(node.op) is type(spec[1].op):
                        node.op = copy.deepcopy(spec[2])
                        self.done = True
                return node

            def visit_UnaryOp(self, node: ast.UnaryOp) -> Any:
                self.generic_visit(node)
                if not self.done and kind == "drop_not" and getattr(node, "lineno", 0) == target_ln and isinstance(node.op, ast.Not):
                    self.done = True
                    return node.operand
                return node

            def visit_Constant(self, node: ast.Constant) -> Any:
                if not self.done and kind == "boolconst" and getattr(node, "lineno", 0) == target_ln and isinstance(node.value, bool):
                    if node.value is spec[1].value:
                        node.value = spec[2]
                        self.done = True
                return node

        patcher = _Patcher()
        mutated_tree = patcher.visit(t_copy)
        ast.fix_missing_locations(mutated_tree)
        if patcher.done:
            mut_code = ast.unparse(mutated_tree)
            if "from __future__ import annotations" not in mut_code:
                mut_code = "from __future__ import annotations\n" + mut_code
            mutants.append({"id": idx + 1, "line": ln, "desc": desc, "code": mut_code})
    return mutants


def _make_sandbox_copy(root_dir: Path) -> Path:
    backend_dir = root_dir / "backend"
    backend_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(APP_SRC, backend_dir / "app", dirs_exist_ok=True)
    tests_dst = backend_dir / "tests"
    tests_dst.mkdir(parents=True, exist_ok=True)
    for fname in ["conftest.py", "test_stage7_core_units.py", "test_stage7_lifecycle_db.py", "test_stage7_delivery_and_crash.py", "test_stage7_negative_controls_and_gaps.py"]:
        shutil.copy2(TESTS_SRC / fname, tests_dst / fname)
    if (REPO_ROOT / "pytest.ini").is_file():
        shutil.copy2(REPO_ROOT / "pytest.ini", root_dir / "pytest.ini")
    return backend_dir


def _run_one_mutant(mut: Dict[str, Any], rel_path: str, test_args: List[str], env_template: Dict[str, str], shared_sandbox: Path | None) -> Tuple[int, str, bool]:
    """Return (line, desc, killed)."""
    own_dir: Path | None = None
    if shared_sandbox is None:
        own_dir = Path(tempfile.mkdtemp(prefix="mut_slot_"))
        sb_backend = _make_sandbox_copy(own_dir)
        run_cwd = own_dir
    else:
        sb_backend = shared_sandbox
        run_cwd = sb_backend.parent

    target_file = sb_backend / "app" / rel_path
    orig_code = target_file.read_text(encoding="utf-8") if shared_sandbox is not None else None
    target_file.write_text(mut["code"], encoding="utf-8")
    env = dict(env_template)
    env["PYTHONPATH"] = f"{sb_backend};{run_cwd}"

    try:
        res = subprocess.run(
            [sys.executable, "-m", "pytest", *[f"backend/{t}" for t in test_args], "-q", "-x", "--tb=no", "-o", "cache_dir=.mut_cache"],
            cwd=str(run_cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=40,
        )
        return (mut["line"], mut["desc"], res.returncode != 0)
    except subprocess.TimeoutExpired:
        return (mut["line"], mut["desc"], True)
    finally:
        if orig_code is not None:
            target_file.write_text(orig_code, encoding="utf-8")
        if own_dir is not None:
            shutil.rmtree(own_dir, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 7 AST mutation testing harness.")
    parser.add_argument(
        "--out",
        default=str(REPO_ROOT / "results" / "alerts" / "stage7_mutation_post_hardening.json"),
        help="Output JSON path (default keeps stage7_mutation_report.json baseline intact).",
    )
    parser.add_argument(
        "--modules",
        nargs="*",
        default=None,
        help="Optional subset of TARGETS names to run.",
    )
    args = parser.parse_args()
    out_path = Path(args.out)
    selected_targets = [c for c in TARGETS if not args.modules or c["name"] in args.modules]

    tmp_root = Path(tempfile.mkdtemp(prefix="stage7_mut_"))
    sb_backend = _make_sandbox_copy(tmp_root)
    base_env = dict(os.environ)

    report: Dict[str, Any] = {
        "hardware": {
            "platform": platform.platform(),
            "cpu_count_logical": psutil.cpu_count(logical=True),
            "ram_gb": round(psutil.virtual_memory().total / (1024**3), 2),
        },
        "modules": {},
    }

    try:
        total_mut = 0
        total_killed = 0
        total_survived = 0

        for cfg in selected_targets:
            target_file = sb_backend / "app" / cfg["rel_path"]
            orig_code = target_file.read_text(encoding="utf-8")
            mutants = _collect_mutants(orig_code, cfg["line_range"][0], cfg["line_range"][1], cfg["max_mutants"])
            t_mod0 = time.perf_counter()

            # Verify sandbox baseline passes
            env = dict(base_env)
            env["PYTHONPATH"] = f"{sb_backend};{tmp_root}"
            base_res = subprocess.run(
                [sys.executable, "-m", "pytest", *[f"backend/{t}" for t in cfg["tests"]], "-q", "-x", "--tb=no"],
                cwd=str(tmp_root),
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if base_res.returncode != 0:
                raise RuntimeError(f"Sandbox baseline failed for {cfg['name']}: {base_res.stdout}\n{base_res.stderr}")

            killed = 0
            survived_list: List[Dict[str, Any]] = []

            if cfg["workers"] > 1:
                with ThreadPoolExecutor(max_workers=cfg["workers"]) as pool:
                    futs = [
                        pool.submit(_run_one_mutant, mut, cfg["rel_path"], cfg["tests"], base_env, None)
                        for mut in mutants
                    ]
                    for fut in as_completed(futs):
                        ln, desc, is_killed = fut.result()
                        if is_killed:
                            killed += 1
                        else:
                            survived_list.append({"line": ln, "desc": desc})
            else:
                for mut in mutants:
                    ln, desc, is_killed = _run_one_mutant(mut, cfg["rel_path"], cfg["tests"], base_env, sb_backend)
                    if is_killed:
                        killed += 1
                    else:
                        survived_list.append({"line": ln, "desc": desc})

            total = len(mutants)
            surv = len(survived_list)
            total_mut += total
            total_killed += killed
            total_survived += surv
            score = round((killed / total) * 100.0, 2) if total else 100.0
            report["modules"][cfg["name"]] = {
                "file": f"backend/app/{cfg['rel_path']}",
                "total_mutants": total,
                "killed": killed,
                "survived": surv,
                "mutation_score_pct": score,
                "duration_sec": round(time.perf_counter() - t_mod0, 2),
                "survivors": sorted(survived_list, key=lambda x: x["line"]),
            }
            print(f"[MUTATION] {cfg['name']}: total={total} killed={killed} survived={surv} score={score}% ({round(time.perf_counter()-t_mod0, 1)}s)", flush=True)

        report["summary"] = {
            "total_mutants": total_mut,
            "killed": total_killed,
            "survived": total_survived,
            "mutation_score_pct": round((total_killed / total_mut) * 100.0, 2) if total_mut else 100.0,
        }
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps(report["summary"], indent=2), flush=True)
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    main()
