import pytest

from harness.implementation.checkpoints import checkpoints
from harness.storage.database import Database


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "recovery.db")
    await database.initialize()
    yield database
    await database.close()


async def test_restart_preserves_completed_components(db):
    await db.ensure_run("run-restart")
    scope = (db.path, "run-restart", "product", "order", "1.0.0", {"rules": ["R1"]})
    source = "def alpha(delivery, facts):\n    return 1\n"
    async with checkpoints(*scope) as store:
        build = store.build
        attempt = await store.reserve("alpha")
        await store.complete(
            {"attempt_id": attempt, "component": "alpha", "outcome": "succeeded"},
            ("alpha", "fingerprint-a", source),
        )
        await store.assembled("sha-one")
    reopened = Database(db.path)
    await reopened.initialize()
    try:
        async with checkpoints(*scope) as store:
            assert store.build == build
            assert await store.lookup("alpha", "fingerprint-a") == (source, build)
            history = await store.history()
            assert [entry["component"] for entry in history] == ["alpha"]
            assert history[0]["attempt_id"] == attempt
            with pytest.raises(ValueError, match="Checkpoint inputs changed"):
                await store.lookup("alpha", "fingerprint-other")
            assert await store.lookup("alpha", "fingerprint-a", "1.0.0") is None
        with pytest.raises(ValueError, match="Checkpoint inputs changed"):
            async with checkpoints(
                db.path, "run-restart", "product", "order", "1.0.0", {"rules": ["R2"]}
            ):
                pytest.fail()
    finally:
        await reopened.close()


async def test_corrupt_checkpoints_are_rejected(db):
    await db.ensure_run("run-corrupt")
    scope = (db.path, "run-corrupt", "product", "order", "1.0.0", {})
    async with checkpoints(*scope) as store:
        build = store.build
        attempt = await store.reserve("part")
        await store.complete(
            {"attempt_id": attempt, "component": "part", "outcome": "succeeded"},
            ("part", "fingerprint", "def part(delivery, facts):\n    return 1\n"),
        )
        await store.db.execute(
            "UPDATE implementation_components SET source=? WHERE build=? AND name=?",
            ("def part(delivery, facts):\n    return 2\n", build, "part"),
        )
        with pytest.raises(ValueError, match="checksum"):
            await store.lookup("part", "fingerprint")
        await store.db.execute(
            "UPDATE implementation_attempts SET record=? WHERE build=?",
            ("{broken", build),
        )
        with pytest.raises(ValueError, match="corrupt"):
            await store.history()
    async with checkpoints(*scope) as store:
        assert store.build == build
        await store.db.execute(
            "UPDATE implementation_builds SET version=? WHERE build=?",
            ("9.9.9", build),
        )
    with pytest.raises(ValueError, match="corrupt"):
        async with checkpoints(*scope):
            pytest.fail()


async def test_stopped_run_cannot_initiate_generation(db):
    await db.ensure_run("run-stop")
    scope = (db.path, "run-stop", "product", "order", "1.0.0", {})
    source = "def first(delivery, facts):\n    return 1\n"
    async with checkpoints(*scope) as store:
        attempt = await store.reserve("first")
        await store.complete(
            {"attempt_id": attempt, "component": "first", "outcome": "succeeded"},
            ("first", "fingerprint-first", source),
        )
        await db.stop_run("run-stop")
        with pytest.raises(ValueError, match="not open"):
            await store.reserve("second")
        pending = await store.one(
            "SELECT COUNT(*) FROM implementation_attempts WHERE build=? AND record IS NULL",
            store.build,
        )
        assert pending[0] == 0
        assert await store.lookup("first", "fingerprint-first") == (source, store.build)
    with pytest.raises(ValueError, match="not open"):
        async with checkpoints(*scope):
            pytest.fail()
    await db.ensure_run("run-stopped-before-open")
    await db.stop_run("run-stopped-before-open")
    with pytest.raises(ValueError, match="not open"):
        async with checkpoints(db.path, "run-stopped-before-open", "product", "order", "1.0.0", {}):
            pytest.fail()
    row = await db._fetchone(
        "SELECT 1 FROM implementation_builds WHERE run_id=?",
        ("run-stopped-before-open",),
    )
    assert row is None


