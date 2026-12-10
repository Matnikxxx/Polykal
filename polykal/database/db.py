from __future__ import annotations

import sqlite3
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Iterator

from .schema import COLUMN_MIGRATIONS, POST_MIGRATION_SQL, SCHEMA, SCHEMA_V2


class Database:
    def __init__(self, path: str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.initialise()

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path,
            timeout=30,
            isolation_level=None,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    def initialise(self) -> None:
        connection = self.connect()
        try:
            connection.executescript(SCHEMA)
            connection.executescript(SCHEMA_V2)
            self._migrate(connection)
        finally:
            connection.close()

    @staticmethod
    def _migrate(connection: sqlite3.Connection) -> None:
        for table, column, ddl in COLUMN_MIGRATIONS:
            present = {
                row[1]
                for row in connection.execute(f"PRAGMA table_info({table})")
            }
            if column not in present:
                connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"
                )
        for sql in POST_MIGRATION_SQL:
            connection.execute(sql)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            connection = self.connect()

            try:
                connection.execute("BEGIN IMMEDIATE")
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()

    def execute(
        self,
        sql: str,
        parameters: tuple | dict = (),
    ) -> None:
        with self.transaction() as connection:
            connection.execute(sql, parameters)

    def query_all(
        self,
        sql: str,
        parameters: tuple | dict = (),
    ) -> list[sqlite3.Row]:
        with closing(self.connect()) as connection:
            return list(connection.execute(sql, parameters).fetchall())

    def query_one(
        self,
        sql: str,
        parameters: tuple | dict = (),
    ) -> sqlite3.Row | None:
        with closing(self.connect()) as connection:
            return connection.execute(sql, parameters).fetchone()