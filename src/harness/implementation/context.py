from __future__ import annotations

import copy
import re
from collections.abc import Mapping

_DIRECT_METADATA_KEYS = frozenset({"discovery", "conversation_refs"})
_RULE_SCOPED_CONTEXT_KEYS = (
    "approval_workflows",
    "financial_calculations",
    "error_handling_rules",
)
_RULE_SKIP_KEYS = frozenset(
    {
        "id",
        "rule_id",
        "source",
        "reason",
        "rationale",
        "risk",
        "conversation_id",
        "event",
        "person",
        "person_name",
        "role",
        "is_default",
        "status",
    }
)
_GLOBAL_MARKERS = (
    "safety",
    "escalat",
    "security",
    "legal",
    "emergency",
    "injury",
    "harm",
    "privacy",
    "compliance",
    "regardless",
    "global",
    "all rules",
    "always",
    "mandatory",
    "must never",
    "never overrid",
    "cannot be overrid",
    "overrides all",
    "non-negotiable",
)
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "these",
        "those",
        "are",
        "was",
        "were",
        "been",
        "being",
        "has",
        "have",
        "had",
        "not",
        "but",
        "into",
        "onto",
        "over",
        "under",
        "above",
        "below",
        "after",
        "before",
        "until",
        "while",
        "when",
        "where",
        "which",
        "who",
        "what",
        "will",
        "shall",
        "should",
        "could",
        "would",
        "may",
        "can",
        "must",
        "does",
        "did",
        "done",
        "their",
        "there",
        "then",
        "than",
        "them",
        "they",
        "its",
        "it",
        "is",
        "be",
        "to",
        "of",
        "in",
        "on",
        "at",
        "by",
        "as",
        "or",
        "an",
        "a",
        "if",
        "each",
        "every",
        "any",
        "all",
        "only",
        "also",
        "just",
        "still",
        "once",
        "exactly",
        "same",
        "new",
        "via",
        "using",
        "use",
        "used",
        "per",
        "about",
        "make",
        "makes",
        "made",
        "take",
        "takes",
        "taken",
        "rule",
        "rules",
        "event",
        "events",
        "data",
        "value",
        "values",
        "status",
        "state",
        "action",
        "actions",
        "tool",
        "tools",
        "request",
        "requests",
        "requested",
        "requires",
        "require",
        "required",
        "need",
        "needs",
        "needed",
    }
)


def _clone(value):
    return copy.deepcopy(value)


def _component_mapping(component):
    if component is None:
        return None
    if isinstance(component, Mapping):
        return component
    dumper = getattr(component, "model_dump", None)
    if callable(dumper):
        data = dumper()
        if isinstance(data, Mapping):
            return data
    fields = ("name", "purpose", "rules", "needs")
    if any(hasattr(component, field) for field in fields):
        return {field: getattr(component, field) for field in fields if hasattr(component, field)}
    return None


def _declaration(component):
    mapping = _component_mapping(component)
    if mapping is None:
        return {}
    return _clone(dict(mapping))


def _manifest_components(manifest):
    if manifest is None:
        return None
    source = manifest
    if not isinstance(source, (Mapping, list, tuple)):
        dumper = getattr(source, "model_dump", None)
        if callable(dumper):
            source = dumper()
    if isinstance(source, Mapping) and "components" in source:
        source = source["components"]
    if isinstance(source, Mapping):
        items = []
        for key, value in source.items():
            mapping = _component_mapping(value)
            if mapping is None:
                return None
            entry = dict(mapping)
            entry.setdefault("name", key)
            items.append(entry)
        source = items
    if not isinstance(source, (list, tuple)):
        return None
    by_name = {}
    for item in source:
        mapping = _component_mapping(item)
        if mapping is None:
            return None
        name = mapping.get("name")
        if not isinstance(name, str) or not name or name in by_name:
            return None
        by_name[name] = _clone(dict(mapping))
    return by_name