async def test_duplicate_worker_lock_and_pending_reconciliation(db):
    await db.ensure_run("run-lock")
    scope = (db.path, "run-lock", "product", "order", "1.0.0", {})
    source = "def alpha(delivery, facts):\n    return 1\n"
    async with checkpoints(*scope) as store:
        build = store.build
        first = await store.reserve("alpha")
        await store.complete(
            {"attempt_id": first, "component": "alpha", "outcome": "succeeded"},
            ("alpha", "fingerprint-alpha", source),
        )
        pending_attempt = await store.reserve("beta")
        with pytest.raises(ValueError, match="active"):
            async with checkpoints(*scope):
                pytest.fail()
    with pytest.raises(ValueError, match="reconciliation"):
        async with checkpoints(*scope):
            pytest.fail()
    components = await db._fetchall(
        "SELECT name,fingerprint,source FROM implementation_components WHERE build=?",
        (build,),
    )
    assert [tuple(row) for row in components] == [("alpha", "fingerprint-alpha", source)]
    pending = await db._fetchall(
        "SELECT attempt_id,name,record FROM implementation_attempts WHERE build=? AND record IS NULL",
        (build,),
    )
    assert [tuple(row) for row in pending] == [(pending_attempt, "beta", None)]

    await db.ensure_run("run-known")
    known_scope = (db.path, "run-known", "product", "order", "1.0.0", {})
    async with checkpoints(*known_scope) as store:
        failed_attempt = await store.reserve("alpha")
        await store.complete(
            {
                "attempt_id": failed_attempt,
                "component": "alpha",
                "outcome": "failed",
                "error": "simulated disconnect",
            }
        )
    async with checkpoints(*known_scope) as store:
        history = await store.history()
        assert [entry["outcome"] for entry in history] == ["failed"]
        assert await store.lookup("alpha", "fingerprint-alpha") is None


async def test_complete_is_atomic_on_component_failure(db):
    await db.ensure_run("run-atomic")
    scope = (db.path, "run-atomic", "product", "order", "1.0.0", {})
    source = "def part(delivery, facts):\n    return 1\n"
    async with checkpoints(*scope) as store:
        attempt = await store.reserve("part")
        with pytest.raises(ValueError, match="origin"):
            await store.complete(
                {"attempt_id": attempt, "component": "part", "outcome": "succeeded"},
                ("part", "fingerprint", source, "missing-origin"),
            )
        with pytest.raises(ValueError, match="does not match"):
            await store.complete(
                {"attempt_id": attempt, "component": "part", "outcome": "succeeded"},
                ("other", "fingerprint", "def other(delivery, facts):\n    return 1\n"),
            )
        row = await store.one(
            "SELECT record FROM implementation_attempts WHERE attempt_id=?",
            attempt,
        )
        assert row[0] is None
        assert await store.lookup("part", "fingerprint") is None
        with pytest.raises(ValueError, match="Unclaimed"):
            await store.complete(
                {"attempt_id": "impl-missing"},
                ("part", "fingerprint", source),
            )
        assert await store.lookup("part", "fingerprint") is None
    with pytest.raises(ValueError, match="reconciliation"):
        async with checkpoints(*scope):
            pytest.fail()


async def test_run_isolation_prevents_cross_run_reuse(db):
    await db.ensure_run("run-one")
    await db.ensure_run("run-two")
    source = "def alpha(delivery, facts):\n    return 1\n"
    first = (db.path, "run-one", "product", "order", "1.0.0", {"rules": ["R1"]})
    async with checkpoints(*first) as store:
        build_one = store.build
        attempt = await store.reserve("alpha")
        await store.complete(
            {"attempt_id": attempt, "component": "alpha", "outcome": "succeeded"},
            ("alpha", "fingerprint-alpha", source),
        )
        await store.assembled("sha-one")
    release = await db.create_candidate_release(
        product_id="product",
        version="1.0.0",
        order_id="order",
        run_id="run-one",
        commit_sha="fixture",
        repo_url=None,
        notes=None,
    )
    await db.activate_release(product_id="product", release_id=release["id"], version="1.0.0")
    second = (db.path, "run-two", "product", "order", "2.0.0", {"rules": ["R1"]})
    async with checkpoints(*second) as store:
        build_two = store.build
        assert build_one != build_two
        assert await store.lookup("alpha", "fingerprint-alpha") is None
        assert await store.lookup("alpha", "fingerprint-alpha", "1.0.0") is None
        assert await store.history() == []
