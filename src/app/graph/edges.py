from app.graph.state import AgentState
from app.config import settings
from app.agents.reviewer import review_enabled


def route_after_agent(state: AgentState) -> str:
    """
    条件路由：判断 Agent 思考完后，下一步去哪。
    如果模型决定调用工具，去 tools 节点；
    否则，说明它给出了最终回答，去 save 节点。
    """
    messages = state["messages"]
    if not messages:
        return "save"

    last_msg = messages[-1]

    # 如果最后一条消息是 AIMessage 并且包含 tool_calls，说明要调工具
    if getattr(last_msg, "tool_calls", None):
        if int(state.get("tool_rounds", 0)) >= settings.AGENT_MAX_ROUNDS:
            return "limit"
        if int(state.get("total_tool_rounds", 0)) >= settings.AGENT_MAX_TOTAL_ROUNDS:
            return "limit"
        return "tools"

    if (
        review_enabled(str(state.get("workflow_version") or ""))
        and state.get("review_status") != "approved"
        and int(state.get("review_attempts", 0)) < 2
    ):
        return "review"
    return "save"


def route_after_tools(state: AgentState) -> str:
    if state.get("termination_reason") in {"loop_detected", "no_progress"}:
        return "limit"
    if state.get("verification_todo_id"):
        return "verify"
    return "agent"


def route_after_verifier(state: AgentState) -> str:
    result = state.get("verification_result") or {}
    if (
        state.get("verification_status") == "failed"
        and result.get("repair_allowed")
        and int(state.get("repair_attempts", 0))
        < settings.MAX_REPAIR_PLANNER_ATTEMPTS
    ):
        return "repair_plan"
    return "agent"


def route_after_review(state: AgentState) -> str:
    if (
        state.get("review_status") == "changes_requested"
        and int(state.get("review_attempts", 0)) < 2
    ):
        return "agent"
    return "save"