def _index_rules(rules):
    if isinstance(rules, Mapping):
        index = {}
        ordered = []
        for key, value in rules.items():
            if not isinstance(key, str) or not isinstance(value, Mapping):
                return None, None
            if key in index:
                return None, None
            index[key] = value
            ordered.append(value)
        return index, ordered
    if isinstance(rules, (list, tuple)):
        index = {}
        ordered = []
        for value in rules:
            if not isinstance(value, Mapping):
                return None, None
            raw_id = value.get("id")
            if raw_id is None or not isinstance(raw_id, (str, int)):
                return None, None
            key = str(raw_id)
            if not key or key in index:
                return None, None
            index[key] = value
            ordered.append(value)
        return index, ordered
    return None, None


def _string_list(value):
    if not isinstance(value, (list, tuple)):
        return None
    result = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (str, int)):
            return None
        text = str(item).strip()
        if not text:
            return None
        result.append(text)
    return result


def _known_rule_ids(rule_index, contract, context):
    known = set(rule_index or {})
    if isinstance(contract, Mapping):
        raw = contract.get("rule_ids")
        ids = _string_list(raw) if isinstance(raw, (list, tuple)) else None
        if ids:
            known.update(ids)
    if isinstance(context, Mapping):
        raw_rules = context.get("rules")
        if isinstance(raw_rules, Mapping):
            known.update(str(key) for key in raw_rules)
        elif isinstance(raw_rules, (list, tuple)):
            for item in raw_rules:
                if isinstance(item, Mapping):
                    raw_id = item.get("id")
                    if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool):
                        known.add(str(raw_id))
    return {item for item in known if item}


def _iter_text(value, skip_keys=frozenset()):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (Mapping, list, tuple, set)):
        if isinstance(value, Mapping):
            for key, item in value.items():
                if isinstance(key, str) and key in skip_keys:
                    continue
                yield from _iter_text(item, skip_keys)
        else:
            for item in value:
                yield from _iter_text(item, skip_keys)


def _rule_scanner(known_ids):
    ids = sorted((item for item in known_ids if item), key=lambda item: (-len(item), item))
    if not ids:
        return lambda value: set()
    pattern = re.compile(
        r"(?<![A-Za-z0-9_])(?:" + "|".join(re.escape(item) for item in ids) + r")(?![A-Za-z0-9_])"
    )

    def scan(value):
        found = set()
        for text in _iter_text(value):
            found.update(pattern.findall(text))
        return found

    return scan


def _has_global_marker(value):
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, str):
                lowered = key.lower()
                if lowered in {"is_global", "global", "safety", "safety_invariant", "shared"} and item:
                    return True
            if _has_global_marker(item):
                return True
        return False
    if isinstance(value, (list, tuple, set)):
        return any(_has_global_marker(item) for item in value)
    if isinstance(value, str):
        lowered = value.lower()
        return any(marker in lowered for marker in _GLOBAL_MARKERS)
    return False


def _entry_relevant(entry, relevant_ids, scan_rule_ids):
    if not isinstance(entry, Mapping):
        return True
    referenced = scan_rule_ids(entry)
    if referenced & relevant_ids:
        return True
    if not referenced:
        return True
    return _has_global_marker(entry)


def _filter_context_rules(value, relevant_ids, known_ids):
    if isinstance(value, (list, tuple)):
        mappings = [item for item in value if isinstance(item, Mapping)]
        if len(mappings) != len(value):
            return _clone(value)
        if any(item.get("id") is None for item in value):
            return _clone(value)
        return [item for item in value if str(item.get("id")) in relevant_ids]
    if isinstance(value, Mapping):
        keys = {str(key) for key in value}
        if keys and keys <= known_ids:
            return {key: item for key, item in value.items() if str(key) in relevant_ids}
    return _clone(value)


