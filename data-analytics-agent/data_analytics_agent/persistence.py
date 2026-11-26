"""Local, typed metadata persistence shared by application stores."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import is_dataclass, replace as dataclass_replace
from functools import lru_cache, wraps
from pathlib import Path
import sqlite3
from tempfile import mkdtemp
import threading
from typing import Any

from pydantic import TypeAdapter


@lru_cache(maxsize=64)
def _adapter(model: Any) -> TypeAdapter:
    return TypeAdapter(model)


def _valid_json_field(field_name: str) -> bool:
    parts = field_name.split(".")
    return bool(parts) and all(
        part and part.replace("_", "").isalnum() for part in parts
    )


class LocalStorage:
    def __init__(self, root: Path | None = None):
        self.root = Path(root or mkdtemp(prefix="analytics-test-"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir(exist_ok=True)
        self.database = self.root / "metadata.sqlite"
        self._local = threading.local()
        self._connections: list[sqlite3.Connection] = []
        self._conn_lock = threading.Lock()
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS metadata (kind TEXT, id TEXT, payload BLOB NOT NULL, PRIMARY KEY(kind,id))"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS tool_commits (run_id TEXT, call_id TEXT, payload TEXT NOT NULL, PRIMARY KEY(run_id,call_id))"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS run_events (run_id TEXT NOT NULL, event_id INTEGER NOT NULL, payload BLOB NOT NULL, PRIMARY KEY(run_id, event_id))"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_metadata_kind_thread ON metadata(kind, json_extract(payload, '$.thread_id'))"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_metadata_kind_source ON metadata(kind, json_extract(payload, '$.source_id'))"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_metadata_kind_run ON metadata(kind, json_extract(payload, '$.run_id'))"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_metadata_kind_rev_run ON metadata(kind, json_extract(payload, '$.revision.run_id'))"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_metadata_kind_dashboard ON metadata(kind, json_extract(payload, '$.dashboard_id'))"
            )

    def _open_connection(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database,
            timeout=30,
            check_same_thread=False,
        )
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA synchronous=NORMAL")
        return connection

    def _thread_connection(self) -> sqlite3.Connection:
        connection = getattr(self._local, "connection", None)
        if connection is None:
            connection = self._open_connection()
            self._local.connection = connection
            with self._conn_lock:
                self._connections.append(connection)
        return connection

    def close(self) -> None:
        with self._conn_lock:
            connections, self._connections = self._connections, []
        for connection in connections:
            try:
                connection.close()
            except sqlite3.Error:
                pass
        if hasattr(self._local, "connection"):
            delattr(self._local, "connection")

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    @contextmanager
    def connect(self):
        depth = getattr(self._local, "tx_depth", 0)
        connection = self._thread_connection()
        if depth > 0:
            self._local.tx_depth = depth + 1
            try:
                if connection.in_transaction:
                    sp = f"sp_{depth}"
                    connection.execute(f"SAVEPOINT {sp}")
                    try:
                        yield connection
                    except BaseException:
                        connection.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                        connection.execute(f"RELEASE SAVEPOINT {sp}")
                        raise
                    else:
                        connection.execute(f"RELEASE SAVEPOINT {sp}")
                else:
                    with connection:
                        yield connection
            finally:
                 self._local.tx_depth = depth
            return
        self._local.tx_depth = 1
        try:
            with connection:
                yield connection
        finally:
            self._local.tx_depth = 0

    def load(self, kind: str, model: Any) -> dict[str, Any]:
        adapter = _adapter(model)
        with self.connect() as connection:
            return {
                key: adapter.validate_json(payload)
                for key, payload in connection.execute(
                    "SELECT id,payload FROM metadata WHERE kind=?", (kind,)
                )
            }

    def load_matching(
        self, kind: str, model: Any, **json_fields: Any
    ) -> dict[str, Any]:
        """Load only records matching exact JSON field values (top-level or dotted path)."""
        adapter = _adapter(model)
        clauses = ["kind=?"]
        params: list[Any] = [kind]
        for field_name, expected in json_fields.items():
            if not _valid_json_field(field_name):
                raise ValueError(f"Unsupported filter field: {field_name}")
            clauses.append(f"json_extract(payload, '$.{field_name}') = ?")
            params.append(expected)
        sql = f"SELECT id, payload FROM metadata WHERE {' AND '.join(clauses)}"
        with self.connect() as connection:
            return {
                key: adapter.validate_json(payload)
                for key, payload in connection.execute(sql, params)
            }

    def put(self, kind: str, key: str, value: Any, model: Any = None):
        payload = _adapter(model or type(value)).dump_json(value)
        with self.connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO metadata VALUES (?,?,?)", (kind, key, payload)
            )

    def get(self, kind: str, key: str, model: Any):
        with self.connect() as connection:
            row = connection.execute(
                "SELECT payload FROM metadata WHERE kind=? AND id=?", (kind, key)
            ).fetchone()
        return _adapter(model).validate_json(row[0]) if row else None

    def append_run_event(
        self, run_id: str, event_id: int, value: Any, model: Any = None
    ) -> None:
        payload = _adapter(model or type(value)).dump_json(value)
        with self.connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO run_events (run_id, event_id, payload) VALUES (?,?,?)",
                (run_id, event_id, payload),
            )

    def load_run_events(self, run_id: str, model: Any) -> list[Any]:
        adapter = _adapter(model)
        with self.connect() as connection:
            return [
                adapter.validate_json(payload)
                for (payload,) in connection.execute(
                    "SELECT payload FROM run_events WHERE run_id=? ORDER BY event_id ASC",
                    (run_id,),
                )
            ]

    def load_all_run_events(self, model: Any) -> dict[str, list[Any]]:
        adapter = _adapter(model)
        grouped: dict[str, list[Any]] = {}
        with self.connect() as connection:
            for run_id, payload in connection.execute(
                "SELECT run_id, payload FROM run_events ORDER BY run_id ASC, event_id ASC"
            ):
                grouped.setdefault(run_id, []).append(adapter.validate_json(payload))
        return grouped

    def has_run_events(self, run_id: str) -> bool:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM run_events WHERE run_id=? LIMIT 1", (run_id,)
            ).fetchone()
        return row is not None

    def delete_run_events(self, run_ids) -> None:
        ids = [(run_id,) for run_id in run_ids]
        if not ids:
            return
        with self.connect() as connection:
            connection.executemany("DELETE FROM run_events WHERE run_id=?", ids)

    def committed(self, run_id: str, call_id: str) -> str | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT payload FROM tool_commits WHERE run_id=? AND call_id=?",
                (run_id, call_id),
            ).fetchone()
        return row[0] if row else None

    def commit(self, run_id: str, call_id: str, payload: str):
        with self.connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO tool_commits VALUES (?,?,?)",
                (run_id, call_id, payload),
            )


def persist_run(method):
    """Persist a run mutation while retaining the store's reentrant lock."""

    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._lock:
            value = method(self, *args, **kwargs)
            key = (
                value
                if method.__name__ == "create"
                else args[0]
                if args
                else kwargs["run_id"]
            )
            item = self._items[key]
            item.last_saved_at = self._clock()
            # Events live in the append-only run_events table so metadata writes stay compact.
            persisted = (
                dataclass_replace(item, events=[])
                if is_dataclass(item) and getattr(item, "events", None)
                else item
            )
            self.storage.put("runs", key, persisted, type(item))
            if hasattr(self, "notify"):
                self.notify(key)
            return value

    return wrapped
