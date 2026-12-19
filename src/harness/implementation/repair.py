"""Bounded, targeted behavioral repair for modular implementations.

Behavioral validation can reject an assembled product even when every function
is syntactically valid.  This module attributes a failed behavioral result to
the components that own the failed public rules (plus their dependents), and
builds safe repair contexts that contain only public mold/contract data,
public rule IDs and the previous generated source.  Raw behavioral errors can
contain private probe input/output details, so they are never copied into a
model prompt.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections import defaultdict, deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from harness.implementation.manifest import Manifest

MAX_REPAIR_ROUNDS = 2
PROGRESS_SCHEMA = "forge-behavior-repair-progress-v1"
SUMMARY_SCHEMA = "forge-behavior-repair-v1"

_COVERAGE_ERROR = "behavioral checks exercised no business rules"
_UNTESTED_CRITICAL_RE = re.compile(r"^untested_critical_money_rule:\s*(.+?)\s*$")
_CONTRACT_ERROR_RES = (
    re.compile(r"^decision contract\b"),
    re.compile(r"^public contract violation\b"),
    re.compile(r"^contract violation\b"),
    re.compile(r"^evaluate result (?:must|does)\b"),
    re.compile(r"^invalid status\b"),
    re.compile(r"^summary must be\b"),
    re.compile(r"^requires_approval must be\b"),
    re.compile(r"^amount_cents must be\b"),
    re.compile(r"^actions(?:\[\d+\])?(?:\.arguments)? must\b"),
    re.compile(r"^actions\[\d+\] must have a non-empty tool$"),
    re.compile(r"^lookup(?:\[\d+\])? must\b"),
    re.compile(r"^lookup\[\d+\] must have a non-empty tool$"),
    re.compile(r"^forbidden_tools must be\b"),
    re.compile(r"^required_tools must be\b"),
    re.compile(r"^allowed_tools must be\b"),
)

REPAIR_GUIDANCE = (
    "Behavioral repair: public behavioral validation failed for the listed public "
    "rule IDs or public contract. Return one corrected function only, preserving the "
    "declared function name, (delivery, facts) signature and declared dependencies. "
    "Fix the behavior using only the supplied public mold, rules and public contract. "
    "Do not access files, environment, network, tests, hidden cases or undeclared "
    "globals, and do not change any other component."
)


class BehaviorRepairError(ValueError):
    """Base error for unsafe or exhausted behavioral repair."""


class UnsafeAttribution(BehaviorRepairError):
    """Raised when a behavioral failure cannot be safely attributed."""


class UnsafeRepairCandidate(BehaviorRepairError):
    """Raised when a repair candidate is malformed or unsafe."""


class RepairExhausted(BehaviorRepairError):
    """Raised when bounded behavioral repair rounds are exhausted."""


@dataclass(frozen=True)
class Attribution:
    affected: tuple[str, ...]
    failed_rule_ids: tuple[str, ...]
    contract_violation: bool
    reasons: dict[str, tuple[str, ...]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "affected_components": list(self.affected),
            "failed_rule_ids": list(self.failed_rule_ids),
            "contract_violation": self.contract_violation,
            "reasons": {
                name: list(self.reasons[name]) for name in sorted(self.reasons)
            },
        }


def _ordered_plan(plan: Any, rule_ids: list[str]) -> tuple[Manifest, list[Any]]:
    if not isinstance(rule_ids, (list, tuple)) or not rule_ids:
        raise UnsafeAttribution("public rule IDs are missing")
    ids: list[str] = []
    for rule_id in rule_ids:
        if not isinstance(rule_id, str) or not rule_id.strip():
            raise UnsafeAttribution("public rule IDs are malformed")
        ids.append(rule_id)
    if len(set(ids)) != len(ids):
        raise UnsafeAttribution("public rule IDs are not unique")
    try:
        if isinstance(plan, Manifest):
            parsed = plan
        elif hasattr(plan, "ordered") and hasattr(plan, "components"):
            parsed = plan
        else:
            parsed = Manifest.model_validate(plan)
        ordered = parsed.ordered(ids)
        normalized = Manifest(components=ordered)
    except Exception:
        raise UnsafeAttribution("component manifest is invalid") from None
    return normalized, ordered


def _is_contract_error(message: str) -> bool:
    return any(pattern.search(message) for pattern in _CONTRACT_ERROR_RES)


def attribute_behavior_failure(
    behavior: Any,
    plan: Any,
    rule_ids: list[str] | tuple[str, ...],
    rules: Mapping[str, Any] | None = None,
) -> Attribution:
    """Attribute a failed behavioral result to components using public rules.

    Only public rule IDs, rule ownership in the manifest and dependency edges
    are used.  Any unattributable, unknown or malformed signal fails closed.
    """
    if not isinstance(behavior, Mapping):
        raise UnsafeAttribution("behavioral validation result is not a mapping")
    if behavior.get("passed") is not False:
        raise UnsafeAttribution("behavioral validation did not report a failure")
    if not isinstance(rule_ids, (list, tuple)):
        raise UnsafeAttribution("public rule IDs are malformed")
    manifest, ordered = _ordered_plan(plan, list(rule_ids))
    components = {component.name: component for component in ordered}
    known_ids = set(str(item) for item in rule_ids)
    if rules is not None:
        if not isinstance(rules, Mapping):
            raise UnsafeAttribution("public rules are malformed")
        known_ids &= {str(key) for key in rules.keys()}

    raw_failed = behavior.get("failed_rule_ids", [])
    if raw_failed is None:
        raw_failed = []
    if not isinstance(raw_failed, (list, tuple)):
        raise UnsafeAttribution("failed rule IDs are malformed")
    failed_ids: list[str] = []

    def add_failed(rule_id: Any) -> None:
        if not isinstance(rule_id, str) or not rule_id.strip():
            raise UnsafeAttribution("failed rule ID is malformed")
        normalized = rule_id.strip()
        if normalized not in known_ids:
            raise UnsafeAttribution("failed rule ID is not part of the public contract")
        if normalized not in failed_ids:
            failed_ids.append(normalized)

    for rule_id in raw_failed:
        add_failed(rule_id)

    raw_errors = behavior.get("errors", [])
    if raw_errors is None:
        raw_errors = []
    if not isinstance(raw_errors, (list, tuple)):
        raise UnsafeAttribution("behavioral errors are malformed")
    errors: list[str] = []
    for item in raw_errors:
        if not isinstance(item, str):
            raise UnsafeAttribution("behavioral errors are malformed")
        stripped = item.strip()
        if stripped:
            errors.append(stripped)

    contract_violation = False
    decision_contract = behavior.get("decision_contract")
    if isinstance(decision_contract, Mapping) and decision_contract.get("outcome") == "failed":
        contract_violation = True
    coverage_error = False
    for message in errors:
        if message == _COVERAGE_ERROR:
            coverage_error = True
            continue
        untested = _UNTESTED_CRITICAL_RE.match(message)
        if untested is not None:
            add_failed(untested.group(1))
            continue
        matched_rule = None
        for rule_id in sorted(known_ids, key=lambda item: (-len(item), item)):
            if message.startswith(f"{rule_id}: "):
                matched_rule = rule_id
                break
        if matched_rule is not None:
            add_failed(matched_rule)
            continue
        if _is_contract_error(message):
            contract_violation = True
            continue
        raise UnsafeAttribution("behavioral failure contains an unattributable error")

    if not failed_ids and not contract_violation:
        if coverage_error:
            raise UnsafeAttribution(
                "behavioral failure has no rule or public-contract attribution"
            )
        raise UnsafeAttribution("behavioral failure could not be attributed")

    reasons: dict[str, set[str]] = defaultdict(set)
    direct: set[str] = set()
    for rule_id in failed_ids:
        owners = [
            component.name
            for component in ordered
            if rule_id in component.rules
        ]
        if not owners:
            raise UnsafeAttribution("failed rule has no owning component")
        for owner in owners:
            direct.add(owner)
            reasons[owner].add(f"behavioral_rule_failed:{rule_id}")
    if contract_violation:
        if "evaluate" not in components:
            raise UnsafeAttribution(
                "public contract violation has no evaluate component to repair"
            )
        direct.add("evaluate")
        reasons["evaluate"].add("public_contract_violation")
    if not direct:
        raise UnsafeAttribution("behavioral failure could not be attributed")

    reverse: dict[str, set[str]] = {name: set() for name in components}
    for name, component in components.items():
        for dependency in component.needs:
            if dependency not in components:
                raise UnsafeAttribution("manifest dependency is not a declared component")
            reverse[dependency].add(name)

    affected = set(direct)
    queue: deque[str] = deque(sorted(direct))
    while queue:
        current = queue.popleft()
        for dependent in sorted(reverse.get(current, ())):
            reasons[dependent].add(f"dependent_of:{current}")
            if dependent not in affected:
                affected.add(dependent)
                queue.append(dependent)

    if not affected:
        raise UnsafeAttribution("no components were implicated by the behavioral failure")
    if not affected <= set(components):
        raise UnsafeAttribution("attribution referenced an unknown component")
    return Attribution(
        affected=tuple(sorted(affected)),
        failed_rule_ids=tuple(failed_ids),
        contract_violation=contract_violation,
        reasons={
            name: tuple(sorted(values))
            for name, values in sorted(reasons.items())
            if name in affected
        },
    )


def repair_instructions(base_instructions: str) -> str:
    if not isinstance(base_instructions, str) or not base_instructions.strip():
        raise UnsafeRepairCandidate("repair instructions are missing")
    return base_instructions.rstrip() + "\n" + REPAIR_GUIDANCE


def build_repair_data(
    base_data: Mapping[str, Any],
    *,
    component_name: str,
    round_number: int,
    attribution: Attribution,
    previous_source: str,
) -> dict[str, Any]:
    """Create a safe component-data payload for one targeted repair request.

    The payload deliberately excludes raw behavioral errors, probe identifiers,
    expectations and any validation internals.  It carries only public rule IDs,
    dependency reasons, the previous generated component source and the public
    component context already supplied during initial generation.
    """
    if not isinstance(base_data, Mapping):
        raise UnsafeRepairCandidate("component context is malformed")
    if not isinstance(component_name, str) or not component_name.strip():
        raise UnsafeRepairCandidate("repair component name is missing")
    if not isinstance(round_number, int) or isinstance(round_number, bool):
        raise UnsafeRepairCandidate("repair round is malformed")
    if round_number < 1 or round_number > MAX_REPAIR_ROUNDS:
        raise UnsafeRepairCandidate("repair round is outside the bounded limit")
    if not isinstance(previous_source, str) or not previous_source.strip():
        raise UnsafeRepairCandidate("previous component source is missing")
    if not isinstance(attribution, Attribution):
        raise UnsafeRepairCandidate("repair attribution is malformed")
    if component_name not in attribution.affected:
        raise UnsafeRepairCandidate("component is not implicated by the failure")
    data = copy.deepcopy(dict(base_data))
    data["behavior_repair"] = {
        "round": round_number,
        "max_rounds": MAX_REPAIR_ROUNDS,
        "component": component_name,
        "failed_rule_ids": list(attribution.failed_rule_ids),
        "reasons": list(attribution.reasons.get(component_name, ())),
        "public_contract_violation": bool(attribution.contract_violation),
        "previous_source": previous_source,
        "guidance": REPAIR_GUIDANCE,
    }
    return data


def checkpoint_name(round_number: int, component_name: str) -> str:
    if not isinstance(round_number, int) or isinstance(round_number, bool):
        raise UnsafeRepairCandidate("repair round is malformed")
    if round_number < 1 or round_number > MAX_REPAIR_ROUNDS:
        raise UnsafeRepairCandidate("repair round is outside the bounded limit")
    if not isinstance(component_name, str) or not component_name.strip():
        raise UnsafeRepairCandidate("repair component name is missing")
    return f"@behavior-repair-r{round_number}-{component_name}"


def progress_checkpoint_name(round_number: int) -> str:
    if not isinstance(round_number, int) or isinstance(round_number, bool):
        raise UnsafeRepairCandidate("repair round is malformed")
    if round_number < 1 or round_number > MAX_REPAIR_ROUNDS:
        raise UnsafeRepairCandidate("repair round is outside the bounded limit")
    return f"@behavior-repair-progress-r{round_number}"


def summary_checkpoint_name() -> str:
    return "@behavior-repair-summary"


def _fingerprint(value: Any) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def progress_fingerprint(
    round_number: int,
    attribution: Attribution,
    candidate_sha256: str,
) -> str:
    return _fingerprint(
        [
            PROGRESS_SCHEMA,
            round_number,
            list(attribution.failed_rule_ids),
            list(attribution.affected),
            bool(attribution.contract_violation),
            candidate_sha256,
        ]
    )


def build_progress_record(
    *,
    round_number: int,
    attribution: Attribution,
    regenerated_components: list[str],
    reused_components: list[str],
    attempt_ids: list[str],
    candidate_sha256: str,
    behavior: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if isinstance(behavior, Mapping):
        passed = behavior.get("passed") is True
        remaining_raw = behavior.get("failed_rule_ids", [])
        remaining = (
            [str(item) for item in remaining_raw]
            if isinstance(remaining_raw, (list, tuple))
            else []
        )
    else:
        passed = True
        remaining = []
    return {
        "schema": PROGRESS_SCHEMA,
        "round": round_number,
        "max_rounds": MAX_REPAIR_ROUNDS,
        "failed_rule_ids": list(attribution.failed_rule_ids),
        "contract_violation": bool(attribution.contract_violation),
        "affected_components": list(attribution.affected),
        "regenerated_components": list(regenerated_components),
        "reused_components": list(reused_components),
        "attempt_ids": list(attempt_ids),
        "attempt_count": len(attempt_ids),
        "candidate_sha256": candidate_sha256,
        "passed": passed,
        "remaining_failed_rule_ids": remaining,
    }


def summary_fingerprint(
    rounds: int,
    attempt_ids: list[str],
    source_sha256: str,
) -> str:
    return _fingerprint(
        [SUMMARY_SCHEMA, int(rounds), list(attempt_ids), source_sha256]
    )


def build_summary_record(
    *,
    rounds: int,
    progress: list[dict[str, Any]],
    attempt_ids: list[str],
    source_sha256: str,
) -> dict[str, Any]:
    return {
        "schema": SUMMARY_SCHEMA,
        "rounds": int(rounds),
        "max_rounds": MAX_REPAIR_ROUNDS,
        "attempt_ids": list(attempt_ids),
        "attempt_count": len(attempt_ids),
        "progress": copy.deepcopy(progress),
        "passed": True,
        "source_sha256": source_sha256,
    }