def _slice_context(
    context,
    relevant_ids,
    known_ids,
    kind_certain,
    relevant_kinds,
    known_kinds,
    relevant_tools,
    known_tools,
):
    ctx = _clone(context)
    for key in _DIRECT_METADATA_KEYS:
        ctx.pop(key, None)
    scanner = _rule_scanner(known_ids)
    if "rules" in ctx:
        ctx["rules"] = _filter_context_rules(ctx["rules"], relevant_ids, known_ids)
    if isinstance(ctx.get("rule_precedence"), list):
        ctx["rule_precedence"] = [
            entry
            for entry in ctx["rule_precedence"]
            if _entry_relevant(entry, relevant_ids, scanner)
        ]
    for key in _RULE_SCOPED_CONTEXT_KEYS:
        if isinstance(ctx.get(key), list):
            ctx[key] = [
                entry for entry in ctx[key] if _entry_relevant(entry, relevant_ids, scanner)
            ]
    if kind_certain and isinstance(ctx.get("delivery_types"), list):
        kept = []
        for entry in ctx["delivery_types"]:
            if isinstance(entry, Mapping):
                raw_kind = entry.get("kind") or entry.get("name")
                if isinstance(raw_kind, str):
                    kind = raw_kind.strip()
                    if kind in known_kinds and kind not in relevant_kinds:
                        continue
            kept.append(entry)
        ctx["delivery_types"] = kept
    if kind_certain and isinstance(ctx.get("service_contracts"), list):
        kept = []
        for entry in ctx["service_contracts"]:
            if isinstance(entry, Mapping):
                raw_name = entry.get("name") or entry.get("tool") or entry.get("id")
                if isinstance(raw_name, str):
                    name = raw_name.strip()
                    if name in known_tools and name not in relevant_tools:
                        continue
            kept.append(entry)
        ctx["service_contracts"] = kept
    return ctx


def _strings_lower(value, skip_keys=frozenset()):
    return "\n".join(text for text in _iter_text(value, skip_keys)).lower()


def _tokens(text):
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(text or ""))
    raw = re.findall(r"[a-z0-9]+", spaced.replace("_", " ").replace("-", " ").lower())
    result = set()
    for token in raw:
        if token.endswith("ies") and len(token) > 4:
            token = token[:-3] + "y"
        elif token.endswith("s") and len(token) > 3 and not token.endswith(("ss", "us", "is")):
            token = token[:-1]
        if len(token) < 3 or token in _STOPWORDS:
            continue
        result.add(token)
    return result


def _tokens_match(left, right):
    if left == right:
        return True
    shorter = min(len(left), len(right))
    prefix = 0
    while prefix < shorter and left[prefix] == right[prefix]:
        prefix += 1
    if prefix >= 5:
        return True
    return prefix >= 4 and (prefix == len(left) or prefix == len(right))


def _token_sets_match(left_tokens, right_tokens):
    if not left_tokens or not right_tokens:
        return False
    for left in left_tokens:
        for right in right_tokens:
            if _tokens_match(left, right):
                return True
    return False


def _tool_metadata(tool_name, schema):
    parts = [str(tool_name)]
    if isinstance(schema, Mapping):
        raw_description = schema.get("description")
        if isinstance(raw_description, str):
            parts.append(raw_description)
    return _tokens(" ".join(parts))


def _rule_tool_tokens(rule):
    return _tokens(_strings_lower(rule, _RULE_SKIP_KEYS))


def _name_in_text(name, text):
    lowered = name.lower()
    candidates = {lowered}
    spaced = lowered.replace("_", " ").replace("-", " ")
    if spaced != lowered:
        candidates.add(spaced)
    for candidate in candidates:
        if not candidate:
            continue
        pattern = r"(?<![a-z0-9_])" + re.escape(candidate) + r"(?![a-z0-9_])"
        if re.search(pattern, text):
            return True
    return False


def _names_in_text(names, text):
    found = set()
    for name in names:
        if isinstance(name, str) and name and _name_in_text(name, text):
            found.add(name)
    return found


def _kind_variants(kind):
    lowered = str(kind or "").strip().lower()
    if not lowered:
        return set()
    variants = {lowered}
    variants.add(lowered.replace(".", " ").replace("_", " ").replace("-", " "))
    variants.add(lowered.replace("_", " "))
    variants.add(lowered.replace(".", " "))
    return {item for item in variants if item}


