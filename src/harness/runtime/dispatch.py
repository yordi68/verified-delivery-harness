from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping

from harness.runtime.app_state import AppState, resolve_db_path
from harness.runtime.delivery_handler import _is_halden_like_pctx
from harness.runtime.model_gateway import ModelGateway
from harness.redaction import redact_text


class BlockedRuntime:
    def __init__(self, summary: str, *, code: str = "blocked", product_id: str = "") -> None:
        self.summary = summary
        self.code = code
        self.product_id = product_id

    def handle_delivery(self, request: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return {"status": "deferred", "summary": self.summary}

    def supports_product(self, product_id: str) -> bool:
        return False


def _probe_gateway_readiness(
    state: AppState,
    product_id: str,
    context: Mapping[str, Any],
    environ: Mapping[str, str] | None,
    *,
    timeout_seconds: float = 2.0,
) -> dict[str, Any]:
    try:
        config = state.get_model_gateway(product_id)
    except Exception:
        config = None
    run_id = str(context.get("run_id") or "").strip() or None
    order_id = str(context.get("origin_order_id") or "").strip() or None
    try:
        gateway = ModelGateway(
            config,
            environ=environ,
            timeout_seconds=timeout_seconds,
            state=state,
            run_id=run_id,
            product_id=product_id,
            order_id=order_id,
            stage="readiness",
            request_id="readiness-probe",
        )
    except Exception as exc:
        return {
            "ready": False,
            "code": "gateway_error",
            "reason": redact_text(str(exc))[:300] or type(exc).__name__,
        }
    if not gateway.configured:
        return {
            "ready": False,
            "code": "not_configured",
            "reason": "model gateway is not configured",
        }
    if run_id and state.is_run_stopped(run_id):
        return {
            "ready": False,
            "code": "run_stopped",
            "reason": "run is stopped; no new model spending is allowed",
        }
    try:
        result = gateway.probe_readiness(timeout_seconds=timeout_seconds)
    except Exception as exc:
        return {
            "ready": False,
            "code": "gateway_error",
            "reason": redact_text(str(exc))[:300] or type(exc).__name__,
        }
    if not isinstance(result, dict):
        return {
            "ready": False,
            "code": "gateway_error",
            "reason": "model gateway readiness probe returned an invalid result",
        }
    return result


def _blocked_summary(product_id: str, reason: str, detail: str = "") -> str:
    text = redact_text(str(detail or reason or "not ready"))[:400]
    subject = f" for product {product_id}" if product_id else ""
    return (
        f"Model gateway is not ready{subject}: {text}. "
        "No unsafe action was taken."
    )


def _context_unavailable(product_id: str, detail: str = "") -> BlockedRuntime:
    suffix = f": {redact_text(str(detail))[:200]}" if detail else ""
    return BlockedRuntime(
        f"Product runtime context is unavailable for product {product_id or '(unknown)'}{suffix}; "
        "no unsafe action was taken.",
        code="context_unavailable",
        product_id=product_id,
    )


def select_product_runtime(
    *,
    halden_runtime: Any,
    generic_runtime: Any,
    db_path: str | Path | None,
    product_id: str,
    order_id: str = "",
    run_id: str = "",
    environ: Mapping[str, str] | None = None,
    readiness_probe: Callable[..., Any] | None = None,
    probe_timeout_seconds: float = 2.0,
) -> Any | None:
    try:
        path = resolve_db_path(db_path)
        if not path or not Path(path).is_file():
            return _context_unavailable(product_id, "database is unavailable")
        state = AppState(path)
        if not state.available:
            return _context_unavailable(product_id, "database is unavailable")
        try:
            context = state.get_product_context(product_id, order_id, run_id)
        except Exception:
            context = None
        if not isinstance(context, Mapping):
            return _context_unavailable(product_id)
        if _is_halden_like_pctx(context):
            if halden_runtime is None:
                return BlockedRuntime(
                    "Halden runtime is unavailable for this product; no unsafe action was taken.",
                    code="runtime_unavailable",
                    product_id=product_id,
                )
            return halden_runtime
        if generic_runtime is None:
            return BlockedRuntime(
                "Generic runtime is unavailable for this product; no unsafe action was taken.",
                code="runtime_unavailable",
                product_id=product_id,
            )
        try:
            supported = generic_runtime.supports_product(product_id) is True
        except Exception:
            supported = False
        if not supported:
            return BlockedRuntime(
                "No saved mold is available for the executing release of this product; "
                "no unsafe action was taken.",
                code="mold_unavailable",
                product_id=product_id,
            )
        try:
            deterministic_support = getattr(
                generic_runtime, "supports_deterministic_product", None
            )
            if callable(deterministic_support) and deterministic_support(product_id) is True:
                return generic_runtime
        except Exception:
            pass
        try:
            if readiness_probe is not None:
                readiness = readiness_probe(state, product_id, context, environ)
            else:
                readiness = _probe_gateway_readiness(
                    state,
                    product_id,
                    context,
                    environ,
                    timeout_seconds=probe_timeout_seconds,
                )
        except Exception as exc:
            readiness = {
                "ready": False,
                "code": "gateway_error",
                "reason": redact_text(str(exc))[:300] or type(exc).__name__,
            }
        if not isinstance(readiness, Mapping) or readiness.get("ready") is not True:
            code = str((readiness or {}).get("code") or "not_ready")
            reason = str((readiness or {}).get("reason") or code)
            return BlockedRuntime(
                _blocked_summary(product_id, reason, reason),
                code=code,
                product_id=product_id,
            )
        return generic_runtime
    except Exception as exc:
        return _context_unavailable(product_id, str(exc))


def _has_mold_or_gateway(
    state: AppState,
    product_id: str,
    context: Mapping[str, Any],
) -> bool:
    try:
        active_version = context.get("active_version")
        if isinstance(active_version, str) and active_version:
            if isinstance(state.get_mold(product_id, active_version), dict):
                return True
        if isinstance(state.get_mold(product_id, None), dict):
            return True
    except Exception:
        pass
    try:
        if state.get_model_gateway(product_id) is not None:
            return True
    except Exception:
        pass
    return False


def select_webhook_handler(
    *,
    db_path: str | Path | None,
    product_id: str,
) -> str:
    try:
        path = resolve_db_path(db_path)
        if not path or not Path(path).is_file():
            return "halden"
        state = AppState(path)
        if not state.available:
            return "halden"
        try:
            context = state.get_product_context(product_id)
        except Exception:
            context = None
        if not isinstance(context, Mapping):
            return "blocked"
        if _is_halden_like_pctx(context):
            return "halden"
        return "generic"
    except Exception:
        return "blocked"
