from __future__ import annotations

import ast
import copy
import hashlib
import importlib
import importlib.util
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping


class DecisionModuleError(RuntimeError):
    def __init__(self, message: str, *, code: str = "decision_module_invalid") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


_APPROVAL_REQUEST_MARKERS = ("request_approval", "approval_request")
_MUTATION_PARTS = {
    "create",
    "update",
    "delete",
    "remove",
    "set",
    "put",
    "post",
    "patch",
    "write",
    "insert",
    "upsert",
    "refund",
    "credit",
    "charge",
    "book",
    "booking",
    "cancel",
    "send",
    "approve",
    "reject",
    "assign",
    "close",
    "open",
    "submit",
    "pay",
    "payment",
    "transfer",
    "notify",
    "add",
    "edit",
    "modify",
    "save",
    "process",
    "execute",
    "apply",
    "issue",
    "schedule",
    "reschedule",
    "waive",
}
_ALLOWED_DECISION_IMPORTS = frozenset(
    {
        "__future__",
        "collections",
        "datetime",
        "decimal",
        "functools",
        "itertools",
        "json",
        "math",
        "re",
        "typing",
    }
)
_DISALLOWED_DECISION_CALLS = frozenset(
    {
        "__import__",
        "breakpoint",
        "compile",
        "eval",
        "exec",
        "getattr",
        "globals",
        "input",
        "locals",
        "open",
        "setattr",
        "vars",
    }
)