def _rule_kinds(rule, rule_id, policy, policy_kinds, delivery_types, scan_rule_ids):
    matched = set()
    for raw_kind in policy_kinds:
        if rule_id in scan_rule_ids(policy.get(raw_kind)):
            matched.add(raw_kind)
    for field in ("applies_to", "kinds", "delivery_kinds", "delivery_types", "kind", "delivery_kind"):
        raw = rule.get(field)
        if raw is None or raw == "" or raw == []:
            continue
        items = raw if isinstance(raw, (list, tuple)) else [raw]
        explicit_matched = False
        for item in items:
            if not isinstance(item, str) or not item.strip():
                continue
            normalized = item.strip().lower().replace(".", " ").replace("_", " ").replace("-", " ")
            for raw_kind in policy_kinds:
                kind_norm = raw_kind.strip().lower().replace(".", " ").replace("_", " ").replace("-", " ")
                if normalized == kind_norm or normalized in kind_norm or kind_norm in normalized:
                    matched.add(raw_kind)
                    explicit_matched = True
        if items and not explicit_matched:
            return None
    text = _strings_lower(rule, _RULE_SKIP_KEYS)
    for raw_kind in policy_kinds:
        if any(variant in text for variant in _kind_variants(raw_kind)):
            matched.add(raw_kind)
        kind_tools = _policy_tool_fields(policy.get(raw_kind))
        if any(_name_in_text(tool, text) for tool in kind_tools):
            matched.add(raw_kind)
    if isinstance(delivery_types, list):
        for entry in delivery_types:
            if not isinstance(entry, Mapping):
                continue
            raw_kind = entry.get("kind") or entry.get("name")
            if not isinstance(raw_kind, str):
                continue
            kind = raw_kind.strip()
            if kind not in policy_kinds:
                continue
            if rule_id in scan_rule_ids(entry):
                matched.add(kind)
    return matched


def _policy_tool_fields(policy):
    tools = set()
    if not isinstance(policy, Mapping):
        return tools
    for key in (
        "allowed_mutating_tools",
        "allowed_tools",
        "approval_required_tools",
        "required_companion_tools",
        "lookup_tools",
        "tools",
    ):
        value = policy.get(key)
        if isinstance(value, (list, tuple)):
            tools.update(item for item in value if isinstance(item, str) and item)
    for key in ("required_lookups",):
        value = policy.get(key)
        if isinstance(value, (list, tuple)):
            tools.update(item for item in value if isinstance(item, str) and item)
    for key in ("required_lookups_by_rule",):
        value = policy.get(key)
        if isinstance(value, (list, tuple)):
            for entry in value:
                if isinstance(entry, Mapping):
                    for field in ("primary_tool", "tool"):
                        raw = entry.get(field)
                        if isinstance(raw, str) and raw:
                            tools.add(raw)
                    for field in ("required_lookups", "lookup_tools", "tools"):
                        raw = entry.get(field)
                        if isinstance(raw, (list, tuple)):
                            tools.update(item for item in raw if isinstance(item, str) and item)
                elif isinstance(entry, str) and entry:
                    tools.add(entry)
    for key in ("required_links",):
        value = policy.get(key)
        if isinstance(value, (list, tuple)):
            for entry in value:
                if isinstance(entry, Mapping):
                    for field in ("tools", "sequence"):
                        raw = entry.get(field)
                        if isinstance(raw, (list, tuple)):
                            tools.update(item for item in raw if isinstance(item, str) and item)
    return tools


def _policy_scan_tools(policy, universe):
    return {
        name
        for name in universe
        if isinstance(name, str) and name and _name_in_text(name, _strings_lower(policy))
    }


