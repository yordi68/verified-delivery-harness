from __future__ import annotations

import copy
import json
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from harness.config import Settings
from harness.discovery.coverage import CATEGORIES
from harness.discovery.requirements import structured_facts as derive_structured_facts

MONEY_MOVING_CATEGORIES = frozenset({"financial_rules", "approvals"})

_AMOUNT_THRESHOLD_KEYS = (
    "approval_limit_cents",
    "approval_threshold_cents",
    "threshold_cents",
    "limit_cents",
    "amount_cents",
    "fee_cents",
    "label_fee_cents",
)

_RULE_ASSERTIONS = (
    "rule_present_in_saved_mold",
    "rule_present_in_committed_mold",
    "rule_id_unique",
    "rule_identity_matches_committed",
    "statement_non_empty",
    "statement_matches_committed",
    "statement_traceable",
    "category_valid",
    "category_matches_committed",
    "structured_facts_consistent",
    "default_provenance_valid",
)


class _CheckSpecList(list):
    def __init__(self, specs: list[dict[str, Any]], metadata: dict[str, Any]) -> None:
        super().__init__(specs)
        self.metadata = metadata


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _safe_name(value: Any) -> str:
    text = re.sub(r"[^A-Za-z0-9]+", "_", str(value or "")).strip("_")
    return text or "rule"


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else None
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"-?\d+", text):
            return int(text)
    return None


def _num_value(value: Any) -> int | float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else value
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return int(value)
        return float(value)
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if not text:
            return None
        try:
            decimal_value = Decimal(text)
        except (InvalidOperation, ValueError):
            return None
        if not decimal_value.is_finite():
            return None
        if decimal_value == decimal_value.to_integral_value():
            return int(decimal_value)
        return float(decimal_value)
    return None


def _numeric_values(raw: Any) -> list[int | float]:
    if isinstance(raw, (list, tuple, set)):
        out: list[int | float] = []
        for item in raw:
            out.extend(_numeric_values(item))
        return out
    number = _num_value(raw)
    return [number] if number is not None else []


def _numeric_set(raw: Any) -> set[int | float]:
    return set(_numeric_values(raw))


def _stable_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
        default=str,
    )


def _extract_unit_values(statement: str, unit: str) -> set[int | float]:
    text = str(statement or "")
    values: set[int | float] = set()
    if unit == "days":
        values.update(_numeric_set(derive_structured_facts(text).get("days")))
    if unit == "hours":
        singular, plural = "hour", "hours"
    elif unit == "weeks":
        singular, plural = "week", "weeks"
    elif unit == "months":
        singular, plural = "month", "months"
    else:
        singular, plural = "day", "days"
    unit_pattern = rf"(?:{singular}|{plural})"
    for match in re.finditer(
        rf"\b(\d+(?:\.\d+)?)[\s-]*{unit_pattern}\b", text, re.IGNORECASE
    ):
        number = _num_value(match.group(1))
        if number is not None:
            values.add(number)
    for match in re.finditer(
        rf"\b{singular}\s+(\d+(?:\.\d+)?)\b", text, re.IGNORECASE
    ):
        number = _num_value(match.group(1))
        if number is not None:
            values.add(number)
    for match in re.finditer(
        rf"\b\d+(?:\.\d+)?\s*(?:to|through|thru|until|-|–|—|and)\s*(?:{unit_pattern}\s+)?(\d+(?:\.\d+)?)\s*{unit_pattern}\b",
        text,
        re.IGNORECASE,
    ):
        number = _num_value(match.group(1))
        if number is not None:
            values.add(number)
    return values


def _facts_derived_sets(statement: str) -> dict[str, set[int | float]]:
    derived = derive_structured_facts(statement)
    return {
        "amounts_cents": _numeric_set(derived.get("amounts_cents")),
        "percentages": _numeric_set(derived.get("percentages")),
        "counts": _numeric_set(derived.get("counts")),
        "days": _extract_unit_values(statement, "days"),
        "hours": _extract_unit_values(statement, "hours"),
        "weeks": _extract_unit_values(statement, "weeks"),
        "months": _extract_unit_values(statement, "months"),
    }


def _stored_fact_values_by_unit(
    structured_facts: dict[str, Any], unit: str
) -> set[int | float]:
    values: set[int | float] = set()
    for key, raw in structured_facts.items():
        if not isinstance(key, str) or key.startswith("previous_"):
            continue
        if key == unit or key.endswith(f"_{unit}"):
            values.update(_numeric_values(raw))
    return values


def _stored_fact_values_cents(structured_facts: dict[str, Any]) -> set[int | float]:
    values: set[int | float] = set()
    for key, raw in structured_facts.items():
        if not isinstance(key, str) or key.startswith("previous_"):
            continue
        if key == "amounts_cents" or key.endswith("_cents"):
            values.update(_numeric_values(raw))
    return values