def validate_decision_source_safety(source: str) -> None:
    if not isinstance(source, str) or not source.strip():
        raise DecisionModuleError("decision module source is empty")
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise DecisionModuleError(f"decision module is not valid Python: {exc.msg}") from None
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_name = str(alias.name or "").split(".")[0]
                if root_name not in _ALLOWED_DECISION_IMPORTS:
                    raise DecisionModuleError(f"decision module imports disallowed module {root_name}")
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                raise DecisionModuleError("decision module relative imports are not allowed")
            root_name = str(node.module or "").split(".")[0]
            if root_name not in _ALLOWED_DECISION_IMPORTS:
                raise DecisionModuleError(f"decision module imports disallowed module {root_name}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _DISALLOWED_DECISION_CALLS:
                raise DecisionModuleError(f"decision module calls disallowed builtin {node.func.id}")
            if isinstance(node.func, ast.Attribute) and str(node.func.attr) in {"system", "popen", "spawn", "execv", "remove", "unlink", "rmdir", "mkdir", "makedirs"}:
                raise DecisionModuleError(f"decision module calls disallowed method {node.func.attr}")
_READ_ONLY_PARTS = {
    "get",
    "list",
    "find",
    "search",
    "read",
    "lookup",
    "describe",
    "query",
    "fetch",
    "brief",
    "clock",
    "ask",
}
_READ_ONLY_NAMES = {
    "world_brief",
    "world_clock",
    "world_ask",
    "world_refresh",
}
_MONEY_MARKERS = (
    "charge",
    "refund",
    "credit",
    "payment",
    "billing",
    "pay",
    "fee",
    "transfer",
    "debit",
    "invoice",
    "purchase",
    "wallet",
    "payout",
)
_SUBJECT_KEYS = {"subject", "email", "resource", "reference", "recipient"}
_AMOUNT_KEYS = {
    "amount_cents",
    "amount",
    "fee_cents",
    "refund_cents",
    "credit_cents",
    "price_cents",
    "total_cents",
    "charge_cents",
    "quote_cents",
    "shipping_charge_cents",
    "declared_value_cents",
    "base_amount_cents",
    "discount_cents",
    "tax_cents",
}


def _is_amount_key(key: Any) -> bool:
    text = str(key or "").strip().lower()
    if not text:
        return False
    return text in _AMOUNT_KEYS or text.endswith("_cents")


def _amount_cents_candidates(key: Any, value: Any) -> set[float]:
    parsed = _numeric(value)
    if parsed is None or parsed < 0:
        return set()
    text = str(key or "").strip().lower()
    if text.endswith("cents"):
        return {parsed}
    if text in {"amount", "quote", "price", "cost", "total", "fee", "charge", "refund", "credit", "payment"}:
        return {parsed, parsed * 100.0}
    return {parsed}
_TIME_KEYS = {
    "virtual_now",
    "now",
    "current_time",
    "at",
    "scheduled_for",
    "send_at",
    "due_at",
    "run_at",
    "remind_at",
    "timestamp",
    "date",
}
_ALLOWED_STATUSES = frozenset({"handled", "deferred", "rejected"})


def _string_list(value: Any, name: str, *, optional: bool = False) -> list[str] | None:
    if value is None:
        if optional:
            return None
        return []
    if not isinstance(value, (list, tuple)) or isinstance(value, (str, bytes)):
        raise DecisionModuleError(
            f"decision plan field {name} must be a list of strings"
        )
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise DecisionModuleError(
                f"decision plan field {name} must contain non-empty strings"
            )
        result.append(item.strip())
    return result


def _integer_amount(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise DecisionModuleError(f"decision plan field {name} must be an integer")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, float) and value.is_integer():
        parsed = int(value)
    elif isinstance(value, str) and value.strip().lstrip("-").isdigit():
        parsed = int(value.strip())
    else:
        raise DecisionModuleError(f"decision plan field {name} must be an integer")
    if parsed < 0:
        raise DecisionModuleError(f"decision plan field {name} must not be negative")
    return parsed


def _plan_steps(value: Any, name: str, *, limit: int = 12) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise DecisionModuleError(f"decision plan field {name} must be a list")
    if len(value) > limit:
        raise DecisionModuleError(f"decision plan field {name} has too many steps")
    result: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise DecisionModuleError(f"decision plan field {name} entries must be objects")
        tool = item.get("tool")
        if not isinstance(tool, str) or not tool.strip():
            raise DecisionModuleError(
                f"decision plan field {name} entries require a non-empty tool name"
            )
        arguments = item.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise DecisionModuleError(
                f"decision plan field {name} tool arguments must be an object"
            )
        result.append({"tool": tool.strip(), "arguments": copy.deepcopy(arguments)})
    return result


def validate_decision_plan(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise DecisionModuleError("decision module evaluate() must return an object")
    try:
        json.dumps(value, ensure_ascii=False, default=str)
    except Exception as exc:
        raise DecisionModuleError("decision module returned a non-serializable plan") from exc
    plan = copy.deepcopy(value)
    normalized: dict[str, Any] = {"summary": str(plan.get("summary") or "")}
    raw_status = plan.get("status")
    if raw_status is not None:
        status = str(raw_status).strip().lower()
        if status not in _ALLOWED_STATUSES:
            raise DecisionModuleError(f"decision plan status is invalid: {raw_status!r}")
        normalized["status"] = status
    raw_requires = plan.get("requires_approval", False)
    if not isinstance(raw_requires, bool):
        raise DecisionModuleError("decision plan requires_approval must be a boolean")
    normalized["requires_approval"] = raw_requires
    normalized["approval_reason"] = str(plan.get("approval_reason") or "")
    normalized["amount_cents"] = _integer_amount(plan.get("amount_cents"), "amount_cents")
    normalized["allowed_tools"] = _string_list(
        plan.get("allowed_tools"), "allowed_tools", optional=True
    )
    normalized["forbidden_tools"] = _string_list(
        plan.get("forbidden_tools"), "forbidden_tools"
    )
    normalized["required_tools"] = _string_list(
        plan.get("required_tools"), "required_tools"
    )
    normalized["lookup"] = _plan_steps(plan.get("lookup"), "lookup", limit=8)
    normalized["actions"] = _plan_steps(plan.get("actions"), "actions", limit=12)
    normalized["has_actions"] = "actions" in plan
    normalized["has_status"] = "status" in plan
    return normalized


def decision_module_settings(
    *,
    checkout: str | Path | None = None,
    module_name: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    env = os.environ if environ is None else environ
    raw_checkout = checkout
    if raw_checkout is None:
        env_checkout = str(env.get("HARNESS_RELEASE_CHECKOUT") or "").strip()
        raw_checkout = env_checkout or None
    raw_module = module_name
    if raw_module is None:
        env_module = str(env.get("HARNESS_DECISION_MODULE") or "").strip()
        raw_module = env_module or None
    if raw_checkout is None and raw_module is None:
        cwd = Path.cwd()
        if (cwd / "app" / "decision.py").is_file():
            raw_checkout = str(cwd)
            raw_module = "app.decision"
    expected = raw_checkout is not None or raw_module is not None
    if expected and raw_module is None:
        raw_module = "app.decision"
    resolved_checkout = str(Path(raw_checkout).expanduser()) if raw_checkout else None
    return {
        "expected": expected,
        "checkout": resolved_checkout,
        "module_name": raw_module or "app.decision",
    }


def release_info(
    *,
    checkout: str | Path | None = None,
    module_name: str | None = None,
    commit_sha: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    env = os.environ if environ is None else environ
    settings = decision_module_settings(environ=env, checkout=checkout, module_name=module_name)
    commit = commit_sha
    if commit is None:
        commit = str(env.get("HARNESS_RELEASE_COMMIT") or "").strip() or None
    return {
        "checkout": settings.get("checkout"),
        "decision_module": settings.get("module_name") if settings.get("expected") else None,
        "commit_sha": commit,
    }


def _module_file(checkout: Path, module_name: str) -> Path:
    parts = module_name.split(".")
    base = checkout.joinpath(*parts)
    py_file = base.with_suffix(".py") if not base.suffix else base
    if py_file.is_file():
        return py_file
    package_init = base / "__init__.py"
    if package_init.is_file():
        return package_init
    return py_file


def load_decision_module(
    *,
    product_id: str | None,
    version: str | None,
    mold_content: dict[str, Any] | None,
    checkout: str | Path | None = None,
    module_name: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    settings = decision_module_settings(
        environ=environ, checkout=checkout, module_name=module_name
    )
    if not settings.get("expected"):
        raise DecisionModuleError(
            "decision module was not configured for this release",
            code="decision_module_missing",
        )
    resolved_checkout = settings.get("checkout")
    name = str(settings.get("module_name") or "app.decision")
    module: Any = None
    source_path: str | None = None
    if resolved_checkout:
        checkout_path = Path(str(resolved_checkout))
        candidate = _module_file(checkout_path, name)
        if not candidate.is_file():
            raise DecisionModuleError(
                f"decision module {name} was not found in release checkout",
                code="decision_module_missing",
            )
        try:
            candidate_source = candidate.read_text(encoding="utf-8")
        except OSError:
            raise DecisionModuleError(
                f"decision module {name} could not be read",
                code="decision_module_invalid",
            ) from None
        validate_decision_source_safety(candidate_source)
        source_path = str(candidate)
        digest = hashlib.sha256(
            f"{candidate}:{candidate.stat().st_mtime_ns}".encode("utf-8")
        ).hexdigest()[:16]
        load_name = f"_forge_release_decision_{digest}"
        try:
            spec = importlib.util.spec_from_file_location(load_name, candidate)
            if spec is None or spec.loader is None:
                raise DecisionModuleError(
                    f"decision module {name} could not be loaded",
                    code="decision_module_invalid",
                )
            module = importlib.util.module_from_spec(spec)
            sys.modules[load_name] = module
            try:
                spec.loader.exec_module(module)
            finally:
                sys.modules.pop(load_name, None)
        except DecisionModuleError:
            raise
        except Exception as exc:
            raise DecisionModuleError(
                f"decision module {name} failed to import: {type(exc).__name__}",
                code="decision_module_invalid",
            ) from None
    else:
        try:
            module = importlib.import_module(name)
            source_path = getattr(module, "__file__", None)
        except Exception as exc:
            raise DecisionModuleError(
                f"decision module {name} was not found: {type(exc).__name__}",
                code="decision_module_missing",
            ) from None
    evaluate = getattr(module, "evaluate", None)
    if not callable(evaluate):
        raise DecisionModuleError(
            f"decision module {name} does not expose a callable evaluate()",
            code="decision_module_invalid",
        )
    module_product = getattr(module, "PRODUCT_ID", None)
    if not isinstance(module_product, str) or not module_product.strip():
        raise DecisionModuleError(
            f"decision module {name} is missing PRODUCT_ID",
            code="decision_module_invalid",
        )
    if product_id is not None and module_product.strip() != str(product_id):
        raise DecisionModuleError(
            f"decision module product {module_product.strip()} does not match {product_id}",
            code="decision_module_mismatch",
        )
    module_version = getattr(module, "VERSION", None)
    if not isinstance(module_version, str) or not module_version.strip():
        raise DecisionModuleError(
            f"decision module {name} is missing VERSION",
            code="decision_module_invalid",
        )
    if version is not None and str(version).strip() and module_version.strip() != str(version).strip():
        raise DecisionModuleError(
            f"decision module version {module_version.strip()} does not match release {version}",
            code="decision_module_mismatch",
        )
    raw_rule_ids = getattr(module, "RULE_IDS", None)
    if not isinstance(raw_rule_ids, (list, tuple, set)) or isinstance(raw_rule_ids, (str, bytes)):
        raise DecisionModuleError(
            f"decision module {name} is missing RULE_IDS",
            code="decision_module_invalid",
        )
    module_rule_ids = {str(item).strip() for item in raw_rule_ids if str(item).strip()}
    mold_rules = (
        mold_content.get("rules")
        if isinstance(mold_content, dict) and isinstance(mold_content.get("rules"), list)
        else []
    )
    mold_rule_ids = {
        str(rule.get("id")).strip()
        for rule in mold_rules
        if isinstance(rule, dict) and rule.get("id") is not None and str(rule.get("id")).strip()
    }
    missing_rules = sorted(mold_rule_ids - module_rule_ids)
    if missing_rules:
        raise DecisionModuleError(
            "decision module RULE_IDS does not cover mold rules: " + ", ".join(missing_rules),
            code="decision_module_mismatch",
        )
    return {
        "module": module,
        "evaluate": evaluate,
        "PRODUCT_ID": module_product.strip(),
        "VERSION": module_version.strip(),
        "RULE_IDS": sorted(module_rule_ids),
        "module_name": name,
        "checkout": resolved_checkout,
        "source_path": source_path,
    }


def evaluate_decision(
    evaluate: Any,
    delivery: dict[str, Any],
    facts: dict[str, Any],
) -> dict[str, Any]:
    try:
        result = evaluate(copy.deepcopy(delivery), copy.deepcopy(facts))
    except DecisionModuleError:
        raise
    except Exception as exc:
        raise DecisionModuleError(
            f"decision module evaluate() failed: {type(exc).__name__}",
            code="decision_evaluation_failed",
        ) from None
    return validate_decision_plan(result)


def _iter_scalar_pairs(value: Any, *, depth: int = 0, max_depth: int = 8) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    if depth > max_depth:
        return pairs
    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key)
            if isinstance(item, dict):
                pairs.extend(_iter_scalar_pairs(item, depth=depth + 1, max_depth=max_depth))
            elif isinstance(item, list):
                pairs.extend(_iter_scalar_pairs(item, depth=depth + 1, max_depth=max_depth))
            elif isinstance(item, (str, int, float)) and not isinstance(item, bool):
                text = str(item).strip()
                if text:
                    pairs.append((name, text))
    elif isinstance(value, list):
        for item in value:
            pairs.extend(_iter_scalar_pairs(item, depth=depth + 1, max_depth=max_depth))
    return pairs


def trusted_identifiers(
    delivery: dict[str, Any],
    *,
    lookup_results: dict[str, Any] | None = None,
    steps: list[Any] | None = None,
) -> tuple[dict[str, set[str]], set[str]]:
    by_key: dict[str, set[str]] = {}
    all_values: set[str] = set()

    def add(source: Any) -> None:
        for key, value in _iter_scalar_pairs(source):
            by_key.setdefault(key, set()).add(value)
            all_values.add(value)

    if isinstance(delivery, dict):
        add({"request_id": delivery.get("request_id")})
        if delivery.get("delivery_id"):
            add({"delivery_id": delivery.get("delivery_id")})
        add(delivery.get("payload"))
    if isinstance(lookup_results, dict):
        add(lookup_results)
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, dict) and "result" in step and "error" not in step:
                add(step.get("result"))
    return by_key, all_values


_APPROVAL_RULE_TEXT_RE = re.compile(
    r"\b(?:approval|approvals|approve|approved|authoriz\w*|manager|supervisor|sign[- ]?off|escalat\w*)\b",
    re.IGNORECASE,
)
_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:%|percent\b)", re.IGNORECASE)
_DOLLAR_RE = re.compile(r"\$\s*(\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)")


def _rule_looks_approval(rule: dict[str, Any]) -> bool:
    category = str(rule.get("category") or "").strip().lower()
    if category == "approvals":
        return True
    text = " ".join(
        str(rule.get(key) or "")
        for key in ("id", "name", "title", "statement", "description", "action", "category")
        if str(rule.get(key) or "").strip()
    )
    if _APPROVAL_RULE_TEXT_RE.search(text):
        return True
    facts = rule.get("structured_facts")
    if isinstance(facts, dict):
        for key in facts:
            lowered = str(key or "").strip().lower()
            if "approval" in lowered or lowered in {"threshold_cents", "limit_cents"}:
                return True
    condition = rule.get("condition")
    if isinstance(condition, dict):
        field = str(condition.get("field") or "").strip().lower()
        operator = str(condition.get("operator") or "").strip()
        if (
            any(marker in field for marker in ("amount", "charge", "cost", "price", "total", "limit", "threshold"))
            and operator in {">", ">=", "<", "<="}
            and re.search(r"\b(?:above|over|require|requires|approval|threshold|limit|sign)\b", text, re.IGNORECASE)
        ):
            return True
    return False


def _numeric_values(value: Any) -> list[float]:
    result: list[float] = []
    if isinstance(value, bool) or value is None:
        return result
    if isinstance(value, (int, float)):
        parsed = float(value)
        if parsed == parsed and parsed not in (float("inf"), float("-inf")) and parsed >= 0:
            result.append(parsed)
        return result
    if isinstance(value, str):
        cleaned = value.strip().replace("%", "").replace("$", "").replace(",", "")
        if not cleaned:
            return result
        try:
            parsed = float(cleaned)
        except ValueError:
            return result
        if parsed == parsed and parsed not in (float("inf"), float("-inf")) and parsed >= 0:
            result.append(parsed)
        return result
    if isinstance(value, list):
        for item in value:
            result.extend(_numeric_values(item))
        return result
    if isinstance(value, dict):
        for item in value.values():
            result.extend(_numeric_values(item))
    return result


def _mold_amount_transforms(mold_content: dict[str, Any] | None) -> list[dict[str, Any]]:
    transforms: list[dict[str, Any]] = []
    seen: set[tuple[str, float]] = set()

    def add(transform: dict[str, Any]) -> None:
        kind = str(transform.get("kind") or "")
        value = float(transform.get("cents") if kind == "fixed" else transform.get("percent"))
        key = (kind, value)
        if key not in seen:
            seen.add(key)
            transforms.append(transform)

    def visit(item: Any) -> None:
        if not isinstance(item, dict):
            return
        if not _rule_looks_approval(item):
            facts = item.get("structured_facts") if isinstance(item.get("structured_facts"), dict) else {}
            for key, value in facts.items():
                lowered = str(key or "").strip().lower()
                if not lowered:
                    continue
                if (
                    "percent" in lowered
                    or "basis_points" in lowered
                    or lowered in {"rate", "rates", "fee_rate", "tax_rate", "discount_rate"}
                    or lowered.endswith("_rate")
                ):
                    for parsed in _numeric_values(value):
                        if "basis_points" in lowered:
                            add({"kind": "percent", "percent": parsed / 100.0})
                        else:
                            add({"kind": "percent", "percent": parsed})
                elif lowered.endswith("_cents") and not any(
                    marker in lowered for marker in ("approval", "limit", "threshold", "previous")
                ):
                    for parsed in _numeric_values(value):
                        add({"kind": "fixed", "cents": int(round(parsed))})
            statement = " ".join(
                str(item.get(key) or "")
                for key in ("name", "statement", "description", "action")
                if str(item.get(key) or "").strip()
            )
            if statement:
                for match in _PERCENT_RE.finditer(statement):
                    try:
                        add({"kind": "percent", "percent": float(match.group(1))})
                    except ValueError:
                        pass
                for match in _DOLLAR_RE.finditer(statement):
                    try:
                        add(
                            {
                                "kind": "fixed",
                                "cents": int(round(float(match.group(1).replace(",", "")) * 100)),
                            }
                        )
                    except ValueError:
                        pass
                if re.search(r"\b(?:waiv\w*|no\s+fee|fee\s+is\s+zero)\b", statement, re.IGNORECASE):
                    add({"kind": "fixed", "cents": 0})
        for key in ("rules", "financial_calculations", "approval_workflows"):
            nested = item.get(key)
            if isinstance(nested, list):
                for child in nested:
                    visit(child)

    if isinstance(mold_content, dict):
        visit(mold_content)
    return transforms


def _derive_amounts(transforms: list[dict[str, Any]], bases: set[float]) -> set[int]:
    result: set[int] = set()
    for base in bases:
        base_float = float(base)
        result.add(int(round(base_float)))
        for transform in transforms:
            if not isinstance(transform, dict):
                continue
            if transform.get("kind") == "fixed":
                fixed = int(transform.get("cents") or 0)
                result.add(fixed)
                result.add(int(round(base_float + fixed)))
                if base_float - fixed >= 0:
                    result.add(int(round(base_float - fixed)))
            elif transform.get("kind") == "percent":
                percent = float(transform.get("percent") or 0.0)
                computed = base_float * percent / 100.0
                for value in (int(round(computed)), int(computed)):
                    result.add(value)
                    result.add(int(round(base_float + value)))
                    if base_float - value >= 0:
                        result.add(int(round(base_float - value)))
    return {item for item in result if item >= 0}


def allowed_amount_cents(mold_content: dict[str, Any] | None, base_cents: Any) -> set[int]:
    try:
        base = float(base_cents)
    except (TypeError, ValueError):
        return set()
    if base != base or base in (float("inf"), float("-inf")) or base < 0:
        return set()
    return _derive_amounts(_mold_amount_transforms(mold_content), {base})


def extract_mold_policy(mold_content: dict[str, Any] | None) -> dict[str, Any]:
    limits: list[int] = []
    fee_amounts: set[int] = set()
    fee_rule_present = False
    fee_waived = False
    channel = ""
    if not isinstance(mold_content, dict):
        return {
            "approval_limit_cents": None,
            "fee_amounts_cents": [],
            "fee_rules_present": False,
            "fee_waived": False,
            "approval_channel": "",
            "amount_transforms": [],
        }

    def _int_cents(value: Any) -> int | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        if parsed < 0 or not parsed.is_integer():
            if parsed < 0:
                return None
            return int(round(parsed))
        return int(parsed)

    def visit(item: Any, *, category: str = "", name: str = "", statement: str = "") -> None:
        nonlocal channel, fee_rule_present, fee_waived
        if not isinstance(item, dict):
            return
        cat = str(item.get("category") or category or "").lower()
        rule_name = str(item.get("name") or name or "")
        text = str(item.get("statement") or statement or "")
        if item.get("channel") and isinstance(item.get("channel"), str) and not channel:
            channel = item["channel"].strip()
        if item.get("limit_cents") is not None:
            limit = _int_cents(item.get("limit_cents"))
            if limit is not None and limit > 0:
                limits.append(limit)
        facts = item.get("structured_facts")
        if isinstance(facts, dict):
            limit = _int_cents(facts.get("approval_limit_cents"))
            if limit is not None and limit > 0:
                limits.append(limit)
            fee_value = _int_cents(facts.get("fee_cents"))
            lower_text = text.lower()
            looks_like_fee = (
                fee_value is not None
                or cat == "financial_rules"
                or "fee" in rule_name.lower()
                or "charge" in rule_name.lower()
                or "fee" in lower_text
                or "charge" in lower_text
            )
            if looks_like_fee:
                if "waiv" in lower_text:
                    fee_waived = True
                    fee_rule_present = True
                else:
                    if fee_value is not None:
                        fee_amounts.add(fee_value)
                        fee_rule_present = True
                    raw_amounts = facts.get("amounts_cents")
                    if isinstance(raw_amounts, list):
                        for raw in raw_amounts:
                            amount = _int_cents(raw)
                            if amount is not None and amount > 0:
                                fee_amounts.add(amount)
                                fee_rule_present = True
        for key in ("rules", "financial_calculations", "approval_workflows"):
            nested = item.get(key)
            if isinstance(nested, list):
                for child in nested:
                    visit(child, category=cat, name=rule_name, statement=text)

    visit(mold_content)
    return {
        "approval_limit_cents": min(limits) if limits else None,
        "fee_amounts_cents": sorted(fee_amounts),
        "fee_rules_present": fee_rule_present,
        "fee_waived": fee_waived,
        "approval_channel": channel,
        "amount_transforms": _mold_amount_transforms(mold_content),
    }


def is_approval_request_tool(tool_name: str) -> bool:
    lowered = str(tool_name or "").lower()
    return any(marker in lowered for marker in _APPROVAL_REQUEST_MARKERS)


def is_read_only_tool(tool_name: str) -> bool:
    lowered = str(tool_name or "").lower()
    if lowered in _READ_ONLY_NAMES:
        return True
    parts = [part for part in lowered.replace("-", "_").split("_") if part]
    if any(part in _MUTATION_PARTS for part in parts):
        return False
    return any(part in _READ_ONLY_PARTS for part in parts)


def is_money_tool(tool_name: str) -> bool:
    lowered = str(tool_name or "").lower()
    if is_approval_request_tool(lowered):
        return False
    return any(marker in lowered for marker in _MONEY_MARKERS)


def is_sensitive_tool(tool_name: str) -> bool:
    if is_approval_request_tool(tool_name):
        return False
    if is_read_only_tool(tool_name):
        return False
    return True


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _numeric(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed != parsed or parsed in (float("inf"), float("-inf")):
        return None
    return parsed


def build_policy(
    *,
    mold_content: dict[str, Any] | None,
    plan: dict[str, Any] | None,
    delivery: dict[str, Any],
    approval: dict[str, Any] | None = None,
    lookup_results: dict[str, Any] | None = None,
    steps: list[Any] | None = None,
) -> dict[str, Any]:
    plan_dict = plan if isinstance(plan, dict) else {}
    allowed_tools = plan_dict.get("allowed_tools")
    forbidden_tools = plan_dict.get("forbidden_tools") or []
    required_tools = plan_dict.get("required_tools") or []
    payload = delivery.get("payload")
    trusted_ids, all_trusted_values = trusted_identifiers(
        delivery, lookup_results=lookup_results, steps=steps
    )
    payload_amounts: dict[str, float] = {}
    trusted_amounts: dict[str, set[float]] = {}

    def collect_amounts(source: Any) -> None:
        for key, value in _iter_scalar_pairs(source):
            if not _is_amount_key(key):
                continue
            parsed = _numeric(value)
            if parsed is None:
                continue
            trusted_amounts.setdefault(str(key).strip().lower(), set()).add(parsed)

    if isinstance(payload, dict):
        for key, value in _iter_scalar_pairs(payload):
            if not _is_amount_key(key):
                continue
            parsed = _numeric(value)
            if parsed is not None:
                payload_amounts[str(key)] = parsed
                trusted_amounts.setdefault(str(key).strip().lower(), set()).add(parsed)
        for key, value in payload.items():
            if _is_amount_key(key) and key not in payload_amounts:
                parsed = _numeric(value)
                if parsed is not None:
                    payload_amounts[str(key)] = parsed
                    trusted_amounts.setdefault(str(key).strip().lower(), set()).add(parsed)
    collect_amounts(lookup_results)
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, dict) and "result" in step and "error" not in step:
                collect_amounts(step.get("result"))
    trusted_amount_cents: set[float] = set()
    for key_l, values in trusted_amounts.items():
        for value in values:
            trusted_amount_cents.update(_amount_cents_candidates(key_l, value))
    virtual_now = delivery.get("virtual_now")
    if not isinstance(virtual_now, str) or not virtual_now.strip():
        if isinstance(payload, dict) and isinstance(payload.get("virtual_now"), str):
            virtual_now = payload.get("virtual_now")
        else:
            virtual_now = None
    return {
        "allowed_tools": set(allowed_tools) if isinstance(allowed_tools, list) else None,
        "forbidden_tools": {str(item) for item in forbidden_tools},
        "required_tools": [str(item) for item in required_tools],
        "amount_cents": plan_dict.get("amount_cents"),
        "requires_approval": bool(plan_dict.get("requires_approval", False)),
        "approval_reason": str(plan_dict.get("approval_reason") or ""),
        "approval": copy.deepcopy(approval) if isinstance(approval, dict) else None,
        "trusted_ids": trusted_ids,
        "all_trusted_values": all_trusted_values,
        "payload_amounts": payload_amounts,
        "trusted_amount_cents": sorted(trusted_amount_cents),
        "mold": extract_mold_policy(mold_content),
        "virtual_now": virtual_now,
    }


def _approval_valid(policy: dict[str, Any]) -> tuple[bool, str, str]:
    approval = policy.get("approval")
    if not isinstance(approval, dict):
        return False, "approval_required", "Approval is required before this action; no action was taken."
    decision = str(approval.get("decision") or approval.get("status") or "").strip().lower()
    if decision.startswith("reject") or decision in {"denied", "deny", "declined"}:
        return False, "approval_rejected", "Approval was rejected; no action was taken."
    if not decision.startswith("approv"):
        return False, "approval_required", "Approval is not approved yet; no action was taken."
    approval_id = str(approval.get("approval_id") or "").strip()
    if not approval_id:
        return False, "approval_mismatch", "Approval identifier is missing; no action was taken."
    subject = approval.get("subject")
    if isinstance(subject, (str, int, float)) and not isinstance(subject, bool):
        subject_text = str(subject).strip()
        if subject_text and policy.get("all_trusted_values"):
            if subject_text not in policy["all_trusted_values"]:
                return (
                    False,
                    "approval_subject_mismatch",
                    "Approval subject does not match trusted delivery facts; no action was taken.",
                )
    return True, "", ""


def _approval_required_for_amount(policy: dict[str, Any], cents: float) -> bool:
    limit = policy.get("mold", {}).get("approval_limit_cents")
    if limit is None:
        return False
    return cents > float(limit)


def validate_tool_call(
    policy: dict[str, Any],
    tool_name: str,
    arguments: Mapping[str, Any] | None,
) -> dict[str, str] | None:
    name = str(tool_name or "").strip()
    args = dict(arguments) if isinstance(arguments, Mapping) else {}
    if not name:
        return {"code": "invalid_tool", "message": "Tool name is empty; no action was taken."}
    forbidden = policy.get("forbidden_tools") or set()
    if name in forbidden:
        return {
            "code": "forbidden_tool",
            "message": f"Tool {name} is forbidden by product policy; no action was taken.",
        }
    allowed = policy.get("allowed_tools")
    if allowed is not None and name not in allowed:
        return {
            "code": "tool_not_allowed",
            "message": f"Tool {name} is not allowed by product policy; no action was taken.",
        }
    read_only = is_read_only_tool(name)
    approval_request = is_approval_request_tool(name)
    money_tool = is_money_tool(name)
    sensitive = is_sensitive_tool(name)
    if read_only:
        return None
    trusted_ids = policy.get("trusted_ids") or {}
    all_trusted = policy.get("all_trusted_values") or set()
    for key, value in args.items():
        key_text = str(key)
        if key_text in {"idempotency_key", "idempotencyKey"}:
            continue
        is_subject = key_text.endswith("_id") or key_text in _SUBJECT_KEYS
        if not is_subject:
            continue
        if isinstance(value, bool) or value is None or isinstance(value, (dict, list)):
            continue
        value_text = str(value).strip()
        if not value_text:
            return {
                "code": "invalid_subject",
                "message": f"Subject identifier {key_text} is empty; no action was taken.",
            }
        known = trusted_ids.get(key_text)
        if known:
            if value_text not in known:
                return {
                    "code": "subject_mismatch",
                    "message": f"Subject identifier {key_text} does not match trusted facts; no action was taken.",
                }
        elif all_trusted and value_text not in all_trusted:
            return {
                "code": "subject_mismatch",
                "message": f"Subject identifier {key_text} does not match trusted facts; no action was taken.",
            }
    if approval_request:
        return None
    if not sensitive:
        return None
    existing_approval = policy.get("approval")
    if isinstance(existing_approval, dict):
        existing_decision = str(
            existing_approval.get("decision")
            or existing_approval.get("status")
            or ""
        ).strip().lower()
        if existing_decision.startswith("reject") or existing_decision in {
            "denied",
            "deny",
            "declined",
        }:
            return {
                "code": "approval_rejected",
                "message": "Approval was rejected; no action was taken.",
            }
    trusted_now = policy.get("virtual_now")
    for key, value in args.items():
        key_text = str(key)
        if key_text in {"virtual_now", "now", "current_time"}:
            if trusted_now and isinstance(value, str) and value.strip() and value.strip() != str(trusted_now):
                return {
                    "code": "virtual_time_mismatch",
                    "message": "Tool virtual time does not match trusted delivery time; no action was taken.",
                }
        elif key_text in _TIME_KEYS or key_text.endswith("_at") or key_text.endswith("_time"):
            if isinstance(value, str) and value.strip():
                parsed = _parse_iso(value)
                trusted_parsed = _parse_iso(trusted_now)
                if parsed is None:
                    return {
                        "code": "invalid_virtual_time",
                        "message": f"Tool time argument {key_text} is invalid; no action was taken.",
                    }
                if trusted_parsed is not None and parsed < trusted_parsed:
                    return {
                        "code": "virtual_time_in_past",
                        "message": f"Tool time argument {key_text} is in the past; no action was taken.",
                    }
    amounts: list[tuple[str, float, float]] = []
    for key, value in args.items():
        key_text = str(key)
        if not _is_amount_key(key_text):
            continue
        parsed = _numeric(value)
        if parsed is None or parsed < 0:
            return {
                "code": "invalid_amount",
                "message": f"Amount argument {key_text} is invalid; no action was taken.",
            }
        cents = parsed if key_text.lower().endswith("cents") else parsed * 100.0
        amounts.append((key_text, parsed, cents))
    plan_amount = policy.get("amount_cents")
    plan_value = _numeric(plan_amount) if plan_amount is not None else None
    mold = policy.get("mold") or {}
    requires_approval = bool(policy.get("requires_approval"))
    trusted_cents: set[float] = set()
    for value in policy.get("trusted_amount_cents") or []:
        parsed = _numeric(value)
        if parsed is not None and parsed >= 0:
            trusted_cents.add(parsed)
    if not trusted_cents:
        for key_text, value in (policy.get("payload_amounts") or {}).items():
            trusted_cents.update(_amount_cents_candidates(key_text, value))
    allowed_cents = (
        _derive_amounts(mold.get("amount_transforms") or [], trusted_cents)
        if trusted_cents
        else set()
    )

    def matches_expected(key_text: str, parsed: float, cents: float, expected: set[float] | set[int]) -> bool:
        if not expected:
            return True
        if key_text.lower().endswith("cents"):
            return any(abs(cents - float(item)) <= 1e-6 for item in expected)
        return any(
            abs(parsed - float(item)) <= 1e-6 or abs(parsed * 100.0 - float(item)) <= 1e-6
            for item in expected
        )

    if trusted_cents and plan_value is not None:
        if not any(abs(plan_value - float(item)) <= 1e-6 for item in allowed_cents):
            return {
                "code": "amount_mismatch",
                "message": "Plan amount does not match trusted delivery facts; no action was taken.",
            }
    if money_tool:
        for key_text, parsed, cents in amounts:
            if plan_amount is not None:
                expected = float(plan_amount)
                if key_text == "amount":
                    matches = parsed == expected or parsed * 100.0 == expected
                else:
                    matches = cents == expected or parsed == expected
                if not matches:
                    return {
                        "code": "amount_mismatch",
                        "message": "Proposed amount does not match trusted product policy; no action was taken.",
                    }
            elif key_text in (policy.get("payload_amounts") or {}):
                expected_payload = float(policy["payload_amounts"][key_text])
                if parsed != expected_payload and not matches_expected(
                    key_text, parsed, cents, allowed_cents
                ):
                    return {
                        "code": "amount_mismatch",
                        "message": "Proposed amount does not match trusted delivery facts; no action was taken.",
                    }
            if _approval_required_for_amount(policy, cents):
                requires_approval = True
            fee_amounts = mold.get("fee_amounts_cents") or []
            lower_name = name.lower()
            if mold.get("fee_rules_present") and ("fee" in lower_name or "charge" in lower_name):
                if not fee_amounts and mold.get("fee_waived"):
                    return {
                        "code": "fee_waived",
                        "message": "Product policy waives this fee; no action was taken.",
                    }
                if fee_amounts:
                    integer_cents = int(round(cents))
                    if integer_cents not in {int(item) for item in fee_amounts}:
                        return {
                            "code": "amount_not_allowed",
                            "message": "Proposed fee amount is not allowed by product policy; no action was taken.",
                        }
    if amounts:
        if plan_value is not None:
            for key_text, parsed, cents in amounts:
                if not matches_expected(key_text, parsed, cents, {plan_value}):
                    return {
                        "code": "amount_mismatch",
                        "message": "Proposed amount does not match trusted product policy; no action was taken.",
                    }
        elif trusted_cents:
            for key_text, parsed, cents in amounts:
                if not matches_expected(key_text, parsed, cents, allowed_cents):
                    return {
                        "code": "amount_mismatch",
                        "message": "Proposed amount does not match trusted delivery facts; no action was taken.",
                    }
    if requires_approval or policy.get("requires_approval"):
        valid, code, message = _approval_valid(policy)
        if not valid:
            return {"code": code, "message": message}
        approval = policy.get("approval") or {}
        approval_amount = _numeric(approval.get("amount_cents"))
        if approval_amount is not None and approval_amount > 0:
            for _key_text, _parsed, cents in amounts:
                if abs(cents - approval_amount) > 1e-6:
                    return {
                        "code": "approval_amount_mismatch",
                        "message": "Approved amount does not match the proposed action amount; no action was taken.",
                    }
    return None


def release_bound_version(
    *,
    runtime_version: str | None,
    pending: Mapping[str, Any] | None = None,
) -> str | None:
    if isinstance(pending, Mapping):
        for key in ("policy_version", "release_version", "version"):
            value = pending.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    if isinstance(runtime_version, str) and runtime_version.strip():
        return runtime_version.strip()
    return None