def _contract_tool_universe(contract):
    universe = set()
    tool_schemas = contract.get("tool_schemas")
    if isinstance(tool_schemas, Mapping):
        universe.update(key for key in tool_schemas if isinstance(key, str) and key)
    for key in ("client_tools", "world_tools"):
        value = contract.get(key)
        if isinstance(value, list):
            universe.update(item for item in value if isinstance(item, str) and item)
    evaluate = contract.get("evaluate_contract")
    if isinstance(evaluate, Mapping):
        lookups = evaluate.get("lookup_tools")
        if isinstance(lookups, list):
            universe.update(item for item in lookups if isinstance(item, str) and item)
        identifiers = evaluate.get("identifier_lookup_tools")
        if isinstance(identifiers, Mapping):
            for value in identifiers.values():
                if isinstance(value, str) and value:
                    universe.add(value)
        policy = evaluate.get("delivery_kind_action_policy")
        if isinstance(policy, Mapping):
            for kind_policy in policy.values():
                if isinstance(kind_policy, Mapping):
                    universe.update(_policy_tool_fields(kind_policy))
    return universe


def _validate_contract_shape(contract):
    if not isinstance(contract, Mapping):
        return False
    tool_schemas = contract.get("tool_schemas")
    if tool_schemas is not None and not isinstance(tool_schemas, Mapping):
        return False
    for key in ("client_tools", "world_tools"):
        value = contract.get(key)
        if value is not None and not isinstance(value, list):
            return False
    evaluate = contract.get("evaluate_contract")
    if evaluate is not None:
        if not isinstance(evaluate, Mapping):
            return False
        policy = evaluate.get("delivery_kind_action_policy")
        if policy is not None:
            if not isinstance(policy, Mapping):
                return False
            for kind_policy in policy.values():
                if not isinstance(kind_policy, Mapping):
                    return False
        lookups = evaluate.get("lookup_tools")
        if lookups is not None and not isinstance(lookups, list):
            return False
        identifiers = evaluate.get("identifier_lookup_tools")
        if identifiers is not None and not isinstance(identifiers, Mapping):
            return False
    return True


def _validate_context_shape(context):
    if context is None:
        return False
    if not isinstance(context, Mapping):
        return False
    for key in ("service_contracts", "delivery_types", "rule_precedence"):
        if key in context and not isinstance(context[key], list):
            return False
    for key in _RULE_SCOPED_CONTEXT_KEYS:
        if key in context and not isinstance(context[key], list):
            return False
    return True


def _filter_policy_entry(policy, relevant_ids, known_ids):
    scanner = _rule_scanner(known_ids)
    result = _clone(dict(policy))
    lookups = result.get("required_lookups_by_rule")
    if isinstance(lookups, list):
        kept = []
        for entry in lookups:
            if isinstance(entry, Mapping):
                raw_rule = entry.get("rule_id")
                if raw_rule is not None and str(raw_rule).strip():
                    if str(raw_rule) not in relevant_ids:
                        continue
            kept.append(entry)
        result["required_lookups_by_rule"] = kept
    links = result.get("required_links")
    if isinstance(links, list):
        kept = []
        for entry in links:
            if isinstance(entry, Mapping):
                raw_rule_ids = entry.get("rule_ids")
                if isinstance(raw_rule_ids, (list, tuple)) and raw_rule_ids:
                    ids = {str(item) for item in raw_rule_ids if isinstance(item, (str, int))}
                    if ids and not (ids & relevant_ids):
                        continue
                elif raw_rule_ids is None:
                    scan = scanner(entry)
                    if scan and not (scan & relevant_ids) and not _has_global_marker(entry):
                        continue
            kept.append(entry)
        result["required_links"] = kept
    return result


