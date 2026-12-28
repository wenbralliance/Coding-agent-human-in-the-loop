from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path

from langchain_core.messages import SystemMessage
from langgraph.types import StreamWriter, interrupt

from app.config import settings
from app.db.connection import db_session
from app.graph.state import AgentState
from app.graph.todo import TodoPlanError, todo_registry
from app.knowledge.indexer import _iter_project_files
from app.observability import (
    approval_pending_seconds,
    record_approval_decision,
    record_approval_pending,
)
from app.runtime.verification import (
    command_hash,
    normalize_command,
    record_verification_result,
)
from app.security import assess_bash_command, requires_manual_approval
from app.tools.bash import bash_sessions
from app.tools.file import get_workspace_dir


def workspace_code_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for relative_path, raw in _iter_project_files(root):
        digest.update(relative_path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(raw).digest())
    return digest.hexdigest()


def classify_verification_failure(
    command: str,
    exit_code: int | None,
    stderr: str,
    stdout: str,
) -> str:
    combined = f"{stderr}\n{stdout}".lower()
    if exit_code is None:
        return "timeout"
    if "syntaxerror" in combined or "indentationerror" in combined:
        return "syntax_error"
    if "modulenotfounderror" in combined or "no module named" in combined:
        return "dependency_error"
    if "permissionerror" in combined or "access is denied" in combined:
        return "permission_denied"
    if "operationalerror" in combined or "database is locked" in combined:
        return "database_error"
    if "assertionerror" in combined or re.search(r"\bfailed \(", combined):
        return "unit_assertion"
    if "typeerror" in combined or "mypy" in command.lower():
        return "type_error"
    if "integration" in command.lower() or "contract" in command.lower():
        return "integration_error"
    if "security" in command.lower() or "injection" in combined:
        return "security_regression"
    return "unknown"


