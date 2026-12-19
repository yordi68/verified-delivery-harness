from __future__ import annotations

import hashlib
import json
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

_METADATA_KEYS = frozenset({
    "version",
    "created_at",
    "updated_at",
    "timestamp",
    "timestamps",
    "generated_at",
    "modified_at",
    "published_at",
    "built_at",
})
_SNAPSHOT_IGNORED_KEYS = frozenset({"order_id", "kind"})
_SCOPE_VOLATILE_KEYS = frozenset({"order_id", "kind"})
_PROPERTY_CONTAINER_KEYS = frozenset({
    "properties",
    "patternProperties",
    "$defs",
    "definitions",
    "dependentSchemas",
})
_SNAPSHOT_HANDLED_KEYS = frozenset({
    "manifest",
    "rules",
    "tool_schemas",
    "shared_constraints",
    "precedence",
    "rule_precedence",
    "scope",
    "identity_scope",
})
_POLICY_KEYS = frozenset({"policy", "global_policy"})


def _is_metadata_key(key: Any) -> bool:
    lowered = str(key).lower()
    return lowered in _METADATA_KEYS or lowered.endswith("_version")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _clean(value: Any) -> Any:
    if hasattr(value, "model_dump") and callable(value.model_dump):
        value = value.model_dump()
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for raw_key, raw_item in value.items():
            key = str(raw_key)
            if _is_metadata_key(key):
                continue
            if key in _PROPERTY_CONTAINER_KEYS and isinstance(raw_item, Mapping):
                cleaned[key] = {str(name): _clean(schema) for name, schema in raw_item.items()}
            else:
                cleaned[key] = _clean(raw_item)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    if isinstance(value, (set, frozenset)):
        items = [_clean(item) for item in value]
        return sorted(items, key=_canonical_json)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


@dataclass(frozen=True)
class _Component:
    name: str
    purpose: Any
    rules: tuple[str, ...] | None
    needs: tuple[str, ...] | None
    rule_issues: tuple[str, ...]
    need_issues: tuple[str, ...]


@dataclass(frozen=True)
class _Manifest:
    components: Mapping[str, _Component]
    all_components: tuple[_Component, ...]
    duplicates: frozenset[str]
    duplicate_counts: Mapping[str, int]


@dataclass(frozen=True)
class _SnapshotData:
    manifest: _Manifest
    rules: Mapping[str, Any]
    tool_schemas: Mapping[str, Any]
    shared_constraints: Any
    precedence: Any
    extras: Mapping[str, Any]
    scope_raw: Any
    scope_conflict: bool


@dataclass(frozen=True)
class ChangeImpact:
    reusable_components: tuple[str, ...]
    directly_affected: tuple[str, ...]
    transitively_affected: tuple[str, ...]
    removed_components: tuple[str, ...]
    reasons: dict[str, tuple[str, ...]]
    added_components: tuple[str, ...] = ()
    global_reasons: tuple[str, ...] = ()
    previous_fingerprint: str = ""
    proposed_fingerprint: str = ""

    @property
    def affected_components(self) -> tuple[str, ...]:
        return tuple(sorted(set(self.directly_affected) | set(self.transitively_affected)))

    @property
    def rebuild_components(self) -> tuple[str, ...]:
        return self.affected_components

    def to_dict(self) -> dict[str, Any]:
        return {
            "reusable_components": list(self.reusable_components),
            "directly_affected": list(self.directly_affected),
            "transitively_affected": list(self.transitively_affected),
            "removed_components": list(self.removed_components),
            "reasons": {name: list(values) for name, values in self.reasons.items()},
            "added_components": list(self.added_components),
            "global_reasons": list(self.global_reasons),
            "previous_fingerprint": self.previous_fingerprint,
            "proposed_fingerprint": self.proposed_fingerprint,
        }


def _parse_names(value: Any, field: str) -> tuple[tuple[str, ...] | None, tuple[str, ...]]:
    if not isinstance(value, (list, tuple)):
        return None, (f"invalid_{field}",)
    names: list[str] = []
    for entry in value:
        if not isinstance(entry, str) or not entry:
            return None, (f"invalid_{field}",)
        names.append(entry)
    issues: list[str] = []
    if len(set(names)) != len(names):
        duplicates = sorted({name for name in names if names.count(name) > 1})
        issues.append(f"duplicate_{field}:" + ",".join(duplicates))
    return tuple(sorted(set(names))), tuple(issues)


