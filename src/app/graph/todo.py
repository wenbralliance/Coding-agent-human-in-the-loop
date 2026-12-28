from __future__ import annotations

import hashlib
import json
import threading
from collections import defaultdict, deque
from typing import Literal

from pydantic import BaseModel, Field

from app.db.connection import db_session
from app.observability import get_run_context
from app.runtime.verification import verification_gate

TodoStatus = Literal["pending", "in_progress", "completed", "blocked"]


class TodoItem(BaseModel):
    id: str = Field(min_length=1, max_length=40, description="稳定的任务步骤 ID")
    title: str = Field(min_length=1, max_length=200, description="可验证的任务步骤")
    goal: str = Field(
        default="",
        max_length=500,
        description="该步骤要实现的具体目标",
    )
    acceptance_criteria: list[str] = Field(
        default_factory=list,
        description="完成该步骤必须满足的可验证条件",
    )
    evidence_node_ids: list[int] = Field(
        default_factory=list,
        description="制定该步骤所依赖的知识图谱节点 ID",
    )
    verification_commands: list[str] = Field(
        default_factory=list,
        description="验证该步骤的命令或检查项",
    )
    risk: Literal["low", "medium", "high"] = "medium"
    status: TodoStatus = "pending"
    depends_on: list[str] = Field(
        default_factory=list,
        description="必须在当前步骤之前完成的步骤 ID",
    )
    parallelizable: bool = Field(
        default=True,
        description="依赖满足后是否允许与其他步骤并行",
    )


class TodoWriteArgs(BaseModel):
    items: list[TodoItem] = Field(min_length=1, max_length=30)
    reason: str = Field(
        default="initial",
        min_length=1,
        max_length=300,
        description="本次创建或修订计划的简短原因",
    )


class TodoReadArgs(BaseModel):
    pass


class TodoPlanError(ValueError):
    pass


def validate_todo_items(items: list[TodoItem]) -> None:
    ids = [item.id for item in items]
    if len(ids) != len(set(ids)):
        raise TodoPlanError("todo 步骤 ID 不能重复")

    known = set(ids)
    for item in items:
        unknown = set(item.depends_on) - known
        if unknown:
            raise TodoPlanError(
                f"步骤 {item.id} 依赖不存在的步骤: {sorted(unknown)}"
            )
        if item.id in item.depends_on:
            raise TodoPlanError(f"步骤 {item.id} 不能依赖自身")
        if any(node_id <= 0 for node_id in item.evidence_node_ids):
            raise TodoPlanError(f"步骤 {item.id} 的 evidence_node_ids 必须为正整数")

    indegree = {item.id: len(set(item.depends_on)) for item in items}
    dependents: dict[str, set[str]] = defaultdict(set)
    for item in items:
        for dependency in set(item.depends_on):
            dependents[dependency].add(item.id)

    ready = deque(sorted(item_id for item_id, degree in indegree.items() if degree == 0))
    visited = 0
    while ready:
        current = ready.popleft()
        visited += 1
        for dependent in sorted(dependents[current]):
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                ready.append(dependent)

    if visited != len(items):
        raise TodoPlanError("todo 依赖关系存在环")

def build_execution_waves(items: list[TodoItem]) -> list[list[str]]:
    """Return topological levels; each level may execute in parallel."""
    validate_todo_items(items)
    levels: dict[str, int] = {}
    by_id = {item.id: item for item in items}
    visiting: set[str] = set()

    def level(item_id: str) -> int:
        if item_id in levels:
            return levels[item_id]
        if item_id in visiting:
            raise TodoPlanError("todo 依赖关系存在环")
        visiting.add(item_id)
        dependencies = by_id[item_id].depends_on
        value = 0 if not dependencies else max(level(dep) for dep in dependencies) + 1
        visiting.remove(item_id)
        levels[item_id] = value
        return value

    for item in items:
        level(item.id)

    grouped: dict[int, list[str]] = defaultdict(list)
    for item in items:
        grouped[levels[item.id]].append(item.id)
    return [sorted(grouped[index]) for index in sorted(grouped)]


class TodoRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._plans: dict[str, list[TodoItem]] = {}

    def set(
        self,
        session_id: str,
        items: list[TodoItem],
        *,
        reason: str = "initial",
        persist: bool = True,
    ) -> int:
        previous = {item.id: item.status for item in self.get(session_id)}
        if persist:
            for item in items:
                if item.status == "completed" and previous.get(item.id) != "completed":
                    gate = verification_gate(session_id, item)
                    if not gate["passed"]:
                        raise TodoPlanError(
                            f"步骤 {item.id} 不能标记为 completed：{gate['reason']}。"
                            "请先执行全部 verification_commands，并根据实际退出码记录结果。"
                        )
        with self._lock:
            self._plans[session_id] = list(items)
        if persist:
            return self._persist_revision(session_id, items, reason)
        return 0

    def get(self, session_id: str) -> list[TodoItem]:
        with self._lock:
            return list(self._plans.get(session_id, []))

    def clear(self, session_id: str) -> None:
        with self._lock:
            self._plans.pop(session_id, None)

    def load_latest(self, session_id: str) -> list[TodoItem]:
        with db_session() as db:
            row = db.execute(
                """
                SELECT items_json
                FROM agent_plan_revisions
                WHERE session_id = ?
                ORDER BY version DESC
                LIMIT 1
                """,
                (session_id,),
            ).fetchone()
        if not row:
            return []
        try:
            items = [
                TodoItem.model_validate(item)
                for item in json.loads(row["items_json"])
            ]
        except (ValueError, TypeError, json.JSONDecodeError):
            return []
        with self._lock:
            self._plans[session_id] = list(items)
        return items

    def _persist_revision(
        self,
        session_id: str,
        items: list[TodoItem],
        reason: str,
    ) -> int:
        item_payload = [item.model_dump() for item in items]
        waves = build_execution_waves(items)
        encoded = json.dumps(
            item_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        run_context = get_run_context()
        with db_session() as db:
            row = db.execute(
                """
                SELECT COALESCE(MAX(version), 0) AS version
                FROM agent_plan_revisions
                WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()
            version = int(row["version"]) + 1
            db.execute(
                """
                INSERT INTO agent_plan_revisions
                    (session_id, run_id, version, reason, plan_sha256,
                     items_json, waves_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    run_context.run_id if run_context else None,
                    version,
                    reason.strip() or "update",
                    digest,
                    json.dumps(item_payload, ensure_ascii=False),
                    json.dumps(waves, ensure_ascii=False),
                ),
            )
        return version


todo_registry = TodoRegistry()


def todo_payload(
    items: list[TodoItem],
    *,
    version: int | None = None,
    reason: str | None = None,
) -> dict:
    waves = build_execution_waves(items)
    return {
        "status": "updated",
        "version": version,
        "reason": reason,
        "items": [item.model_dump() for item in items],
        "execution_waves": waves,
        "summary": {
            "total": len(items),
            "completed": sum(item.status == "completed" for item in items),
            "parallelizable": sum(item.parallelizable for item in items),
        },
    }