def _constraint_tools_from_policy(policy, universe):
    tools = set()
    ignored = {
        "allowed_mutating_tools",
        "allowed_tools",
    }
    for key, value in policy.items():
        if key in ignored:
            continue
        if key in ("approval_required_tools", "required_companion_tools", "lookup_tools", "tools"):
            if isinstance(value, list):
                tools.update(item for item in value if isinstance(item, str) and item in universe)
            continue
        if key == "required_lookups_by_rule" and isinstance(value, list):
            for entry in value:
                if isinstance(entry, Mapping):
                    for field in ("primary_tool", "tool"):
                        raw = entry.get(field)
                        if isinstance(raw, str) and raw in universe:
                            tools.add(raw)
                    for field in ("required_lookups", "lookup_tools", "tools"):
                        raw = entry.get(field)
                        if isinstance(raw, list):
                            tools.update(item for item in raw if isinstance(item, str) and item in universe)
            continue
        if key == "required_links" and isinstance(value, list):
            for entry in value:
                if isinstance(entry, Mapping):
                    for field in ("tools", "sequence"):
                        raw = entry.get(field)
                        if isinstance(raw, list):
                            tools.update(item for item in raw if isinstance(item, str) and item in universe)
            continue
        text = _strings_lower(value)
        if text:
            tools.update(_names_in_text(universe, text))
    return tools


