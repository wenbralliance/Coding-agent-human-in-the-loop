from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field

from app.knowledge.indexer import knowledge_indexer
from app.knowledge.query import knowledge_queries
from app.tools.base import tool
from app.tools.file import get_workspace_dir


def _resolve_project_root(raw_root: str) -> Path:
    workspace = get_workspace_dir().resolve()
    if not raw_root.strip():
        return workspace
    candidate = Path(raw_root).expanduser()
    if not candidate.is_absolute():
        candidate = workspace / candidate
    candidate = candidate.resolve()
    if not candidate.is_relative_to(workspace):
        raise ValueError("知识图谱只能索引当前 workspace 内的项目")
    if not candidate.is_dir():
        raise ValueError(f"项目目录不存在: {raw_root}")
    return candidate


def _json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


class KnowledgeIndexArgs(BaseModel):
    root: str = Field(default="", description="workspace 内的项目相对目录，留空使用 workspace 根目录")
    force: bool = Field(default=False, description="忽略增量缓存并重新解析全部文件")


@tool(
    KnowledgeIndexArgs,
    "增量建立或刷新项目知识图谱。首次理解项目、修改代码后应调用；结果包含节点、关系和解析证据。",
    timeout=180,
)
def knowledge_index(root: str = "", force: bool = False) -> str:
    project_root = _resolve_project_root(root)
    report = knowledge_indexer.index(project_root, force=force)
    return _json(report.as_dict())


class KnowledgeStatusArgs(BaseModel):
    root: str = Field(default="", description="workspace 内的项目相对目录，留空使用 workspace 根目录")


@tool(KnowledgeStatusArgs, "查看项目知识图谱的索引状态、Git 版本和最近一次运行。")
def knowledge_status(root: str = "") -> str:
    project_root = _resolve_project_root(root)
    return _json(knowledge_queries.status(root_path=str(project_root)))


class KnowledgeSearchArgs(BaseModel):
    query: str = Field(min_length=1, max_length=300, description="符号、文件、接口、表或组件名称")
    kinds: str = Field(default="", description="可选节点类型，英文逗号分隔，如 symbol,endpoint,db_table")
    limit: int = Field(default=12, ge=1, le=50)
    root: str = Field(default="", description="workspace 内的项目相对目录，留空使用 workspace 根目录")


@tool(
    KnowledgeSearchArgs,
    "在项目知识图谱中检索代码和系统节点，返回 file:line 证据和结构化属性。",
    retryable=True,
)
def knowledge_search(
    query: str,
    kinds: str = "",
    limit: int = 12,
    root: str = "",
) -> str:
    project_root = _resolve_project_root(root)
    kind_list = [item.strip() for item in kinds.split(",") if item.strip()]
    status = knowledge_queries.status(root_path=str(project_root))
    return _json(
        {
            "query": query,
            "project_id": status.get("id"),
            "results": knowledge_queries.search(
                query,
                root_path=str(project_root),
                kinds=kind_list or None,
                limit=limit,
            ),
        }
    )


class KnowledgeImpactArgs(BaseModel):
    query: str = Field(min_length=1, max_length=300, description="待修改的文件、符号、接口或数据库表")
    depth: int = Field(default=2, ge=1, le=5)
    root: str = Field(default="", description="workspace 内的项目相对目录，留空使用 workspace 根目录")


@tool(
    KnowledgeImpactArgs,
    "基于调用、导入、测试覆盖、接口和数据库关系，分析修改某个节点的影响范围与风险。",
    retryable=True,
)
def knowledge_impact(query: str, depth: int = 2, root: str = "") -> str:
    project_root = _resolve_project_root(root)
    return _json(
        knowledge_queries.impact(
            query,
            root_path=str(project_root),
            depth=depth,
        )
    )


class KnowledgeTraceArgs(BaseModel):
    query: str = Field(min_length=1, max_length=300, description="要追踪的接口、函数或组件")
    depth: int = Field(default=3, ge=1, le=6)
    root: str = Field(default="", description="workspace 内的项目相对目录，留空使用 workspace 根目录")


@tool(
    KnowledgeTraceArgs,
    "沿路由、调用、导入、数据库和依赖关系追踪系统执行链或模块依赖。",
    retryable=True,
)
def knowledge_trace(query: str, depth: int = 3, root: str = "") -> str:
    project_root = _resolve_project_root(root)
    return _json(
        knowledge_queries.trace(
            query,
            root_path=str(project_root),
            depth=depth,
        )
    )


class KnowledgeArchitectureArgs(BaseModel):
    root: str = Field(default="", description="workspace 内的项目相对目录，留空使用 workspace 根目录")


@tool(
    KnowledgeArchitectureArgs,
    "汇总组件、接口、工具、数据库表、外部依赖、测试和边关系，形成系统架构视图。",
    retryable=True,
)
def knowledge_architecture(root: str = "") -> str:
    project_root = _resolve_project_root(root)
    return _json(
        knowledge_queries.architecture(root_path=str(project_root))
    )
