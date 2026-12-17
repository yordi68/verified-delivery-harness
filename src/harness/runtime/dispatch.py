from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from harness.runtime.app_state import AppState, resolve_db_path
from harness.runtime.delivery_handler import _is_halden_like_pctx
from harness.runtime.model_gateway import ModelGateway


def _gateway_configured(
    state: AppState,
    product_id: str,
    environ: Mapping[str, str] | None,
) -> bool:
    try:
        gateway = ModelGateway(state.get_model_gateway(product_id), environ=environ)
        return gateway.configured is True
    except Exception:
        return False


def select_product_runtime(
    *,
    halden_runtime: Any,
    generic_runtime: Any,
    db_path: str | Path | None,
    product_id: str,
    order_id: str = "",
    run_id: str = "",
    environ: Mapping[str, str] | None = None,
) -> Any | None:
    try:
        path = resolve_db_path(db_path)
        if not path or not Path(path).is_file():
            return halden_runtime
        state = AppState(path)
        if not state.available:
            return halden_runtime
        try:
            context = state.get_product_context(product_id, order_id, run_id)
        except Exception:
            context = None
        if not isinstance(context, Mapping):
            return halden_runtime
        if _is_halden_like_pctx(context):
            return halden_runtime
        if generic_runtime is None:
            return halden_runtime
        try:
            supported = generic_runtime.supports_product(product_id) is True
        except Exception:
            supported = False
        if not supported:
            return halden_runtime
        if _gateway_configured(state, product_id, environ):
            return generic_runtime
        return halden_runtime
    except Exception:
        return halden_runtime if halden_runtime is not None else generic_runtime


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
            return "halden"
        if _is_halden_like_pctx(context):
            return "halden"
        if _has_mold_or_gateway(state, product_id, context):
            return "generic"
        return "halden"
    except Exception:
        return "halden"
