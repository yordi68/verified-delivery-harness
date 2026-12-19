from __future__ import annotations

import fcntl
import json
import uuid
from contextlib import asynccontextmanager

import aiosqlite

from harness.implementation.manifest import digest, encode


SCHEMA = """
CREATE TABLE IF NOT EXISTS implementation_builds (
    build TEXT PRIMARY KEY, run_id TEXT NOT NULL, product_id TEXT NOT NULL,
    order_id TEXT NOT NULL, version TEXT NOT NULL, source_sha TEXT,
    UNIQUE(run_id, product_id, order_id, version)
);
CREATE TABLE IF NOT EXISTS implementation_attempts (
    attempt_id TEXT PRIMARY KEY, build TEXT NOT NULL REFERENCES implementation_builds,
    name TEXT NOT NULL, record TEXT, started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS implementation_attempt_build ON implementation_attempts(build);
CREATE TABLE IF NOT EXISTS implementation_components (
    build TEXT NOT NULL REFERENCES implementation_builds, name TEXT NOT NULL,
    fingerprint TEXT NOT NULL, source TEXT NOT NULL, checksum TEXT NOT NULL,
    origin TEXT NOT NULL REFERENCES implementation_builds, PRIMARY KEY(build, name)
);
"""


@asynccontextmanager
async def checkpoints(path, run_id, product_id, order_id, version, inputs):
    if not all((run_id, product_id, order_id, version)):
        raise ValueError("Missing implementation scope")
    scope = (run_id, product_id, order_id, version)
    build = digest(["sqlite-v1", scope, inputs])
    with path.with_suffix(".implementation.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Another implementation worker is active") from None
        async with aiosqlite.connect(path, isolation_level=None) as db:
            await db.executescript("PRAGMA foreign_keys=ON;" + SCHEMA)
            await db.execute(
                "INSERT INTO implementation_builds VALUES (?,?,?,?,?,NULL) ON CONFLICT(build) DO NOTHING",
                (build, *scope),
            )
            store = Store(db, build, run_id)
            await store.check_open()
            if await store.one("SELECT 1 FROM implementation_attempts WHERE build=? AND record IS NULL", build):
                raise ValueError("Unresolved implementation attempt requires ledger reconciliation")
            yield store


class Store:
    def __init__(self, db, build, run_id):
        self.db = db
        self.build = build
        self.run_id = run_id

    async def one(self, sql, *args):
        async with self.db.execute(sql, args) as cursor:
            return await cursor.fetchone()

    async def check_open(self):
        if not await self.one("SELECT 1 FROM runs WHERE run_id=? AND status='open'", self.run_id):
            raise ValueError("Implementation run is not open")

    async def history(self):
        async with self.db.execute(
            "SELECT name, record FROM implementation_attempts WHERE build=? ORDER BY rowid", (self.build,)
        ) as rows:
            return [dict(json.loads(record), component=name) async for name, record in rows]

    async def reserve(self, name):
        await self.check_open()
        attempt_id = "impl-" + uuid.uuid4().hex
        await self.db.execute("INSERT INTO implementation_attempts(attempt_id,build,name) VALUES (?,?,?)",
                              (attempt_id, self.build, name))
        return attempt_id

    async def complete(self, record, component=None):
        await self.db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await self.db.execute(
                "UPDATE implementation_attempts SET record=? WHERE build=? AND attempt_id=? AND record IS NULL",
                (encode(record), self.build, record["attempt_id"]),
            )
            if cursor.rowcount != 1:
                raise ValueError("Unclaimed implementation attempt")
            if component:
                await self.save(*component)
            await self.db.commit()
        except BaseException:
            await self.db.rollback()
            raise

    async def save(self, name, fingerprint, source, origin=None):
        await self.db.execute("INSERT INTO implementation_components VALUES (?,?,?,?,?,?)",
                              (self.build, name, fingerprint, source, digest(source), origin or self.build))

    async def lookup(self, name, fingerprint, active_version=None):
        if active_version:
            row = await self.one(
                """SELECT b.build FROM implementation_builds b
                JOIN implementation_builds current ON current.build=? AND current.run_id=b.run_id
                AND current.product_id=b.product_id
                JOIN releases r ON r.run_id=b.run_id AND r.product_id=b.product_id
                AND r.version=b.version AND r.order_id=b.order_id
                WHERE b.version=? AND r.status='active' AND b.source_sha IS NOT NULL""",
                self.build, active_version,
            )
            if not row:
                return None
            key = row[0]
        else:
            key = self.build
        row = await self.one(
            "SELECT fingerprint,source,checksum,origin FROM implementation_components WHERE build=? AND name=?",
            key, name,
        )
        if not row:
            return None
        if row[0] != fingerprint:
            if active_version:
                return None
            raise ValueError("Checkpoint inputs changed")
        if digest(row[1]) != row[2]:
            raise ValueError("Checkpoint checksum failed")
        return row[1], row[3]

    async def assembled(self, sha):
        await self.check_open()
        cursor = await self.db.execute(
            "UPDATE implementation_builds SET source_sha=? WHERE build=? AND (source_sha IS NULL OR source_sha=?)",
            (sha, self.build, sha),
        )
        if cursor.rowcount != 1:
            raise ValueError("Assembly checksum changed")
