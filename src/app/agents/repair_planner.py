from __future__ import annotations

import json
import logging

from langchain_core.messages import SystemMessage
from langgraph.types import StreamWriter

from app.graph.state import AgentState
from app.llm.client import chat_async


logger = logging.getLogger(__name__)


async def repair_planner_node(state: AgentState, writer: StreamWriter) -> dict:
    """Read-only failure analyst. Implementer remains the only code writer."""
    result = state.get("verification_result") or {}
    failure_class = str(result.get("failure_class") or "unknown")
    fallback = {
        "failure_class": failure_class,
        "hypothesis": f"根据 Verifier 失败输出定位 {failure_class} 根因",
        "target_files": [],
        "rollback_recommended": int(state.get("repair_attempts", 0)) >= 2,
    }
    plan = fallback
    prompt = f"""你是只读 Repair Planner Agent。不要修改代码。
根据 Verifier 结果生成一次最小修复建议，只输出 JSON：
{{"failure_class":"...","hypothesis":"...","target_files":["..."],"rollback_recommended":false}}
不要建议降低安全策略、绕过审批或删除失败测试，除非测试本身明确错误并有证据。

用户目标：{state.get("user_input", "")}
Verifier 结果：{json.dumps(result, ensure_ascii=False)}
当前修复次数：{state.get("repair_attempts", 0)}
"""
    try:
        response = await chat_async(
            [{"role": "user", "content": prompt}],
            session_id=state["session_id"],
            call_type="repair_planning",
        )
        raw = response.get("content", "").strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        plan = json.loads(raw)
    except Exception as exc:
        logger.warning("Repair Planner 失败，使用确定性建议: %s", exc)
        writer(
            {
                "type": "warning",
                "content": "Repair Planner 模型失败，已使用确定性修复建议。",
            }
        )
    return {
        "messages": [
            SystemMessage(
                content="[Repair Planner Agent] "
                + json.dumps(plan, ensure_ascii=False)
            )
        ],
        "repair_hypothesis": plan,
    }
