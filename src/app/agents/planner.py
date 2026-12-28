from __future__ import annotations

import json
import logging
from typing import Any

from langchain_core.messages import SystemMessage
from langgraph.types import StreamWriter

from app.config import settings
from app.graph.state import AgentState
from app.graph.todo import TodoItem, TodoPlanError, todo_registry, validate_todo_items
from app.llm.client import chat_async


logger = logging.getLogger(__name__)


def _fallback_plan(state: AgentState) -> list[TodoItem]:
    pack = state.get("context_pack") or {}
    evidence_ids = [
        int(item["id"])
        for item in (pack.get("anchors") or [])[:8]
        if item.get("id") is not None
    ]
    verification_commands = [
        item.get("command")
        for item in (pack.get("affected_tests") or [])
        if item.get("command")
    ]
    return [
        TodoItem(
            id="implement",
            title="实现用户目标",
            goal=state["user_input"][:500],
            acceptance_criteria=["完成用户请求并通过项目验证"],
            evidence_node_ids=evidence_ids,
            verification_commands=verification_commands[:8],
            risk="medium",
        )
    ]


async def planner_node(state: AgentState, writer: StreamWriter) -> dict:
    """Create an evidence-backed todo plan before handing work to Implementer."""
    if state.get("todos") or not settings.MULTI_AGENT_ENABLED:
        return {}
    session_id = state["session_id"]
    pack = state.get("context_pack") or {}
    prompt = f"""你是 Planner Agent，只负责制定计划，不修改代码。
根据用户目标和 Context Pack 输出 JSON 对象，格式：
{{"items":[
  {{"id":"step-1","title":"...","goal":"...",
    "acceptance_criteria":["..."],"evidence_node_ids":[1],
    "verification_commands":["..."],"risk":"low|medium|high",
    "depends_on":[],"parallelizable":true,"status":"pending"}}
]}}
规则：
1. 3 到 12 个可验证步骤；id 稳定且不重复。
2. evidence_node_ids 只能引用 Context Pack 中真实数字 ID，没有证据时用空数组。
3. verification_commands 必须是可执行的真实检查命令；不确定时留空，由 Implementer 补充。
4. 不要输出 Markdown。

用户目标：
{state["user_input"]}

Context Pack：
{json.dumps(pack, ensure_ascii=False, separators=(",", ":"))}
"""
    items: list[TodoItem] = []
    try:
        response = await chat_async(
            [{"role": "user", "content": prompt}],
            session_id=session_id,
            call_type="planning",
        )
        raw = response.get("content", "").strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        payload: Any = json.loads(raw)
        items = [TodoItem.model_validate(item) for item in payload.get("items", [])]
        validate_todo_items(items)
    except Exception as exc:
        logger.warning("Planner Agent 计划失败，使用确定性回退: %s", exc)
        items = _fallback_plan(state)
        writer({"type": "warning", "content": "Planner 结构化输出失败，已使用回退计划。"})
    try:
        version = todo_registry.set(
            session_id,
            items,
            reason="planner_initial",
        )
    except TodoPlanError:
        items = _fallback_plan(state)
        version = todo_registry.set(
            session_id,
            items,
            reason="planner_fallback",
        )
    summary = SystemMessage(
        content=(
            f"[Planner Agent] 已生成计划版本 {version}，共 {len(items)} 步。"
            "Implementer 必须在修改后请求 Verifier 验证。"
        )
    )
    return {
        "messages": [summary],
        "todos": [item.model_dump() for item in items],
    }
