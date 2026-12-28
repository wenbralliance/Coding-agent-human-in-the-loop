from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path


LEGACY_MIGRATION_ID = "legacy-shared-checkpoint-v1"


@dataclass(frozen=True)
class CheckpointMigrationResult:
    copied_checkpoints: int = 0
    copied_writes: int = 0
    skipped_reason: str = ""


_CHECKPOINT_SCHEMA = """
CREATE TABLE IF NOT EXISTS checkpoints (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    parent_checkpoint_id TEXT,
    type TEXT,
    checkpoint BLOB,
    metadata BLOB,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);

CREATE TABLE IF NOT EXISTS writes (
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    task_path TEXT NOT NULL DEFAULT '',
    idx INTEGER NOT NULL,
    channel TEXT NOT NULL,
    type TEXT,
    value BLOB,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);

CREATE TABLE IF NOT EXISTS checkpoint_migrations (
    migration_id TEXT PRIMARY KEY,
    completed_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    copied_checkpoints INTEGER NOT NULL DEFAULT 0,
    copied_writes INTEGER NOT NULL DEFAULT 0
);
"""


def _table_exists(db: sqlite3.Connection, table: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _table_columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {
        str(row[1])
        for row in db.execute(f"PRAGMA table_info({table})").fetchall()
    }


def _column_or_default(
    columns: set[str],
    name: str,
    default_sql: str,
) -> str:
    return name if name in columns else f"{default_sql} AS {name}"


def _mark_migrated(
    db: sqlite3.Connection,
    *,
    copied_checkpoints: int,
    copied_writes: int,
) -> None:
    db.execute(
        """
        INSERT OR IGNORE INTO checkpoint_migrations
            (migration_id, copied_checkpoints, copied_writes)
        VALUES (?, ?, ?)
        """,
        (LEGACY_MIGRATION_ID, copied_checkpoints, copied_writes),
    )


def migrate_legacy_checkpoints(
    legacy_db_path: str | Path,
    checkpoint_db_path: str | Path,
) -> CheckpointMigrationResult:
    """Copy checkpoints from the old shared business DB exactly once."""
    legacy_path = Path(legacy_db_path).expanduser().resolve()
    target_path = Path(checkpoint_db_path).expanduser().resolve()
    if legacy_path == target_path:
        return CheckpointMigrationResult(skipped_reason="same_database")

    target_path.parent.mkdir(parents=True, exist_ok=True)
    target = sqlite3.connect(str(target_path), timeout=5)
    source: sqlite3.Connection | None = None
    try:
        target.execute("PRAGMA busy_timeout=5000")
        target.execute("PRAGMA journal_mode=WAL")
        target.executescript(_CHECKPOINT_SCHEMA)
        if "task_path" not in _table_columns(target, "writes"):
            target.execute(
                "ALTER TABLE writes ADD COLUMN task_path TEXT NOT NULL DEFAULT ''"
            )
        target.commit()

        already_migrated = target.execute(
            """
            SELECT 1
            FROM checkpoint_migrations
            WHERE migration_id = ?
            """,
            (LEGACY_MIGRATION_ID,),
        ).fetchone()
        if already_migrated:
            return CheckpointMigrationResult(skipped_reason="already_migrated")

        if not legacy_path.exists():
            with target:
                _mark_migrated(
                    target,
                    copied_checkpoints=0,
                    copied_writes=0,
                )
            return CheckpointMigrationResult(skipped_reason="no_legacy_database")

        source = sqlite3.connect(str(legacy_path), timeout=5)
        source.execute("PRAGMA busy_timeout=5000")
        has_checkpoints = _table_exists(source, "checkpoints")
        has_writes = _table_exists(source, "writes")
        if not has_checkpoints and not has_writes:
            with target:
                _mark_migrated(
                    target,
                    copied_checkpoints=0,
                    copied_writes=0,
                )
            return CheckpointMigrationResult(skipped_reason="no_legacy_tables")

        checkpoint_rows: list[tuple] = []
        if has_checkpoints:
            columns = _table_columns(source, "checkpoints")
            required = {"thread_id", "checkpoint_id"}
            missing = required - columns
            if missing:
                raise RuntimeError(
                    f"旧版 checkpoints 表缺少必要字段: {sorted(missing)}"
                )
            selected = ", ".join(
                [
                    "thread_id",
                    _column_or_default(columns, "checkpoint_ns", "''"),
                    "checkpoint_id",
                    _column_or_default(columns, "parent_checkpoint_id", "NULL"),
                    _column_or_default(columns, "type", "NULL"),
                    _column_or_default(columns, "checkpoint", "NULL"),
                    _column_or_default(columns, "metadata", "NULL"),
                ]
            )
            checkpoint_rows = source.execute(
                f"""
                SELECT {selected}
                FROM checkpoints
                """
            ).fetchall()

        write_rows: list[tuple] = []
        if has_writes:
            columns = _table_columns(source, "writes")
            required = {
                "thread_id",
                "checkpoint_id",
                "task_id",
                "idx",
                "channel",
            }
            missing = required - columns
            if missing:
                raise RuntimeError(
                    f"旧版 writes 表缺少必要字段: {sorted(missing)}"
                )
            selected = ", ".join(
                [
                    "thread_id",
                    _column_or_default(columns, "checkpoint_ns", "''"),
                    "checkpoint_id",
                    "task_id",
                    _column_or_default(columns, "task_path", "''"),
                    "idx",
                    "channel",
                    _column_or_default(columns, "type", "NULL"),
                    _column_or_default(columns, "value", "NULL"),
                ]
            )
            write_rows = source.execute(
                f"""
                SELECT {selected}
                FROM writes
                """
            ).fetchall()

        with target:
            if checkpoint_rows:
                checkpoint_cursor = target.executemany(
                    """
                    INSERT OR IGNORE INTO checkpoints
                        (thread_id, checkpoint_ns, checkpoint_id,
                         parent_checkpoint_id, type, checkpoint, metadata)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    checkpoint_rows,
                )
                copied_checkpoints = max(0, checkpoint_cursor.rowcount)
            else:
                copied_checkpoints = 0

            if write_rows:
                write_cursor = target.executemany(
                    """
                    INSERT OR IGNORE INTO writes
                        (thread_id, checkpoint_ns, checkpoint_id, task_id,
                         task_path, idx, channel, type, value)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    write_rows,
                )
                copied_writes = max(0, write_cursor.rowcount)
            else:
                copied_writes = 0

            _mark_migrated(
                target,
                copied_checkpoints=copied_checkpoints,
                copied_writes=copied_writes,
            )

        return CheckpointMigrationResult(
            copied_checkpoints=copied_checkpoints,
            copied_writes=copied_writes,
        )
    finally:
        if source is not None:
            source.close()
        target.close()