def _structured_facts_failures(
    rule: dict[str, Any], statement: str
) -> list[str]:
    structured = rule.get("structured_facts")
    if structured is None:
        structured = {}
    if not isinstance(structured, dict):
        return ["structured_facts must be an object"]
    failures: list[str] = []
    derived = _facts_derived_sets(statement)
    for key, raw in structured.items():
        if not isinstance(key, str) or key.startswith("previous_"):
            continue
        if key == "amounts_cents" or key.endswith("_cents"):
            values = _numeric_set(raw)
            if not values:
                continue
            expected = derived["amounts_cents"]
            if not expected:
                failures.append(
                    f"structured_facts.{key} {sorted(values)} is not supported by statement amounts"
                )
            else:
                missing = values - expected
                if missing:
                    failures.append(
                        f"structured_facts.{key} {sorted(missing)} does not match statement amounts {sorted(expected)}"
                    )
            continue
        matched_unit = None
        for unit in ("days", "hours", "weeks", "months"):
            if key == unit or key.endswith(f"_{unit}"):
                matched_unit = unit
                break
        if matched_unit is not None:
            values = _numeric_set(raw)
            if not values:
                continue
            expected = derived[matched_unit]
            if not expected:
                failures.append(
                    f"structured_facts.{key} {sorted(values)} is not supported by statement {matched_unit}"
                )
            else:
                missing = values - expected
                if missing:
                    failures.append(
                        f"structured_facts.{key} {sorted(missing)} does not match statement {matched_unit} {sorted(expected)}"
                    )
            continue
        if key == "window_value":
            unit = str(structured.get("window_unit") or "").lower().rstrip("s")
            if unit not in derived:
                unit = "days"
            values = _numeric_set(raw)
            if values:
                expected = derived.get(unit, set())
                if not expected:
                    failures.append(
                        f"structured_facts.window_value {sorted(values)} is not supported by statement {unit}"
                    )
                elif values - expected:
                    failures.append(
                        f"structured_facts.window_value {sorted(values - expected)} does not match statement {unit} {sorted(expected)}"
                    )
            continue
        if key == "percentages" or key == "percent" or key.endswith("_percent") or key.endswith("_percentage"):
            values = _numeric_set(raw)
            if not values:
                continue
            expected = derived["percentages"]
            if not expected:
                failures.append(
                    f"structured_facts.{key} {sorted(values)} is not supported by statement percentages"
                )
            elif values - expected:
                failures.append(
                    f"structured_facts.{key} {sorted(values - expected)} does not match statement percentages {sorted(expected)}"
                )
            continue
        if key == "counts" or key.endswith("_count") or key.endswith("_counts"):
            values = _numeric_set(raw)
            if not values:
                continue
            expected = derived["counts"]
            if not expected:
                failures.append(
                    f"structured_facts.{key} {sorted(values)} is not supported by statement counts"
                )
            elif values - expected:
                failures.append(
                    f"structured_facts.{key} {sorted(values - expected)} does not match statement counts {sorted(expected)}"
                )
            continue

    condition = rule.get("condition")
    if isinstance(condition, dict):
        raw_value = condition.get("value")
        value = _num_value(raw_value)
        if value is not None:
            field = str(condition.get("field") or "").lower()
            if "amount" in field or "cent" in field:
                stored_values = _stored_fact_values_cents(structured)
                if stored_values and value not in stored_values:
                    failures.append(
                        f"condition amount {value} does not match structured_facts amounts {sorted(stored_values)}"
                    )
                elif not stored_values and derived["amounts_cents"] and value not in derived["amounts_cents"]:
                    failures.append(
                        f"condition amount {value} does not match statement amounts {sorted(derived['amounts_cents'])}"
                    )
            else:
                for unit in ("days", "hours", "weeks", "months"):
                    if unit in field or field.endswith(unit[:-1]):
                        stored_values = _stored_fact_values_by_unit(structured, unit)
                        if stored_values and value not in stored_values:
                            failures.append(
                                f"condition {unit} {value} does not match structured_facts {sorted(stored_values)}"
                            )
                        elif not stored_values and derived[unit] and value not in derived[unit]:
                            failures.append(
                                f"condition {unit} {value} does not match statement {sorted(derived[unit])}"
                            )
                        break
    return failures


