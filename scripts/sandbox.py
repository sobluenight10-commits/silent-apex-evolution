"""Static and runtime sandbox checks for generated candidate workers.

Candidate code never receives API tokens or LLM credentials during tests. Network
calls are not executed in unit tests: an allowlisted fixture function is injected.
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ALLOWED_IMPORTS = {"math", "json", "re", "datetime", "urllib.parse", "collections"}
BANNED_NAMES = {"open", "eval", "exec", "compile", "__import__", "input", "exit", "quit", "globals", "locals"}


def validate_source(code: str) -> list[str]:
    errors: list[str] = []
    if not isinstance(code, str) or len(code) < 40:
        return ["worker_code is too short"]
    if len(code) > 20000:
        return ["worker_code exceeds 20000 characters"]
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return [f"SyntaxError line {exc.lineno}"]

    functions = [node.name for node in tree.body if isinstance(node, ast.FunctionDef)]
    if "run_job" not in functions:
        errors.append("top-level run_job function is required")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in {m.split(".")[0] for m in ALLOWED_IMPORTS}:
                    errors.append(f"disallowed import: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module.split(".")[0] not in {m.split(".")[0] for m in ALLOWED_IMPORTS}:
                errors.append(f"disallowed import from: {module}")
        elif isinstance(node, ast.Name) and node.id in BANNED_NAMES:
            errors.append(f"banned name: {node.id}")
        elif isinstance(node, ast.Attribute) and node.attr in {"system", "popen", "spawn", "environ"}:
            errors.append(f"banned attribute: {node.attr}")
    return sorted(set(errors))


def run_tests(code: str, test_cases: list[dict[str, Any]]) -> dict[str, Any]:
    static_errors = validate_source(code)
    if static_errors:
        return {"passed": False, "static_errors": static_errors, "failures": []}
    if not isinstance(test_cases, list) or len(test_cases) < 2:
        return {"passed": False, "static_errors": [], "failures": ["at least 2 fixture test cases required"]}

    with tempfile.TemporaryDirectory(prefix="evolution_sandbox_") as tmp:
        root = Path(tmp)
        (root / "worker.py").write_text(code, encoding="utf-8")
        (root / "cases.json").write_text(json.dumps(test_cases, ensure_ascii=False), encoding="utf-8")
        runner = r'''
import json
import importlib.util
from pathlib import Path

class FixtureHTTP:
    def __init__(self, fixtures):
        self.fixtures = fixtures or {}
    def __call__(self, url, **kwargs):
        return self.get(url, **kwargs)
    def get(self, url, **kwargs):
        if url in self.fixtures:
            return self.fixtures[url]
        for key, value in self.fixtures.items():
            if isinstance(url, str) and url.startswith(key):
                return value
        raise AssertionError("unexpected fixture URL: " + str(url))

spec = importlib.util.spec_from_file_location("worker", Path(__file__).with_name("worker.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
cases = json.loads(Path(__file__).with_name("cases.json").read_text())
results = []
for index, case in enumerate(cases):
    try:
        rows = module.run_job(case["input"]["query"], int(case["input"]["max_items"]), FixtureHTTP(case.get("fixtures")))
        if not isinstance(rows, list):
            raise AssertionError("run_job did not return list")
        rows = rows[: int(case["input"]["max_items"])]
        required = case.get("required_fields") or ["title", "evidence_url"]
        for row in rows:
            if not isinstance(row, dict):
                raise AssertionError("row is not dict")
            for field in required:
                if field not in row or row[field] is None:
                    raise AssertionError("missing required field: " + field)
        if len(rows) < int(case.get("min_rows", 0)):
            raise AssertionError(f"expected at least {case.get('min_rows')} rows, got {len(rows)}")
        results.append({"index": index, "passed": True, "rows": rows})
    except Exception as exc:
        results.append({"index": index, "passed": False, "error": type(exc).__name__ + ": " + str(exc)[:200]})
print(json.dumps(results, ensure_ascii=False))
'''
        (root / "runner.py").write_text(runner, encoding="utf-8")
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(root), "PYTHONHASHSEED": "0"}
        try:
            completed = subprocess.run(
                [sys.executable, str(root / "runner.py")],
                cwd=str(root), env=env, capture_output=True, text=True, timeout=20,
            )
        except subprocess.TimeoutExpired:
            return {"passed": False, "static_errors": [], "failures": ["test timeout"]}
        if completed.returncode != 0:
            return {"passed": False, "static_errors": [], "failures": [completed.stderr[-400:]]}
        results = json.loads(completed.stdout)
        failures = [row["error"] for row in results if not row["passed"]]
        return {"passed": not failures, "static_errors": [], "failures": failures, "results": results}