async def verifier_node(state: AgentState, writer: StreamWriter) -> dict:
    """Independent deterministic verifier. It never edits business code."""
    session_id = state["session_id"]
    todo_id = state.get("verification_todo_id") or ""
    items = todo_registry.get(session_id)
    item = next((candidate for candidate in items if candidate.id == todo_id), None)
    if item is None:
        payload = {
            "status": "blocked",
            "todo_id": todo_id,
            "message": "Verifier 找不到待验证 todo",
        }
        return {
            "messages": [SystemMessage(content="[Verifier Agent] " + json.dumps(payload, ensure_ascii=False))],
            "verification_status": "blocked",
            "verification_result": payload,
            "verification_todo_id": "",
        }
    commands = [
        normalize_command(command)
        for command in item.verification_commands
        if command.strip()
    ]
    if not commands:
        payload = {
            "status": "blocked",
            "todo_id": todo_id,
            "message": "todo 未配置 verification_commands",
            "failure_class": "verification_not_configured",
        }
        return {
            "messages": [SystemMessage(content="[Verifier Agent] " + json.dumps(payload, ensure_ascii=False))],
            "verification_status": "blocked",
            "verification_result": payload,
            "verification_todo_id": "",
        }

    workspace = get_workspace_dir().resolve()
    code_hash = await asyncio.to_thread(workspace_code_hash, workspace)
    assessments = [
        assess_bash_command(command, workspace, workspace)
        for command in commands
    ]
    blocked_assessments = [item for item in assessments if item.blocked]
    if blocked_assessments:
        findings = [
            {
                "code": finding.code,
                "level": finding.level,
                "message": finding.message,
            }
            for item in blocked_assessments
            for finding in item.findings
        ]
        payload = {
            "status": "blocked",
            "todo_id": todo_id,
            "message": "验证计划包含当前权限策略禁止执行的命令",
            "failure_class": "permission_denied",
            "findings": findings,
        }
        return {
            "messages": [
                SystemMessage(
                    content="[Verifier Agent] "
                    + json.dumps(payload, ensure_ascii=False)
                )
            ],
            "verification_status": "blocked",
            "verification_result": payload,
            "verification_todo_id": "",
        }

    plan_material = "\0".join([todo_id, code_hash, *commands])
    approval_id = hashlib.sha256(plan_material.encode("utf-8")).hexdigest()[:24]
    manual_required = settings.PERMISSION_MODE == "strict" or any(
        requires_manual_approval(item, settings.PERMISSION_MODE)
        for item in assessments
    )
    if manual_required:
        findings_payload = [
            {
                "code": finding.code,
                "level": finding.level,
                "message": finding.message,
            }
            for item in assessments
            for finding in item.findings
        ]
        if not findings_payload:
            findings_payload = [
                {
                    "code": "code_execution",
                    "level": "high",
                    "message": "验证计划会执行项目测试或构建命令，审批绑定当前代码哈希。",
                }
            ]
        plan_risk = (
            "critical"
            if any(item.risk_level == "critical" for item in assessments)
            else "high"
        )
        record_approval_pending(
            approval_id=approval_id,
            tool_name="verifier",
            action_hash=approval_id,
            risk_level=plan_risk,
        )
        response = interrupt(
            {
                "type": "verification",
                "tool": "verifier",
                "todo_id": todo_id,
                "plan_id": approval_id,
                "filename": f"todo:{todo_id}",
                "code": "\n".join(commands),
                "commands": commands,
                "code_hash": code_hash,
                "risk_level": plan_risk,
                "approval_id": approval_id,
                "findings": findings_payload,
            }
        )
        decision = response.get("action") if isinstance(response, dict) else "reject"
        record_approval_decision(
            approval_id=approval_id,
            tool_name="verifier",
            action_hash=approval_id,
            risk_level=plan_risk,
            decision="approved" if decision == "approve" else "rejected",
            wait_seconds=approval_pending_seconds(approval_id),
        )
        if decision != "approve":
            payload = {
                "status": "blocked",
                "todo_id": todo_id,
                "message": "用户拒绝或代码已变化，验证计划未执行",
                "failure_class": "permission_denied",
            }
            return {
                "messages": [
                    SystemMessage(
                        content="[Verifier Agent] "
                        + json.dumps(payload, ensure_ascii=False)
                    )
                ],
                "verification_status": "blocked",
                "verification_result": payload,
                "verification_todo_id": "",
            }

    results = []
    all_passed = True
    failure_class = ""
    for command in commands:
        digest = command_hash(command)
        with db_session() as db:
            previous = db.execute(
                """
                SELECT status FROM verification_runs
                WHERE session_id = ? AND todo_id = ?
                  AND command_hash = ? AND code_hash = ?
                """,
                (session_id, todo_id, digest, code_hash),
            ).fetchone()
        if previous and previous["status"] == "passed":
            results.append(
                {
                    "command": command,
                    "status": "passed",
                    "exit_code": 0,
                    "cached": True,
                }
            )
            continue
        try:
            bash_result = await asyncio.to_thread(
                bash_sessions.execute,
                session_id=session_id,
                command=command,
                workspace=workspace,
                parallel=False,
                timeout=float(settings.BASH_TIMEOUT),
            )
            passed = bash_result.exit_code == 0
            status = "passed" if passed else "failed"
            exit_code = bash_result.exit_code
            duration_ms = bash_result.duration_ms
            stderr = bash_result.stderr
            stdout = bash_result.stdout
        except Exception as exc:
            passed = False
            status = "timeout" if "超时" in str(exc) else "failed"
            exit_code = None
            duration_ms = 0
            stderr = str(exc)
            stdout = ""
        record_verification_result(
            session_id=session_id,
            todo_id=todo_id,
            command=command,
            status=status,
            exit_code=exit_code,
            duration_ms=duration_ms,
            code_hash=code_hash,
        )
        if not passed:
            all_passed = False
            failure_class = classify_verification_failure(
                command,
                exit_code,
                stderr,
                stdout,
            )
        results.append(
            {
                "command": command,
                "status": status,
                "exit_code": exit_code,
                "duration_ms": duration_ms,
                "stdout_tail": stdout[-2000:],
                "stderr_tail": stderr[-3000:],
                "failure_class": failure_class if not passed else "",
            }
        )
        if not passed:
            break

    if all_passed:
        completed_items = [
            candidate.model_copy(update={"status": "completed"})
            if candidate.id == todo_id
            else candidate
            for candidate in items
        ]
        try:
            todo_registry.set(
                session_id,
                completed_items,
                reason="verifier_passed",
            )
        except TodoPlanError:
            all_passed = False
    else:
        in_progress = [
            candidate.model_copy(update={"status": "in_progress"})
            if candidate.id == todo_id and candidate.status != "completed"
            else candidate
            for candidate in items
        ]
        todo_registry.set(
            session_id,
            in_progress,
            reason=f"verifier_failed:{failure_class or 'unknown'}",
        )
    payload = {
        "status": "passed" if all_passed else "failed",
        "todo_id": todo_id,
        "code_hash": code_hash,
        "results": results,
        "failure_class": "" if all_passed else (failure_class or "unknown"),
        "repair_allowed": not all_passed
        and failure_class
        not in {"permission_denied", "security_regression"},
    }
    status_text = "全部验证通过" if all_passed else f"验证失败：{payload['failure_class']}"
    writer(
        {
            "type": "verification",
            "status": payload["status"],
            "content": status_text,
        }
    )
    return {
        "messages": [
            SystemMessage(
                content="[Verifier Agent] "
                + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            )
        ],
        "verification_status": payload["status"],
        "verification_result": payload,
        "verification_todo_id": "",
        "repair_attempts": int(state.get("repair_attempts", 0))
        + (0 if all_passed else 1),
    }