def _source_failures(
    rule: dict[str, Any], known_conversation_ids: set[int] | None
) -> list[str]:
    failures: list[str] = []
    is_default = rule.get("is_default") is True
    source = rule.get("source")
    if is_default:
        if not isinstance(source, dict) or not source:
            failures.append("default rule missing source/default marker")
        if not str(rule.get("rationale") or "").strip():
            failures.append("default rule missing rationale")
        if not str(rule.get("risk") or "").strip():
            failures.append("default rule missing risk")
        if not str(rule.get("reason") or "").strip():
            failures.append("default rule missing reason")
        return failures
    if not isinstance(source, dict) or not source:
        failures.append("rule missing source object")
    else:
        cid = _as_int(source.get("conversation_id"))
        if cid is None:
            failures.append("rule source missing numeric conversation_id")
        elif known_conversation_ids is not None and cid not in known_conversation_ids:
            failures.append(f"rule source conversation_id {cid} is not known")
    if not str(rule.get("reason") or "").strip():
        failures.append("rule missing reason")
    needs_change_provenance = (
        rule.get("status") == "modified" or rule.get("modified_by_order") is not None
    )
    if needs_change_provenance:
        change = source.get("change") if isinstance(source, dict) else None
        if not isinstance(change, dict):
            failures.append("modified rule source missing change provenance")
        else:
            change_cid = _as_int(change.get("conversation_id"))
            if change_cid is None:
                failures.append("modified rule source.change missing numeric conversation_id")
            elif known_conversation_ids is not None and change_cid not in known_conversation_ids:
                failures.append(f"modified rule source.change conversation_id {change_cid} is not known")
    return failures


def _rule_matches(rules: Any, rule_id: str) -> list[dict[str, Any]]:
    if not isinstance(rules, list):
        return []
    matches: list[dict[str, Any]] = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        raw_id = rule.get("id")
        if raw_id is None:
            continue
        if str(raw_id).strip() == rule_id:
            matches.append(rule)
    return matches


def _evaluate_rule_once(
    spec: dict[str, Any],
    saved_mold: dict[str, Any],
    committed_mold: dict[str, Any] | None,
    known_conversation_ids: set[int] | None,
) -> tuple[list[str], dict[str, Any]]:
    failures: list[str] = []
    details: dict[str, Any] = {"missing_rule": False}
    rule_id = str(spec.get("rule_id") or "").strip()
    if not rule_id:
        failures.append("check spec is missing a rule_id")
        return failures, details
    if not isinstance(saved_mold, dict):
        failures.append("saved mold is not an object")
        return failures, details
    saved_rules = saved_mold.get("rules")
    if not isinstance(saved_rules, list):
        failures.append("saved mold rules is not a list")
        return failures, details
    saved_matches = _rule_matches(saved_rules, rule_id)
    if not saved_matches:
        failures.append(f"rule {rule_id} is missing from saved mold")
        details["missing_rule"] = True
        details["missing_saved"] = True
    elif len(saved_matches) > 1:
        failures.append(f"duplicate rule id {rule_id} in saved mold")
    rule = saved_matches[0] if saved_matches else None

    committed_rule: dict[str, Any] | None = None
    if committed_mold is not None:
        if not isinstance(committed_mold, dict):
            failures.append("committed mold is not an object")
        else:
            committed_rules = committed_mold.get("rules")
            if not isinstance(committed_rules, list):
                failures.append("committed mold rules is not a list")
            else:
                committed_matches = _rule_matches(committed_rules, rule_id)
                if not committed_matches:
                    failures.append(f"rule {rule_id} is missing from committed mold")
                    details["missing_rule"] = True
                    details["missing_committed"] = True
                elif len(committed_matches) > 1:
                    failures.append(f"duplicate rule id {rule_id} in committed mold")
                committed_rule = committed_matches[0] if committed_matches else None

    if rule is None:
        return failures, details
    category = rule.get("category")
    statement = rule.get("statement")
    details["category"] = category
    details["is_default"] = rule.get("is_default")
    if not isinstance(category, str) or not category or category not in CATEGORIES:
        failures.append(f"rule {rule_id} has invalid category {category!r}")
    spec_category = spec.get("category")
    if spec_category is not None and category != spec_category:
        failures.append(
            f"rule {rule_id} category {category!r} does not match examiner spec {spec_category!r}"
        )
    if not isinstance(statement, str) or not statement.strip():
        failures.append(f"rule {rule_id} statement is empty")
    else:
        spec_statement = spec.get("statement")
        if spec_statement is not None and statement != spec_statement:
            failures.append(f"rule {rule_id} statement does not match examiner spec")
    if "is_default" in spec and bool(rule.get("is_default")) != bool(spec.get("is_default")):
        failures.append(
            f"rule {rule_id} is_default {bool(rule.get('is_default'))} does not match examiner spec {bool(spec.get('is_default'))}"
        )
    failures.extend(
        f"rule {rule_id}: {item}"
        for item in _source_failures(rule, known_conversation_ids)
    )
    failures.extend(
        f"rule {rule_id}: {item}"
        for item in _structured_facts_failures(rule, str(statement or ""))
    )
    if committed_rule is not None and rule is not None:
        for field, label in (
            ("category", "category"),
            ("statement", "statement"),
            ("is_default", "default flag"),
            ("structured_facts", "structured_facts"),
            ("source", "source"),
            ("condition", "condition"),
        ):
            if _stable_json(rule.get(field)) != _stable_json(committed_rule.get(field)):
                failures.append(
                    f"rule {rule_id} {label} differs between saved and committed mold"
                )
        if isinstance(committed_rule.get("statement"), str) and not committed_rule.get("statement", "").strip():
            failures.append(f"rule {rule_id} committed statement is empty")
        committed_category = committed_rule.get("category")
        if not isinstance(committed_category, str) or committed_category not in CATEGORIES:
            failures.append(
                f"rule {rule_id} committed mold has invalid category {committed_category!r}"
            )
    return failures, details


