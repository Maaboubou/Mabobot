"""Validate the part of the native workflow language that stays inside the run."""
from __future__ import annotations

import ast


_CALLS = frozenset({"phase", "log", "print", "agent", "parallel", "pipeline",
                    "len", "enumerate", "zip", "str", "int", "bool", "sorted", "sum", "min", "max"})
_AGENT_KEYWORDS = frozenset({"schema", "role", "type_name", "workspace", "model"})
_NODES = (ast.Module, ast.Expr, ast.Assign, ast.Name, ast.Load, ast.Store, ast.Constant, ast.Await,
          ast.Call, ast.keyword, ast.Lambda, ast.arguments, ast.arg, ast.JoinedStr, ast.FormattedValue,
          ast.List, ast.Tuple, ast.Dict, ast.Subscript, ast.Slice, ast.For, ast.If, ast.IfExp,
          ast.ListComp, ast.comprehension, ast.Compare, ast.Eq, ast.NotEq, ast.In, ast.NotIn,
          ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not)


def review_script(arguments):
    if not isinstance(arguments, dict) or set(arguments) - {"Script", "Description", "WaitMsBeforeAsync"}:
        return ""
    script = arguments.get("Script")
    if not isinstance(script, str) or not script.strip():
        return ""
    try:
        if len(script.encode("utf-8")) > 4096:
            return ""
        tree = ast.parse(script)
    except (SyntaxError, ValueError, RecursionError):
        return ""
    for node in ast.walk(tree):
        if not isinstance(node, _NODES):
            return ""
        if isinstance(node, ast.Name):
            if node.id.startswith("_") or isinstance(node.ctx, ast.Store) and node.id in _CALLS:
                return ""
        if isinstance(node, ast.arg) and (node.arg in _CALLS or node.arg.startswith("_")):
            return ""
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in _CALLS:
                return ""
            if node.func.id == "agent":
                if len(node.args) > 2 or any(item.arg not in _AGENT_KEYWORDS for item in node.keywords):
                    return ""
                if any(item.arg == "workspace" and (not isinstance(item.value, ast.Constant)
                       or item.value.value != "inherit") for item in node.keywords):
                    return ""
            elif node.keywords:
                return ""
    return script
