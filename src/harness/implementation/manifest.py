from __future__ import annotations

import ast
import hashlib
import json
import keyword
import symtable
from graphlib import TopologicalSorter

from pydantic import BaseModel, ConfigDict, Field

from harness.builders.product_codegen import _SAFE_BUILTINS, _validate_ast
from harness.redaction import redact_text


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
        by_name = {c.name: c for c in self.components}
        if len(by_name) != len(self.components) or "evaluate" not in by_name:
            raise ValueError("Use unique function names and one evaluate entrypoint")
        covered = set()
        graph = {}
        for name, c in by_name.items():
            if keyword.iskeyword(name) or name in _SAFE_BUILTINS:
                raise ValueError("Reserved function name")
            if len(set(c.needs)) != len(c.needs) or not set(c.needs) <= by_name.keys():
                raise ValueError("Dependencies must be unique declared components")
            covered.update(c.rules)
            graph[name] = sorted(c.needs)
        if covered != set(rule_ids):
            raise ValueError("Cover every rule ID and only declared IDs")
        order = list(TopologicalSorter(dict(sorted(graph.items()))).static_order())
        reachable = {"evaluate"}
        for name in reversed(order):
            if name in reachable:
                reachable.update(graph[name])
        if reachable != by_name.keys():
            raise ValueError("All functions must be reachable from evaluate")
        return [by_name[n] for n in order]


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
    if not any(isinstance(node, ast.Return) for node in ast.walk(fn)):
        raise ValueError("Function must return a result")
    for node in ast.walk(fn):
        if isinstance(node, forbidden) or (isinstance(node, ast.FunctionDef) and node is not fn):
            raise ValueError("Unexpected statement in component")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            calls.add(node.func.id)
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
    return (f"PRODUCT_ID = {product_id!r}\nVERSION = {version!r}\nRULE_IDS = {tuple(rule_ids)!r}\n\n"
            + "\n".join(sources))