def _parse_component(raw: Any) -> _Component:
    if hasattr(raw, "model_dump") and callable(raw.model_dump):
        raw = raw.model_dump()
    if not isinstance(raw, Mapping):
        raise ValueError("Component must be a mapping")
    name = raw.get("name")
    if not isinstance(name, str) or not name:
        raise ValueError("Component requires a non-empty name")
    rules, rule_issues = _parse_names(raw.get("rules") if "rules" in raw else None, "rules")
    needs, need_issues = _parse_names(raw.get("needs") if "needs" in raw else None, "needs")
    return _Component(
        name=name,
        purpose=_clean(raw.get("purpose")),
        rules=rules,
        needs=needs,
        rule_issues=rule_issues,
        need_issues=need_issues,
    )


def _manifest_items(value: Any) -> Any:
    if hasattr(value, "model_dump") and callable(value.model_dump):
        value = value.model_dump()
    elif not isinstance(value, Mapping) and hasattr(value, "components"):
        value = {"components": value.components}
    if isinstance(value, Mapping):
        if "components" not in value:
            raise ValueError("Manifest requires components")
        items = value["components"]
    else:
        items = value
    if not isinstance(items, (list, tuple)):
        raise ValueError("Manifest components must be a list")
    return items


def _parse_manifest(value: Any) -> _Manifest:
    parsed = tuple(_parse_component(item) for item in _manifest_items(value))
    counts: dict[str, int] = {}
    by_name: dict[str, _Component] = {}
    for component in parsed:
        counts[component.name] = counts.get(component.name, 0) + 1
        if component.name not in by_name:
            by_name[component.name] = component
    duplicates = frozenset(name for name, count in counts.items() if count > 1)
    return _Manifest(
        components=by_name,
        all_components=parsed,
        duplicates=duplicates,
        duplicate_counts=counts,
    )


def _extract_rule_value(rule_id: str, raw: Any) -> Any:
    cleaned = _clean(raw)
    if isinstance(cleaned, Mapping) and "id" in cleaned and str(cleaned.get("id")) == rule_id:
        cleaned = {key: item for key, item in cleaned.items() if str(key) != "id"}
    return cleaned


def _extract_rules(raw: Any) -> Mapping[str, Any]:
    if raw is None:
        return {}
    result: dict[str, Any] = {}
    if isinstance(raw, Mapping):
        for raw_key, raw_value in raw.items():
            rule_id = str(raw_key)
            if rule_id in result:
                raise ValueError("Duplicate rule id")
            result[rule_id] = _extract_rule_value(rule_id, raw_value)
        return result
    if isinstance(raw, (list, tuple)):
        for entry in raw:
            if hasattr(entry, "model_dump") and callable(entry.model_dump):
                entry = entry.model_dump()
            if not isinstance(entry, Mapping) or entry.get("id") is None:
                raise ValueError("Rule entries require an id")
            rule_id = str(entry["id"])
            if not rule_id or rule_id in result:
                raise ValueError("Rule ids must be unique and non-empty")
            result[rule_id] = _extract_rule_value(rule_id, entry)
        return result
    raise ValueError("rules must be a mapping or list")


