from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.knowledge.indexer import knowledge_indexer
from app.knowledge.query import knowledge_queries
from app.tools.file import get_workspace_dir


router = APIRouter(prefix="/api/knowledge", tags=["knowledge-graph"])


def _workspace_root(raw_root: str) -> Path:
    workspace = get_workspace_dir().resolve()
    if not raw_root.strip():
        return workspace
    candidate = Path(raw_root).expanduser()
    if not candidate.is_absolute():
        candidate = workspace / candidate
    candidate = candidate.resolve()
    if not candidate.is_relative_to(workspace):
        raise HTTPException(status_code=403, detail="只能索引当前 workspace 内的项目")
    if not candidate.is_dir():
        raise HTTPException(status_code=404, detail=f"项目目录不存在: {raw_root}")
    return candidate


class KnowledgeIndexRequest(BaseModel):
    root: str = Field(default="", description="workspace 内的项目相对目录")
    force: bool = False


@router.post("/index")
async def index_project(req: KnowledgeIndexRequest):
    root = _workspace_root(req.root)
    try:
        report = await asyncio.to_thread(
            knowledge_indexer.index,
            root,
            force=req.force,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"知识图谱索引失败: {exc}") from exc
    return report.as_dict()


@router.get("/projects")
def knowledge_projects():
    return knowledge_queries.status()


@router.get("/status")
def knowledge_status(root: str = ""):
    project_root = _workspace_root(root)
    try:
        return knowledge_queries.status(root_path=str(project_root))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/search")
def knowledge_search(
    q: str = Query(min_length=1, max_length=300),
    kinds: str = "",
    limit: int = Query(default=12, ge=1, le=50),
    root: str = "",
):
    project_root = _workspace_root(root)
    kind_list = [item.strip() for item in kinds.split(",") if item.strip()]
    try:
        return {
            "query": q,
            "results": knowledge_queries.search(
                q,
                root_path=str(project_root),
                kinds=kind_list or None,
                limit=limit,
            ),
        }
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/impact")
def knowledge_impact(
    q: str = Query(min_length=1, max_length=300),
    depth: int = Query(default=2, ge=1, le=5),
    root: str = "",
):
    project_root = _workspace_root(root)
    try:
        return knowledge_queries.impact(
            q,
            root_path=str(project_root),
            depth=depth,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/trace")
def knowledge_trace(
    q: str = Query(min_length=1, max_length=300),
    depth: int = Query(default=3, ge=1, le=6),
    root: str = "",
):
    project_root = _workspace_root(root)
    try:
        return knowledge_queries.trace(
            q,
            root_path=str(project_root),
            depth=depth,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/architecture")
def knowledge_architecture(root: str = ""):
    project_root = _workspace_root(root)
    try:
        return knowledge_queries.architecture(root_path=str(project_root))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/nodes/{node_id}")
def knowledge_node(node_id: int):
    node = knowledge_queries.get_node(node_id)
    if not node:
        raise HTTPException(status_code=404, detail="知识图谱节点不存在")
    return node