def generate_checks(
    mold: dict, *, product_id: str, version: str
) -> list[dict[str, Any]]:
    if not isinstance(mold, dict):
        raise ValueError("mold must be a JSON object/dict")
    rules = mold.get("rules")
    if rules is None:
        raise ValueError("mold.rules must be a list")
    if not isinstance(rules, list):
        raise ValueError("mold.rules must be a list")
    generated_at = _now_iso()
    specs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    used_names: set[str] = set()
    rule_ids: list[str] = []
    for index, rule in enumerate(rules):
        if not isinstance(rule, dict):
            raise ValueError(f"rule at index {index} must be an object")
        raw_id = rule.get("id")
        if raw_id is None or isinstance(raw_id, bool):
            raise ValueError(f"rule at index {index} is missing a non-empty id")
        rule_id = str(raw_id).strip()
        if not rule_id:
            raise ValueError(f"rule at index {index} is missing a non-empty id")
        if rule_id in seen_ids:
            raise ValueError(f"duplicate rule id {rule_id}")
        category = rule.get("category")
        if not isinstance(category, str) or not category.strip():
            raise ValueError(f"rule {rule_id} is missing a category")
        statement = rule.get("statement")
        if not isinstance(statement, str) or not statement.strip():
            raise ValueError(f"rule {rule_id} is missing a statement")
        base_name = f"examiner_rule_{_safe_name(rule_id)}_{_safe_name(category)}"
        check_name = base_name
        suffix = 2
        while check_name in used_names:
            check_name = f"{base_name}_{suffix}"
            suffix += 1
        used_names.add(check_name)
        seen_ids.add(rule_id)
        rule_ids.append(rule_id)
        repeat_runs = 2 if category in MONEY_MOVING_CATEGORIES else 1
        specs.append(
            {
                "check_name": check_name,
                "rule_id": rule_id,
                "category": category,
                "statement": statement,
                "kind": "rule_contract",
                "assertions": list(_RULE_ASSERTIONS),
                "repeat_runs": repeat_runs,
                "is_default": bool(rule.get("is_default")),
                "product_id": product_id,
                "version": version,
                "generated_at": generated_at,
                "rule_index": index,
            }
        )
    metadata = {
        "schema_version": "1",
        "product_id": product_id,
        "version": version,
        "rule_count": len(specs),
        "generated_at": generated_at,
        "rule_ids": list(rule_ids),
        "coverage": {
            "rule_ids": list(rule_ids),
            "covered_rule_ids": [spec["rule_id"] for spec in specs],
            "missing_rule_ids": [],
            "check_count": len(specs),
            "rule_count": len(rule_ids),
        },
        "checks": specs,
    }
    return _CheckSpecList(specs, metadata)


def _safe_path_segment(value: Any, label: str) -> str:
    text = str(value or "").strip()
    if not text or text in {".", ".."} or "/" in text or "\\" in text:
        raise ValueError(f"invalid {label} for examiner path: {value!r}")
    return text


