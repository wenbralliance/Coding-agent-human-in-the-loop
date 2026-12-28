from __future__ import annotations

import hashlib
import re
from typing import Any

from app.db.connection import db_session
from app.observability import get_run_context


def normalize_command(command: str) -> str:
    return re.sub(r"\s+", " ", command.strip())


def command_hash(command: str) -> str:
    normalized = normalize_command(command)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def matching_verification_command(
    todo_items: list[Any],
    todo_id: str,
    executed_command: str,
) -> str | None:
    normalized = normalize_command(executed_command)
    if not normalized:
        return None
    for item in todo_items:
        if getattr(item, "id", None) != todo_id:
            continue
        for command in getattr(item, "verification_commands", []):
            if normalize_command(command) == normalized:
                return normalize_command(command)
    return None


def record_verification_result(
    *,
    session_id: str,
    todo_id: str,
    command: str,
    status: str,
    exit_code: int | None,
    duration_ms: int,
    code_hash: str = "",
) -> bool:
    normalized = normalize_command(command)
    if not normalized or not todo_id:
        return False
    digest = command_hash(normalized)
    context = get_run_context()
    with db_session() as db:
        db.execute(
            """
            INSERT INTO verification_runs
                (session_id, run_id, todo_id, command, command_hash,
                 code_hash, status, exit_code, duration_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id, todo_id, command_hash) DO UPDATE SET
                run_id = excluded.run_id,
                command = excluded.command,
                code_hash = excluded.code_hash,
                status = excluded.status,
                exit_code = excluded.exit_code,
                duration_ms = excluded.duration_ms,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                session_id,
                context.run_id if context else None,
                todo_id,
                normalized,
                digest,
                code_hash,
                status,
                exit_code,
                max(0, int(duration_ms)),
            ),
        )
        verification_row = db.execute(
            """
            SELECT id FROM verification_runs
            WHERE session_id = ? AND todo_id = ? AND command_hash = ?
            """,
            (session_id, todo_id, digest),
        ).fetchone()
        verification_id = int(verification_row["id"])
        if status == "passed":
            db.execute(
                """
                UPDATE repair_attempts
                SET status = 'resolved',
                    verification_id = ?,
                    finished_at = CURRENT_TIMESTAMP
                WHERE session_id = ?
                  AND todo_id = ?
                  AND status IN ('detected', 'in_progress')
                """,
                (verification_id, session_id, todo_id),
            )
        else:
            failure_signature = hashlib.sha256(
                f"{todo_id}\0{digest}\0{status}\0{exit_code}".encode("utf-8")
            ).hexdigest()[:24]
            existing = db.execute(
                """
                SELECT id FROM repair_attempts
                WHERE session_id = ?
                  AND todo_id = ?
                  AND failure_signature = ?
                  AND status IN ('detected', 'in_progress')
                ORDER BY id DESC LIMIT 1
                """,
                (session_id, todo_id, failure_signature),
            ).fetchone()
            if not existing:
                latest_snapshot = db.execute(
                    """
                    SELECT id FROM workspace_snapshots
                    WHERE session_id = ? AND todo_id = ?
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (session_id, todo_id),
                ).fetchone()
                db.execute(
                    """
                    INSERT INTO repair_attempts
                        (session_id, run_id, todo_id, failure_signature,
                         snapshot_id, status, verification_id)
                    VALUES (?, ?, ?, ?, ?, 'detected', ?)
                    """,
                    (
                        session_id,
                        context.run_id if context else None,
                        todo_id,
                        failure_signature,
                        latest_snapshot["id"] if latest_snapshot else None,
                        verification_id,
                    ),
                )
    return True


def verification_gate(
    session_id: str,
    item: Any,
) -> dict[str, Any]:
    commands = [
        normalize_command(command)
        for command in getattr(item, "verification_commands", [])
        if command.strip()
    ]
    if not commands:
        return {
            "passed": False,
            "reason": "todo 尚未配置 verification_commands",
            "commands": [],
        }
    results: list[dict[str, Any]] = []
    with db_session() as db:
        for command in commands:
            row = db.execute(
                """
                SELECT status, exit_code, duration_ms, updated_at
                FROM verification_runs
                WHERE session_id = ? AND todo_id = ? AND command_hash = ?
                """,
                (session_id, getattr(item, "id", ""), command_hash(command)),
            ).fetchone()
            results.append(
                {
                    "command": command,
                    "status": str(row["status"]) if row else "not_run",
                    "exit_code": row["exit_code"] if row else None,
                    "duration_ms": int(row["duration_ms"] or 0) if row else 0,
                    "updated_at": row["updated_at"] if row else None,
                }
            )
    passed = all(result["status"] == "passed" for result in results)
    return {
        "passed": passed,
        "reason": "" if passed else "存在未运行或未通过的验证命令",
        "commands": results,
    }
