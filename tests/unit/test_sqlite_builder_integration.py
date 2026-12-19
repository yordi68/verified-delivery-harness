from __future__ import annotations

from types import SimpleNamespace

import pytest

from harness.builders.placeholder import BuilderError, PlaceholderBuilder
from tests.unit.test_product_codegen_contract import (
    _freight_mold,
    _freight_source,
    _order,
    db,
    settings,
)
from tests.unit.test_sqlite_implementation import Gateway


class StaticGateway:
    configured = True
    model = "fixture-model"
    provider = "local"

    def __init__(self, source):
        self.source = source
        self.calls = []

    def complete(self, messages, **kwargs):
        self.calls.append({"messages": messages, "kwargs": kwargs})
        return SimpleNamespace(
            text=self.source,
            model=self.model,
            provider=self.provider,
            input_tokens=11,
            output_tokens=22,
            cost_usd=0.001,
        )


async def test_flag_off_preserves_normal_generation_path(db, settings, monkeypatch):
    monkeypatch.delenv("SIMHOURS_SQLITE_IMPLEMENTATION", raising=False)
    modular_calls = []

    async def fail_modular(*args, **kwargs):
        modular_calls.append((args, kwargs))
        raise AssertionError("modular engine must not run when flag is off")

    monkeypatch.setattr("harness.implementation.engine.build_modular", fail_modular)
    order = _order()
    await db.save_mold(product_id="freight", version="1.0.0", content=_freight_mold())
    source = _freight_source("1.0.0", 50000, ("R1", "R2"))
    gateway = StaticGateway(source)
    builder = PlaceholderBuilder(settings, db, codegen_gateway=gateway)
    release = await builder.build(order, None)
    codegen = release["codegen"]
    assert codegen["source"] == "model"
    assert codegen["outcome"] == "succeeded"
    assert "workflow" not in codegen
    assert len(gateway.calls) == 1
    assert gateway.calls[0]["kwargs"]["attempt_id"] == "codegen:order-freight-1:attempt-1"
    assert gateway.calls[0]["kwargs"]["request_id"] == "codegen:order-freight-1"
    assert gateway.calls[0]["kwargs"]["max_tokens"] == 16384
    assert gateway.calls[0]["kwargs"]["stage"] == "build"
    calls = await db.list_model_calls(order["run_id"])
    assert len(calls) == 1
    assert calls[0]["attempt_id"] == "codegen:order-freight-1:attempt-1"
    assert calls[0]["outcome"] == "succeeded"
    assert not modular_calls


async def test_flag_on_uses_modular_engine_with_reserved_attempts(db, settings, monkeypatch):
    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    await db.save_mold(product_id="freight", version="1.0.0", content=_freight_mold())
    gateway = Gateway()
    builder = PlaceholderBuilder(settings, db, codegen_gateway=gateway)
    release = await builder.build(order, None)
    codegen = release["codegen"]
    assert codegen["source"] == "model"
    assert codegen["outcome"] == "succeeded"
    assert codegen["workflow"] == "sqlite-v1"
    assert codegen["build_id"]
    assert set(codegen["components"]) == {"threshold", "identifier", "evaluate"}
    attempts = codegen["attempts"]
    assert len(attempts) == len(gateway.calls) == 4
    assert all(str(attempt["attempt_id"]).startswith("impl-") for attempt in attempts)
    assert len({attempt["attempt_id"] for attempt in attempts}) == len(attempts)
    calls = await db.list_model_calls(order["run_id"])
    assert len(calls) == len(attempts)
    assert {call["attempt_id"] for call in calls} == {attempt["attempt_id"] for attempt in attempts}
    assert all(call["stage"] == "build" for call in calls)
    assert all(call["requested_max_tokens"] == 16384 for call in calls)
    rows = await db._fetchall(
        "SELECT attempt_id, name, record FROM implementation_attempts ORDER BY rowid"
    )
    assert len(rows) == len(attempts)
    assert {row["attempt_id"] for row in rows} == {attempt["attempt_id"] for attempt in attempts}
    assert {row["name"] for row in rows} == {"@manifest", "threshold", "identifier", "evaluate"}
    assert all(row["record"] is not None for row in rows)
    assert await db.get_candidate_release_for_order(order["order_id"]) is not None


async def test_invalid_assembled_modular_candidate_cannot_bypass_behavioral_preflight(
    db, settings, monkeypatch
):
    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    await db.save_mold(product_id="freight", version="1.0.0", content=_freight_mold())
    seen = {}

    def reject_candidate(source, **kwargs):
        seen["source"] = source
        seen["kwargs"] = kwargs
        return {"passed": False, "errors": ["synthetic behavioral violation"]}

    monkeypatch.setattr(
        "harness.verification.behavior.evaluate_decision_source_behavior",
        reject_candidate,
    )
    builder = PlaceholderBuilder(settings, db, codegen_gateway=Gateway())
    with pytest.raises(BuilderError, match="behavioral gate failed"):
        await builder.build(order, None)
    assert "def evaluate(delivery, facts):" in seen["source"]
    assert seen["kwargs"]["product_id"] == "freight"
    assert seen["kwargs"]["version"] == "1.0.0"
    assert await db.list_releases() == []
    assert not (settings.products_dir / "freight" / "app" / "decision.py").exists()


async def test_invalid_assembled_modular_candidate_cannot_bypass_validation(
    db, settings, monkeypatch
):
    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    monkeypatch.setattr(
        "harness.implementation.engine.validate_decision_source",
        lambda *args, **kwargs: None,
    )
    order = _order()
    await db.ensure_run(order["run_id"])
    await db.save_mold(product_id="freight", version="1.0.0", content=_freight_mold())

    class InvalidGateway(Gateway):
        def complete(self, messages, **kwargs):
            response = super().complete(messages, **kwargs)
            if self.calls[-1] == "evaluate":
                response.text = response.text.replace("freight_dispatch", "undeclared_action")
            return response

    builder = PlaceholderBuilder(settings, db, codegen_gateway=InvalidGateway())
    with pytest.raises(BuilderError, match="unknown client tool undeclared_action"):
        await builder.build(order, None)
    assert await db.list_releases() == []
    assert not (settings.products_dir / "freight" / "app" / "decision.py").exists()