def write_check_specs(
    settings: Settings,
    product_id: str,
    version: str,
    specs: list[dict[str, Any]],
) -> Path:
    safe_product = _safe_path_segment(product_id, "product_id")
    safe_version = _safe_path_segment(version, "version")
    if ".." in safe_version:
        raise ValueError(f"invalid version for examiner path: {version!r}")
    spec_list = list(specs or [])
    metadata = getattr(specs, "metadata", None)
    if not isinstance(metadata, dict):
        generated_at = None
        rule_ids: list[str] = []
        for spec in spec_list:
            if isinstance(spec, dict):
                if generated_at is None and spec.get("generated_at"):
                    generated_at = spec.get("generated_at")
                rid = spec.get("rule_id")
                if rid is not None:
                    rule_ids.append(str(rid))
        metadata = {
            "product_id": safe_product,
            "version": safe_version,
            "rule_count": len(spec_list),
            "generated_at": generated_at or _now_iso(),
            "rule_ids": rule_ids,
            "coverage": {
                "rule_ids": rule_ids,
                "covered_rule_ids": rule_ids,
                "missing_rule_ids": [],
                "check_count": len(spec_list),
                "rule_count": len(rule_ids),
            },
        }
    document = {
        "schema_version": str(metadata.get("schema_version") or "1"),
        "product_id": safe_product,
        "version": safe_version,
        "rule_count": len(spec_list),
        "generated_at": str(metadata.get("generated_at") or _now_iso()),
        "rule_ids": list(metadata.get("rule_ids") or []),
        "coverage": copy.deepcopy(metadata.get("coverage") or {}),
        "checks": spec_list,
    }
    path = settings.data_dir / "examiner" / safe_product / f"v{safe_version}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return path


def evaluate_checks(
    specs: list[dict[str, Any]] | dict[str, Any],
    *,
    saved_mold: dict,
    committed_mold: dict | None,
    known_conversation_ids: set[int] | None = None,
) -> dict[str, Any]:
    if isinstance(specs, dict):
        spec_list = list(specs.get("checks") or [])
    elif isinstance(specs, (list, tuple)):
        spec_list = [spec for spec in specs if isinstance(spec, dict)]
    else:
        spec_list = []
    saved_rules = saved_mold.get("rules") if isinstance(saved_mold, dict) else None
    saved_rule_list = saved_rules if isinstance(saved_rules, list) else []
    if not spec_list:
        if not saved_rule_list:
            placeholder = isinstance(saved_mold, dict) and saved_mold.get("placeholder") is True
            return {
                "passed": True,
                "skipped": True,
                "reason": "no_rules_legacy_placeholder",
                "placeholder": placeholder,
                "rule_count": 0,
                "checks": [],
                "failed_rules": [],
                "missing_rules": [],
                "uncovered_rules": [],
                "saved_rule_count": 0,
            }
        uncovered = sorted(
            {
                str(rule.get("id"))
                for rule in saved_rule_list
                if isinstance(rule, dict) and rule.get("id") not in (None, "")
            }
        )
        return {
            "passed": False,
            "skipped": False,
            "reason": "no_checks_for_rules",
            "rule_count": 0,
            "checks": [],
            "failed_rules": uncovered,
            "missing_rules": [],
            "uncovered_rules": uncovered,
            "saved_rule_count": len(saved_rule_list),
        }

    checks: list[dict[str, Any]] = []
    missing_rules: set[str] = set()
    for spec in spec_list:
        rule_id = str(spec.get("rule_id") or "").strip()
        category = spec.get("category")
        if category is None:
            matches = _rule_matches(saved_rule_list, rule_id)
            if matches:
                category = matches[0].get("category")
        default_runs = 2 if category in MONEY_MOVING_CATEGORIES else 1
        raw_repeat = spec.get("repeat_runs")
        repeat_runs = _as_int(raw_repeat)
        if repeat_runs is None or repeat_runs < 1:
            repeat_runs = default_runs
        runs: list[dict[str, Any]] = []
        all_failures: list[str] = []
        last_details: dict[str, Any] = {}
        for run_number in range(1, repeat_runs + 1):
            run_failures, run_details = _evaluate_rule_once(
                spec,
                saved_mold,
                committed_mold,
                known_conversation_ids,
            )
            last_details = run_details
            if run_details.get("missing_rule"):
                if rule_id:
                    missing_rules.add(rule_id)
            unique_run_failures = list(dict.fromkeys(run_failures))
            runs.append(
                {
                    "run": run_number,
                    "outcome": "passed" if not unique_run_failures else "failed",
                    "failures": unique_run_failures,
                }
            )
            all_failures.extend(unique_run_failures)
        outcome = "passed" if all(run["outcome"] == "passed" for run in runs) else "failed"
        unique_failures = list(dict.fromkeys(all_failures))
        check_name = str(
            spec.get("check_name")
            or f"examiner_rule_{_safe_name(rule_id)}_{_safe_name(category)}"
        )
        checks.append(
            {
                "rule_id": rule_id,
                "check_name": check_name,
                "category": category,
                "outcome": outcome,
                "repeat_runs": repeat_runs,
                "runs": runs,
                "details": {
                    "failures": unique_failures,
                    "is_money_moving": category in MONEY_MOVING_CATEGORIES,
                    "statement": spec.get("statement"),
                    "expected_category": spec.get("category"),
                    "actual_category": last_details.get("category"),
                    "is_default": last_details.get("is_default"),
                },
            }
        )

    spec_rule_ids = {str(spec.get("rule_id") or "").strip() for spec in spec_list}
    all_rule_ids: set[str] = set()
    for mold in (saved_mold, committed_mold):
        if not isinstance(mold, dict):
            continue
        rules = mold.get("rules")
        if not isinstance(rules, list):
            continue
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            raw_id = rule.get("id")
            if raw_id is not None and str(raw_id).strip():
                all_rule_ids.add(str(raw_id).strip())
    uncovered_rules = sorted(all_rule_ids - spec_rule_ids)
    failed_rules = sorted(
        {
            check["rule_id"]
            for check in checks
            if check["outcome"] == "failed" and check["rule_id"]
        }
        | set(uncovered_rules)
    )
    missing_list = sorted(missing_rules)
    passed = not failed_rules and not missing_list
    return {
        "passed": passed,
        "skipped": False,
        "reason": None,
        "rule_count": len(checks),
        "checks": checks,
        "failed_rules": failed_rules,
        "missing_rules": missing_list,
        "uncovered_rules": uncovered_rules,
        "saved_rule_count": len(saved_rule_list),
    }


