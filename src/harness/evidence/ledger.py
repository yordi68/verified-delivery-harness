"""Append-only evidence files and the stage ledger.

Writes the same records to SQLite and to the auditable JSONL files under the
workspace (``ledger/``, ``conversations/``, ``deliveries/``). Every record is
passed through redaction before it touches disk.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from harness.config import Settings
from harness.redaction import redact_obj
from harness.storage.database import Database, utcnow


class EvidenceLedger:
    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db
        self._lock = asyncio.Lock()

    def _append_jsonl(self, path: Path, record: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(redact_obj(record), ensure_ascii=False, default=str)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    async def record_stage(
        self,
        *,
        run_id: str | None,
        product_id: str | None,
        order_id: str | None,
        stage: str,
        outcome: str,
        duration_ms: int,
        harness: str = "forge",
        model: str | None = None,
        issue_id: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cost_usd: float | None = None,
        commit_sha: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "ts": utcnow(),
            "run_id": run_id,
            "product_id": product_id,
            "order_id": order_id,
            "stage": stage,
            "harness": harness,
            "model": model,
            "issue_id": issue_id,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": cost_usd,
            "duration_ms": duration_ms,
            "outcome": outcome,
            "commit_sha": commit_sha,
            "details": details or {},
        }
        async with self._lock:
            await self.db.insert_stage_run(entry)
            run_key = run_id or "unassigned"
            self._append_jsonl(self.settings.ledger_dir / run_key / "stages.jsonl", entry)
        return entry

    async def record_conversation_event(
        self,
        *,
        run_id: str | None,
        order_id: str | None,
        event: str,
        data: Any,
        person_id: str | None = None,
        question: str | None = None,
        answer: str | None = None,
        virtual_now: str | None = None,
    ) -> int:
        record = {
            "ts": utcnow(),
            "run_id": run_id,
            "order_id": order_id,
            "event": event,
            "person_id": person_id,
            "question": question,
            "answer": answer,
            "virtual_now": virtual_now,
            "data": data,
        }
        async with self._lock:
            conversation_id = await self.db.insert_conversation(
                run_id=run_id,
                order_id=order_id,
                person_id=person_id,
                question=question,
                answer=answer,
                virtual_now=virtual_now,
            )
            record["conversation_id"] = conversation_id
            run_key = run_id or "unassigned"
            order_key = order_id or "unknown-order"
            self._append_jsonl(self.settings.conversations_dir / run_key / f"{order_key}.jsonl", record)
        return conversation_id

    async def record_delivery(self, record: dict[str, Any]) -> None:
        run_key = record.get("run_id") or "unassigned"
        async with self._lock:
            self._append_jsonl(self.settings.deliveries_dir / run_key / "deliveries.jsonl", record)
