"""Stable idempotency keys for business operations.

Level 3 deduplication (see plan section 9): separate request ids can still
represent the same underlying business operation, so generated product apps
derive keys from business identity, not from the delivery request id.
"""

from __future__ import annotations

import re


def _component(value: str) -> str:
    cleaned = re.sub(r"[:\s]+", "-", str(value).strip())
    if not cleaned:
        raise ValueError("idempotency key components must be non-empty")
    return cleaned


def business_idempotency_key(
    *,
    run_id: str,
    product_id: str,
    case_id: str,
    line_id: str,
    operation: str,
    operation_id: str,
) -> str:
    """Return ``<run>:<product>:<case>:<line>:<operation>:<operation-id>``."""
    return ":".join(
        _component(part)
        for part in (run_id, product_id, case_id, line_id, operation, operation_id)
    )
