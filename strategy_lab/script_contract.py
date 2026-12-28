"""Static validation for user-provided strategy scripts.

Scripts are never executed during validation. A compatible script must expose
``generate_signals(candles, config)`` and return a list of signal dictionaries.
The validator rejects imports and obvious filesystem/network/process access.
"""
from __future__ import annotations

import ast
from dataclasses import asdict, dataclass


@dataclass
class ScriptValidation:
    valid: bool
    errors: list[str]
    warnings: list[str]

    def to_dict(self) -> dict:
        return asdict(self)


_BLOCKED_NAMES = {"open", "exec", "eval", "compile", "__import__", "input", "globals", "locals"}
_BLOCKED_ATTRS = {"system", "popen", "run", "Popen", "connect", "request", "urlopen", "execute", "commit"}


class _Visitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.errors: list[str] = []

    def visit_Import(self, node: ast.Import) -> None:
        self.errors.append(f"Imports are not allowed (line {node.lineno}).")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self.errors.append(f"Imports are not allowed (line {node.lineno}).")

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name) and node.func.id in _BLOCKED_NAMES:
            self.errors.append(f"Blocked call {node.func.id} (line {node.lineno}).")
        if isinstance(node.func, ast.Attribute) and node.func.attr in _BLOCKED_ATTRS:
            self.errors.append(f"Blocked operation {node.func.attr} (line {node.lineno}).")
        self.generic_visit(node)


def validate_script(source: str) -> ScriptValidation:
    errors: list[str] = []
    warnings: list[str] = []
    if len(source.strip()) < 40:
        return ScriptValidation(False, ["Paste the complete Python script."], warnings)
    try:
        tree = ast.parse(source, mode="exec")
    except SyntaxError as exc:
        return ScriptValidation(False, [f"Syntax error on line {exc.lineno}: {exc.msg}"], warnings)
    visitor = _Visitor()
    visitor.visit(tree)
    errors.extend(visitor.errors)
    functions = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    target = next((node for node in functions if node.name == "generate_signals"), None)
    if target is None:
        errors.append("Required function generate_signals(candles, config) is missing.")
    elif len(target.args.args) < 2:
        errors.append("generate_signals must accept candles and config arguments.")
    if not any(isinstance(node, ast.FunctionDef) and node.name == "strategy_info" for node in functions):
        warnings.append("Optional strategy_info() metadata function is missing.")
    return ScriptValidation(not errors, sorted(set(errors)), sorted(set(warnings)))
