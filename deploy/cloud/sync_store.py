"""Durable local mirror and pending cloud sync queue for offline/hybrid mode."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


class SyncStore:
    """Persists live cloud presentation, offline pending cases, and staff mirrors."""

    def __init__(self, database: Path) -> None:
        self.path = Path(database)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=20.0)
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.execute(
                'CREATE TABLE IF NOT EXISTS offline_sync_meta ('
                'key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_ms INTEGER NOT NULL)'
            )
            self.db.execute(
                'CREATE TABLE IF NOT EXISTS offline_pending_sync ('
                'submission_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, '
                'payload_json TEXT NOT NULL, created_ms INTEGER NOT NULL, '
                'synced INTEGER NOT NULL DEFAULT 0, synced_ms INTEGER, last_error TEXT NOT NULL DEFAULT "")'
            )

    def close(self) -> None:
        with self.lock:
            self.db.close()

    def get_meta(self, key: str) -> dict[str, Any] | list[Any] | None:
        with self.lock:
            row = self.db.execute('SELECT value FROM offline_sync_meta WHERE key=?', (key,)).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row['value'])
        except ValueError:
            return None

    def set_meta(self, key: str, value: Any) -> None:
        now = int(time.time() * 1000)
        encoded = json.dumps(value, ensure_ascii=False)
        with self.lock, self.db:
            self.db.execute(
                'INSERT INTO offline_sync_meta(key, value, updated_ms) VALUES(?, ?, ?) '
                'ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_ms=excluded.updated_ms',
                (key, encoded, now),
            )

    def has_synced_presentation(self) -> bool:
        return self.get_meta('live_presentation') is not None

    def get_live_presentation(self) -> dict[str, Any] | None:
        data = self.get_meta('live_presentation')
        return data if isinstance(data, dict) else None

    def save_live_presentation(self, value: dict[str, Any]) -> None:
        self.set_meta('live_presentation', value)

    def save_mirror(self, name: str, value: Any) -> None:
        self.set_meta(f'mirror:{name}', value)

    def get_mirror(self, name: str) -> Any:
        return self.get_meta(f'mirror:{name}')

    def enqueue_pending_chat(self, submission_id: str, session_id: str, payload: dict[str, Any]) -> None:
        now = int(time.time() * 1000)
        encoded = json.dumps(payload, ensure_ascii=False)
        with self.lock, self.db:
            self.db.execute(
                'INSERT INTO offline_pending_sync(submission_id, session_id, payload_json, created_ms, synced, last_error) '
                'VALUES(?, ?, ?, ?, 0, "") '
                'ON CONFLICT(submission_id) DO UPDATE SET '
                'session_id=excluded.session_id, payload_json=excluded.payload_json, synced=0, last_error=""',
                (submission_id, session_id or '', encoded, now),
            )

    def list_pending(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.db.execute(
                'SELECT submission_id, session_id, payload_json, created_ms FROM offline_pending_sync '
                'WHERE synced=0 ORDER BY created_ms ASC LIMIT ?',
                (limit,),
            ).fetchall()
        items = []
        for row in rows:
            try:
                payload = json.loads(row['payload_json'])
            except ValueError:
                continue
            items.append({
                'submission_id': row['submission_id'],
                'session_id': row['session_id'],
                'payload': payload,
                'created_ms': row['created_ms'],
            })
        return items

    def pending_count(self) -> int:
        with self.lock:
            row = self.db.execute('SELECT COUNT(*) FROM offline_pending_sync WHERE synced=0').fetchone()
        return int(row[0]) if row else 0

    def mark_synced(self, submission_id: str) -> None:
        now = int(time.time() * 1000)
        with self.lock, self.db:
            self.db.execute(
                'UPDATE offline_pending_sync SET synced=1, synced_ms=?, last_error="" WHERE submission_id=?',
                (now, submission_id),
            )

    def record_error(self, submission_id: str, error: str) -> None:
        with self.lock, self.db:
            self.db.execute(
                'UPDATE offline_pending_sync SET last_error=? WHERE submission_id=?',
                (error[:200], submission_id),
            )
