from langgraph.graph import StateGraph, START, END
from app.graph.state import AgentState
from app.graph.nodes import *
from app.graph.edges import (
    route_after_agent,
    route_after_review,
    route_after_tools,
    route_after_verifier,
)
from app.agents.planner import planner_node
from app.agents.verifier import verifier_node
from app.agents.repair_planner import repair_planner_node
from app.agents.reviewer import reviewer_node


def build_graph():
    builder = StateGraph(AgentState)

    # 1. 加节点
    builder.add_node("prepare", prepare_context)
    builder.add_node("planner", planner_node)
    builder.add_node("agent", agent_node)
    builder.add_node("tools", tools_node)
    builder.add_node("verifier", verifier_node)
    builder.add_node("repair_planner", repair_planner_node)
    builder.add_node("reviewer", reviewer_node)
    builder.add_node("limit", tool_limit)
    builder.add_node("save", save_and_extract)

    # 2. 连边（固定路线）
    builder.add_edge(START, "prepare")
    builder.add_edge("prepare", "planner")
    builder.add_edge("planner", "agent")

    # 3. 条件路由（Agent 出来可能去工具，也可能去保存）
    builder.add_conditional_edges(
        "agent",
        route_after_agent,
        {
            "tools": "tools",
            "limit": "limit",
            "save": "save"
            ,"review": "reviewer"
        }
    )

    # 4. 工具执行完，回到 agent 继续思考（ReAct 循环）
    builder.add_conditional_edges(
        "tools",
        route_after_tools,
        {
            "agent": "agent",
            "limit": "limit",
            "verify": "verifier",
        },
    )
    builder.add_conditional_edges(
        "verifier",
        route_after_verifier,
        {"repair_plan": "repair_planner", "agent": "agent"},
    )
    builder.add_edge("repair_planner", "agent")
    builder.add_conditional_edges(
        "reviewer",
        route_after_review,
        {"agent": "agent", "save": "save"},
    )
    builder.add_edge("limit", "save")

    # 5. 保存完就结束
    builder.add_edge("save", END)

    return builder.compile()