def _extract_tool_schemas(raw: Any) -> Mapping[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("tool_schemas must be a mapping")
    return {str(name): _clean(schema) for name, schema in raw.items()}


def _extract_precedence(snapshot: Mapping[str, Any]) -> Any:
    keys = [key for key in ("precedence", "rule_precedence") if key in snapshot]
    if not keys:
        return []
    if len(keys) == 1:
        value = snapshot[keys[0]]
        return [] if value is None else _clean(value)
    return {
        key: [] if snapshot[key] is None else _clean(snapshot[key])
        for key in keys
    }


def _extract_extras(snapshot: Mapping[str, Any]) -> Mapping[str, Any]:
    extras: dict[str, Any] = {}
    for raw_key, raw_value in snapshot.items():
        key = str(raw_key)
        if key in _SNAPSHOT_HANDLED_KEYS or key in _SNAPSHOT_IGNORED_KEYS:
            continue
        if _is_metadata_key(key):
            continue
        cleaned = _clean(raw_value)
        if cleaned is None or cleaned == {} or cleaned == []:
            continue
        extras[key] = cleaned
    return extras


def _extract_raw_scope(snapshot: Mapping[str, Any]) -> tuple[Any, bool]:
    keys = [key for key in ("scope", "identity_scope") if key in snapshot and snapshot[key] is not None]
    if not keys:
        return None, False
    if len(keys) == 1:
        return snapshot[keys[0]], False
    values = [_clean(snapshot[key]) for key in keys]
    conflict = any(value != values[0] for value in values[1:])
    return snapshot[keys[0]], conflict


def _load_snapshot(snapshot: Mapping[str, Any]) -> _SnapshotData:
    if not isinstance(snapshot, Mapping):
        raise TypeError("Snapshot must be a mapping")
    if "manifest" not in snapshot:
        raise ValueError("Snapshot requires manifest")
    raw_scope, scope_conflict = _extract_raw_scope(snapshot)
    raw_constraints = snapshot.get("shared_constraints")
    return _SnapshotData(
        manifest=_parse_manifest(snapshot["manifest"]),
        rules=_extract_rules(snapshot.get("rules")),
        tool_schemas=_extract_tool_schemas(snapshot.get("tool_schemas")),
        shared_constraints=[] if raw_constraints is None else _clean(raw_constraints),
        precedence=_extract_precedence(snapshot),
        extras=_extract_extras(snapshot),
        scope_raw=raw_scope,
        scope_conflict=scope_conflict,
    )


def _normalize_scope(raw: Any) -> Mapping[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    scope: dict[str, Any] = {}
    for raw_key, raw_value in raw.items():
        key = str(raw_key)
        if key in _SCOPE_VOLATILE_KEYS or _is_metadata_key(key):
            continue
        value = _clean(raw_value)
        if value is None or value == "" or value == [] or value == {}:
            if key in ("client_id", "run_id"):
                return None
            continue
        scope[key] = value
    for required in ("client_id", "run_id"):
        if required not in scope:
            return None
        value = scope[required]
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            return None
        if isinstance(value, str) and not value.strip():
            return None
    return scope


def _resolve_scope(data: _SnapshotData, provided_scope: Any) -> tuple[Mapping[str, Any] | None, str | None]:
    if data.scope_conflict:
        return None, "mismatch"
    own = _normalize_scope(data.scope_raw)
    if provided_scope is not None:
        provided = _normalize_scope(provided_scope)
        if provided is None:
            return None, "missing"
        if data.scope_raw is not None:
            if own is None:
                return None, "missing"
            if own != provided:
                return None, "mismatch"
            return own, None
        return provided, None
    if data.scope_raw is None:
        return None, "missing"
    if own is None:
        return None, "missing"
    return own, None


def _manifest_payload(manifest: _Manifest) -> list[dict[str, Any]]:
    entries = [
        {
            "name": component.name,
            "purpose": component.purpose,
            "rules": None if component.rules is None else list(component.rules),
            "needs": None if component.needs is None else list(component.needs),
            "rule_issues": list(component.rule_issues),
            "need_issues": list(component.need_issues),
        }
        for component in manifest.all_components
    ]
    entries.sort(key=lambda entry: (entry["name"], _canonical_json(entry)))
    return entries


def _fingerprint_data(data: _SnapshotData, provided_scope: Any) -> str:
    resolved, problem = _resolve_scope(data, provided_scope)
    if problem is None:
        scope_payload: Any = {key: resolved[key] for key in sorted(resolved)}
    else:
        scope_payload = {
            "problem": problem,
            "resolved": None if resolved is None else {key: resolved[key] for key in sorted(resolved)},
            "raw": None if data.scope_raw is None else _clean(data.scope_raw),
            "provided": None if provided_scope is None else _clean(provided_scope),
        }
    payload = {
        "scope": scope_payload,
        "manifest": _manifest_payload(data.manifest),
        "rules": {key: data.rules[key] for key in sorted(data.rules)},
        "tool_schemas": {key: data.tool_schemas[key] for key in sorted(data.tool_schemas)},
        "shared_constraints": data.shared_constraints,
        "precedence": data.precedence,
        "extras": {key: data.extras[key] for key in sorted(data.extras)},
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def semantic_fingerprint(snapshot: Mapping[str, Any], *, scope: Mapping[str, Any] | None = None) -> str:
    return _fingerprint_data(_load_snapshot(snapshot), scope)


def _rule_reasons(
    previous_component: _Component,
    proposed_component: _Component,
    previous_rules: Mapping[str, Any],
    proposed_rules: Mapping[str, Any],
) -> set[str]:
    reasons: set[str] = set()
    previous_assigned = set(previous_component.rules or ())
    proposed_assigned = set(proposed_component.rules or ())
    for rule_id in proposed_assigned & previous_assigned:
        in_previous = rule_id in previous_rules
        in_proposed = rule_id in proposed_rules
        if in_previous and in_proposed:
            if previous_rules[rule_id] != proposed_rules[rule_id]:
                reasons.add(f"rule_changed:{rule_id}")
        elif in_proposed and not in_previous:
            reasons.add(f"rule_added:{rule_id}")
        elif in_previous and not in_proposed:
            reasons.add(f"rule_removed:{rule_id}")
        else:
            reasons.add(f"rule_missing:{rule_id}")
    for rule_id in proposed_assigned - previous_assigned:
        if rule_id in proposed_rules:
            if rule_id in previous_rules:
                reasons.add(f"rule_assigned:{rule_id}")
            else:
                reasons.add(f"rule_added:{rule_id}")
        elif rule_id in previous_rules:
            reasons.add(f"rule_removed:{rule_id}")
        else:
            reasons.add(f"rule_missing:{rule_id}")
    for rule_id in previous_assigned - proposed_assigned:
        if rule_id in proposed_rules:
            reasons.add(f"rule_unassigned:{rule_id}")
        else:
            reasons.add(f"rule_removed:{rule_id}")
    return reasons


def _cycle_nodes(components: Mapping[str, _Component]) -> set[str]:
    graph: dict[str, set[str]] = {}
    for name, component in components.items():
        if component.needs is None:
            graph[name] = set()
        else:
            graph[name] = {dependency for dependency in component.needs if dependency in components}
    cycles: set[str] = set()
    for name in components:
        pending = list(graph.get(name, ()))
        seen: set[str] = set()
        while pending:
            current = pending.pop()
            if current == name:
                cycles.add(name)
                break
            if current in seen:
                continue
            seen.add(current)
            pending.extend(graph.get(current, ()))
    return cycles


def analyze_change_impact(
    previous: Mapping[str, Any],
    proposed: Mapping[str, Any],
    *,
    scope: Mapping[str, Any] | None = None,
) -> ChangeImpact:
    previous_data = _load_snapshot(previous)
    proposed_data = _load_snapshot(proposed)
    previous_manifest = previous_data.manifest
    proposed_manifest = proposed_data.manifest
    previous_names = set(previous_manifest.components)
    proposed_names = set(proposed_manifest.components)

    global_reasons: set[str] = set()
    previous_scope, previous_problem = _resolve_scope(previous_data, scope)
    proposed_scope, proposed_problem = _resolve_scope(proposed_data, scope)
    if previous_problem == "missing" or proposed_problem == "missing":
        global_reasons.add("scope_missing")
    if previous_problem == "mismatch" or proposed_problem == "mismatch":
        global_reasons.add("scope_mismatch")
    if previous_problem is None and proposed_problem is None and previous_scope != proposed_scope:
        global_reasons.add("scope_mismatch")
    if previous_data.shared_constraints != proposed_data.shared_constraints:
        global_reasons.add("shared_constraints_changed")
    if previous_data.precedence != proposed_data.precedence:
        global_reasons.add("precedence_changed")
    for key in sorted(set(previous_data.extras) | set(proposed_data.extras)):
        previous_value = previous_data.extras.get(key)
        proposed_value = proposed_data.extras.get(key)
        if key not in previous_data.extras or key not in proposed_data.extras or previous_value != proposed_value:
            if key in _POLICY_KEYS:
                global_reasons.add("global_policy_changed")
            else:
                global_reasons.add(f"global_context_changed:{key}")
    for name in sorted(set(previous_data.tool_schemas) | set(proposed_data.tool_schemas)):
        if name not in previous_data.tool_schemas:
            global_reasons.add(f"tool_schema_added:{name}")
        elif name not in proposed_data.tool_schemas:
            global_reasons.add(f"tool_schema_removed:{name}")
        elif previous_data.tool_schemas[name] != proposed_data.tool_schemas[name]:
            global_reasons.add(f"tool_schema_changed:{name}")

    direct_reasons: dict[str, set[str]] = {name: set() for name in proposed_names}
    for name in sorted(proposed_names):
        proposed_component = proposed_manifest.components[name]
        if name in proposed_manifest.duplicates or name in previous_manifest.duplicates:
            direct_reasons[name].add("ambiguous_manifest")
        if name not in previous_names:
            direct_reasons[name].add("component_added")
        for _issue in proposed_component.rule_issues:
            direct_reasons[name].add("ambiguous_manifest")
        for issue in proposed_component.need_issues:
            direct_reasons[name].add(f"ambiguous_dependency:{issue}")
        for dependency in proposed_component.needs or ():
            if dependency not in proposed_names:
                direct_reasons[name].add(f"ambiguous_dependency:unknown_need:{dependency}")
        if name in previous_names:
            previous_component = previous_manifest.components[name]
            for _issue in previous_component.rule_issues:
                direct_reasons[name].add("ambiguous_manifest")
            for issue in previous_component.need_issues:
                direct_reasons[name].add(f"ambiguous_dependency:previous_{issue}")
            if name not in previous_manifest.duplicates and name not in proposed_manifest.duplicates:
                if previous_component.rules is not None and proposed_component.rules is not None:
                    direct_reasons[name].update(
                        _rule_reasons(
                            previous_component,
                            proposed_component,
                            previous_data.rules,
                            proposed_data.rules,
                        )
                    )
                if previous_component.needs is not None and proposed_component.needs is not None:
                    if previous_component.needs != proposed_component.needs:
                        direct_reasons[name].add("dependencies_changed")
                if previous_component.purpose != proposed_component.purpose:
                    direct_reasons[name].add("purpose_changed")
        if proposed_component.rules is not None:
            for rule_id in proposed_component.rules:
                if rule_id not in proposed_data.rules:
                    if rule_id in previous_data.rules:
                        direct_reasons[name].add(f"rule_removed:{rule_id}")
                    else:
                        direct_reasons[name].add(f"rule_missing:{rule_id}")
    for name in _cycle_nodes(proposed_manifest.components):
        direct_reasons[name].add("ambiguous_dependency:cycle")

    needs_map: dict[str, tuple[str, ...]] = {}
    for name, component in proposed_manifest.components.items():
        if component.needs is None:
            needs_map[name] = ()
        else:
            needs_map[name] = tuple(dependency for dependency in component.needs if dependency in proposed_names)
    reverse: dict[str, set[str]] = {name: set() for name in proposed_names}
    for name, dependencies in needs_map.items():
        for dependency in dependencies:
            reverse.setdefault(dependency, set()).add(name)

    direct = {name for name, reasons in direct_reasons.items() if reasons}
    transitive: set[str] = set()
    affected = set(direct)
    transitive_reasons: dict[str, set[str]] = {name: set() for name in proposed_names}
    queue = deque(sorted(direct))
    while queue:
        current = queue.popleft()
        for dependent in sorted(reverse.get(current, ())):
            reason = f"dependency_affected:{current}"
            if dependent in direct:
                direct_reasons[dependent].add(reason)
                continue
            transitive_reasons[dependent].add(reason)
            if dependent not in affected:
                affected.add(dependent)
                transitive.add(dependent)
                queue.append(dependent)

    removed_components = tuple(sorted(previous_names - proposed_names))
    added_components = tuple(sorted(proposed_names - previous_names))
    previous_fingerprint = _fingerprint_data(previous_data, scope)
    proposed_fingerprint = _fingerprint_data(proposed_data, scope)

    if global_reasons:
        final_reasons: dict[str, tuple[str, ...]] = {}
        for name in sorted(proposed_names):
            local = set(direct_reasons.get(name, ())) | set(transitive_reasons.get(name, ()))
            final_reasons[name] = tuple(sorted(local | global_reasons))
        return ChangeImpact(
            reusable_components=(),
            directly_affected=tuple(sorted(proposed_names)),
            transitively_affected=(),
            removed_components=removed_components,
            reasons=final_reasons,
            added_components=added_components,
            global_reasons=tuple(sorted(global_reasons)),
            previous_fingerprint=previous_fingerprint,
            proposed_fingerprint=proposed_fingerprint,
        )

    reasons: dict[str, tuple[str, ...]] = {}
    for name in sorted(direct):
        reasons[name] = tuple(sorted(direct_reasons[name]))
    for name in sorted(transitive):
        reasons[name] = tuple(sorted(transitive_reasons[name]))
    return ChangeImpact(
        reusable_components=tuple(sorted(proposed_names - affected)),
        directly_affected=tuple(sorted(direct)),
        transitively_affected=tuple(sorted(transitive)),
        removed_components=removed_components,
        reasons=reasons,
        added_components=added_components,
        global_reasons=(),
        previous_fingerprint=previous_fingerprint,
        proposed_fingerprint=proposed_fingerprint,
    )