def _slice_contract(
    contract,
    rule_index,
    relevant_ids,
    known_ids,
    context,
    tool_universe,
):
    evaluate = contract.get("evaluate_contract")
    policy = evaluate.get("delivery_kind_action_policy") if isinstance(evaluate, Mapping) else None
    policy_kinds = list(policy.keys()) if isinstance(policy, Mapping) else []
    if not isinstance(policy, Mapping) or not policy_kinds or not relevant_ids:
        return _clone(contract), False, set(), set(), set()
    scanner = _rule_scanner(known_ids)
    delivery_types = context.get("delivery_types") if isinstance(context, Mapping) else None
    relevant_kinds = set()
    kind_certain = True
    if len(policy_kinds) == 1:
        relevant_kinds = {policy_kinds[0]}
    else:
        for rule_id in relevant_ids:
            rule = rule_index.get(rule_id)
            if rule is None:
                kind_certain = False
                break
            matched = _rule_kinds(rule, rule_id, policy, policy_kinds, delivery_types, scanner)
            if matched is None or not matched:
                kind_certain = False
                break
            relevant_kinds.update(matched)
    if not kind_certain:
        return _clone(contract), False, set(), set(policy_kinds), set()

    kept_policy = {}
    for raw_kind in policy_kinds:
        if raw_kind not in relevant_kinds:
            continue
        kept_policy[raw_kind] = _filter_policy_entry(policy[raw_kind], relevant_ids, known_ids)

    all_policy_tools = set()
    for kind_policy in kept_policy.values():
        all_policy_tools.update(_policy_tool_fields(kind_policy))
    global_tools = set()
    if isinstance(evaluate, Mapping):
        lookups = evaluate.get("lookup_tools")
        if isinstance(lookups, list):
            global_tools.update(item for item in lookups if isinstance(item, str) and item in tool_universe)
        identifiers = evaluate.get("identifier_lookup_tools")
        if isinstance(identifiers, Mapping):
            for value in identifiers.values():
                if isinstance(value, str) and value in tool_universe:
                    global_tools.add(value)
        for key, value in evaluate.items():
            if key in {
                "delivery_kind_action_policy",
                "lookup_tools",
                "identifier_lookup_tools",
                "rule_actions_by_kind",
                "allowed_imports",
            }:
                continue
            global_tools.update(_names_in_text(tool_universe, _strings_lower(value)))
    for key, value in contract.items():
        if key in {"tool_schemas", "client_tools", "world_tools", "evaluate_contract", "rule_ids"}:
            continue
        global_tools.update(_names_in_text(tool_universe, _strings_lower(value)))

    tool_schemas = contract.get("tool_schemas")
    schema_map = tool_schemas if isinstance(tool_schemas, Mapping) else {}
    metadata = {}
    for tool_name in tool_universe:
        raw_schema = schema_map.get(tool_name) if isinstance(schema_map, Mapping) else None
        metadata[tool_name] = _tool_metadata(tool_name, raw_schema)
    scoped_tools = set()
    mutating_scope = set()
    for kind_policy in kept_policy.values():
        for key in ("allowed_tools", "approval_required_tools", "required_companion_tools"):
            value = kind_policy.get(key)
            if isinstance(value, list):
                scoped_tools.update(item for item in value if isinstance(item, str) and item in tool_universe)
        value = kind_policy.get("allowed_mutating_tools")
        if isinstance(value, list):
            mutating = [item for item in value if isinstance(item, str) and item in tool_universe]
            mutating_scope.update(mutating)
            scoped_tools.update(mutating)

    match_metadata = {name: set(tokens) for name, tokens in metadata.items()}
    if len(scoped_tools) >= 2:
        common_tokens = set.intersection(
            *(match_metadata.get(name, set()) for name in scoped_tools)
        )
        for name in scoped_tools:
            match_metadata[name] = match_metadata.get(name, set()) - common_tokens
    rule_token_matches = {}
    rule_exact_matches = {}
    for rule_id in relevant_ids:
        rule = rule_index.get(rule_id) or {}
        tokens = _rule_tool_tokens(rule)
        text = _strings_lower(rule)
        exact = _names_in_text(tool_universe, text)
        rule_exact_matches[rule_id] = exact
        tokens_found = {
            tool_name
            for tool_name in scoped_tools
            if _token_sets_match(tokens, match_metadata.get(tool_name, set()))
        }
        rule_token_matches[rule_id] = tokens_found

    narrow = bool(relevant_ids) and bool(kept_policy)
    if narrow:
        if mutating_scope:
            for rule_id in relevant_ids:
                matched = rule_token_matches[rule_id] | (rule_exact_matches[rule_id] & mutating_scope)
                if not (matched & mutating_scope):
                    narrow = False
                    break
        if not any(rule_exact_matches[rule_id] or rule_token_matches[rule_id] for rule_id in relevant_ids):
            narrow = False

    constraint_tools = set()
    for kind_policy in kept_policy.values():
        constraint_tools.update(_constraint_tools_from_policy(kind_policy, tool_universe))
    relevant_tools = set(global_tools) | set(constraint_tools)
    for rule_id in relevant_ids:
        relevant_tools.update(rule_exact_matches[rule_id])
        relevant_tools.update(rule_token_matches[rule_id])
    if not narrow:
        relevant_tools.update(all_policy_tools)
        relevant_tools.update(_policy_scan_tools(kept_policy, tool_universe))
    relevant_tools = {name for name in relevant_tools if isinstance(name, str) and name in tool_universe}

    for kind_policy in kept_policy.values():
        for key in (
            "allowed_mutating_tools",
            "allowed_tools",
            "approval_required_tools",
            "required_companion_tools",
        ):
            value = kind_policy.get(key)
            if isinstance(value, list):
                kind_policy[key] = [
                    item
                    for item in value
                    if not isinstance(item, str) or item in relevant_tools or item not in tool_universe
                ]

    sliced = _clone(dict(contract))
    if isinstance(sliced.get("tool_schemas"), Mapping):
        sliced["tool_schemas"] = {
            key: value
            for key, value in sliced["tool_schemas"].items()
            if not isinstance(key, str) or key in relevant_tools
        }
    for key in ("client_tools", "world_tools"):
        raw = sliced.get(key)
        if isinstance(raw, list):
            sliced[key] = [
                item
                for item in raw
                if not isinstance(item, str) or item in relevant_tools
            ]
    if isinstance(sliced.get("evaluate_contract"), Mapping):
        evaluate_copy = sliced["evaluate_contract"]
        evaluate_copy["delivery_kind_action_policy"] = kept_policy
        raw_actions = evaluate_copy.get("rule_actions_by_kind")
        if isinstance(raw_actions, Mapping):
            kept_actions = {}
            for kind, entries in raw_actions.items():
                if kind not in relevant_kinds:
                    continue
                if isinstance(entries, list):
                    kept_entries = []
                    for entry in entries:
                        if isinstance(entry, Mapping):
                            rule_id = entry.get("rule_id")
                            if (isinstance(rule_id, str) and rule_id
                                    and rule_id not in relevant_ids):
                                continue
                        kept_entries.append(_clone(entry))
                    kept_actions[kind] = kept_entries
                else:
                    kept_actions[kind] = _clone(entries)
            evaluate_copy["rule_actions_by_kind"] = kept_actions
    return sliced, True, relevant_kinds, set(policy_kinds), relevant_tools


