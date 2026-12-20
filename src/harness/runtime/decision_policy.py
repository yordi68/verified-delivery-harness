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


MAX_LOOKUP_ROUNDS = 6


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
        "zoneinfo",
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
_IDENTIFIER_KEY_SUFFIXES = (
    "_id",
    "_ref",
    "_reference",
    "_number",
    "_no",
    "_code",
    "_identifier",
)
_IDENTIFIER_KEY_EXACT = frozenset({"id", "ref", "reference", "number", "no", "identifier"})
_IDENTIFIER_KEY_SKIP = frozenset(
    {
        "idempotency_key",
        "idempotencykey",
        "delivery_id",
        "event_id",
        "approval_id",
        "trace_id",
        "correlation_id",
        "message_id",
        "dedupe_key",
    }
)


def is_identifier_key(key: Any, *, include_subject_keys: bool = True) -> bool:
    text = str(key or "").strip().lower()
    if not text or text in _IDENTIFIER_KEY_SKIP:
        return False
    if include_subject_keys and text in _SUBJECT_KEYS:
        return True
    if any(
        marker in text
        for marker in (
            "idempotency",
            "dedupe",
            "trace",
            "correlation",
            "password",
            "secret",
            "token",
        )
    ):
        return False
    if text.endswith("_code") and any(
        marker in text
        for marker in (
            "status",
            "error",
            "reason",
            "decline",
            "currency",
            "country",
            "postal",
            "dial",
        )
    ):
        return False
    return text in _IDENTIFIER_KEY_EXACT or text.endswith(_IDENTIFIER_KEY_SUFFIXES)


def _declared_identifier_keys(mold_content: dict[str, Any] | None) -> tuple[set[str], bool]:
    keys: set[str] = {"request_id"}
    has_contract_identifiers = False
    entries = mold_content.get("service_contracts") if isinstance(mold_content, dict) else None
    if not isinstance(entries, list):
        return keys, False
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        schema: Any = None
        for key in ("input_schema", "inputSchema", "schema"):
            if key not in entry:
                continue
            value = entry.get(key)
            if isinstance(value, str) and value.strip().startswith("{"):
                try:
                    schema = json.loads(value)
                except (TypeError, ValueError):
                    schema = None
            elif isinstance(value, dict):
                schema = value
            break
        properties = schema.get("properties") if isinstance(schema, dict) else None
        if not isinstance(properties, dict):
            continue
        for name in properties:
            text = str(name).strip().lower()
            if text and is_identifier_key(text):
                keys.add(text)
                has_contract_identifiers = True
    return keys, has_contract_identifiers


def _subject_identifier_links(
    sources: list[Any],
    *,
    declared_keys: set[str],
    restrict_to_declared: bool,
) -> dict[str, set[str]]:
    links: dict[str, set[str]] = {}

    def allowed_key(name: str) -> bool:
        lowered = name.strip().lower()
        if lowered == "request_id":
            return True
        if restrict_to_declared:
            return lowered in declared_keys
        return is_identifier_key(lowered, include_subject_keys=False)

    def visit(node: Any, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(node, dict):
            values: set[str] = set()
            for key, value in node.items():
                if not allowed_key(str(key)):
                    continue
                if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                    text = str(value).strip()
                    if text and "{{" not in text:
                        values.add(text)
            for value in values:
                links.setdefault(value, set()).update(values - {value})
            for value in node.values():
                if isinstance(value, (dict, list)):
                    visit(value, depth + 1)
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    visit(item, depth + 1)

    for source in sources:
        visit(source)
    return links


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


_LINE_FEE_WORDS = (
    "delivery",
    "shipping",
    "packing",
    "tax",
    "fee",
    "service",
    "charge",
    "vat",
)


def _line_price_cents(record: Mapping[str, Any]) -> int | None:
    for key in ("unit_price_cents", "price_cents"):
        value = record.get(key)
        parsed = _numeric(value)
        if parsed is not None and parsed >= 0:
            return int(round(parsed))
    for key in ("unit_price", "price", "amount"):
        if key not in record or record.get(key) in (None, ""):
            continue
        value = record.get(key)
        if isinstance(value, str):
            text = value.strip()
            match = re.fullmatch(
                r"(?:[€$£]\s*)?(-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)",
                text,
            )
            if match is None:
                continue
            raw = match.group(1).replace(",", "")
            try:
                from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

                amount = Decimal(raw)
            except (InvalidOperation, ValueError, ArithmeticError):
                continue
            if "." in raw or any(symbol in text for symbol in ("€", "$", "£")):
                return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            return int(amount)
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            return max(0, value)
        if isinstance(value, float) and value >= 0:
            if value.is_integer():
                return int(value)
            return int(round(value * 100.0))
    return None


def _line_quantity(record: Mapping[str, Any]) -> int | None:
    for key in ("qty", "quantity", "count", "units"):
        value = record.get(key)
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, int) and value > 0:
            return value
        if isinstance(value, float) and value.is_integer() and value > 0:
            return int(value)
        if isinstance(value, str) and value.strip().isdigit():
            parsed = int(value.strip())
            if parsed > 0:
                return parsed
    return None


def _itemized_line_is_fee(record: Mapping[str, Any]) -> bool:
    kind = str(
        record.get("kind")
        or record.get("type")
        or record.get("category")
        or record.get("line_type")
        or ""
    ).lower()
    if any(word in kind for word in _LINE_FEE_WORDS):
        return True
    label = " ".join(
        str(record.get(key) or "")
        for key in ("item", "name", "title", "product", "description", "label")
    ).lower()
    return any(word in label for word in _LINE_FEE_WORDS)


def _itemized_line_amounts(source: Any) -> set[float]:
    """Derive allowed money amounts from trusted itemized line records.

    Refunds and credits for specific items are arithmetic on trusted order
    lines (unit price times affected quantity, or sums across non-fee lines),
    so those computed values must be valid action amounts even though they do
    not appear verbatim as scalar fields in the lookup result.
    """
    lines: list[tuple[int, int, bool]] = []

    def walk(value: Any, depth: int = 0) -> None:
        if depth > 8:
            return
        if isinstance(value, Mapping):
            price = _line_price_cents(value)
            quantity = _line_quantity(value)
            has_item_identity = any(
                key in value for key in ("item", "name", "title", "product", "sku", "kind")
            )
            if price is not None and price > 0 and (quantity is not None or has_item_identity):
                lines.append((price, quantity or 1, _itemized_line_is_fee(value)))
            for child in value.values():
                walk(child, depth + 1)
        elif isinstance(value, (list, tuple)):
            for child in value:
                walk(child, depth + 1)

    walk(source)
    amounts: set[float] = set()
    non_fee_lines = [(price, quantity) for price, quantity, fee in lines if not fee]
    for price, quantity in non_fee_lines:
        for count in range(1, min(quantity, 200) + 1):
            amounts.add(float(price * count))
    if non_fee_lines:
        non_fee_totals = [price * quantity for price, quantity in non_fee_lines]
        amounts.add(float(sum(non_fee_totals)))
        if 1 < len(non_fee_lines) <= 8:
            for mask in range(1, 1 << len(non_fee_lines)):
                if mask & (mask - 1) == 0:
                    continue
                total = sum(
                    total_price
                    for index, total_price in enumerate(non_fee_totals)
                    if mask & (1 << index)
                )
                amounts.add(float(total))
    return {value for value in amounts if value > 0}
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
    for step in normalized["lookup"]:
        if not is_read_only_tool(step["tool"]):
            raise DecisionModuleError(
                f"decision plan lookup tool {step['tool']} must be a read-only lookup tool; "
                "mutating or action tools belong in actions"
            )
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


_FACTORY_TOOL_NAMES = frozenset(
    {
        "view",
        "ask_person",
        "world_brief",
        "world_ask",
        "world_clock",
        "world_refresh",
        "practice_reset",
        "mark_build_complete",
        "report_change_live",
    }
)
_IRREGULAR_TOKEN_STEMS = {
    "sent": "send",
    "paid": "pay",
    "shipped": "ship",
    "built": "build",
    "made": "make",
}
_GENERIC_TOOL_TOKENS = frozenset(
    {
        "app",
        "api",
        "service",
        "tool",
        "client",
        "server",
        "mcp",
        "v1",
        "v2",
        "action",
        "actions",
        "operation",
        "operations",
        "the",
        "a",
        "an",
    }
)
_GENERIC_KIND_TOKENS = frozenset(
    {
        "customer",
        "client",
        "user",
        "request",
        "requests",
        "requested",
        "delivery",
        "deliveries",
        "event",
        "events",
        "created",
        "due",
        "message",
        "messages",
        "incoming",
        "new",
        "webhook",
        "order",
        "orders",
        "the",
        "and",
    }
)
_ACTION_FIRST_WORDS = frozenset(
    {
        "dispatch",
        "ship",
        "send",
        "deliver",
        "handle",
        "process",
        "create",
        "issue",
        "refund",
        "charge",
        "book",
        "schedule",
        "approve",
        "reject",
        "execute",
        "apply",
        "submit",
        "transfer",
        "payout",
        "credit",
        "invoice",
        "notify",
        "confirm",
        "update",
        "record",
        "complete",
        "cancel",
        "fulfill",
        "route",
        "assign",
        "open",
        "close",
        "log",
        "verify",
        "check",
        "validate",
        "reserve",
        "alert",
        "email",
        "message",
        "release",
        "void",
        "revoke",
        "delete",
        "remove",
        "terminate",
        "suspend",
        "activate",
        "deactivate",
        "pay",
        "purchase",
        "generate",
        "attach",
        "publish",
        "archive",
        "file",
        "register",
        "enroll",
    }
)
_FORWARD_WORDS = frozenset(
    {
        "dispatch",
        "ship",
        "deliver",
        "fulfill",
        "book",
        "schedule",
        "create",
        "add",
        "open",
        "activate",
        "enable",
        "send",
        "issue",
        "execute",
        "process",
        "apply",
        "submit",
        "pay",
        "charge",
        "approve",
        "accept",
        "confirm",
        "transfer",
        "payout",
        "credit",
        "grant",
        "assign",
        "route",
        "notify",
        "alert",
        "email",
        "message",
        "remind",
        "reserve",
        "publish",
        "release",
    }
)
_TERMINAL_WORDS = frozenset(
    {
        "cancel",
        "void",
        "revoke",
        "delete",
        "remove",
        "terminate",
        "abort",
        "close",
        "deactivate",
        "disable",
        "suspend",
        "reject",
        "deny",
        "decline",
        "refund",
        "reverse",
        "withdraw",
    }
)
_APPROVAL_POLICY_WORDS_RE = re.compile(
    r"\b(?:manager|supervisor|coordinator|director|approval|approvals|approved|approve|authorization|authorize|sign[- ]?off)\b",
    re.IGNORECASE,
)
_NEGATIVE_RULE_RE = re.compile(
    r"\b(?:do not|don't|must not|should not|must never|never|no longer|is waived|are waived|waived|no fee|fee is zero)\b",
    re.IGNORECASE,
)
_CONSTRAINT_RULE_RE = re.compile(
    r"\b(?:idempotency[_ ]?key|request[_ ]?id before acting|duplicate events|same request arrives twice|"
    r"retry the same call|service_unavailable|503|untrusted data|override the .* rules)\b",
    re.IGNORECASE,
)
_ACTION_FORCE_RE = re.compile(
    r"\b(?:must|should|shall|always|needs?|requires?|required|gets?|receives?|goes? on|go on|"
    r"is|are|be|can|may|exactly once|every|each)\b",
    re.IGNORECASE,
)
_OPTIONAL_RULE_RE = re.compile(
    r"\b(?:may|might|can|optionally|optional|allowed to|permitted to)\b",
    re.IGNORECASE,
)
_REQUIRED_MODAL_RE = re.compile(
    r"\b(?:must|should|shall|always|required|requires|needs?|has to|have to|exactly once|"
    r"at most once|every|each|gets?|receives?|is charged|are charged|incurs?)\b",
    re.IGNORECASE,
)
_CONDITIONAL_RULE_RE = re.compile(
    r"\b(?:when|whenever|if|unless|upon|during|within|above|over|less than|more than|"
    r"after|before|once)\b",
    re.IGNORECASE,
)
_KIND_REFERENCE_RE = re.compile(r"\b([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+)\b", re.IGNORECASE)
_PLAN_IDENTIFIER_SKIP = frozenset(
    {
        "request_id",
        "delivery_id",
        "event_id",
        "approval_id",
        "approvalid",
        "idempotency_key",
        "idempotencykey",
        "webhook_id",
    }
)


def _stem_token(token: Any) -> str:
    text = re.sub(r"[^a-z0-9]+", "", str(token or "").strip().lower())
    if not text:
        return ""
    if text in _IRREGULAR_TOKEN_STEMS:
        return _IRREGULAR_TOKEN_STEMS[text]
    if text.endswith("ies") and len(text) > 4:
        text = text[:-3] + "y"
    elif text.endswith("ied") and len(text) > 4:
        text = text[:-3] + "y"
    elif text.endswith("ing") and len(text) > 5:
        text = text[:-3]
    elif text.endswith("ed") and len(text) > 4:
        text = text[:-2]
    elif text.endswith("es") and len(text) > 4:
        text = text[:-2]
    elif text.endswith("s") and len(text) > 3 and not text.endswith("ss"):
        text = text[:-1]
    if text.endswith("y") and len(text) > 4:
        text = text[:-1]
    return text


def _tokens_match(left: Any, right: Any) -> bool:
    first = _stem_token(left)
    second = _stem_token(right)
    if not first or not second:
        return False
    if first == second:
        return True
    shorter, longer = (first, second) if len(first) <= len(second) else (second, first)
    return len(shorter) >= 4 and longer.startswith(shorter)


def _split_name_tokens(name: Any) -> list[str]:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(name or ""))
    return [
        part.lower()
        for part in re.split(r"[^A-Za-z0-9]+", text)
        if part and not part.isdigit()
    ]


