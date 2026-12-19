from __future__ import annotations

import ast
import hashlib
import json
import keyword
import symtable
from graphlib import CycleError, TopologicalSorter

from pydantic import BaseModel, ConfigDict, Field

from harness.builders.product_codegen import _SAFE_BUILTINS, _validate_ast
from harness.redaction import redact_text

_SIMPLE_RULE_LIMIT = 2
_COMPLEX_EVALUATE_LINE_LIMIT = 60
_COMPLEX_EVALUATE_NODE_LIMIT = 320
_FUNCTION_LINE_LIMIT = 300
_FUNCTION_NODE_LIMIT = 1500


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


class Component(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")
    purpose: str = Field(min_length=1, max_length=600)
    rules: list[str]
    needs: list[str]


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    components: list[Component] = Field(min_length=1, max_length=24)

    def ordered(self, rule_ids):
        raw_ids = list(rule_ids)
        if any(not isinstance(rule_id, str) or not rule_id for rule_id in raw_ids):
            raise ValueError("Rule IDs must be non-empty strings")
        if len(set(raw_ids)) != len(raw_ids):
            raise ValueError("Rule IDs must be unique")
        ids = set(raw_ids)
        by_name = {}
        for component in self.components:
            if component.name in by_name:
                raise ValueError("Use unique function names and one evaluate entrypoint")
            by_name[component.name] = component
        if "evaluate" not in by_name:
            raise ValueError("Use unique function names and one evaluate entrypoint")
        covered = set()
        graph = {}
        for name, component in sorted(by_name.items()):
            if keyword.iskeyword(name) or name in _SAFE_BUILTINS:
                raise ValueError("Reserved function name")
            if len(set(component.rules)) != len(component.rules):
                raise ValueError("Component rules must be unique")
            if len(set(component.needs)) != len(component.needs):
                raise ValueError("Dependencies must be unique declared components")
            if any(need not in by_name for need in component.needs):
                raise ValueError("Dependencies must be unique declared components")
            if name in component.needs:
                raise ValueError("Circular dependency in components")
            covered.update(component.rules)
            graph[name] = sorted(component.needs)
        unknown = covered - ids
        if unknown:
            raise ValueError("Unknown rule ID " + sorted(unknown)[0])
        missing = ids - covered
        if missing:
            raise ValueError("Missing rule coverage " + sorted(missing)[0])
        if len(ids) > _SIMPLE_RULE_LIMIT:
            if len(by_name) < 2:
                raise ValueError("Complex product requires modular components")
            if not by_name["evaluate"].needs:
                raise ValueError("Complex evaluate must delegate to components")
            if not any(component.rules for name, component in by_name.items()
                       if name != "evaluate"):
                raise ValueError("Complex product requires component rule ownership")
        try:
            order = list(TopologicalSorter(graph).static_order())
        except CycleError as exc:
            raise ValueError("Circular dependency in components") from exc
        reachable = {"evaluate"}
        pending = ["evaluate"]
        while pending:
            current = pending.pop()
            for dependency in graph[current]:
                if dependency not in reachable:
                    reachable.add(dependency)
                    pending.append(dependency)
        if reachable != set(by_name):
            raise ValueError("All functions must be reachable from evaluate")
        return [
            by_name[name].model_copy(
                update={"rules": sorted(by_name[name].rules), "needs": graph[name]}
            )
            for name in order
        ]


def validate_function(text, component):
    source = text.strip()
    if source.startswith(("```python\n", "```\n")) and source.endswith("```"):
        source = source.split("\n", 1)[1][:-3].strip()
    if not source or redact_text(source) != source:
        raise ValueError("Empty or sensitive source")
    _validate_ast(source)
    tree = ast.parse(source)
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        raise ValueError("Return one function only")
    fn = tree.body[0]
    signature = ast.parse(f"def {component.name}(delivery, facts): pass").body[0]
    if (fn.name != component.name or ast.dump(fn.args) != ast.dump(signature.args)
            or fn.decorator_list or fn.returns or fn.type_params):
        raise ValueError(f"Expected def {component.name}(delivery, facts) without annotations")
    forbidden = (ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal, ast.ClassDef,
                 ast.AsyncFunctionDef, ast.Yield, ast.YieldFrom)
    calls = set()
    if not any(isinstance(node, ast.Return) and node.value is not None for node in ast.walk(fn)):
        raise ValueError("Function must return a result")
    for node in ast.walk(fn):
        if isinstance(node, forbidden) or (isinstance(node, ast.FunctionDef) and node is not fn):
            raise ValueError("Unexpected statement in component")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            calls.add(node.func.id)
            if node.func.id in component.needs:
                if (len(node.args) != 2 or node.keywords
                        or any(isinstance(arg, ast.Starred) for arg in node.args)):
                    raise ValueError("Call declared dependencies with (delivery, facts)")
    lines = source.count("\n") + 1
    nodes = sum(1 for _ in ast.walk(fn))
    if lines > _FUNCTION_LINE_LIMIT or nodes > _FUNCTION_NODE_LIMIT:
        raise ValueError("Component function is too large")
    if (component.name == "evaluate"
            and len(set(component.rules)) > _SIMPLE_RULE_LIMIT):
        if not component.needs:
            raise ValueError("Complex evaluate must delegate to components")
        if lines > _COMPLEX_EVALUATE_LINE_LIMIT or nodes > _COMPLEX_EVALUATE_NODE_LIMIT:
            raise ValueError("Complex evaluate function is too large")
    scope = symtable.symtable(source, "component", "exec").get_children()[0]
    pending = [scope]
    while pending:
        current = pending.pop()
        pending.extend(current.get_children())
        unknown = set(current.get_globals()) - set(_SAFE_BUILTINS) - set(component.needs)
        if unknown:
            raise ValueError("Undeclared global " + sorted(unknown)[0])
    if not set(component.needs) <= (calls & set(scope.get_globals())):
        raise ValueError("Call each declared dependency directly")
    compile(tree, "component", "exec")
    return source + "\n"


def assemble(product_id, version, rule_ids, sources):
    ordered_rules = tuple(sorted(set(rule_ids)))
    ordered_sources = sorted(sources)
    return (f"PRODUCT_ID = {product_id!r}\nVERSION = {version!r}\nRULE_IDS = {ordered_rules!r}\n\n"
            + "\n".join(ordered_sources))