def _mutation(
    mutation_id: str,
    name: str,
    description: str,
    rule_id: str,
    expected_detection: list[str],
    saved_mold: dict[str, Any],
    committed_mold: dict[str, Any],
) -> dict[str, Any]:
    return {
        "id": mutation_id,
        "name": name,
        "description": description,
        "rule_id": rule_id,
        "expected_detection": list(expected_detection),
        "saved_mold": saved_mold,
        "committed_mold": committed_mold,
    }


def _copy_pair(mold: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    saved = copy.deepcopy(mold)
    committed = copy.deepcopy(mold)
    return saved, committed


def _rules_for(mold: dict[str, Any]) -> list[Any]:
    rules = mold.get("rules")
    return rules if isinstance(rules, list) else []


def _threshold_target(rules: list[dict[str, Any]]) -> dict[str, Any]:
    for rule in rules:
        structured = rule.get("structured_facts")
        if isinstance(structured, dict):
            for key in _AMOUNT_THRESHOLD_KEYS:
                if _num_value(structured.get(key)) is not None:
                    return rule
            amounts = structured.get("amounts_cents")
            if _numeric_values(amounts):
                return rule
    for rule in rules:
        if str(rule.get("category") or "") in MONEY_MOVING_CATEGORIES:
            return rule
    for rule in rules:
        if "$" in str(rule.get("statement") or ""):
            return rule
    return rules[0]


def _mutate_threshold(rule: dict[str, Any]) -> bool:
    structured = rule.get("structured_facts")
    if not isinstance(structured, dict):
        structured = {}
        rule["structured_facts"] = structured
    for key in _AMOUNT_THRESHOLD_KEYS:
        value = _num_value(structured.get(key))
        if value is not None:
            new_value = int(value) + 7777 if isinstance(value, int) or float(value).is_integer() else value + 77.77
            structured[key] = new_value
            return True
    amounts = structured.get("amounts_cents")
    values = _numeric_values(amounts)
    if values:
        changed = []
        for value in values:
            if isinstance(value, int) or float(value).is_integer():
                changed.append(int(value) + 7777)
            else:
                changed.append(value + 77.77)
        structured["amounts_cents"] = changed
        return True
    statement = str(rule.get("statement") or "")
    if "$" in statement:
        match = re.search(r"\$\s*(\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)", statement)
        if match is not None:
            number = _num_value(match.group(1))
            if number is not None:
                replacement = _num_value(f"{number * 2}") if isinstance(number, int) else number * 2
                rule["statement"] = statement.replace(match.group(0), f"${replacement}", 1)
                return True
    structured["approval_limit_cents"] = 12345678
    return False


def _flip_structured_fact(rule: dict[str, Any]) -> bool:
    structured = rule.get("structured_facts")
    if not isinstance(structured, dict):
        structured = {}
        rule["structured_facts"] = structured
    preferred_units = ("days", "hours", "weeks", "months")
    for key, raw in list(structured.items()):
        if not isinstance(key, str) or key.startswith("previous_"):
            continue
        if key in preferred_units or any(key.endswith(f"_{unit}") for unit in preferred_units):
            values = _numeric_values(raw)
            if values:
                if isinstance(raw, (list, tuple)):
                    structured[key] = [int(values[0]) + 137 if isinstance(values[0], int) or float(values[0]).is_integer() else values[0] + 13.7] + list(raw[1:])
                else:
                    value = values[0]
                    structured[key] = int(value) + 137 if isinstance(value, int) or float(value).is_integer() else value + 13.7
                return True
    for key, raw in list(structured.items()):
        if not isinstance(key, str) or key.startswith("previous_"):
            continue
        if key == "amounts_cents" or key.endswith("_cents") or key == "percentages" or key.endswith("_percent") or key == "counts" or key.endswith("_count") or key.endswith("_counts"):
            values = _numeric_values(raw)
            if values:
                if isinstance(raw, (list, tuple)):
                    structured[key] = [int(values[0]) + 137 if isinstance(values[0], int) or float(values[0]).is_integer() else values[0] + 13.7] + list(raw[1:])
                else:
                    value = values[0]
                    structured[key] = int(value) + 137 if isinstance(value, int) or float(value).is_integer() else value + 13.7
                return True
    structured["days"] = 987654321
    return True


def planted_bug_mutations(mold: dict) -> list[dict[str, Any]]:
    if not isinstance(mold, dict):
        raise ValueError("mold must be a JSON object/dict")
    rules = _rules_for(mold)
    dict_rules = [rule for rule in rules if isinstance(rule, dict) and rule.get("id") not in (None, "")]
    if not dict_rules:
        return []
    mutations: list[dict[str, Any]] = []
    first = dict_rules[0]
    first_id = str(first.get("id"))

    saved, committed = _copy_pair(mold)
    for target_mold in (saved, committed):
        target_rules = _rules_for(target_mold)
        for index, rule in enumerate(target_rules):
            if isinstance(rule, dict) and str(rule.get("id")) == first_id:
                del target_rules[index]
                break
    mutations.append(
        _mutation(
            "drop_rule",
            "drop_rule",
            f"Remove rule {first_id} from saved and committed molds",
            first_id,
            [first_id],
            saved,
            committed,
        )
    )

    saved, committed = _copy_pair(mold)
    threshold_rule_id = first_id
    for target_mold in (saved, committed):
        target_rules = [rule for rule in _rules_for(target_mold) if isinstance(rule, dict)]
        target = _threshold_target(target_rules)
        threshold_rule_id = str(target.get("id"))
        _mutate_threshold(target)
    mutations.append(
        _mutation(
            "change_threshold",
            "change_money_or_approval_threshold",
            f"Change a money/approval threshold on rule {threshold_rule_id}",
            threshold_rule_id,
            [threshold_rule_id],
            saved,
            committed,
        )
    )

    saved, committed = _copy_pair(mold)
    target_id = first_id
    financial = [rule for rule in _rules_for(saved) if isinstance(rule, dict) and str(rule.get("category")) == "financial_rules"]
    if financial:
        target_id = str(financial[0].get("id"))
    for target_mold in (saved, committed):
        for rule in _rules_for(target_mold):
            if isinstance(rule, dict) and str(rule.get("id")) == target_id:
                old_category = str(rule.get("category") or "")
                rule["category"] = "inputs" if old_category != "inputs" else "financial_rules"
                break
    mutations.append(
        _mutation(
            "change_category",
            "change_rule_category",
            f"Change category of rule {target_id} to a different valid category",
            target_id,
            [target_id],
            saved,
            committed,
        )
    )

    saved, committed = _copy_pair(mold)
    source_target = None
    for rule in _rules_for(saved):
        if not isinstance(rule, dict):
            continue
        if rule.get("is_default") is not True and isinstance(rule.get("source"), dict) and _as_int(rule.get("source", {}).get("conversation_id")) is not None:
            source_target = rule
            break
    if source_target is None:
        for rule in _rules_for(saved):
            if isinstance(rule, dict) and rule.get("is_default") is not True:
                source_target = rule
                break
    if source_target is None:
        source_target = next(rule for rule in _rules_for(saved) if isinstance(rule, dict))
    source_id = str(source_target.get("id"))
    for target_mold in (saved, committed):
        for rule in _rules_for(target_mold):
            if isinstance(rule, dict) and str(rule.get("id")) == source_id:
                rule.pop("source", None)
                if rule.get("is_default") is True:
                    rule["is_default"] = False
                break
    mutations.append(
        _mutation(
            "remove_source",
            "remove_rule_source",
            f"Remove source/conversation grounding from rule {source_id}",
            source_id,
            [source_id],
            saved,
            committed,
        )
    )

    saved = copy.deepcopy(mold)
    committed = copy.deepcopy(mold)
    tamper_target = next(rule for rule in _rules_for(committed) if isinstance(rule, dict))
    tamper_id = str(tamper_target.get("id"))
    old_statement = str(tamper_target.get("statement") or "")
    tamper_target["statement"] = (old_statement + " " if old_statement else "") + "Tampered committed statement."
    old_category = str(tamper_target.get("category") or "")
    tamper_target["category"] = "inputs" if old_category != "inputs" else "financial_rules"
    mutations.append(
        _mutation(
            "tamper_committed",
            "tamper_committed_mold",
            f"Rewrite statement and category of rule {tamper_id} only in the committed mold",
            tamper_id,
            [tamper_id],
            saved,
            committed,
        )
    )

    saved, committed = _copy_pair(mold)
    for target_mold in (saved, committed):
        target_rules = _rules_for(target_mold)
        first_rule = next(rule for rule in target_rules if isinstance(rule, dict) and str(rule.get("id")) == first_id)
        target_rules.append(copy.deepcopy(first_rule))
    mutations.append(
        _mutation(
            "duplicate_rule_id",
            "duplicate_rule_id",
            f"Duplicate rule id {first_id}",
            first_id,
            [first_id],
            saved,
            committed,
        )
    )

    saved, committed = _copy_pair(mold)
    for target_mold in (saved, committed):
        target = next(rule for rule in _rules_for(target_mold) if isinstance(rule, dict) and str(rule.get("id")) == first_id)
        if target.get("is_default") is True:
            target.pop("rationale", None)
            target.pop("risk", None)
            target["rationale"] = ""
            target["risk"] = ""
        else:
            target["is_default"] = True
            target.pop("rationale", None)
            target.pop("risk", None)
    mutations.append(
        _mutation(
            "default_provenance",
            "remove_default_flag_or_provenance",
            f"Tamper default flag/provenance on rule {first_id}",
            first_id,
            [first_id],
            saved,
            committed,
        )
    )

    saved, committed = _copy_pair(mold)
    fact_target_id = first_id
    for target_mold in (saved, committed):
        target_rules = [rule for rule in _rules_for(target_mold) if isinstance(rule, dict)]
        target = next((rule for rule in target_rules if rule.get("structured_facts")), target_rules[0])
        fact_target_id = str(target.get("id"))
        _flip_structured_fact(target)
    mutations.append(
        _mutation(
            "flip_structured_fact",
            "flip_structured_fact_value",
            f"Flip a structured_facts value on rule {fact_target_id} while leaving its statement unchanged",
            fact_target_id,
            [fact_target_id],
            saved,
            committed,
        )
    )
    return mutations


def run_mutation_suite(
    mold: dict, specs: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    if not isinstance(mold, dict):
        raise ValueError("mold must be a JSON object/dict")
    product_id = str(mold.get("product_id") or "unknown")
    version = str(mold.get("version") or "unknown")
    if specs is None:
        generated = generate_checks(mold, product_id=product_id, version=version)
        spec_list: list[dict[str, Any]] = list(generated)
    elif isinstance(specs, dict):
        spec_list = list(specs.get("checks") or [])
    else:
        spec_list = list(specs)
    mutations = planted_bug_mutations(mold)
    report_mutations: list[dict[str, Any]] = []
    caught_count = 0
    for mutation in mutations:
        summary = evaluate_checks(
            spec_list,
            saved_mold=mutation["saved_mold"],
            committed_mold=mutation["committed_mold"],
        )
        failed_checks = [
            check for check in summary.get("checks") or [] if check.get("outcome") == "failed"
        ]
        detected_by = sorted(
            {
                str(check.get("rule_id"))
                for check in failed_checks
                if check.get("rule_id")
            }
            | set(summary.get("missing_rules") or [])
        )
        caught = bool(failed_checks) or bool(summary.get("missing_rules"))
        if caught:
            caught_count += 1
        failure_messages: list[str] = []
        for check in failed_checks:
            for failure in (check.get("details") or {}).get("failures") or []:
                failure_messages.append(str(failure))
        report_mutations.append(
            {
                "id": mutation["id"],
                "name": mutation["name"],
                "description": mutation["description"],
                "rule_id": mutation["rule_id"],
                "expected_detection": mutation["expected_detection"],
                "caught": caught,
                "detected_by": detected_by,
                "failed_checks": [check.get("check_name") for check in failed_checks],
                "failed_rules": summary.get("failed_rules") or [],
                "missing_rules": summary.get("missing_rules") or [],
                "failure_messages": list(dict.fromkeys(failure_messages))[:20],
            }
        )
    total = len(report_mutations)
    missed_count = total - caught_count
    return {
        "product_id": product_id,
        "version": version,
        "generated_at": _now_iso(),
        "rule_count": len([rule for rule in _rules_for(mold) if isinstance(rule, dict)]),
        "spec_count": len(spec_list),
        "total": total,
        "caught": caught_count,
        "missed": missed_count,
        "all_caught": missed_count == 0,
        "mutations": report_mutations,
    }