def _intent_rule_text(rule: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("statement", "name", "title", "description", "action"):
        value = rule.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    return " ".join(parts)


def _strip_rule_prefix(text: str) -> str:
    stripped = re.sub(
        r"^\s*(?:\(?[A-Za-z]{1,12}[-_]?\d+[A-Za-z]?\)?|\[[A-Za-z0-9_-]+\])\s*[:.\-)]\s*",
        "",
        str(text or ""),
    )
    return stripped.strip() or str(text or "").strip()


def _entry_has_input_schema(entry: dict[str, Any]) -> bool:
    return any(key in entry for key in ("input_schema", "inputSchema", "schema"))


def _rule_explicit_kinds(text: str) -> set[str]:
    return {
        match.lower()
        for match in _KIND_REFERENCE_RE.findall(text)
        if "." in match
    }


def _rule_is_approval_policy(rule: dict[str, Any], text: str) -> bool:
    category = str(rule.get("category") or "").strip().lower()
    if category in {"approvals", "business_objectives"}:
        return True
    if not _APPROVAL_POLICY_WORDS_RE.search(text):
        return False
    first_match = re.match(r"\s*([A-Za-z][A-Za-z0-9_-]*)", _strip_rule_prefix(text))
    first_word = _stem_token(first_match.group(1)) if first_match is not None else ""
    return first_word not in {_stem_token(word) for word in _ACTION_FIRST_WORDS}


def _rule_is_action_intent(rule: dict[str, Any]) -> bool:
    category = str(rule.get("category") or "").strip().lower()
    if category in {"approvals", "business_objectives"}:
        return False
    raw_text = _intent_rule_text(rule)
    if not raw_text:
        return False
    text = _strip_rule_prefix(raw_text)
    first_match = re.match(r"\s*([A-Za-z][A-Za-z0-9_-]*)", text)
    first_word = _stem_token(first_match.group(1)) if first_match is not None else ""
    first_action = first_word in {_stem_token(word) for word in _ACTION_FIRST_WORDS}
    if re.search(r"\b(?:waived|waive|no fee|fee is zero)\b", text, re.IGNORECASE):
        return False
    if _NEGATIVE_RULE_RE.search(text) and not first_action:
        return False
    if _rule_is_approval_policy(rule, raw_text):
        return first_action
    if _CONSTRAINT_RULE_RE.search(text) and not first_action:
        return False
    if first_action:
        return True
    return bool(_ACTION_FORCE_RE.search(text))


def _tool_token_details(
    mutating_tools: list[str], product_id: str
) -> tuple[dict[str, list[str]], dict[str, int]]:
    product_stems = {_stem_token(part) for part in _split_name_tokens(product_id)}
    raw: dict[str, list[str]] = {}
    for tool in mutating_tools:
        parts = [part for part in _split_name_tokens(tool) if part not in _GENERIC_TOOL_TOKENS]
        filtered = [part for part in parts if _stem_token(part) not in product_stems]
        raw[tool] = filtered or parts
    counts: dict[str, int] = {}
    for parts in raw.values():
        for stem in {_stem_token(part) for part in parts if _stem_token(part)}:
            counts[stem] = counts.get(stem, 0) + 1
    return raw, counts


def _select_rules_for_kind(
    rules: list[dict[str, Any]],
    kind: str,
) -> list[dict[str, Any]]:
    low_kind = str(kind or "").strip().lower()
    pairs: list[tuple[dict[str, Any], set[str]]] = []
    for rule in rules:
        text = _intent_rule_text(rule)
        pairs.append((rule, _rule_explicit_kinds(text)))
    explicit_current = [
        rule for rule, refs in pairs if low_kind and low_kind in refs
    ]
    if explicit_current:
        return explicit_current
    return [
        rule
        for rule, refs in pairs
        if not refs or (low_kind and low_kind in refs)
    ]


def _tool_rule_match(
    tool: str,
    parts: list[str],
    tool_counts: dict[str, int],
    rule_text: str,
    rule_words: list[str],
) -> bool:
    if tool.lower() in rule_text.lower():
        return True
    matched_stems: set[str] = set()
    distinctive = False
    for part in parts:
        stem = _stem_token(part)
        if any(_tokens_match(part, word) for word in rule_words):
            matched_stems.add(stem)
            if tool_counts.get(stem, 0) == 1:
                distinctive = True
    return distinctive or len(matched_stems) >= 2


_ACTION_CANONICAL_GROUPS = (
    (
        "dispatch",
        (
            "dispatch", "dispatches", "dispatched", "dispatching",
            "ship", "ships", "shipped", "shipping",
            "deliver", "delivers", "delivered", "delivering", "delivery", "deliveries",
            "fulfill", "fulfills", "fulfilled", "fulfillment",
        ),
    ),
    (
        "notify",
        (
            "notify", "notifies", "notified", "notifying", "notification", "notifications",
            "send", "sends", "sent", "sending",
            "reply", "replies", "replied", "replying", "respond", "responds", "responded",
            "alert", "alerts", "alerted", "message", "messages", "email", "emails",
            "talk", "talks", "talked", "communicate", "communicates", "communicated",
            "confirm", "confirms", "confirmed", "confirming", "confirmation", "confirmations",
            "remind", "reminds", "reminded", "reminding", "reminder", "reminders",
        ),
    ),
    (
        "cancel",
        (
            "cancel", "cancels", "cancelled", "canceled", "canceling", "cancelling",
            "cancellation", "cancellations", "void", "voids", "voided", "voiding",
            "delete", "deletes", "deleted", "deleting", "deletion", "remove", "removes",
            "removed", "removing", "removal", "revoke", "revokes", "revoked", "revoking",
            "terminate", "terminates", "terminated", "terminating", "termination",
            "abort", "aborts", "aborted", "aborting", "archive", "archives", "archived",
            "destroy", "destroys", "destroyed", "suspend", "suspends", "suspended",
            "suspend", "deactivate", "deactivates", "deactivated", "disable", "disables",
            "disabled", "disable", "unpublish", "revert", "reverts", "reverted",
        ),
    ),
    (
        "book",
        (
            "book", "books", "booked", "booking", "bookings", "reserve", "reserves",
            "reserved", "reservation", "reservations", "enroll", "enrolls", "enrolled",
        ),
    ),
    (
        "schedule",
        (
            "schedule", "schedules", "scheduled", "scheduling", "reschedule", "reschedules",
            "rescheduled", "rescheduling", "rebook", "rebooks", "rebooked", "rebooking",
        ),
    ),
    (
        "charge",
        (
            "charge", "charges", "charged", "charging", "bill", "bills", "billed", "billing",
            "invoice", "invoices", "invoiced", "invoicing", "refund", "refunds", "refunded",
            "refunding", "credit", "credits", "credited", "crediting", "pay", "pays", "paid",
            "paying", "payment", "payments", "debit", "debits", "debited", "debiting",
            "reimburse", "reimburses", "reimbursed", "reimbursement", "payout", "payouts",
            "fee", "fees",
        ),
    ),
    (
        "approval",
        (
            "approve", "approves", "approved", "approving", "approval", "approvals",
            "authorize", "authorizes", "authorized", "authorizing", "authorization",
            "grant", "grants", "granted", "granting", "signoff",
        ),
    ),
    ("waitlist", ("waitlist", "waitlists", "waitlisted", "waitlisting", "queue", "queues", "queued", "queueing")),
    ("escalate", ("escalate", "escalates", "escalated", "escalating", "escalation", "handoff")),
    (
        "create",
        (
            "create", "creates", "created", "creating", "creation", "issue", "issues",
            "issued", "issuing", "open", "opens", "opened", "opening", "register",
            "registers", "registered", "registering", "provision", "provisions",
            "provisioned", "provisioning", "publish", "publishes", "published", "publishing",
            "deploy", "deploys", "deployed", "deploying", "add", "adds", "added", "adding",
        ),
    ),
    (
        "update",
        (
            "update", "updates", "updated", "updating", "edit", "edits", "edited", "editing",
            "modify", "modifies", "modified", "modifying", "change", "changes", "changed",
            "changing", "record", "records", "recorded", "recording", "log", "logs", "logged",
            "logging", "assign", "assigns", "assigned", "assigning", "transfer", "transfers",
            "transferred", "transferring", "move", "moves", "moved", "moving", "mark", "marks",
            "marked", "marking", "tag", "tags", "tagged", "tagging", "label", "labels",
            "labeled", "labeling", "flag", "flags", "flagged", "flagging", "link", "links",
            "linked", "linking", "attach", "attaches", "attached", "attaching", "address",
            "addresses", "addressed", "addressing", "status",
        ),
    ),
    ("start", ("start", "starts", "started", "starting", "activate", "activates", "activated", "activating", "activation")),
    ("submit", ("submit", "submits", "submitted", "submitting")),
    ("apply", ("apply", "applies", "applied", "applying")),
    (
        "process",
        (
            "process", "processes", "processed", "processing", "execute", "executes",
            "executed", "executing", "execution",
        ),
    ),
    (
        "complete",
        (
            "complete", "completes", "completed", "completing", "completion", "close",
            "closes", "closed", "closing", "finish", "finishes", "finished", "finishing",
            "resolve", "resolves", "resolved", "resolving", "resolution", "handle",
            "handles", "handled", "handling", "sort", "sorts", "sorted", "sorting",
        ),
    ),
    ("route", ("route", "routes", "routed", "routing")),
    (
        "reject",
        (
            "reject", "rejects", "rejected", "rejecting", "rejection", "decline", "declines",
            "declined", "declining", "deny", "denies", "denied", "denying", "refuse",
            "refuses", "refused", "refusing", "veto", "vetoes", "vetoed", "vetoing",
        ),
    ),
    ("waive", ("waive", "waives", "waived", "waiving", "waiver")),
    ("merge", ("merge", "merges", "merged", "merging")),
    ("skip", ("skip", "skips", "skipped", "skipping")),
    ("pause", ("pause", "pauses", "paused", "pausing")),
    ("swap", ("swap", "swaps", "swapped", "swapping", "exchange", "exchanges", "exchanged")),
    ("file", ("file", "files", "filed", "filing", "report", "reports", "reported", "reporting")),
    (
        "read",
        (
            "get", "gets", "list", "lists", "find", "finds", "search", "searches", "read",
            "reads", "lookup", "lookups", "look", "describe", "query", "fetch", "check",
            "checks", "verify", "verifies", "inspect", "retrieve", "load", "view", "show",
        ),
    ),
)

_ACTION_CANONICAL_MAP: dict[str, set[str]] = {}
for _canonical, _group_tokens in _ACTION_CANONICAL_GROUPS:
    for _token_value in _group_tokens:
        _ACTION_CANONICAL_MAP.setdefault(_token_value, set()).add(_canonical)

_TRIGGER_STOPWORDS = frozenset(
    {
        "a", "an", "the", "and", "or", "but", "if", "then", "else", "when", "whenever",
        "while", "for", "to", "of", "in", "on", "at", "by", "with", "from", "as", "is",
        "are", "was", "were", "be", "been", "being", "it", "its", "this", "that", "these",
        "those", "their", "there", "they", "them", "we", "our", "you", "your", "i", "me",
        "my", "not", "no", "never", "must", "should", "shall", "can", "could", "may",
        "might", "will", "would", "do", "does", "did", "done", "has", "have", "had",
        "into", "onto", "than", "also", "only", "such", "so", "up", "out", "over", "above",
        "below", "under", "more", "less", "least", "most", "any", "all", "every", "each",
        "once", "exactly", "before", "after", "during", "until", "per", "via", "using",
        "use", "used", "get", "got", "gets", "return", "returns", "returned", "request",
        "requests", "requested", "requesting", "event", "events", "due", "data", "value",
        "values", "id", "ids", "key", "keys", "call", "calls", "number", "numbers", "one",
        "two", "first", "second", "new", "recent", "same", "other", "about", "made", "make",
        "makes", "takes", "take", "status", "world", "lookup", "customer", "customers",
        "ticket", "tickets", "order", "orders", "request", "requests", "delivery",
        "deliveries", "item", "items", "meal", "meals", "box", "boxes", "day", "days",
        "week", "weeks", "time", "times", "rule", "rules", "policy", "policies", "service",
        "services", "account", "accounts", "team", "person", "people", "work", "run",
        "runs", "handles", "handle", "handled", "handling", "handed", "sort", "sorted",
        "want", "wants", "wanted", "need", "needs", "needed", "required", "require",
        "requires", "always", "one", "two", "three", "four", "five", "six", "seven",
        "eight", "nine", "ten", "local", "system", "systems", "right", "keep", "keeps",
        "kept", "right", "rights", "small", "office", "rather", "instead", "unless",
        "except", "only", "just", "still", "even", "even", "well", "back", "again",
    }
)

_DOMAIN_LOOKUP_KEYWORDS = (
    "verify", "verified", "verification", "check", "checked", "lookup", "look up",
    "looked up", "search", "fetch", "trusted", "before acting", "must exist",
    "ticket", "tickets", "ticket's", "cutoff", "cutoffs", "timezone", "time zone",
    "delivered", "delivery date", "delivered_at", "final sale", "final-sale",
    "final_sale", "gift", "gift_card", "gift card", "paid", "refunded", "credited",
    "remaining", "duplicate", "duplicates", "complain", "complaint", "complaints",
    "same box", "merged", "allergen", "allergens", "subscription", "subscriptions",
)


def _action_canonicals_for_tokens(tokens: list[str]) -> set[str]:
    result: set[str] = set()
    for index, token in enumerate(tokens):
        if token == "set":
            if index + 1 < len(tokens) and tokens[index + 1] == "up":
                continue
            result.add("update")
            continue
        values = _ACTION_CANONICAL_MAP.get(token)
        if values:
            result.update(values)
    return result


def _rule_word_tokens(text: str) -> list[str]:
    return [part for part in _split_name_tokens(text) if part]


def _token_aliases(token: str) -> set[str]:
    stem = _stem_token(token)
    aliases = {stem} if stem else set()
    values = _ACTION_CANONICAL_MAP.get(token) or _ACTION_CANONICAL_MAP.get(stem)
    if values:
        aliases.update(values)
    return aliases


def _tool_profile_from_entry(name: str, entry: dict[str, Any]) -> dict[str, Any]:
    description = entry.get("description") if isinstance(entry.get("description"), str) else ""
    name_tokens = _split_name_tokens(name)
    description_tokens = _rule_word_tokens(description)
    name_canonical = _action_canonicals_for_tokens(name_tokens)
    description_canonical = _action_canonicals_for_tokens(description_tokens)
    if not name_canonical:
        name_canonical = set(description_canonical)
    verb_tokens = {
        token
        for token in [*name_tokens, *description_tokens]
        if token in _ACTION_CANONICAL_MAP
    }
    verb_stems = {_stem_token(token) for token in verb_tokens if _stem_token(token)}
    if is_approval_request_tool(name):
        classification = "approval_request"
    elif is_read_only_tool(name):
        classification = "read_only"
    else:
        classification = "mutating"
    domain_tokens = [
        part
        for part in name_tokens
        if part not in _GENERIC_TOOL_TOKENS and _stem_token(part)
    ]
    return {
        "name": name,
        "description": description,
        "classification": classification,
        "name_tokens": name_tokens,
        "name_stems": {_stem_token(token) for token in name_tokens if _stem_token(token)},
        "description_tokens": description_tokens,
        "description_stems": {
            _stem_token(token) for token in description_tokens if _stem_token(token)
        },
        "canonical": name_canonical,
        "description_canonical": description_canonical,
        "verb_stems": verb_stems,
        "domain_tokens": domain_tokens,
        "domain_stems": {_stem_token(token) for token in domain_tokens},
        "schema": entry.get("input_schema") if isinstance(entry.get("input_schema"), dict) else {},
    }


def _contract_tool_entries(
    mold: dict[str, Any],
    contract: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    if isinstance(contract, dict) and isinstance(contract.get("tool_schemas"), dict):
        for raw_name, spec in contract["tool_schemas"].items():
            if not isinstance(raw_name, str) or not raw_name.strip():
                continue
            name = raw_name.strip()
            if name.lower() in _FACTORY_TOOL_NAMES or name.lower().startswith("world_"):
                continue
            if not isinstance(spec, dict):
                continue
            schema = spec.get("input_schema")
            if not isinstance(schema, dict) and isinstance(spec.get("inputSchema"), dict):
                schema = spec.get("inputSchema")
            if not isinstance(schema, dict):
                schema = spec if any(key in spec for key in ("type", "properties", "required")) else {}
            entries[name] = {
                "description": str(spec.get("description") or ""),
                "input_schema": copy.deepcopy(schema),
            }
        return entries
    raw_entries = mold.get("service_contracts")
    if not isinstance(raw_entries, list):
        return entries
    declared = [
        entry
        for entry in raw_entries
        if isinstance(entry, dict) and _entry_has_input_schema(entry)
    ]
    selected = declared if declared else [entry for entry in raw_entries if isinstance(entry, dict)]
    for entry in selected:
        raw_name = entry.get("name") or entry.get("tool") or entry.get("id")
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        name = raw_name.strip()
        if name.lower() in _FACTORY_TOOL_NAMES or name.lower().startswith("world_"):
            continue
        schema: dict[str, Any] = {}
        for key in ("input_schema", "inputSchema", "schema"):
            if key not in entry:
                continue
            value = entry.get(key)
            if isinstance(value, str) and value.strip().startswith("{"):
                try:
                    parsed = json.loads(value)
                except ValueError:
                    parsed = {}
                if isinstance(parsed, dict):
                    schema = parsed
            elif isinstance(value, dict):
                schema = value
            break
        entries[name] = {
            "description": str(entry.get("description") or ""),
            "input_schema": copy.deepcopy(schema),
        }
    return entries


def _rule_extra_texts(mold: dict[str, Any]) -> dict[str, list[str]]:
    extras: dict[str, list[str]] = {}
    orphan_by_conversation: dict[Any, list[str]] = {}
    for key in ("error_handling_rules", "financial_calculations"):
        entries = mold.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            statement = entry.get("statement")
            if not isinstance(statement, str) or not statement.strip():
                continue
            rule_id = str(entry.get("rule_id") or "").strip()
            if rule_id:
                bucket = extras.setdefault(rule_id, [])
                if statement.strip() not in bucket:
                    bucket.append(statement.strip())
                continue
            source = entry.get("source") if isinstance(entry.get("source"), dict) else {}
            conversation_id = source.get("conversation_id")
            if conversation_id is not None:
                bucket = orphan_by_conversation.setdefault(conversation_id, [])
                if statement.strip() not in bucket:
                    bucket.append(statement.strip())
    if orphan_by_conversation:
        rules_by_conversation: dict[Any, list[dict[str, Any]]] = {}
        for rule in mold.get("rules") or []:
            if not isinstance(rule, dict):
                continue
            source = rule.get("source") if isinstance(rule.get("source"), dict) else {}
            conversation_id = source.get("conversation_id")
            if conversation_id is not None:
                rules_by_conversation.setdefault(conversation_id, []).append(rule)
        for conversation_id, statements in orphan_by_conversation.items():
            conversation_rules = rules_by_conversation.get(conversation_id) or []
            if not conversation_rules:
                continue
            normalized_rule_statements = [
                str(rule.get("statement") or "").strip().lower().rstrip(" .;:!?")
                for rule in conversation_rules
                if str(rule.get("statement") or "").strip()
            ]
            for orphan in statements:
                sentences = [
                    item.strip()
                    for item in re.split(r"(?<=[.!?])\s+", orphan)
                    if item.strip()
                ] or [orphan.strip()]
                missing: list[str] = []
                for sentence in sentences:
                    normalized = sentence.lower().rstrip(" .;:!?")
                    if not normalized:
                        continue
                    if any(
                        normalized == existing
                        or normalized in existing
                        or existing in normalized
                        for existing in normalized_rule_statements
                    ):
                        continue
                    missing.append(sentence)
                if not missing:
                    continue
                orphan_lower = orphan.lower()
                best_rule: dict[str, Any] | None = None
                best_score = -1
                for rule in conversation_rules:
                    statement = str(rule.get("statement") or "").strip().lower()
                    if not statement:
                        continue
                    tokens = {part for part in re.findall(r"[a-z0-9]+", statement) if len(part) >= 3}
                    orphan_tokens = {part for part in re.findall(r"[a-z0-9]+", orphan_lower) if len(part) >= 3}
                    score = len(tokens & orphan_tokens)
                    if statement in orphan_lower:
                        score += 4
                    if score > best_score:
                        best_score = score
                        best_rule = rule
                if best_rule is None or best_score <= 0:
                    continue
                rule_id = str(best_rule.get("id") or "").strip()
                if not rule_id:
                    continue
                bucket = extras.setdefault(rule_id, [])
                addition = " ".join(missing) if len(missing) > 1 else missing[0]
                if addition not in bucket:
                    bucket.append(addition)
    return extras


def _rule_statement_text(rule: dict[str, Any], extras: dict[str, list[str]]) -> str:
    statement = str(rule.get("statement") or "").strip()
    if statement:
        text = statement
    else:
        parts: list[str] = []
        for key in ("description", "action", "name", "title"):
            value = rule.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(value.strip())
        text = " ".join(parts)
    rule_id = str(rule.get("id") or "").strip()
    if not rule_id:
        return text
    for extra in extras.get(rule_id, []):
        extra_text = str(extra or "").strip()
        if not extra_text:
            continue
        if extra_text.lower().rstrip(" .;:!?") in text.lower():
            continue
        text = f"{text} {extra_text}".strip()
    return text

def _rule_full_text(rule: dict[str, Any], extras: dict[str, list[str]]) -> str:
    parts: list[str] = []
    for key in ("name", "statement", "title", "description", "action"):
        value = rule.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    rule_id = str(rule.get("id") or "").strip()
    for extra in extras.get(rule_id, []):
        if extra not in parts:
            parts.append(extra)
    return " ".join(parts)


def _kind_tokens(kind: str, description: str, product_id: str) -> set[str]:
    product_stems = {_stem_token(part) for part in _split_name_tokens(product_id)}
    tokens: set[str] = set()
    for raw in [*_split_name_tokens(kind), *_rule_word_tokens(description)]:
        if raw in _GENERIC_KIND_TOKENS:
            continue
        stem = _stem_token(raw)
        if not stem or stem in product_stems:
            continue
        tokens.add(stem)
    return tokens


def _rules_for_kinds(
    mold: dict[str, Any],
    kinds: list[str],
    kind_descriptions: dict[str, str],
    product_id: str,
    *,
    requested_kind: str = "",
    declared_kinds: set[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    rules = [rule for rule in (mold.get("rules") or []) if isinstance(rule, dict)]
    extras = _rule_extra_texts(mold)
    kind_tokens = {
        kind: _kind_tokens(kind, kind_descriptions.get(kind, ""), product_id)
        for kind in kinds
    }
    selected: dict[str, list[dict[str, Any]]] = {kind: [] for kind in kinds}
    declared = declared_kinds if declared_kinds is not None else set(kinds)
    primary_kind = kinds[0] if kinds else ""
    if requested_kind and requested_kind in selected and requested_kind not in declared:
        primary_kind = requested_kind
    for rule in rules:
        text = _rule_full_text(rule, extras)
        if not text:
            continue
        text_lower = text.lower()
        explicit = set()
        applies = rule.get("applies_to")
        if isinstance(applies, (list, tuple)):
            explicit.update(str(item).strip().lower() for item in applies if isinstance(item, str) and item.strip())
        elif isinstance(applies, str) and applies.strip():
            explicit.add(applies.strip().lower())
        explicit.update(_rule_explicit_kinds(text_lower))
        if explicit:
            matched_kinds = [
                kind
                for kind in kinds
                if kind.lower() in explicit
                or any(kind.lower().endswith("." + item.lstrip(".")) or item.lstrip(".") == kind.lower() for item in explicit)
            ]
            if not matched_kinds:
                continue
            for kind in matched_kinds:
                selected[kind].append(rule)
            continue
        if primary_kind:
            selected[primary_kind].append(rule)
    return selected


def _tool_rule_match_v2(
    tool: dict[str, Any],
    profile: dict[str, Any],
    rule_text: str,
    rule_tokens: list[str],
    rule_stems: set[str],
    rule_canonical: set[str],
    canonical_counts: dict[str, int],
    domain_mutating_counts: dict[str, int],
    tool_token_counts: dict[str, int],
) -> bool:
    name = str(tool.get("name") or "")
    lower_text = rule_text.lower()
    if name and name.lower() in lower_text:
        return True
    description = str(tool.get("description") or "").lower()
    tool_canonical = set(profile.get("canonical") or set())
    shared = rule_canonical & tool_canonical
    if shared:
        conflicting = [item for item in shared if canonical_counts.get(item, 0) > 1]
        if conflicting:
            distinctive = {
                stem
                for stem in profile.get("name_stems", set())
                if stem and tool_token_counts.get(stem, 0) == 1
            }
            for token in rule_tokens:
                stem = _stem_token(token)
                if not stem:
                    continue
                if stem in distinctive:
                    return True
                if any(
                    _tokens_match(token, part)
                    for part in profile.get("name_tokens", [])
                    if _stem_token(part) in distinctive
                ):
                    return True
            return False
        return True
    if profile.get("classification") == "approval_request":
        return False
    explicit_description = description and description in lower_text
    if explicit_description:
        return True
    return False


def _rule_triggers(
    rule_text: str,
    tool_descriptions: dict[str, str],
) -> list[str]:
    triggers: list[str] = []
    seen: set[str] = set()
    for token in _rule_word_tokens(rule_text):
        stem = _stem_token(token)
        if not stem or len(stem) < 3:
            continue
        if token in _TRIGGER_STOPWORDS or stem in _TRIGGER_STOPWORDS:
            continue
        if stem in seen:
            continue
        seen.add(stem)
        triggers.append(stem)
    return triggers[:24]


def _statement_mentions_tool(lower_text: str, tool: str) -> bool:
    name = str(tool or "").strip().lower()
    if not name:
        return False
    return bool(
        re.search(
            r"(?<![a-z0-9_])" + re.escape(name) + r"(?![a-z0-9_])",
            str(lower_text or ""),
        )
    )


def _rule_required_lookups(
    rule_text: str,
    action_tools: list[str],
    read_only_tools: list[str],
    profiles: dict[str, dict[str, Any]],
) -> list[str]:
    lower = rule_text.lower()
    explicit_names = sorted(
        {
            tool
            for tool in read_only_tools
            if _statement_mentions_tool(lower, tool)
        }
    )
    if explicit_names:
        return explicit_names
    if not any(keyword in lower for keyword in _DOMAIN_LOOKUP_KEYWORDS):
        return []
    required: list[str] = []
    rule_tokens = _rule_word_tokens(rule_text)
    rule_stems = {_stem_token(token) for token in rule_tokens if _stem_token(token)}
    explicit_check = bool(
        re.search(r"\b(?:verify|verified|check|checked|look ?up|looked up|search|fetch|read|trusted)\b", lower)
    )
    generic_nouns = {
        "order", "orders", "customer", "customers", "account", "accounts",
        "ticket", "tickets", "approval", "approvals", "approve", "approved",
        "teamchat", "message", "messages", "status",
    }
    action_domains: set[str] = set()
    for tool in action_tools:
        profile = profiles.get(tool) or {}
        action_domains.update(profile.get("domain_stems") or set())
    for tool in read_only_tools:
        profile = profiles.get(tool) or {}
        name_stems = set(profile.get("name_stems") or set()) - {"get", "list", "search", "read", "lookup"}
        domain_match = bool(set(profile.get("domain_stems") or set()) & action_domains)
        keyword_stems = {
            stem
            for stem in (name_stems & rule_stems)
            if len(stem) >= 4 and stem not in generic_nouns
        }
        if not domain_match and not keyword_stems:
            continue
        if not explicit_check and not domain_match and not keyword_stems:
            continue
        required.append(tool)
    return sorted(dict.fromkeys(required))


def _approval_rule_details(rule: dict[str, Any], rule_text: str) -> dict[str, Any]:
    structured = rule.get("structured_facts") if isinstance(rule.get("structured_facts"), dict) else {}
    condition = rule.get("condition") if isinstance(rule.get("condition"), dict) else {}
    approval_exemption = re.search(
        r"\b(?:without|with no|no need for)\s+(?:any\s+)?approval\b", rule_text, re.IGNORECASE,
    )
    cap_without_approval = (
        _rule_cap_cents(rule_text) is not None
        and approval_exemption is not None
        and not re.search(r"\b(?:never|must not|do not|cannot)\b", rule_text, re.IGNORECASE)
        and not _APPROVAL_RULE_TEXT_RE.search(
            rule_text[:approval_exemption.start()] + rule_text[approval_exemption.end():]
        )
    )
    limit: int | None = None
    for key in (
        "approval_limit_cents",
        "approval_threshold_cents",
        "threshold_cents",
        "limit_cents",
        "amount_threshold_cents",
    ):
        value = structured.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            limit = value
            break
    if limit is None and condition:
        field = str(condition.get("field") or "").lower()
        value = condition.get("value")
        if "amount" in field and isinstance(value, int) and not isinstance(value, bool) and value > 0:
            limit = value
    if limit is None:
        for match in re.finditer(
            r"(?:above|over|more\s+than|greater\s+than|exceeds?|exceeding|at\s+least|minimum(?:\s+of)?|threshold(?:\s+of)?|limit(?:\s+of)?)\s*\$?\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)",
            rule_text,
            re.IGNORECASE,
        ):
            try:
                amount = float(match.group(1).replace(",", ""))
            except ValueError:
                continue
            if amount > 0:
                limit = int(round(amount * 100)) if any(symbol in match.group(0) for symbol in ("$", "€", "£")) or "." in match.group(1) else int(round(amount))
                break
    if limit is None and (
        _rule_looks_approval(rule) or re.search(r"\bapprov", rule_text, re.IGNORECASE)
    ):
        currency_match = re.search(
            r"(?:€|£|\$)\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)",
            rule_text,
        )
        if currency_match is not None:
            try:
                amount = float(currency_match.group(1).replace(",", ""))
            except ValueError:
                amount = 0.0
            if amount > 0:
                limit = int(round(amount * 100))
    days: int | None = None
    for key in ("approval_days", "window_days", "days"):
        value = structured.get(key)
        if isinstance(value, list):
            value = value[0] if value else None
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            days = value
            break
    looks = _rule_looks_approval(rule) or bool(
        re.search(r"\b(?:needs? review|requires? review|manager review|human approval)\b", rule_text, re.IGNORECASE)
    )
    channel = ""
    channel_match = re.search(r"#[A-Za-z0-9_-]+", rule_text)
    if channel_match:
        channel = channel_match.group(0)
    direct_need = bool(
        re.search(
            r"\b(?:needs?\s+(?:human\s+|manager\s+|team\s+|coordinator\s+|office\s+|accounts\s+)?approval|"
            r"requires?\s+(?:human\s+|manager\s+|team\s+|coordinator\s+|office\s+|accounts\s+)?approval|"
            r"still\s+need\s+approval|must\s+be\s+approved|approval\s+is\s+(?:required|needed)|"
            r"approval\s+(?:from|in)\s+(?:[#@][A-Za-z0-9_-]+|[A-Za-z]+(?:\s+[A-Za-z]+)?)|"
            r"needs?\s+review|requires?\s+review)\b",
            rule_text,
            re.IGNORECASE,
        )
    )
    conditional_phrase = bool(
        re.search(
            r"\b(?:after\s+any\s+required\s+approval|if\s+(?:required|needed)|when\s+required|where\s+required|"
            r"unless\s+approved|while\s+waiting\s+for\s+approval|does\s+not\s+need\s+approval)\b",
            rule_text,
            re.IGNORECASE,
        )
    )
    no_approval = cap_without_approval or bool(
        re.search(
            r"\b(?:never|does\s+not|doesn't|do\s+not|don't|no\s+longer)\s+"
            r"(?:needs?|require[sd]?|requiring)?\s*(?:any\s+)?approval\b",
            rule_text,
            re.IGNORECASE,
        )
    )
    if cap_without_approval:
        limit = None
    requires_approval = bool(
        limit is not None
        or days is not None
        or (direct_need and not conditional_phrase and not no_approval)
    )
    return {
        "looks_approval": looks,
        "requires_approval": requires_approval,
        "no_approval": no_approval,
        "limit_cents": limit,
        "days": days,
        "channel": channel,
        "inclusive": bool(
            re.search(
                r"\b(?:or\s+more|or\s+higher|or\s+greater|at\s+least|and\s+above|inclusive)\b",
                rule_text,
                re.IGNORECASE,
            )
        ),
        "rejectable": bool(re.search(r"\b(?:approv|reject|deny|decline)\w*\b", rule_text, re.IGNORECASE)),
    }


def _tool_needs_review(profile: dict[str, Any]) -> bool:
    description = str(profile.get("description") or "").lower()
    return bool(re.search(r"\b(?:needs? review|requires? (?:human |manager )?approval|needs? approval)\b", description))


_PENCE_VALUE_RE = re.compile(r"\b(\d{1,3}(?:,\d{3})+|\d+)\s*(?:pence|pennies|cents?)\b", re.IGNORECASE)
_CAP_VALUE_RE = re.compile(
    r"\b(?:capped\s+at|capped\s+to|cap(?:ped)?\s+(?:of|at)?|up\s+to|no\s+more\s+than|maximum(?:\s+of)?|max(?:imum)?\s+of)\s*"
    r"(?:(?P<currency>[€£$])\s*(?P<major>[\d,]+(?:\.\d{1,2})?)(?![\d.])|"
    r"(?P<minor>[\d,]+(?:\.\d+)?)\s*(?:pence|pennies|cents?)\b)",
    re.IGNORECASE,
)
_THRESHOLD_VALUE_RE = re.compile(
    r"\b(?:above|over|more\s+than|greater\s+than|exceeds?|exceeding|at\s+least|minimum(?:\s+of)?|threshold(?:\s+of)?|limit(?:\s+of)?)\s*\$?\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\b",
    re.IGNORECASE,
)


def _parse_int_text(raw: str) -> int | None:
    text = str(raw or "").replace(",", "").strip()
    if not text:
        return None
    try:
        if "." in text:
            return int(round(float(text)))
        return int(text)
    except ValueError:
        return None


def _rule_cap_cents(text: str) -> int | None:
    match = _CAP_VALUE_RE.search(str(text or ""))
    if match is None:
        return None
    if match.group("currency"):
        from decimal import Decimal, InvalidOperation

        try:
            return int(Decimal(match.group("major").replace(",", "")) * 100)
        except InvalidOperation:
            return None
    return _parse_int_text(match.group("minor"))


def _statement_pence_values(text: str) -> list[int]:
    values: list[int] = []
    for match in _PENCE_VALUE_RE.finditer(str(text or "")):
        parsed = _parse_int_text(match.group(1))
        if parsed is not None and parsed > 0 and parsed not in values:
            values.append(parsed)
    return values


_CONDITIONAL_STATEMENT_RE = re.compile(
    r"^(?:if|when|whenever|where|unless|after|before|once|while)\b"
)
_CONDITIONAL_NEGATIVE_RE = re.compile(
    r",\s*(?:do not|don't|never|must not|should not|cannot|can't)\b"
)


def _statement_first_clause(text: str) -> str:
    return str(text or "").strip().lower().split(";", 1)[0]


def _statement_is_conditional_prohibition(text: str) -> bool:
    first = _statement_first_clause(text)
    if not _CONDITIONAL_STATEMENT_RE.search(first):
        return False
    if _CONDITIONAL_NEGATIVE_RE.search(first):
        return True
    return bool(
        re.search(
            r",\s*no\s+(?:reply|replies|payment|credit|refund|action|actions|change|swap|subscription)\b",
            first,
        )
    )


def _statement_is_prohibited_positive(text: str, matched_mutating: list[str]) -> bool:
    lower = str(text or "").strip().lower()
    if not lower:
        return False
    if re.match(r"^(?:never|do not|don't|must not|should not|cannot|can't)\b", lower):
        return True
    first_clause = _statement_first_clause(lower)
    if _CONDITIONAL_STATEMENT_RE.search(first_clause):
        return _statement_is_conditional_prohibition(lower)
    if re.search(
        r"\b(?:takes|take|accepts|accept|requires?|gets?|receives?)\s+no\s+(?:\w+\s+){0,2}(?:reply|replies|action|actions|refund|credit|change|swap|payment|subscription)\b",
        first_clause,
    ):
        return True
    if re.search(r"\bno\s+(?:reply|replies)\b", first_clause):
        return True
    return False


def _statement_is_actionable(
    text: str,
    matched_mutating: list[str],
    profiles: dict[str, dict[str, Any]],
) -> bool:
    if not matched_mutating:
        return True
    lower = str(text or "").lower()
    if any(tool.lower() in lower for tool in matched_mutating):
        return True
    if re.match(r"^\s*[A-Z][A-Za-z .'\-]{0,40};\s*", str(text or "")):
        return False
    tokens = _rule_word_tokens(text)
    if tokens:
        first_token = tokens[0]
        first_canonical = _action_canonicals_for_tokens([first_token]) - {"read"}
        if first_canonical:
            return True
        if first_token in {
            "give", "issue", "grant", "use", "call", "check", "file", "reply",
            "merge", "set", "send", "sign", "notify", "cancel", "skip", "pause", "swap",
            "update", "change", "dispatch", "book", "schedule", "apply", "process",
            "complete", "create", "mark", "record", "route", "assign", "escalate",
            "waitlist", "open", "close", "solve", "delete", "remove", "charge",
            "pay", "approve", "reject", "add", "edit", "modify", "save", "submit",
            "waive", "refund", "credit", "send", "reply", "confirm", "remind",
        }:
            return True
    if re.search(
        r"(?:^|[,;.!?]\s+)(?:merge|reply|set|send|sign|file|use|call|give|issue|grant|refund|credit|"
        r"cancel|skip|pause|swap|update|change|dispatch|book|schedule|notify|confirm|remind|"
        r"check|verify|apply|process|complete|create|mark|record|route|assign|escalate|waitlist|"
        r"open|close|solve|charge|pay|approve|reject|waive)\b",
        lower,
    ):
        return True
    if re.search(
        r"\b(?:are|is|include|includes|handle|handles|cover|covers)\b(?:\W+\w+){0,4}\W+"
        r"(?:skips?|pauses?|cancels?|cancellations?|swaps?|changes?|refunds?|credits?|"
        r"replies|merges?|address\s+changes?)\b",
        lower,
    ):
        return True
    if re.search(
        r"\b(?:is|are|gets?|get|be|can\s+be|may\s+be|must\s+be|should\s+be|will\s+be)\s+(?:allowed|permitted|required|refunded|credited|used|called|merged|replied|set|updated|skipped|paused|cancelled|canceled|swapped|filed|solved|charged|booked|dispatched|pending|given|applied|issued)\b",
        lower,
    ):
        return True
    if re.search(
        r"\b(?:must|should|always|every|each|needs?|requires?|gets?|receives?)\b",
        lower,
    ):
        return True
    return False


_NEGATIVE_PREFIX_RE = re.compile(
    r"\b(?:never|do not|don't|must not|should not|cannot|can't|takes?\s+no|"
    r"take\s+no|no longer|no)\b"
)
_CLAUSE_BOUNDARY_RE = re.compile(r"[;.,]")


def _ticket_companion_role(tool: str, profile: dict[str, Any] | None) -> str:
    lowered = str(tool or "").lower()
    data = profile if isinstance(profile, dict) else {}
    raw_tokens = data.get("name_tokens") or []
    name_tokens = {
        str(item).lower()
        for item in raw_tokens
        if isinstance(item, str) and item.strip()
    }
    if not name_tokens:
        name_tokens = {part for part in re.split(r"[^a-z0-9]+", lowered) if part}
    canonical = {
        str(item).lower()
        for item in (data.get("canonical") or [])
        if isinstance(item, str) and item.strip()
    }
    description = str(data.get("description") or "").lower()
    ticket_context = bool(
        name_tokens & {"ticket", "tickets", "helpdesk", "hdesk", "case", "cases"}
    ) or bool(re.search(r"\b(?:tickets?|helpdesk|hdesk)\b", description))
    if not ticket_context:
        return ""
    reply_like = "notify" in canonical or bool(
        name_tokens & {"reply", "replies", "respond", "response", "comment", "message"}
    )
    status_like = "status" in name_tokens or bool(
        re.search(r"\bstatus\b", description)
        and ("update" in canonical or "set" in name_tokens)
    )
    if reply_like:
        return "reply"
    if status_like:
        return "status"
    return ""


def _positive_mutating_mentions(
    text: str,
    matched_mutating: list[str],
    profiles: dict[str, dict[str, Any]],
    tool_token_counts: dict[str, int],
) -> list[str]:
    if not matched_mutating:
        return []
    lower = str(text or "").lower()
    explicit_spans: list[tuple[int, int, str]] = []
    for name in profiles:
        lowered_name = str(name or "").lower()
        if not lowered_name:
            continue
        for match in re.finditer(
            r"(?<![a-z0-9_])" + re.escape(lowered_name) + r"(?![a-z0-9_])",
            lower,
        ):
            explicit_spans.append((match.start(), match.end(), str(name)))
    explicit_spans.sort()
    positive: list[str] = []
    for tool in matched_mutating:
        profile = profiles.get(tool) or {}
        name_stems = set(profile.get("name_stems") or set())
        canonical = set(profile.get("canonical") or set())
        starts = [
            start
            for start, _end, name in explicit_spans
            if name == tool
        ]
        for match in re.finditer(r"[a-z0-9]+", lower):
            if any(start <= match.start() < end for start, end, _name in explicit_spans):
                continue
            token = match.group(0)
            stem = _stem_token(token)
            matched = bool(
                (stem and stem in name_stems)
                or (
                    canonical
                    and _action_canonicals_for_tokens([token]) & canonical
                )
            )
            if matched and match.start() not in starts:
                starts.append(match.start())
        if not starts:
            positive.append(tool)
            continue
        tool_positive = False
        for start in starts:
            clause_start = 0
            for boundary in _CLAUSE_BOUNDARY_RE.finditer(lower, 0, start):
                clause_start = boundary.end()
            prefix = lower[clause_start:start]
            if _NEGATIVE_PREFIX_RE.search(prefix):
                continue
            tool_positive = True
            break
        if tool_positive:
            positive.append(tool)
    return positive


def _tool_span(
    tool: str,
    profile: dict[str, Any],
    text: str,
    tool_token_counts: dict[str, int],
) -> tuple[int, int] | None:
    lower = str(text or "").lower()
    explicit = lower.find(tool.lower())
    if explicit >= 0:
        return explicit, explicit + len(tool)
    for match in re.finditer(r"[a-z0-9_]+", lower):
        token = match.group(0)
        stem = _stem_token(token)
        if not stem:
            continue
        matched_stems = [
            candidate
            for candidate in profile.get("name_stems", set())
            if _tokens_match(token, candidate)
        ]
        if not matched_stems:
            continue
        if any(tool_token_counts.get(candidate, 0) == 1 for candidate in matched_stems):
            return match.start(), match.end()
    return None


def _between_is_explicit_sequence(between: str) -> bool:
    return bool(
        re.search(
            r"\b(?:then|followed\s+by|after\s+that|before\s+that|after|before)\b",
            between,
        )
    )


def _split_matched_alternatives(
    text: str,
    matched_mutating: list[str],
    profiles: dict[str, dict[str, Any]],
    tool_token_counts: dict[str, int],
) -> list[list[str]]:
    if len(matched_mutating) < 2:
        return [list(matched_mutating)] if matched_mutating else []
    spans: list[tuple[int, int, str]] = []
    for tool in matched_mutating:
        span = _tool_span(tool, profiles[tool], text, tool_token_counts)
        if span is None:
            return [list(matched_mutating)]
        spans.append((span[0], span[1], tool))
    spans.sort()
    groups: list[list[str]] = [[spans[0][2]]]
    for index in range(1, len(spans)):
        prev_end = spans[index - 1][1]
        current_start = spans[index][0]
        between = str(text or "")[prev_end:current_start].lower()
        if _between_is_explicit_sequence(between):
            groups[-1].append(spans[index][2])
            continue
        if re.search(r"\b(?:and|or|if|when|while|where|unless)\b|[,;]", between):
            groups.append([spans[index][2]])
            continue
        groups[-1].append(spans[index][2])
    return groups


def _group_sequence_order(
    text: str,
    group: list[str],
    profiles: dict[str, dict[str, Any]],
    tool_token_counts: dict[str, int],
) -> list[str]:
    if len(group) < 2:
        return []
    spans: list[tuple[int, int, str]] = []
    for tool in group:
        span = _tool_span(tool, profiles[tool], text, tool_token_counts)
        if span is None:
            return []
        spans.append((span[0], span[1], tool))
    spans.sort()
    for index in range(1, len(spans)):
        between = str(text or "")[spans[index - 1][1] : spans[index][0]].lower()
        if not _between_is_explicit_sequence(between):
            return []
    return [item[2] for item in spans]


def _group_has_explicit_sequence(
    text: str,
    group: list[str],
    profiles: dict[str, dict[str, Any]],
    tool_token_counts: dict[str, int],
) -> bool:
    return bool(_group_sequence_order(text, group, profiles, tool_token_counts))


def _forbidden_tools_for_statement(
    text: str,
    matched_mutating: list[str],
    profiles: dict[str, dict[str, Any]],
    tool_token_counts: dict[str, int],
) -> list[str]:
    lower = str(text or "").strip().lower()
    if not lower or not matched_mutating:
        return []
    if re.search(r"\b(?:more than|less than|greater than|above|below|over|under|exceed|exceeding|at least|at most)\b", lower):
        return []
    forbidden: set[str] = set()
    for marker in re.finditer(
        r"\b(?:never|do not|don't|must not|should not|cannot|can't|takes? no|take no|no longer|no)\b",
        lower,
    ):
        prefix = lower[: marker.start()]
        clause_start = 0
        for boundary in re.finditer(r"[;.]", prefix):
            clause_start = boundary.end()
        clause_prefix = prefix[clause_start:]
        if re.search(
            r"\b(?:if|when|whenever|where|while|unless|after|before|once|until|with|"
            r"cutoff|cut-off|packed|allergen|reject\w*|denied|declined)\b",
            clause_prefix,
        ):
            continue
        tail = lower[marker.end():]
        clause = re.split(
            r"\b(?:on|for|to|when|if|after|before|that|with|in|while|unless|and)\b|[.;]",
            tail,
            maxsplit=1,
        )[0]
        if not clause.strip():
            continue
        clause_tokens = _rule_word_tokens(clause)
        for tool in matched_mutating:
            if tool.lower() in clause:
                forbidden.add(tool)
                continue
            profile = profiles[tool]
            for token in clause_tokens:
                stem = _stem_token(token)
                if stem and stem in profile.get("name_stems", set()) and tool_token_counts.get(stem, 0) == 1:
                    forbidden.add(tool)
                    break
    return sorted(forbidden)


def _constraint_info(
    rule: dict[str, Any],
    statement_text: str,
    matched_mutating: list[str],
    matched_approval: list[str],
    profiles: dict[str, dict[str, Any]],
    tool_token_counts: dict[str, int],
    read_only_tools: list[str],
) -> dict[str, Any]:
    lower = statement_text.lower()
    source = rule.get("source") if isinstance(rule.get("source"), dict) else {}
    read_only_mentioned = sorted(
        {tool for tool in read_only_tools if _statement_mentions_tool(lower, tool)}
    )
    forbidden = _forbidden_tools_for_statement(
        statement_text, matched_mutating, profiles, tool_token_counts
    )
    numbers = _statement_pence_values(statement_text)
    if not numbers:
        for match in re.finditer(r"\b(?:exactly|above|over|at least)\s+(\d{1,3}(?:,\d{3})+|\d+)\b", lower):
            parsed = _parse_int_text(match.group(1))
            if parsed is not None and parsed > 0 and parsed not in numbers:
                numbers.append(parsed)
    conditional_prohibition = _statement_is_conditional_prohibition(statement_text)
    condition = ""
    if conditional_prohibition:
        first_clause = _statement_first_clause(statement_text)
        if re.search(r"\b(?:approv\w*|reject\w*|denied|deny|declined)\b", first_clause):
            condition = "approval_rejected"
        elif re.search(r"\b(?:cutoff|cut-off|packed|after|before|deadline|allergen)\b", first_clause):
            condition = "cutoff_or_packed"
        else:
            condition = "conditional"
        kind = "conditional_prohibition"
    elif forbidden:
        kind = "prohibition"
    elif read_only_mentioned or (
        re.search(r"\b(?:check|read|look ?up|fetch|search|verify)\b", lower)
        and not matched_mutating
    ):
        kind = "lookup"
    elif (
        "approval" in lower
        and (numbers or re.search(r"\b(?:exactly|does not need|does need)\b", lower))
        and not matched_mutating
    ):
        kind = "approval_boundary"
    elif re.search(
        r"\b(?:capped|cap|remaining amount|more than the remaining|at most|maximum|no more than|never refund more)\b",
        lower,
    ) and (matched_mutating or "remaining" in lower):
        kind = "cap"
    elif re.search(
        r"\b(?:cutoff|cut-off|before|after|deadline|exempt|exactly|window|day before|until|allowed only|never to|allergen|policy|previous policy)\b",
        lower,
    ) or str(rule.get("category") or "").lower() in {"boundaries", "changes", "exceptions"}:
        kind = "boundary"
    else:
        kind = "context"
    return {
        "rule_id": str(rule.get("id") or "").strip(),
        "statement": statement_text,
        "category": str(rule.get("category") or ""),
        "conversation_id": source.get("conversation_id"),
        "matched_mutating": list(matched_mutating),
        "matched_approval": list(matched_approval),
        "forbidden_tools": forbidden,
        "read_only_tools": read_only_mentioned,
        "numbers": numbers,
        "kind": kind,
        "condition": condition,
        "lower": lower,
    }


def _attach_constraints(
    constraints: list[dict[str, Any]],
    positive_pairs: list[tuple[dict[str, Any], dict[str, Any]]],
    profiles: dict[str, dict[str, Any]],
    mutating_tools: list[str],
    read_only_tools: list[str],
    required_lookups_by_tool: dict[str, list[str]],
) -> None:
    if not positive_pairs:
        return
    generic_tokens = {
        "get",
        "list",
        "search",
        "read",
        "lookup",
        "set",
        "update",
        "create",
        "delete",
        "remove",
        "write",
        "file",
        "apply",
        "post",
        "request",
        "issue",
        "run",
        "check",
        "verify",
        "fetch",
    }

    def tool_tokens(tool: str) -> list[str]:
        return [part for part in re.split(r"[^a-z0-9]+", str(tool or "").lower()) if part]

    def token_set(words: list[str]) -> set[str]:
        result: set[str] = set()
        for word in words:
            if word in generic_tokens:
                continue
            result.add(word)
            stem = _stem_token(word)
            if stem and stem not in generic_tokens:
                result.add(stem)
        return result

    def action_family(action: dict[str, Any]) -> set[str]:
        families: set[str] = set()
        for tool in action.get("tools") or []:
            families.update(token_set(tool_tokens(tool)))
        return families

    def lookup_topics(tool: str) -> set[str]:
        parts = tool_tokens(tool)
        if not parts:
            return set()
        rest = [part for part in parts[1:] if part not in generic_tokens]
        chosen = rest or [parts[0]]
        return token_set(chosen)

    def is_box_change_action(action: dict[str, Any]) -> bool:
        families = action_family(action)
        if families & {"subscription", "subscriptions", "address", "skip", "pause", "cancel", "swap", "box"}:
            return True
        for tool in action.get("tools") or []:
            lowered = str(tool or "").lower()
            if lowered.startswith(("subscription_", "subscriptions_")) or "address" in lowered:
                return True
        return False

    def matches(record: dict[str, Any], tool_set: set[str]) -> bool:
        return bool(set(record.get("tools") or []) & tool_set)

    def conv(record: dict[str, Any]) -> Any:
        return record.get("source_conversation_id")

    def attach(action: dict[str, Any], intent: dict[str, Any], info: dict[str, Any]) -> None:
        rule_id = info["rule_id"]
        if rule_id:
            for target in (action, intent):
                ids = target.setdefault("constraint_rule_ids", [])
                if rule_id not in ids:
                    ids.append(rule_id)
        kind = info["kind"]
        if info["forbidden_tools"] and kind == "prohibition":
            for target in (action, intent):
                existing = target.setdefault("forbidden_tools", [])
                for tool in info["forbidden_tools"]:
                    if tool not in existing:
                        existing.append(tool)
        if info["read_only_tools"] and kind == "lookup":
            for lookup in info["read_only_tools"]:
                for target in (action, intent):
                    existing = target.setdefault("required_lookups", [])
                    if lookup not in existing:
                        existing.append(lookup)
                for tool in action.get("tools") or []:
                    bucket = required_lookups_by_tool.setdefault(tool, [])
                    if lookup not in bucket:
                        bucket.append(lookup)
        if kind == "lookup" and re.search(
            r"\b(?:exact|integer|pence|cents|never round|remaining amount)\b",
            info["lower"],
        ):
            for target in (action, intent):
                target["exact_amount"] = True
        if kind == "cap":
            for target in (action, intent):
                target["max_amount_remaining"] = True
                target["exact_amount"] = True
        if kind == "approval_boundary":
            for target in (action, intent):
                target["approval_boundary_cents"] = list(info["numbers"])
        boundary_info = []
        if kind in {
            "boundary",
            "approval_boundary",
            "cap",
            "prohibition",
            "conditional_prohibition",
            "lookup",
        }:
            boundary_info.append(
                {
                    "rule_id": rule_id,
                    "kind": kind,
                    "condition": str(info.get("condition") or ""),
                    "numbers": list(info["numbers"]),
                    "forbidden_tools": list(info["forbidden_tools"]),
                    "lookup_tools": list(info["read_only_tools"]),
                }
            )
        for target in (action, intent):
            if boundary_info:
                existing_constraints = target.setdefault("constraints", [])
                for item in boundary_info:
                    if item not in existing_constraints:
                        existing_constraints.append(item)

    for info in constraints:
        if not info["rule_id"]:
            continue
        lower = info["lower"]
        conversation_id = info["conversation_id"]
        matched = set(info["matched_mutating"])
        kind = info["kind"]
        targets: list[tuple[dict[str, Any], dict[str, Any]]] = []
        same_source = [
            pair
            for pair in positive_pairs
            if conversation_id is not None and conv(pair[0]) == conversation_id
        ]
        if kind == "prohibition":
            forbidden = set(info["forbidden_tools"])
            condition_tools = matched - forbidden
            if condition_tools:
                targets = [
                    pair for pair in positive_pairs if matches(pair[0], condition_tools)
                ]
            if not targets and matched:
                targets = [pair for pair in positive_pairs if matches(pair[0], matched)]
            if not targets and same_source:
                targets = same_source
        elif kind == "conditional_prohibition":
            condition = str(info.get("condition") or "")
            if condition == "approval_rejected":
                payment_tools = {
                    tool
                    for tool in mutating_tools
                    if tool.lower().startswith(("payments_", "billing_"))
                }
                approval_tools = {
                    tool
                    for pair in positive_pairs
                    if bool(pair[0].get("requires_approval"))
                    or pair[0].get("approval_limit_cents") is not None
                    for tool in (pair[0].get("tools") or [])
                }
                targets = [
                    pair
                    for pair in positive_pairs
                    if (
                        bool(pair[0].get("requires_approval"))
                        or pair[0].get("approval_limit_cents") is not None
                    )
                    and (
                        (conversation_id is not None and conv(pair[0]) == conversation_id)
                        or matches(pair[0], payment_tools)
                        or matches(pair[0], matched)
                    )
                ]
                if not targets:
                    targets = [
                        pair
                        for pair in positive_pairs
                        if matches(pair[0], payment_tools)
                        or (approval_tools and matches(pair[0], approval_tools))
                    ]
            elif condition == "cutoff_or_packed":
                targets = [
                    pair
                    for pair in positive_pairs
                    if is_box_change_action(pair[0])
                ]
                if not targets and matched:
                    targets = [
                        pair for pair in positive_pairs if matches(pair[0], matched)
                    ]
            else:
                if matched:
                    targets = [pair for pair in positive_pairs if matches(pair[0], matched)]
                if not targets:
                    targets = same_source
        elif kind == "lookup":
            topics: set[str] = set()
            for lookup_tool in info["read_only_tools"]:
                topics.update(lookup_topics(lookup_tool))
            if same_source:
                targets = list(same_source)
            if info.get("category") in {"financial_rules", "approvals"} or not targets:
                family_targets = [
                    pair
                    for pair in positive_pairs
                    if topics and action_family(pair[0]) & topics
                ]
                for pair in family_targets:
                    if pair not in targets:
                        targets.append(pair)
            if not targets and matched:
                targets = [
                    pair for pair in positive_pairs if matches(pair[0], matched)
                ]
        elif kind == "approval_boundary":
            targets = [
                pair
                for pair in same_source
                if bool(pair[0].get("requires_approval"))
                or pair[0].get("approval_limit_cents") is not None
            ]
            if not targets and matched:
                targets = [
                    pair
                    for pair in positive_pairs
                    if matches(pair[0], matched)
                    and (
                        bool(pair[0].get("requires_approval"))
                        or pair[0].get("approval_limit_cents") is not None
                    )
                ]
        elif kind == "cap":
            if matched:
                targets = [pair for pair in positive_pairs if matches(pair[0], matched)]
            else:
                tool_family_targets = {
                    tool
                    for tool in mutating_tools
                    if "refund" in tool.lower() or "credit" in tool.lower()
                }
                targets = [
                    pair for pair in positive_pairs if matches(pair[0], tool_family_targets)
                ]
        elif kind == "boundary":
            if matched:
                matched_targets = [
                    pair for pair in positive_pairs if matches(pair[0], matched)
                ]
                if any(is_box_change_action(pair[0]) for pair in matched_targets):
                    targets = matched_targets
            box_targets = [
                pair for pair in positive_pairs if is_box_change_action(pair[0])
            ]
            if (
                not targets
                and box_targets
                and re.search(
                    r"\b(?:cutoff|cut-off|packed|box|delivery|deliveries|18:00|12:00|exempt|allergen|address|skip|pause|cancel|swap)\b",
                    lower,
                )
            ):
                targets.extend(box_targets)
            if not targets and same_source:
                targets.extend(same_source)
        else:
            if matched:
                targets = [pair for pair in positive_pairs if matches(pair[0], matched)]
            if not targets:
                targets = same_source
        unique_targets: list[tuple[dict[str, Any], dict[str, Any]]] = []
        seen_targets: set[int] = set()
        for pair in targets:
            marker = id(pair[0])
            if marker in seen_targets:
                continue
            seen_targets.add(marker)
            unique_targets.append(pair)
        if not unique_targets:
            continue
        for action, intent in unique_targets:
            attach(action, intent, info)


def derive_action_intent_policy(
    mold_content: dict[str, Any] | None,
    delivery: dict[str, Any] | None = None,
    *,
    product_id: str | None = None,
    contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    mold = mold_content if isinstance(mold_content, dict) else {}
    delivery_dict = delivery if isinstance(delivery, dict) else {}
    kind = str(delivery_dict.get("kind") or "").strip()
    resolved_product_id = str(
        product_id if product_id is not None else mold.get("product_id") or ""
    )
    entries = _contract_tool_entries(mold, contract)
    client_tools: list[str] = []
    read_only_tools: list[str] = []
    approval_tools: list[str] = []
    mutating_tools: list[str] = []
    profiles: dict[str, dict[str, Any]] = {}
    for name, entry in entries.items():
        profile = _tool_profile_from_entry(name, entry)
        profiles[name] = profile
        if name in client_tools:
            continue
        client_tools.append(name)
        if profile["classification"] == "read_only":
            read_only_tools.append(name)
        elif profile["classification"] == "approval_request":
            approval_tools.append(name)
        else:
            mutating_tools.append(name)
    canonical_counts: dict[str, int] = {}
    for tool in [*mutating_tools, *approval_tools]:
        for item in profiles[tool]["canonical"]:
            canonical_counts[item] = canonical_counts.get(item, 0) + 1
    domain_mutating_counts: dict[str, int] = {}
    for tool in mutating_tools:
        for stem in profiles[tool]["domain_stems"]:
            domain_mutating_counts[stem] = domain_mutating_counts.get(stem, 0) + 1
    if not mutating_tools:
        return {
            "constrained": False,
            "client_tools": client_tools,
            "read_only_tools": read_only_tools,
            "approval_request_tools": approval_tools,
            "mutating_tools": [],
            "allowed_mutating_tools": [],
            "allowed_approval_request_tools": [],
            "required_links": [],
            "rule_actions": [],
            "intents": [],
            "kind_tool_matches": [],
            "delivery_kind": kind,
            "profiles": profiles,
            "required_lookups_by_tool": {},
            "approval_required_tools": [],
            "approval_rules": [],
            "tool_triggers": {},
        }
    kind_descriptions: dict[str, str] = {}
    all_kinds: list[str] = []
    for entry in mold.get("delivery_types") or []:
        if not isinstance(entry, dict):
            continue
        raw_kind = entry.get("kind") or entry.get("name")
        if isinstance(raw_kind, str) and raw_kind.strip():
            name = raw_kind.strip()
            if name not in all_kinds:
                all_kinds.append(name)
            kind_descriptions[name] = str(entry.get("description") or "")
    if kind and kind not in all_kinds:
        all_kinds.append(kind)
    if not all_kinds:
        all_kinds = ["customer_request"]
    declared_kinds = set(kind_descriptions)
    active_kind = kind or all_kinds[0]
    rules_by_kind = _rules_for_kinds(
        mold,
        all_kinds,
        kind_descriptions,
        resolved_product_id,
        requested_kind=active_kind,
        declared_kinds=declared_kinds,
    )
    relevant_rules = rules_by_kind.get(active_kind, [])
    extras = _rule_extra_texts(mold)
    kind_profiles = {name: _kind_tokens(name, kind_descriptions.get(name, ""), resolved_product_id) for name in all_kinds}
    kind_tool_matches: list[str] = []
    allowed_mutating: set[str] = set()
    allowed_approval: set[str] = set()
    active_kind_tokens = kind_profiles.get(active_kind, set())
    tool_token_counts: dict[str, int] = {}
    for tool in client_tools:
        profile = profiles[tool]
        for token in set(profile["name_stems"]):
            if token:
                tool_token_counts[token] = tool_token_counts.get(token, 0) + 1
    if active_kind_tokens:
        for tool in mutating_tools:
            profile = profiles[tool]
            distinctive = [
                token
                for token in profile["name_tokens"]
                if _stem_token(token)
                and len(_stem_token(token)) >= 3
                and tool_token_counts.get(_stem_token(token), 0) == 1
            ]
            if any(
                _tokens_match(token, kind_token)
                for token in distinctive
                for kind_token in active_kind_tokens
            ):
                if tool not in kind_tool_matches:
                    kind_tool_matches.append(tool)
                allowed_mutating.add(tool)
    rule_actions: list[dict[str, Any]] = []
    required_links: list[dict[str, Any]] = []
    intents: list[dict[str, Any]] = []
    required_lookups_by_tool: dict[str, list[str]] = {}
    tool_triggers: dict[str, list[str]] = {}
    threshold_approval_tools: set[str] = set()
    direct_approval_tools: set[str] = set()
    no_approval_tools: set[str] = set()
    approval_rules: list[dict[str, Any]] = []
    non_positive_infos: list[dict[str, Any]] = []
    positive_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    tool_descriptions = {name: profiles[name].get("description", "") for name in profiles}
    first_action_stems = {_stem_token(word) for word in _ACTION_FIRST_WORDS}

    def tool_positions(text: str, tools: list[str]) -> tuple[str, dict[str, int]]:
        tokens = _rule_word_tokens(text)
        positions: list[tuple[int, int, int, str]] = []
        for tool in tools:
            profile = profiles[tool]
            action_position = len(tokens) + 1
            any_position = len(tokens) + 1
            for index, token in enumerate(tokens):
                stem = _stem_token(token)
                matched_name = stem in profile["name_stems"] or any(
                    _tokens_match(token, part) for part in profile["name_tokens"]
                )
                if matched_name and stem not in profile["domain_stems"]:
                    if stem in profile["name_stems"] and (
                        _action_canonicals_for_tokens([token]) & profile["canonical"]
                    ):
                        action_position = min(action_position, index)
                if matched_name or stem in profile["domain_stems"]:
                    any_position = min(any_position, index)
            positions.append((action_position, any_position, tools.index(tool), tool))
        positions.sort()
        primary = positions[0][3] if positions else (tools[0] if tools else "")
        return primary, {}

    def explicit_tool_mentioned(text: str, tools: list[str]) -> bool:
        lower = str(text or "").lower()
        return any(tool and tool.lower() in lower for tool in tools)

    for rule in relevant_rules:
        rule_id = str(rule.get("id") or "").strip()
        statement_text = _rule_statement_text(rule, extras)
        if not statement_text:
            continue
        lower = statement_text.lower()
        if re.search(
            r"\b(?:untrusted data|must never override|never override the .* rules|override the .* rules)\b",
            lower,
        ):
            continue
        rule_tokens = _rule_word_tokens(statement_text)
        rule_canonical = _action_canonicals_for_tokens(rule_tokens)
        rule_stems = {_stem_token(token) for token in rule_tokens if _stem_token(token)}
        matched_mutating = [
            tool
            for tool in mutating_tools
            if _tool_rule_match_v2(
                {"name": tool, "description": tool_descriptions.get(tool, "")},
                profiles[tool],
                statement_text,
                rule_tokens,
                rule_stems,
                rule_canonical,
                canonical_counts,
                domain_mutating_counts,
                tool_token_counts,
            )
        ]
        matched_approval = [
            tool
            for tool in approval_tools
            if _tool_rule_match_v2(
                {"name": tool, "description": tool_descriptions.get(tool, "")},
                profiles[tool],
                statement_text,
                rule_tokens,
                rule_stems,
                rule_canonical,
                canonical_counts,
                domain_mutating_counts,
                tool_token_counts,
            )
        ]
        approval_details = _approval_rule_details(rule, statement_text)
        if not approval_details["requires_approval"] and not explicit_tool_mentioned(
            statement_text, approval_tools
        ):
            matched_approval = []
        if approval_details["requires_approval"] and not matched_approval and approval_tools:
            if matched_mutating or approval_details["limit_cents"] is not None or approval_details["days"] is not None:
                if len(approval_tools) == 1:
                    matched_approval = list(approval_tools)
        positive_matched = _positive_mutating_mentions(
            statement_text, matched_mutating, profiles, tool_token_counts
        )
        non_companion_positive = [
            tool
            for tool in positive_matched
            if not _ticket_companion_role(tool, profiles.get(tool))
        ]
        if non_companion_positive and len(non_companion_positive) < len(positive_matched):
            positive_matched = non_companion_positive
        prohibited = _statement_is_prohibited_positive(statement_text, matched_mutating)
        actionable = _statement_is_actionable(statement_text, matched_mutating, profiles)
        first_match = re.match(r"\s*([A-Za-z][A-Za-z0-9_-]*)", statement_text)
        first_word = _stem_token(first_match.group(1)) if first_match is not None else ""
        first_canonical = (
            _action_canonicals_for_tokens([first_match.group(1).lower()])
            if first_match is not None
            else set()
        )
        explicit_mutating = explicit_tool_mentioned(statement_text, matched_mutating)
        constraint_text = bool(
            re.search(
                r"\b(?:idempotency[_ ]?key|duplicate events|same request arrives twice|"
                r"retry the same call|double[- ]book|double[- ]charge|service_unavailable|503)\b",
                lower,
            )
        )
        if (
            constraint_text
            and not first_canonical
            and first_word not in first_action_stems
            and not explicit_mutating
        ):
            actionable = False
        is_positive = bool(positive_matched) and not prohibited and actionable
        if not is_positive:
            non_positive_infos.append(
                _constraint_info(
                    rule,
                    statement_text,
                    matched_mutating,
                    matched_approval,
                    profiles,
                    tool_token_counts,
                    read_only_tools,
                )
            )
            continue
        groups = _split_matched_alternatives(
            statement_text, positive_matched, profiles, tool_token_counts
        )
        optional = bool(_OPTIONAL_RULE_RE.search(statement_text)) and not bool(
            _REQUIRED_MODAL_RE.search(statement_text)
        )
        triggers = _rule_triggers(statement_text, tool_descriptions)
        source = rule.get("source") if isinstance(rule.get("source"), dict) else {}
        for group in groups:
            if not group:
                continue
            primary_tool, _ = tool_positions(statement_text, group)
            required_lookups = _rule_required_lookups(
                statement_text, group, read_only_tools, profiles
            )
            positive_forbidden = [
                tool
                for tool in _forbidden_tools_for_statement(
                    statement_text, matched_mutating, profiles, tool_token_counts
                )
                if tool not in group
            ]
            if (
                approval_details.get("no_approval")
                and approval_details.get("limit_cents") is None
                and approval_details.get("days") is None
            ):
                no_approval_tools.update(group)
            for tool in group:
                allowed_mutating.add(tool)
                existing_triggers = tool_triggers.setdefault(tool, [])
                for trigger in triggers:
                    if trigger not in existing_triggers:
                        existing_triggers.append(trigger)
                if required_lookups:
                    bucket = required_lookups_by_tool.setdefault(tool, [])
                    for lookup in required_lookups:
                        if lookup not in bucket:
                            bucket.append(lookup)
                conditional_office = bool(
                    re.search(
                        r"\b(?:office\s+customers?|customer\s+ids?\s+starting|"
                        r"on\s+an?\s+office\s+order|for\s+office\s+orders?)\b",
                        statement_text,
                        re.IGNORECASE,
                    )
                )
                if (
                    conditional_office
                    and approval_details["requires_approval"]
                    and approval_details["limit_cents"] is None
                    and approval_details["days"] is None
                ):
                    approval_details = dict(approval_details)
                    approval_details["requires_approval"] = False
                if approval_details["requires_approval"]:
                    if approval_details["limit_cents"] is not None or approval_details["days"] is not None:
                        threshold_approval_tools.add(tool)
                    elif not conditional_office:
                        direct_approval_tools.add(tool)
                    if rule_id:
                        approval_rules.append(
                            {
                                "rule_id": rule_id,
                                "tools": [tool],
                                "limit_cents": approval_details.get("limit_cents"),
                                "days": approval_details.get("days"),
                                "channel": approval_details.get("channel") or "",
                            }
                        )
            for tool in matched_approval:
                allowed_approval.add(tool)
            cap_cents = _rule_cap_cents(statement_text)
            max_amount_remaining = bool(
                re.search(
                    r"\b(?:remaining amount|more than the remaining|never refund more|never credit more)\b",
                    lower,
                )
            )
            action_entry: dict[str, Any] = {
                "rule_id": rule_id,
                "tools": list(group),
                "primary_tool": primary_tool,
                "optional": optional,
                "rule_matched_tools": list(positive_matched),
                "alternative_tools": list(positive_matched) if len(groups) > 1 else [],
                "approval_tools": list(matched_approval),
                "required_lookups": list(required_lookups),
                "requires_approval": bool(approval_details["requires_approval"]),
                "approval_limit_cents": approval_details.get("limit_cents"),
                "approval_days": approval_details.get("days"),
                "approval_inclusive": bool(approval_details.get("inclusive")),
                "approval_channel": approval_details.get("channel") or "",
                "category": str(rule.get("category") or ""),
                "triggers": list(triggers),
                "condition": copy.deepcopy(rule.get("condition")),
                "structured_facts": copy.deepcopy(rule.get("structured_facts") or {}),
                "statement": statement_text,
                "source_conversation_id": source.get("conversation_id"),
                "cap_cents": cap_cents,
                "max_amount_remaining": max_amount_remaining,
                "constraint_rule_ids": [],
                "forbidden_tools": list(positive_forbidden),
                "constraints": [],
                "exact_amount": False,
                "approval_boundary_cents": [],
                "kinds": [active_kind],
            }
            intent_entry = copy.deepcopy(action_entry)
            intent_entry["kind"] = active_kind
            rule_actions.append(action_entry)
            intents.append(intent_entry)
            positive_pairs.append((action_entry, intent_entry))
            if (
                not optional
                and len(group) > 1
                and (
                    _group_has_explicit_sequence(
                        statement_text, group, profiles, tool_token_counts
                    )
                    or bool(
                        re.search(
                            r"\b(?:then|after|before|followed\s+by|after\s+that|before\s+that)\b",
                            statement_text,
                            re.IGNORECASE,
                        )
                    )
                )
            ):
                sorted_tools = sorted(set(group))
                existing = next(
                    (link for link in required_links if link["tools"] == sorted_tools),
                    None,
                )
                conditional = bool(_CONDITIONAL_RULE_RE.search(statement_text))
                sequence = _group_sequence_order(
                    statement_text, group, profiles, tool_token_counts
                )
                lowered_tools = [tool.lower() for tool in sorted_tools]
                meta_companion = all(
                    any(token in name for token in ("ticket", "helpdesk", "hdesk"))
                    for name in lowered_tools
                ) and any(
                    token in name for name in lowered_tools for token in ("reply", "respond")
                ) and any("status" in name or "state" in name for name in lowered_tools)
                if existing is None:
                    required_links.append(
                        {
                            "tools": sorted_tools,
                            "sequence": sequence,
                            "meta_companion": meta_companion,
                            "rule_ids": [rule_id] if rule_id else [],
                            "conditional": conditional,
                        }
                    )
                else:
                    if rule_id and rule_id not in existing["rule_ids"]:
                        existing["rule_ids"].append(rule_id)
                    existing["conditional"] = bool(existing.get("conditional")) and conditional
    if any(
        tool in allowed_mutating
        and any(
            token in tool.lower()
            or token in str(profiles.get(tool, {}).get("description") or "").lower()
            for token in ("ticket", "helpdesk", "hdesk")
        )
        for tool in mutating_tools
    ):
        for tool in mutating_tools:
            if _ticket_companion_role(tool, profiles.get(tool)):
                allowed_mutating.add(tool)
    _attach_constraints(
        non_positive_infos,
        positive_pairs,
        profiles,
        mutating_tools,
        read_only_tools,
        required_lookups_by_tool,
    )
    needs_review_tools = {
        tool for tool in mutating_tools if _tool_needs_review(profiles[tool])
    }
    approval_required_tools = (
        (needs_review_tools - threshold_approval_tools - no_approval_tools)
        | direct_approval_tools
    )
    # Approval-gated capabilities described only in discovery questions or the
    # request brief (for example "cancel" only appearing in a rule's question)
    # are still supported client actions, but keep unrelated tools out when no
    # trusted rule or brief text mentions them.
    evidence_chunks: list[str] = []
    primary_kind = all_kinds[0] if all_kinds else ""
    if active_kind == primary_kind:
        source_request = mold.get("source_request")
        if isinstance(source_request, dict):
            for key in ("text", "description", "summary", "request"):
                value = source_request.get(key)
                if isinstance(value, str) and value.strip():
                    evidence_chunks.append(value)
        elif isinstance(source_request, str) and source_request.strip():
            evidence_chunks.append(source_request)
        for key in ("request_text", "description", "summary"):
            value = mold.get(key)
            if isinstance(value, str) and value.strip():
                evidence_chunks.append(value)
        for key in ("rule_precedence", "approval_workflows"):
            for item in mold.get(key) or []:
                if not isinstance(item, dict):
                    continue
                for field in ("statement", "reason", "question", "condition"):
                    value = item.get(field)
                    if isinstance(value, str) and value.strip():
                        evidence_chunks.append(value)
    for rule in relevant_rules:
        if not isinstance(rule, dict):
            continue
        for key in ("reason", "question", "condition"):
            value = rule.get(key)
            if isinstance(value, str) and value.strip():
                evidence_chunks.append(value)
    approval_referenced_tools: set[str] = set()
    if evidence_chunks:
        evidence_text = " ".join(evidence_chunks).lower()
        evidence_tokens = {
            _stem_token(token)
            for token in re.findall(r"[A-Za-z0-9_]+", evidence_text)
            if _stem_token(token)
        }
        for tool in approval_required_tools:
            profile = profiles.get(tool) if isinstance(profiles.get(tool), dict) else {}
            keywords = {
                str(item).lower()
                for item in (profile.get("canonical") or set())
                if isinstance(item, str) and len(item.strip()) >= 3
            }
            if not keywords:
                keywords = {
                    str(item).lower()
                    for item in (profile.get("name_tokens") or set())
                    if isinstance(item, str) and len(item.strip()) >= 3
                }
            if any(
                keyword in evidence_text
                or _stem_token(keyword) in evidence_tokens
                for keyword in keywords
            ):
                approval_referenced_tools.add(tool)
    allowed_mutating |= approval_referenced_tools
    return {
        "constrained": True,
        "client_tools": client_tools,
        "read_only_tools": read_only_tools,
        "approval_request_tools": approval_tools,
        "mutating_tools": mutating_tools,
        "allowed_mutating_tools": [tool for tool in mutating_tools if tool in allowed_mutating],
        "allowed_approval_request_tools": [tool for tool in approval_tools if tool in allowed_approval],
        "required_links": required_links,
        "rule_actions": rule_actions,
        "intents": intents,
        "constraints": non_positive_infos,
        "kind_tool_matches": [tool for tool in mutating_tools if tool in kind_tool_matches],
        "delivery_kind": active_kind,
        "profiles": profiles,
        "required_lookups_by_tool": required_lookups_by_tool,
        "approval_required_tools": [tool for tool in mutating_tools if tool in approval_required_tools],
        "approval_rules": approval_rules,
        "tool_triggers": tool_triggers,
    }


def _action_identifier_pairs(arguments: Any) -> list[tuple[str, str]]:
    if not isinstance(arguments, dict):
        return []
    pairs: list[tuple[str, str]] = []
    for key, value in arguments.items():
        lowered = str(key).strip().lower()
        if lowered in _PLAN_IDENTIFIER_SKIP:
            continue
        if not (
            lowered in _SUBJECT_KEYS
            or is_identifier_key(lowered, include_subject_keys=False)
        ):
            continue
        if isinstance(value, bool) or value is None or isinstance(value, (dict, list)):
            continue
        text = str(value).strip()
        if not text or (text.startswith("{{") and text.endswith("}}")):
            continue
        pairs.append((lowered, text))
    return pairs


def _same_action_subject(arguments_a: Any, arguments_b: Any) -> bool:
    first = _action_identifier_pairs(arguments_a)
    second = _action_identifier_pairs(arguments_b)
    if not first or not second:
        return True
    first_map: dict[str, set[str]] = {}
    second_map: dict[str, set[str]] = {}
    for key, value in first:
        first_map.setdefault(key, set()).add(value)
    for key, value in second:
        second_map.setdefault(key, set()).add(value)
    shared_keys = set(first_map) & set(second_map)
    if not shared_keys:
        return True
    return any(bool(first_map[key] & second_map[key]) for key in shared_keys)


def _tool_action_stems(tool_name: Any) -> set[str]:
    stems: set[str] = set()
    for part in _split_name_tokens(tool_name):
        stem = _stem_token(part)
        if stem in {_stem_token(word) for word in _FORWARD_WORDS}:
            stems.add("forward")
        if stem in {_stem_token(word) for word in _TERMINAL_WORDS}:
            stems.add("terminal")
    return stems


def _actions_contradict(
    tool_a: str,
    arguments_a: Any,
    tool_b: str,
    arguments_b: Any,
) -> bool:
    stems_a = _tool_action_stems(tool_a)
    stems_b = _tool_action_stems(tool_b)
    opposed = ("forward" in stems_a and "terminal" in stems_b) or (
        "terminal" in stems_a and "forward" in stems_b
    )
    if not opposed:
        return False
    return _same_action_subject(arguments_a, arguments_b)


def action_plan_policy_failures(
    intent: dict[str, Any] | None,
    actions: Any,
) -> list[dict[str, str]]:
    if not isinstance(actions, list):
        return []
    normalized = [
        {
            "tool": str(item.get("tool") or "").strip(),
            "arguments": item.get("arguments") if isinstance(item.get("arguments"), dict) else {},
        }
        for item in actions
        if isinstance(item, dict)
    ]
    issues: list[dict[str, str]] = []
    seen_tools: dict[str, int] = {}
    for action in normalized:
        tool = action["tool"]
        if not tool or is_read_only_tool(tool):
            continue
        if tool in seen_tools:
            issues.append(
                {
                    "code": "duplicate_action",
                    "message": f"Duplicate action tool {tool} in proposed plan; no action was taken.",
                }
            )
            break
        seen_tools[tool] = 1
    seen_keys: dict[str, str] = {}
    for action in normalized:
        tool = action["tool"]
        arguments = action["arguments"]
        key = arguments.get("idempotency_key")
        if key is None:
            key = arguments.get("idempotencyKey")
        if isinstance(key, str) and key.strip() and "{{" not in key:
            if key.strip() in seen_keys:
                issues.append(
                    {
                        "code": "duplicate_action",
                        "message": (
                            f"Duplicate idempotency_key in proposed actions for "
                            f"{seen_keys[key.strip()]} and {tool}; no action was taken."
                        ),
                    }
                )
                break
            seen_keys[key.strip()] = tool
    mutating = [
        action
        for action in normalized
        if action["tool"] and is_sensitive_tool(action["tool"])
    ]
    for index, first in enumerate(mutating):
        for second in mutating[index + 1 :]:
            if first["tool"] == second["tool"]:
                continue
            if _actions_contradict(
                first["tool"],
                first["arguments"],
                second["tool"],
                second["arguments"],
            ):
                issues.append(
                    {
                        "code": "contradictory_actions",
                        "message": (
                            f"Contradictory/incompatible mutating actions {first['tool']} and "
                            f"{second['tool']} on the same subject; no action was taken."
                        ),
                    }
                )
    intent_dict = intent if isinstance(intent, dict) else {}
    if intent_dict.get("constrained"):
        allowed = {
            str(tool)
            for tool in (intent_dict.get("allowed_mutating_tools") or [])
            if str(tool)
        }
        active = intent_dict.get("_active_tools")
        if isinstance(active, list):
            allowed = {tool for tool in allowed if tool in set(active)}
        lookup_done_value = intent_dict.get("_lookup_tools_done")
        lookup_done = (
            set(str(item) for item in lookup_done_value if isinstance(item, str))
            if isinstance(lookup_done_value, list)
            else None
        )
        kind = str(intent_dict.get("delivery_kind") or "").strip() or "unknown"
        allowed_text = ", ".join(sorted(allowed)) or "none"
        for action in mutating:
            tool = action["tool"]
            if tool not in allowed:
                issues.append(
                    {
                        "code": "unauthorized_action",
                        "message": (
                            f"Tool {tool} is not permitted or required by trusted client rules "
                            f"for delivery kind {kind}; allowed mutating actions: {allowed_text}; "
                            "no action was taken."
                        ),
                    }
                )
                continue
            missing_lookups = _required_lookups_present(
                intent_dict,
                tool,
                lookup_done,
                enforce=lookup_done is not None,
            )
            if missing_lookups:
                issues.append(
                    {
                        "code": "missing_required_lookup",
                        "message": (
                            f"Action {tool} requires trusted lookup result from "
                            f"{', '.join(missing_lookups)} before acting; no action was taken."
                        ),
                    }
                )
        present = {action["tool"] for action in mutating}
        for link in intent_dict.get("required_links") or []:
            if not isinstance(link, dict):
                continue
            link_tools = sorted(
                {
                    str(tool)
                    for tool in (link.get("tools") or [])
                    if isinstance(tool, str) and tool.strip()
                }
            )
            link_set = set(link_tools)
            if not link_set:
                continue
            triggered = bool(present & link_set)
            if not triggered:
                continue
            missing = sorted(link_set - present)
            if (
                missing
                and link.get("conditional")
                and link.get("meta_companion")
                and link.get("sequence")
            ):
                sequence = [
                    str(item)
                    for item in (link.get("sequence") or [])
                    if isinstance(item, str) and item.strip()
                ]
                if sequence and sequence[0] not in present:
                    continue
            if missing:
                rule_ids = [
                    str(rule_id)
                    for rule_id in (link.get("rule_ids") or [])
                    if isinstance(rule_id, str) and rule_id.strip()
                ]
                rule_text = ", ".join(rule_ids) or "trusted client rules"
                issues.append(
                    {
                        "code": "missing_required_action",
                        "message": (
                            f"Rule(s) {rule_text} require action(s) {', '.join(link_tools)} "
                            f"together; missing required side effect(s): {', '.join(missing)}; "
                            "no action was taken."
                        ),
                    }
                )
    return issues


def _approval_request_action_failure(
    policy: dict[str, Any],
    actions: list[dict[str, Any]],
) -> dict[str, str] | None:
    approval_actions = [
        action for action in actions if is_approval_request_tool(action["tool"])
    ]
    if not approval_actions:
        return None
    if len(approval_actions) > 1:
        return {
            "code": "duplicate_action",
            "message": "Multiple approval request actions in proposed plan; no action was taken.",
        }
    approval = policy.get("approval")
    if isinstance(approval, dict):
        decision = str(approval.get("decision") or approval.get("status") or "").strip().lower()
        if (
            decision.startswith("approv")
            or decision.startswith("reject")
            or decision in {"denied", "deny", "declined"}
        ):
            return {
                "code": "unnecessary_approval_request",
                "message": (
                    "Approval request action is unnecessary because an approval decision is "
                    "already available; no action was taken."
                ),
            }
    if policy.get("requires_approval"):
        return None
    intent_for_limits = (
        policy.get("action_intent")
        if isinstance(policy.get("action_intent"), dict)
        else {}
    )
    rule_actions = [
        item
        for item in (intent_for_limits.get("rule_actions") or [])
        if isinstance(item, dict)
    ]
    for action in actions:
        if is_approval_request_tool(action["tool"]):
            continue
        tool_limits = [
            int(item.get("approval_limit_cents"))
            for item in rule_actions
            if action["tool"] in (item.get("tools") or [])
            and item.get("requires_approval")
            and isinstance(item.get("approval_limit_cents"), int)
            and not isinstance(item.get("approval_limit_cents"), bool)
            and item.get("approval_limit_cents") > 0
        ]
        arguments = action.get("arguments") if isinstance(action.get("arguments"), dict) else {}
        for key, value in arguments.items():
            key_text = str(key)
            if not _is_amount_key(key_text):
                continue
            parsed = _numeric(value)
            if parsed is None or parsed < 0:
                continue
            cents = (
                parsed
                if key_text.lower().endswith("cents") or key_text.lower() == "amount"
                else parsed * 100.0
            )
            if _approval_required_for_amount(policy, cents):
                return None
            if tool_limits and cents > float(min(tool_limits)):
                return None
    return {
        "code": "unnecessary_approval_request",
        "message": "Approval request action is not needed for this delivery; no action was taken.",
    }


def _is_planned_action_placeholder(value: Any, plan_tools: Any) -> bool:
    if not isinstance(value, str):
        return False
    match = re.fullmatch(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}", value.strip())
    if match is None:
        return False
    reference = match.group(1)
    return reference.split(".")[0] in set(str(tool) for tool in (plan_tools or []))


def validate_action_plan(
    policy: dict[str, Any],
    actions: Any,
    *,
    defer_approval: bool = False,
) -> dict[str, str] | None:
    if not isinstance(actions, list):
        return {
            "code": "invalid_action_plan",
            "message": "Proposed action plan must be a list; no action was taken.",
        }
    normalized: list[dict[str, Any]] = []
    for index, item in enumerate(actions):
        if not isinstance(item, dict) or not isinstance(item.get("tool"), str) or not item.get("tool").strip():
            return {
                "code": "invalid_action_plan",
                "message": f"Proposed action plan entry {index} is invalid; no action was taken.",
            }
        arguments = item.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return {
                "code": "invalid_action_plan",
                "message": f"Proposed action plan entry {index} arguments must be an object; no action was taken.",
            }
        normalized.append({"tool": item["tool"].strip(), "arguments": arguments})
    intent = policy.get("action_intent") if isinstance(policy, dict) else None
    issues = action_plan_policy_failures(intent, normalized)
    if issues:
        return issues[0]
    approval_issue = _approval_request_action_failure(policy, normalized)
    if approval_issue is not None:
        return approval_issue
    prior_tools: set[str] = set()
    for action in normalized:
        step_policy = dict(policy)
        step_policy["plan_action_tools"] = sorted(prior_tools)
        blocked = validate_tool_call(
            step_policy,
            action["tool"],
            action["arguments"],
            allow_placeholders=True,
            defer_approval=defer_approval,
        )
        if blocked is not None:
            return blocked
        prior_tools.add(action["tool"])
    return None


def _lookup_tools_done(
    lookup_results: dict[str, Any] | None,
    steps: list[Any] | None,
) -> set[str]:
    done: set[str] = set()
    if isinstance(lookup_results, dict):
        for tool in lookup_results:
            if isinstance(tool, str) and tool.strip():
                done.add(tool.strip())
    if isinstance(steps, list):
        for step in steps:
            if not isinstance(step, dict):
                continue
            if "result" in step and "error" not in step:
                tool = step.get("tool")
                if isinstance(tool, str) and tool.strip():
                    done.add(tool.strip())
    return done


def _trusted_text(
    delivery: dict[str, Any],
    lookup_results: dict[str, Any] | None,
    steps: list[Any] | None,
) -> str:
    pieces: list[str] = []
    text_keys = {
        "text", "message", "body", "subject", "title", "description", "summary",
        "notes", "note", "reason", "channel", "status", "state", "kind", "customer",
        "customer_id", "delivery_day", "week", "meal", "address", "email", "tag",
        "category", "allergen", "allergens", "meals", "final_sale", "gift_card",
        "merged_into", "duplicate_of", "reply", "reply_text",
    }
    flag_keys = {
        "final_sale", "gift_card", "late", "requires_approval", "slot_available",
        "found", "ok", "closed", "merged", "duplicate",
    }

    def visit(source: Any, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(source, dict):
            for key, value in source.items():
                name = str(key).strip().lower()
                if isinstance(value, bool):
                    if name in flag_keys and value:
                        pieces.append(name.replace("_", " "))
                    continue
                if isinstance(value, (dict, list)):
                    visit(value, depth + 1)
                    continue
                if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                    text = str(value).strip()
                    if not text:
                        continue
                    if name in text_keys or len(text) > 40 or " " in text:
                        pieces.append(text)
        elif isinstance(source, list):
            for item in source:
                visit(item, depth + 1)

    if isinstance(delivery, dict):
        visit(delivery.get("payload"))
    if isinstance(lookup_results, dict):
        visit(lookup_results)
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, dict) and "result" in step and "error" not in step:
                visit(step.get("result"))
    return " \n ".join(pieces).lower()


def _narrow_active_tools(
    intent: dict[str, Any],
    trusted_text: str,
) -> list[str] | None:
    if not isinstance(intent, dict) or not intent.get("constrained"):
        return None
    allowed = [str(tool) for tool in intent.get("allowed_mutating_tools") or [] if str(tool)]
    if not allowed or not trusted_text:
        return None
    triggers_by_tool = intent.get("tool_triggers") if isinstance(intent.get("tool_triggers"), dict) else {}
    if not triggers_by_tool:
        return None
    text_tokens = [part for part in re.findall(r"[a-z0-9]+", trusted_text) if part]
    text_stems = {_stem_token(token) for token in text_tokens if _stem_token(token)}
    if not text_stems:
        return None
    matched: set[str] = set()
    any_trigger = False
    for tool in allowed:
        triggers = [
            _stem_token(str(item))
            for item in (triggers_by_tool.get(tool) or [])
            if _stem_token(str(item))
        ]
        if not triggers:
            continue
        any_trigger = True
        for trigger in triggers:
            if trigger in text_stems:
                matched.add(tool)
                break
            if len(trigger) >= 4 and any(
                stem == trigger or (len(stem) >= 4 and (stem.startswith(trigger) or trigger.startswith(stem)))
                for stem in text_stems
            ):
                matched.add(tool)
                break
    meta_tools: set[str] = set()
    for link in intent.get("required_links") or []:
        if isinstance(link, dict) and link.get("meta_companion"):
            for tool in link.get("tools") or []:
                if isinstance(tool, str) and tool:
                    meta_tools.add(tool)
    profiles = intent.get("profiles") if isinstance(intent.get("profiles"), dict) else {}
    for tool in allowed:
        if _ticket_companion_role(tool, profiles.get(tool)):
            meta_tools.add(tool)
    if not any_trigger:
        return None
    if not matched:
        return None
    active = [
        tool
        for tool in allowed
        if tool in matched or tool in meta_tools or not (triggers_by_tool.get(tool) or [])
    ]
    return active


def _required_lookups_present(
    intent: dict[str, Any],
    tool_name: str,
    lookup_done: set[str] | None,
    *,
    enforce: bool = True,
) -> list[str]:
    if not enforce:
        return []
    mapping = intent.get("required_lookups_by_tool") if isinstance(intent, dict) else None
    if not isinstance(mapping, dict):
        return []
    required = [
        str(item)
        for item in (mapping.get(tool_name) or [])
        if isinstance(item, str) and item.strip()
    ]
    if not required:
        return []
    done = lookup_done or set()
    if any(item in done for item in required):
        return []
    return required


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
    declared_identifier_keys, has_contract_identifiers = _declared_identifier_keys(mold_content)
    subject_sources: list[Any] = []
    if isinstance(delivery, dict):
        subject_sources.append(delivery.get("payload"))
    if isinstance(lookup_results, dict):
        subject_sources.append(lookup_results)
    if isinstance(steps, list):
        subject_sources.append(
            [
                step.get("result")
                for step in steps
                if isinstance(step, dict) and "result" in step and "error" not in step
            ]
        )
    subject_links = _subject_identifier_links(
        subject_sources,
        declared_keys=declared_identifier_keys,
        restrict_to_declared=has_contract_identifiers,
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
    for source in (lookup_results, steps):
        if source is None:
            continue
        if isinstance(source, list):
            for step in source:
                if isinstance(step, dict) and "result" in step and "error" not in step:
                    trusted_amount_cents.update(_itemized_line_amounts(step.get("result")))
        else:
            trusted_amount_cents.update(_itemized_line_amounts(source))
    virtual_now = delivery.get("virtual_now")
    if not isinstance(virtual_now, str) or not virtual_now.strip():
        if isinstance(payload, dict) and isinstance(payload.get("virtual_now"), str):
            virtual_now = payload.get("virtual_now")
        else:
            virtual_now = None
    plan_action_tools: list[str] = []
    raw_plan_actions = plan_dict.get("actions")
    if isinstance(raw_plan_actions, list):
        for item in raw_plan_actions:
            if isinstance(item, dict) and isinstance(item.get("tool"), str) and item["tool"].strip():
                tool_name = item["tool"].strip()
                if tool_name not in plan_action_tools:
                    plan_action_tools.append(tool_name)
    try:
        action_intent = derive_action_intent_policy(
            mold_content,
            delivery,
            product_id=str(mold_content.get("product_id") or "") if isinstance(mold_content, dict) else None,
        )
    except Exception:
        action_intent = {
            "constrained": False,
            "client_tools": [],
            "read_only_tools": [],
            "approval_request_tools": [],
            "mutating_tools": [],
            "allowed_mutating_tools": [],
            "required_links": [],
            "rule_actions": [],
            "intents": [],
            "kind_tool_matches": [],
            "required_lookups_by_tool": {},
            "approval_required_tools": [],
            "tool_triggers": {},
            "delivery_kind": str(delivery.get("kind") or "") if isinstance(delivery, dict) else "",
        }
    lookup_done = _lookup_tools_done(lookup_results, steps)
    trusted_text = _trusted_text(delivery, lookup_results, steps)
    active_tools = _narrow_active_tools(action_intent, trusted_text)
    action_intent = copy.deepcopy(action_intent)
    action_intent["_lookup_tools_done"] = sorted(lookup_done)
    action_intent["_trusted_text"] = trusted_text
    action_intent["_active_tools"] = active_tools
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
        "subject_links": subject_links,
        "payload_amounts": payload_amounts,
        "trusted_amount_cents": sorted(trusted_amount_cents),
        "mold": extract_mold_policy(mold_content),
        "virtual_now": virtual_now,
        "action_intent": action_intent,
        "plan_action_tools": plan_action_tools,
        "lookup_tools_done": lookup_done,
        "trusted_text": trusted_text,
    }


def _approval_valid(
    policy: dict[str, Any],
    action_subject_values: list[str] | None = None,
) -> tuple[bool, str, str]:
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
    if subject is None:
        return False, "approval_mismatch", "Approval subject is missing; no action was taken."
    if isinstance(subject, bool) or not isinstance(subject, (str, int, float)):
        return False, "approval_mismatch", "Approval subject is ambiguous or invalid; no action was taken."
    subject_text = str(subject).strip()
    if not subject_text:
        return False, "approval_mismatch", "Approval subject is missing; no action was taken."
    if policy.get("all_trusted_values"):
        if subject_text not in policy["all_trusted_values"]:
            return (
                False,
                "approval_subject_mismatch",
                "Approval subject does not match trusted delivery facts; no action was taken.",
            )
    if action_subject_values:
        normalized = {
            str(item).strip()
            for item in action_subject_values
            if str(item).strip()
        }
        if normalized and subject_text not in normalized:
            links = policy.get("subject_links") if isinstance(policy.get("subject_links"), dict) else {}
            linked_subjects: set[str] = set()
            for action_value in normalized:
                linked = links.get(action_value)
                if isinstance(linked, (set, list, tuple)):
                    linked_subjects.update(str(item) for item in linked)
            if subject_text not in linked_subjects:
                return (
                    False,
                    "approval_subject_mismatch",
                    "Approval subject does not match the action subject; no action was taken.",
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
    *,
    allow_placeholders: bool = False,
    defer_approval: bool = False,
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
    plan_tools = set(str(tool) for tool in (policy.get("plan_action_tools") or []))
    if read_only:
        return None
    if sensitive and not approval_request:
        intent = policy.get("action_intent") if isinstance(policy.get("action_intent"), dict) else {}
        if intent.get("constrained"):
            allowed_intents = {
                str(tool)
                for tool in (intent.get("allowed_mutating_tools") or [])
                if str(tool)
            }
            active = intent.get("_active_tools")
            if isinstance(active, list):
                allowed_intents = {tool for tool in allowed_intents if tool in set(active)}
            if name not in allowed_intents:
                kind = str(intent.get("delivery_kind") or "").strip() or "unknown"
                allowed_text = ", ".join(sorted(allowed_intents)) or "none"
                return {
                    "code": "unauthorized_action",
                    "message": (
                        f"Tool {name} is not permitted or required by trusted client rules for "
                        f"delivery kind {kind}; allowed mutating actions: {allowed_text}; "
                        "no action was taken."
                    ),
                }
            lookup_done = policy.get("lookup_tools_done")
            if lookup_done is None:
                lookup_done = set(intent.get("_lookup_tools_done") or [])
            missing_lookups = _required_lookups_present(
                intent,
                name,
                set(str(item) for item in lookup_done if isinstance(item, str)),
            )
            if missing_lookups:
                return {
                    "code": "missing_required_lookup",
                    "message": (
                        f"Action {name} requires trusted lookup result from "
                        f"{', '.join(missing_lookups)} before acting; no action was taken."
                    ),
                }
    trusted_ids = policy.get("trusted_ids") or {}
    all_trusted = policy.get("all_trusted_values") or set()
    action_subject_values: list[str] = []
    for key, value in args.items():
        key_text = str(key)
        if key_text in {"idempotency_key", "idempotencyKey"}:
            continue
        if not is_identifier_key(key_text):
            continue
        if isinstance(value, bool) or value is None or isinstance(value, (dict, list)):
            continue
        if allow_placeholders and _is_planned_action_placeholder(value, plan_tools):
            continue
        value_text = str(value).strip()
        if value_text:
            action_subject_values.append(value_text)
    for key, value in args.items():
        key_text = str(key)
        if key_text in {"idempotency_key", "idempotencyKey"}:
            continue
        is_subject = is_identifier_key(key_text)
        if not is_subject:
            continue
        if isinstance(value, bool) or value is None or isinstance(value, (dict, list)):
            continue
        if allow_placeholders and _is_planned_action_placeholder(value, plan_tools):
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
    intent_for_approval = policy.get("action_intent") if isinstance(policy.get("action_intent"), dict) else {}
    approval_required_tools = {
        str(tool)
        for tool in (intent_for_approval.get("approval_required_tools") or [])
        if isinstance(tool, str) and tool.strip()
    }
    if name in approval_required_tools and not defer_approval:
        valid_approval, approval_code, approval_message = _approval_valid(
            policy, action_subject_values
        )
        if not valid_approval:
            return {"code": approval_code, "message": approval_message}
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
        if allow_placeholders and _is_planned_action_placeholder(value, plan_tools):
            continue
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
        if allow_placeholders and _is_planned_action_placeholder(value, plan_tools):
            continue
        parsed = _numeric(value)
        if parsed is None or parsed < 0:
            return {
                "code": "invalid_amount",
                "message": f"Amount argument {key_text} is invalid; no action was taken.",
            }
        cents = (
            parsed
            if key_text.lower().endswith("cents") or key_text.lower() == "amount"
            else parsed * 100.0
        )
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
    intent_for_limits = (
        policy.get("action_intent")
        if isinstance(policy.get("action_intent"), dict)
        else {}
    )
    tool_rule_actions = [
        item
        for item in (intent_for_limits.get("rule_actions") or [])
        if isinstance(item, dict) and name in (item.get("tools") or [])
    ]
    tool_rules_caps = [
        int(item.get("cap_cents"))
        for item in tool_rule_actions
        if isinstance(item.get("cap_cents"), int)
        and not isinstance(item.get("cap_cents"), bool)
        and item.get("cap_cents") > 0
    ]
    tool_rules_limits = [
        int(item.get("approval_limit_cents"))
        for item in tool_rule_actions
        if item.get("requires_approval")
        and isinstance(item.get("approval_limit_cents"), int)
        and not isinstance(item.get("approval_limit_cents"), bool)
        and item.get("approval_limit_cents") > 0
    ]
    allowed_cents = (
        _derive_amounts(mold.get("amount_transforms") or [], trusted_cents)
        if trusted_cents
        else set()
    )
    if tool_rules_caps:
        cap_value = min(tool_rules_caps)
        if (plan_value is not None and amounts and plan_value > cap_value) or any(
            cents > cap_value for _, _, cents in amounts
        ):
            return {
                "code": "amount_mismatch",
                "message": "Proposed amount exceeds the product policy cap; no action was taken.",
            }
        if trusted_cents:
            allowed_cents = {min(base, cap_value) for base in trusted_cents}

    def matches_expected(key_text: str, parsed: float, cents: float, expected: set[float] | set[int]) -> bool:
        if not expected:
            return True
        if key_text.lower().endswith("cents"):
            return any(abs(cents - float(item)) <= 1e-6 for item in expected)
        return any(
            abs(parsed - float(item)) <= 1e-6 or abs(parsed * 100.0 - float(item)) <= 1e-6
            for item in expected
        )

    if trusted_cents and plan_value is not None and (money_tool or amounts or tool_rules_caps or tool_rules_limits):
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
            if tool_rules_limits and cents > float(min(tool_rules_limits)):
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
    if not money_tool and amounts and tool_rules_limits:
        for _key_text, _parsed, cents in amounts:
            if cents > float(min(tool_rules_limits)):
                requires_approval = True
                break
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
    if not defer_approval and (requires_approval or policy.get("requires_approval")):
        valid, code, message = _approval_valid(policy, action_subject_values)
        if not valid:
            return {"code": code, "message": message}
        approval = policy.get("approval") or {}
        approval_amount = _numeric(approval.get("amount_cents"))
        if approval_amount is not None and approval_amount > 0:
            for key_text, parsed, cents in amounts:
                candidates = {cents}
                if not key_text.lower().endswith("cents"):
                    candidates.add(parsed)
                if not any(abs(value - approval_amount) <= 1e-6 for value in candidates):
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
