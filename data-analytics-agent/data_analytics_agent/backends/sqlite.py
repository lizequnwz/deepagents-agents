"""Read-only SQLite backend implementation."""

from __future__ import annotations

import sqlite3
import time
from urllib.parse import quote as url_quote
import pyarrow as pa
from threading import Event
from pathlib import Path

from data_analytics_agent.backends.base import (
    ColumnInfo,
    SQLExecutionError,
    TableInfo,
)
from data_analytics_agent.backends.validation import validate_readonly_sql


class SQLiteBackend:
    dialect = "sqlite"
    backend_type = "sqlite"

    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path.expanduser()

    def _uri(self) -> str:
        resolved = self.database_path.resolve(strict=True)
        escaped = url_quote(resolved.as_posix(), safe="/:")
        return f"file:{escaped}?mode=ro"

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(
            self._uri(),
            uri=True,
            check_same_thread=False,
        )

    def execute_batches(
        self, query: str, *, timeout_seconds: float, cancel: Event | None = None
    ):
        validate_readonly_sql(query, dialect=self.dialect)
        deadline = time.monotonic() + timeout_seconds
        timed_out_flag = False

        def _progress() -> int:
            nonlocal timed_out_flag
            if cancel and cancel.is_set():
                return 1
            if time.monotonic() >= deadline:
                timed_out_flag = True
                return 1
            return 0

        connection = self._connect()
        try:
            connection.set_progress_handler(_progress, 1000)
            cursor = connection.execute(query)
            columns = [column[0] for column in cursor.description or []]
            emitted = False
            while True:
                if cancel and cancel.is_set():
                    raise InterruptedError("SQL stopped.")
                rows = cursor.fetchmany(8192)
                if not rows:
                    break
                emitted = True
                arrays = []
                for index in range(len(columns)):
                    col_vals = [row[index] for row in rows]
                    try:
                        arrays.append(pa.array(col_vals))
                    except (pa.ArrowInvalid, pa.ArrowTypeError, TypeError):
                        arrays.append(
                            pa.array(
                                [None if v is None else str(v) for v in col_vals],
                                type=pa.string(),
                            )
                        )
                yield pa.RecordBatch.from_arrays(arrays, names=columns)
            if not emitted:
                yield self._empty_batch(columns)
        except sqlite3.DatabaseError as exc:
            if cancel and cancel.is_set():
                raise InterruptedError("SQL stopped.") from exc
            if timed_out_flag or "interrupted" in str(exc).lower():
                raise TimeoutError(
                    f"SQL execution exceeded {timeout_seconds:g} seconds."
                ) from exc
            raise SQLExecutionError(str(exc)) from exc
        finally:
            connection.close()

    @staticmethod
    def _empty_batch(columns):
        return pa.RecordBatch.from_arrays(
            [pa.array([], type=pa.string()) for _ in columns], names=columns
        )

    def get_table_schema(self, table_names: list[str]) -> list[TableInfo]:
        connection = self._connect()
        try:
            if not table_names:
                return []
            placeholders = ", ".join("?" for _ in table_names)
            rows = connection.execute(
                f"""
                SELECT name
                FROM sqlite_master
                WHERE type IN ('table', 'view')
                  AND name NOT LIKE 'sqlite_%'
                  AND name COLLATE NOCASE IN ({placeholders})
                """,
                table_names,
            ).fetchall()
            available = {str(row[0]).casefold(): str(row[0]) for row in rows}
            unknown = [name for name in table_names if name.casefold() not in available]
            if unknown:
                raise ValueError("Unknown table(s): " + ", ".join(sorted(unknown)))

            tables: list[TableInfo] = []
            for requested_name in table_names:
                physical_name = available[requested_name.casefold()]
                quoted_name = physical_name.replace('"', '""')
                rows = connection.execute(
                    f'PRAGMA table_info("{quoted_name}")'
                ).fetchall()
                columns = tuple(
                    ColumnInfo(
                        name=str(row[1]),
                        data_type=str(row[2] or ""),
                        nullable=not bool(row[3]),
                        primary_key=bool(row[5]),
                    )
                    for row in rows
                )
                tables.append(TableInfo(name=physical_name, columns=columns))
        finally:
            connection.close()
        return tables
