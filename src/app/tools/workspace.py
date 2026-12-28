from __future__ import annotations

import asyncio
import hashlib
import json

from langgraph.types import interrupt
from pydantic import BaseModel, Field

from app.config import settings
from app.observability import (
    approval_pending_seconds,
    record_approval_decision,
    record_approval_pending,
    record_audit,
)
from app.runtime.workspace import workspace_snapshots
from app.tools.base import tool
from app.tools.file import get_workspace_dir
from app.tools.process_manager import get_current_session


class WorkspaceSnapshotArgs(BaseModel):
    label: str = Field(default="manual snapshot", min_length=1, max_length=300)


@tool(
    WorkspaceSnapshotArgs,
    "为当前 workspace 的源码文件创建可恢复快照，用于大型修改前的手动检查点。",
    timeout=120,
)
async def workspace_snapshot(label: str = "manual snapshot") -> str:
    result = await asyncio.to_thread(
        workspace_snapshots.create,
        get_workspace_dir(),
        label=label,
        session_id=get_current_session() or "unknown",
    )
    return json.dumps(result.as_dict(), ensure_ascii=False)


class WorkspaceRollbackArgs(BaseModel):
    snapshot_id: str = Field(min_length=1, max_length=100)


@tool(
    WorkspaceRollbackArgs,
    "将 workspace 恢复到指定快照，删除该快照之后新增的源码文件。默认需要人工批准，全部自动模式除外。",
    timeout=180,
)
async def workspace_rollback(snapshot_id: str) -> str:
    snapshot = workspace_snapshots.get(snapshot_id)
    if not snapshot:
        return json.dumps(
            {"status": "not_found", "snapshot_id": snapshot_id},
            ensure_ascii=False,
        )
    approval_id = hashlib.sha256(
        f"workspace_rollback\0{snapshot_id}".encode("utf-8")
    ).hexdigest()[:24]
    if settings.PERMISSION_MODE == "full":
        decision = "approve"
        decision_label = "automatic_policy:full"
    else:
        record_approval_pending(
            approval_id=approval_id,
            tool_name="workspace_rollback",
            action_hash=approval_id,
            risk_level="critical",
        )
        response = interrupt(
            {
                "type": "workspace_rollback",
                "tool": "workspace_rollback",
                "snapshot_id": snapshot_id,
                "filename": snapshot_id,
                "code": (
                    f"恢复 {snapshot['file_count']} 个文件到快照 "
                    f"{snapshot['created_at']}，并删除快照后新增的源码文件。"
                ),
                "risk_level": "critical",
                "approval_id": approval_id,
                "findings": [
                    {
                        "code": "workspace_rollback",
                        "level": "critical",
                        "message": "该操作会覆盖当前源码并删除新增源码文件。",
                    }
                ],
            }
        )
        decision = response.get("action") if isinstance(response, dict) else "reject"
        elapsed = approval_pending_seconds(approval_id)
        record_approval_decision(
            approval_id=approval_id,
            tool_name="workspace_rollback",
            action_hash=approval_id,
            risk_level="critical",
            decision="approved" if decision == "approve" else "rejected",
            wait_seconds=elapsed,
        )
        if decision != "approve":
            return json.dumps(
                {"status": "rejected", "snapshot_id": snapshot_id},
                ensure_ascii=False,
            )
        decision_label = "approved"
    result = await asyncio.to_thread(workspace_snapshots.restore, snapshot_id)
    record_audit(
        action="workspace_rollback",
        resource=str(snapshot["root_path"]),
        decision=decision_label,
        detail={
            "snapshot_id": snapshot_id,
            "restored": len(result["restored_files"]),
            "removed": len(result["removed_new_files"]),
        },
    )
    return json.dumps({"status": "restored", **result}, ensure_ascii=False)