def _fallback_result(component, manifest_by_name, ruled_component, all_rules, rules_raw, contract, context):
    component_map = _component_mapping(component)
    if component_map is None:
        function = {}
        needs = []
    else:
        function = _clone(dict(component_map))
        raw_needs = component_map.get("needs") if isinstance(component_map, Mapping) else []
        needs = raw_needs if isinstance(raw_needs, (list, tuple)) else []
    dependencies = []
    if isinstance(manifest_by_name, Mapping):
        for need in needs:
            if isinstance(need, str) and need in manifest_by_name:
                dependencies.append(_clone(manifest_by_name[need]))
    if ruled_component is not None:
        rules_value = ruled_component
    elif all_rules is not None:
        rules_value = _clone(all_rules)
    else:
        rules_value = _clone(rules_raw)
    return {
        "function": function,
        "dependencies": dependencies,
        "rules": rules_value,
        "contract": _clone(contract),
        "context": _clone(context),
    }


def build_component_context(component, manifest, rules, contract, context) -> dict:
    component_map = _component_mapping(component)
    rule_index, ordered_rules = _index_rules(rules)
    manifest_by_name = _manifest_components(manifest)
    if component_map is None or rule_index is None:
        return _fallback_result(
            component,
            manifest_by_name,
            None,
            ordered_rules,
            rules,
            contract,
            context,
        )
    raw_component_rules = component_map.get("rules")
    raw_needs = component_map.get("needs")
    if not isinstance(raw_component_rules, (list, tuple)) or not isinstance(raw_needs, (list, tuple)):
        return _fallback_result(
            component,
            manifest_by_name,
            None,
            ordered_rules,
            rules,
            contract,
            context,
        )
    rule_ids = _string_list(raw_component_rules)
    needs = _string_list(raw_needs)
    if rule_ids is None or needs is None:
        return _fallback_result(
            component,
            manifest_by_name,
            None,
            ordered_rules,
            rules,
            contract,
            context,
        )
    dependencies = []
    dependency_manifest_ok = True
    for need in needs:
        if manifest_by_name is None or need not in manifest_by_name:
            dependency_manifest_ok = False
            break
        dependencies.append(_clone(manifest_by_name[need]))
    resolved_rules = []
    rules_resolved = True
    for rule_id in rule_ids:
        if rule_id not in rule_index:
            rules_resolved = False
            break
        resolved_rules.append(_clone(dict(rule_index[rule_id])))
    if not rules_resolved or not dependency_manifest_ok:
        return _fallback_result(
            component,
            manifest_by_name,
            resolved_rules if rules_resolved else None,
            ordered_rules,
            rules,
            contract,
            context,
        )
    if not _validate_contract_shape(contract) or not _validate_context_shape(context):
        return _fallback_result(
            component,
            manifest_by_name,
            resolved_rules,
            ordered_rules,
            rules,
            contract,
            context,
        )

    relevant_ids = set(rule_ids)
    context_copy = _clone(context)
    known_ids = _known_rule_ids(rule_index, contract, context_copy)
    tool_universe = _contract_tool_universe(contract)
    sliced_contract, kind_certain, relevant_kinds, known_kinds, relevant_tools = _slice_contract(
        contract,
        rule_index,
        relevant_ids,
        known_ids,
        context_copy,
        tool_universe,
    )
    if not kind_certain:
        return _fallback_result(
            component,
            manifest_by_name,
            resolved_rules,
            ordered_rules,
            rules,
            contract,
            context,
        )
    sliced_context = _slice_context(
        context_copy,
        relevant_ids,
        known_ids,
        kind_certain,
        relevant_kinds,
        known_kinds,
        relevant_tools,
        tool_universe,
    )
    return {
        "function": _declaration(component),
        "dependencies": dependencies,
        "rules": resolved_rules,
        "contract": sliced_contract,
        "context": sliced_context,
    }
