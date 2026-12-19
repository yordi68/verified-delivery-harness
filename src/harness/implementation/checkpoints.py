from __future__ import annotations

import errno
import fcntl
import json
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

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
    path = Path(path)
    scope = (run_id, product_id, order_id, version)
    build = digest(["sqlite-v1", scope, inputs])
    lock_path = path.resolve().with_suffix(".implementation.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise ValueError("Another implementation worker is active") from None
            raise
        try:
            async with aiosqlite.connect(path, isolation_level=None) as db:
                await db.execute("PRAGMA busy_timeout=5000")
                await db.execute("PRAGMA foreign_keys=ON")
                await db.executescript(SCHEMA)
                store = Store(db, build, run_id)
                await db.execute("BEGIN IMMEDIATE")
                try:
                    row = await store.one(
                        "SELECT run_id, product_id, order_id, version "
                        "FROM implementation_builds WHERE build=?",
                        build,
                    )
                    if row is not None:
                        if tuple(row) != scope:
                            raise ValueError("Implementation checkpoint scope corrupted")
                    else:
                        conflicting = await store.one(
                            "SELECT build FROM implementation_builds WHERE run_id=? "
                            "AND product_id=? AND order_id=? AND version=?",
                            *scope,
                        )
                        if conflicting is not None:
                            raise ValueError("Checkpoint inputs changed")
                        await db.execute(
                            "INSERT INTO implementation_builds VALUES (?,?,?,?,?,NULL)",
                            (build, *scope),
                        )
                    await store.check_open()
                    if await store.one(
                        "SELECT 1 FROM implementation_attempts WHERE build=? AND record IS NULL",
                        build,
                    ):
                        raise ValueError("Unresolved implementation attempt requires ledger reconciliation")
                    await db.commit()
                except BaseException:
                    await db.rollback()
                    raise
                yield store
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


class Store:
    def __init__(self, db, build, run_id):
        self.db = db
        self.build = build
        self.run_id = run_id

    async def one(self, sql, *args):
        async with self.db.execute(sql, args) as cursor:
            return await cursor.fetchone()

    async def check_open(self):
        row = await self.one(
            "SELECT 1 FROM runs r JOIN implementation_builds b "
            "ON b.build=? AND b.run_id=r.run_id "
            "WHERE r.run_id=? AND r.status='open'",
            self.build, self.run_id,
        )
        if not row:
            raise ValueError("Implementation run is not open")

    async def history(self):
        async with self.db.execute(
            "SELECT a.name, a.record FROM implementation_attempts a "
            "JOIN implementation_builds b ON b.build=a.build AND b.run_id=? "
            "WHERE a.build=? ORDER BY a.rowid",
            (self.run_id, self.build),
        ) as rows:
            entries = []
            async for name, record in rows:
                try:
                    parsed = json.loads(record)
                except (TypeError, ValueError):
                    raise ValueError("Checkpoint history corrupt: checksum failed") from None
                if not isinstance(parsed, dict):
                    raise ValueError("Checkpoint history corrupt: checksum failed")
                entry = dict(parsed)
                entry["component"] = name
                entries.append(entry)
            return entries

    async def reserve(self, name):
        attempt_id = "impl-" + uuid.uuid4().hex
        await self.db.execute("BEGIN IMMEDIATE")
        try:
            await self.check_open()
            await self.db.execute(
                "INSERT INTO implementation_attempts(attempt_id,build,name) VALUES (?,?,?)",
                (attempt_id, self.build, name),
            )
            await self.db.commit()
        except BaseException:
            await self.db.rollback()
            raise
        return attempt_id

    async def complete(self, record, component=None):
        if not isinstance(record, dict) or not isinstance(record.get("attempt_id"), str) or not record["attempt_id"]:
            raise ValueError("Unclaimed implementation attempt")
        payload = encode(record)
        await self.db.execute("BEGIN IMMEDIATE")
        try:
            attempt = await self.one(
                "SELECT name FROM implementation_attempts "
                "WHERE build=? AND attempt_id=? AND record IS NULL",
                self.build, record["attempt_id"],
            )
            if not attempt:
                raise ValueError("Unclaimed implementation attempt")
            values = None
            if component:
                values = tuple(component)
                if len(values) not in (3, 4) or values[0] != attempt[0]:
                    raise ValueError("Implementation component does not match attempt")
            cursor = await self.db.execute(
                "UPDATE implementation_attempts SET record=? WHERE build=? AND attempt_id=? AND record IS NULL",
                (payload, self.build, record["attempt_id"]),
            )
            if cursor.rowcount != 1:
                raise ValueError("Unclaimed implementation attempt")
            if values is not None:
                await self.save(*values)
            await self.db.commit()
        except BaseException:
            await self.db.rollback()
            raise

    async def _verify_origin(self, owner, origin):
        row = await self.one(
            "SELECT 1 FROM implementation_builds b "
            "JOIN implementation_builds o ON o.build=? "
            "WHERE b.build=? AND b.run_id=? AND o.run_id=b.run_id "
            "AND o.product_id=b.product_id",
            origin, owner, self.run_id,
        )
        if not row:
            raise ValueError("Implementation checkpoint origin is corrupt")

    async def save(self, name, fingerprint, source, origin=None):
        if not isinstance(source, str) or not source:
            raise ValueError("Empty or corrupt implementation checkpoint source")
        origin = origin or self.build
        await self._verify_origin(self.build, origin)
        checksum = digest(source)
        cursor = await self.db.execute(
            "INSERT INTO implementation_components(build,name,fingerprint,source,checksum,origin) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(build,name) DO NOTHING",
            (self.build, name, fingerprint, source, checksum, origin),
        )
        inserted = cursor.rowcount
        await cursor.close()
        if inserted == 1:
            return
        row = await self.one(
            "SELECT fingerprint,source,checksum,origin FROM implementation_components "
            "WHERE build=? AND name=?",
            self.build, name,
        )
        if not row:
            raise ValueError("Checkpoint component conflict")
        if row[0] != fingerprint:
            raise ValueError("Checkpoint inputs changed")
        if row[1] != source or row[2] != checksum or row[3] != origin:
            raise ValueError("Checkpoint checksum failed")

    async def lookup(self, name, fingerprint, active_version=None):
        if active_version:
            row = await self.one(
                """SELECT b.build FROM implementation_builds b
                JOIN implementation_builds current ON current.build=? AND current.run_id=?
                AND current.run_id=b.run_id AND current.product_id=b.product_id
                JOIN releases r ON r.run_id=b.run_id AND r.product_id=b.product_id
                AND r.version=b.version AND r.order_id=b.order_id
                WHERE b.version=? AND b.run_id=? AND r.status='active' AND b.source_sha IS NOT NULL""",
                self.build, self.run_id, active_version, self.run_id,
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
        if not isinstance(row[1], str) or digest(row[1]) != row[2]:
            raise ValueError("Checkpoint checksum failed")
        if row[0] != fingerprint:
            if active_version:
                return None
            raise ValueError("Checkpoint inputs changed")
        await self._verify_origin(key, row[3])
        return row[1], row[3]

    async def assembled(self, sha):
        if not isinstance(sha, str) or not sha:
            raise ValueError("Assembly checksum missing")
        await self.db.execute("BEGIN IMMEDIATE")
        try:
            await self.check_open()
            cursor = await self.db.execute(
                "UPDATE implementation_builds SET source_sha=? WHERE build=? AND (source_sha IS NULL OR source_sha=?)",
                (sha, self.build, sha),
            )
            if cursor.rowcount != 1:
                raise ValueError("Assembly checksum changed")
            await self.db.commit()
        except BaseException:
            await self.db.rollback()
            raise
