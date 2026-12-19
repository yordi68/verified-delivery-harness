import json
from types import SimpleNamespace

import pytest

from harness.builders.placeholder import BuilderError, PlaceholderBuilder
from harness.implementation.checkpoints import checkpoints
from harness.implementation.manifest import Component, Manifest, validate_function
from harness.storage.database import Database
from tests.unit.test_product_codegen_contract import _freight_mold, _freight_source, _order, db, settings


def plan():
    return {"components": [
        {"name": "threshold", "rules": ["R1"], "needs": [], "purpose": "Return approval limit"},
        {"name": "identifier", "rules": ["R2"], "needs": [], "purpose": "Return shipment identifier"},
        {"name": "evaluate", "rules": ["R2"], "needs": ["identifier", "threshold"], "purpose": "Plan"},
    ]}


class Gateway:
    configured = True
    model = "fixture"
    provider = "local"

    def __init__(self):
        self.calls = []
        self.truncate = False
        self.fail = False

    def complete(self, messages, **kwargs):
        payload = json.loads(messages[-1]["content"])
        name = payload.get("function", {}).get("name", "@manifest")
        self.calls.append(name)
        finish = "stop"
        if name == "@manifest":
            text = json.dumps(plan())
        elif name == "identifier":
            text = "def identifier(delivery, facts):\n    return str((delivery.get('payload') or {}).get('shipment_id') or 'unknown')"
        elif name == "threshold":
            if self.fail:
                raise RuntimeError("simulated disconnect")
            if self.truncate:
                self.truncate = False
                text = "def threshold(delivery, facts): return ('cutoff-sensitive'"
                finish = "length"
            else:
                assert "cutoff-sensitive" not in str(messages)
                value = payload["rules"][0]["structured_facts"]["approval_limit_cents"]
                text = f"def threshold(delivery, facts): return {value}"
        else:
            source = _freight_source("1.0.0", 50000, ("R1", "R2"))
            text = source[source.index("def evaluate"):]
            text = text.replace("POLICY['approval_amount_cents']", "threshold(delivery, facts)")
            text = text.replace("str(payload.get('shipment_id') or 'unknown')", "identifier(delivery, facts)")
        return SimpleNamespace(text=text, model=self.model, provider=self.provider, finish_reason=finish,
                               input_tokens=12, output_tokens=20, cost_usd=0.0)


async def test_restart_repair_and_change(db, settings, monkeypatch):
    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    gateway = Gateway()
    gateway.fail = True
    builder = PlaceholderBuilder(settings, db, gateway)
    with pytest.raises(BuilderError, match="disconnect"):
        await builder._generate_decision(order, "freight", "1.0.0", _freight_mold())
    assert gateway.calls == ["@manifest", "identifier", "threshold"]
    gateway = Gateway()
    gateway.truncate = True
    reopened = Database(db.path)
    await reopened.initialize()
    try:
        builder = PlaceholderBuilder(settings, reopened, gateway)
        result = await builder._generate_decision(order, "freight", "1.0.0", _freight_mold())
        assert gateway.calls == ["threshold", "threshold", "evaluate"]
        assert result["metadata"]["repair_attempts"] == 1
        assert result["metadata"]["workflow"] == "sqlite-v1"
        calls = await db.list_model_calls(order["run_id"])
        assert len(set(c["attempt_id"] for c in calls)) == len(calls) == 6
        assert len(result["metadata"]["attempts"]) == 6
        gateway.calls.clear()
        again = await builder._generate_decision(order, "freight", "1.0.0", _freight_mold())
        assert not gateway.calls
        assert result["source_code"] == again["source_code"]
        release = await db.create_candidate_release(
            product_id="freight", version="1.0.0", order_id=order["order_id"], run_id=order["run_id"],
            commit_sha="fixture", repo_url=None, notes=None)
        await db.activate_release(product_id="freight", release_id=release["id"], version="1.0.0")
        change = _order(kind="change", order_id="change")
        mold = dict(_freight_mold(threshold_cents=70000), version="2.0.0", kind="change")
        changed = await builder._generate_decision(change, "freight", "2.0.0", mold)
        assert gateway.calls == ["@manifest", "identifier", "threshold", "evaluate"]
        assert "return 70000" in changed["source_code"]
        assert "return 50000" not in changed["source_code"]
    finally:
        await reopened.close()


async def test_crash_isolation_and_stop(db):
    scope = (db.path, "r", "p", "o", "1", {})
    await db.ensure_run("r")
    async with checkpoints(*scope) as store:
        await store.reserve("part")
        with pytest.raises(ValueError, match="active"):
            async with checkpoints(*scope):
                pytest.fail()
    with pytest.raises(ValueError, match="reconciliation"):
        async with checkpoints(*scope):
            pytest.fail()
    await db.ensure_run("other")
    async with checkpoints(db.path, "other", "p", "o", "1", {}) as store:
        assert not await store.history()
        await db.stop_run("other")
        with pytest.raises(ValueError, match="not open"):
            await store.reserve("part")


@pytest.mark.parametrize("issue", ["missing", "cycle", "unreachable", "unknown"])
def test_manifest_rejects_invalid_graph(issue):
    obj = plan()
    first, second, last = obj["components"]
    if issue == "missing":
        first["rules"] = []
    elif issue == "cycle":
        first["needs"] = ["evaluate"]
    elif issue == "unreachable":
        last["needs"] = ["threshold"]
    else:
        second["needs"] = ["absent"]
    with pytest.raises(ValueError):
        Manifest.model_validate(obj).ordered(["R1", "R2"])


@pytest.mark.parametrize("body", ["return external()", "import os", "return delivery.__class__", "return 1\nx = 2"])
def test_reject_unsafe_fragment(body):
    component = Component.model_validate(plan()["components"][0])
    with pytest.raises(ValueError):
        validate_function("def threshold(delivery, facts): " + body, component)


async def test_checkpoint_tamper_detected(db):
    await db.ensure_run("r")
    async with checkpoints(db.path, "r", "p", "o", "1", {}) as store:
        await store.save("part", "key", "original")
        await store.db.execute("UPDATE implementation_components SET source='changed'")
        with pytest.raises(ValueError, match="checksum"):
            await store.lookup("part", "key")


async def test_assembly_must_pass_product_validation(db, settings, monkeypatch):
    class InvalidGateway(Gateway):
        def complete(self, messages, **kwargs):
            response = super().complete(messages, **kwargs)
            if self.calls[-1] == "evaluate":
                response.text = response.text.replace("freight_dispatch", "undeclared_action")
            return response

    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    await db.save_mold(product_id="freight", version="1.0.0", content=_freight_mold())
    builder = PlaceholderBuilder(settings, db, InvalidGateway())
    with pytest.raises(BuilderError, match="unknown client tool"):
        await builder.build(order, None)
    assert not await db.list_releases()
    row = await db._fetchone("SELECT source_sha FROM implementation_builds", ())
    assert row["source_sha"] is None


async def test_type_error_does_not_reissue_gateway_request(db, settings, monkeypatch):
    class BrokenGateway(Gateway):
        def complete(self, messages, **kwargs):
            self.calls.append(kwargs["attempt_id"])
            raise TypeError("provider decoder failed")

    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    gateway = BrokenGateway()
    builder = PlaceholderBuilder(settings, db, gateway)
    with pytest.raises(BuilderError, match="decoder failed"):
        await builder._generate_decision(order, "freight", "1.0.0", _freight_mold())
    assert len(gateway.calls) == 1
