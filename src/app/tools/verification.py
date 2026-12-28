from __future__ import annotations

import json

from pydantic import BaseModel, Field

from app.graph.todo import todo_registry
from app.tools.base import tool
from app.tools.process_manager import get_current_session


class RequestVerificationArgs(BaseModel):
    todo_id: str = Field(min_length=1, max_length=80)


@tool(
    RequestVerificationArgs,
    "Implementer 完成修改后，把指定 todo 交给独立 Verifier 执行验证。Verifier 只读代码并运行已审批的验证命令。",
)
def request_verification(todo_id: str) -> str:
    session_id = get_current_session() or "unknown"
    item = next(
        (todo for todo in todo_registry.get(session_id) if todo.id == todo_id),
        None,
    )
    if item is None:
        return json.dumps(
            {
                "status": "not_found",
                "todo_id": todo_id,
                "message": "todo 不存在，请先更新计划",
            },
            ensure_ascii=False,
        )
    if not item.verification_commands:
        return json.dumps(
            {
                "status": "verification_not_configured",
                "todo_id": todo_id,
                "message": "请先为该 todo 补充 verification_commands",
            },
            ensure_ascii=False,
        )
    return json.dumps(
        {
            "status": "verification_requested",
            "todo_id": todo_id,
            "commands": item.verification_commands,
            "message": "已交给 Verifier；不要自行标记 completed。",
        },
        ensure_ascii=False,
    )
