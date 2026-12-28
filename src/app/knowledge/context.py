from __future__ import annotations

import json
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from app.knowledge.indexer import knowledge_indexer
from app.knowledge.query import knowledge_queries


PREFERRED_ANCHOR_KINDS = {
    "symbol",
    "tool",
    "endpoint",
    "db_table",
    "service",
    "file",
    "config",
}


@dataclass
class ChangeContextPack:
    task: str
    project_root: str
    project_id: int | None
    graph_status: str
    anchors: list[dict[str, Any]] = field(default_factory=list)
    impacted: list[dict[str, Any]] = field(default_factory=list)
    affected_tests: list[dict[str, Any]] = field(default_factory=list)
    affected_endpoints: list[dict[str, Any]] = field(default_factory=list)
    affected_tables: list[dict[str, Any]] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    truncated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def untrusted_context_json(self) -> str:
        payload = self.as_dict()
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _git_changed_files(root: Path) -> list[str]:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=all"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    paths: list[str] = []
    for line in result.stdout.splitlines():
        if len(line) < 4:
            continue
        raw_path = line[3:].strip().strip('"')
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1]
        if raw_path:
            paths.append(raw_path.replace("\\", "/"))
    return sorted(set(paths))


def _compact_node(
    node: dict[str, Any],
    *,
    evidence_count: int = 2,
) -> dict[str, Any]:
    compact = {
        "id": node.get("id"),
        "stable_key": node.get("stable_key"),
        "kind": node.get("kind"),
        "name": node.get("name"),
        "qualified_name": node.get("qualified_name"),
        "file_path": node.get("file_path"),
        "line_start": node.get("line_start"),
        "evidence": [
            {
                "file_path": item.get("file_path"),
                "line_start": item.get("line_start"),
                "snippet": item.get("snippet"),
                "confidence": item.get("confidence"),
            }
            for item in (node.get("evidence") or [])[:evidence_count]
        ],
    }
    if node.get("kind") == "test" and node.get("qualified_name"):
        compact["command"] = f"python -m unittest {node['qualified_name']} -v"
    return compact


def build_context_pack(
    task: str,
    project_root: str | Path,
    *,
    max_nodes: int = 12,
    max_edges: int = 24,
    depth: int = 2,
    auto_index: bool = True,
) -> ChangeContextPack:
    root = Path(project_root).expanduser().resolve()
    max_nodes = max(3, min(int(max_nodes), 40))
    max_edges = max(3, min(int(max_edges), 100))
    depth = max(1, min(int(depth), 4))
    warnings: list[str] = []
    graph_status = "not_indexed"
    project_id: int | None = None
    if auto_index:
        try:
            report = knowledge_indexer.index(root)
            project_id = report.project_id
            graph_status = report.status
            warnings.extend(report.errors)
        except Exception as exc:
            graph_status = "unavailable"
            warnings.append(f"知识图谱刷新失败: {exc}")
    if project_id is None:
        try:
            status = knowledge_queries.status(root_path=str(root))
            project_id = int(status["id"])
            graph_status = str(status.get("status") or graph_status)
        except ValueError:
            return ChangeContextPack(
                task=task,
                project_root=str(root),
                project_id=None,
                graph_status=graph_status,
                risks=warnings or ["项目尚未建立知识图谱"],
                truncated=False,
            )

    raw_search = knowledge_queries.search(
        task,
        project_id=project_id,
        kinds=sorted(PREFERRED_ANCHOR_KINDS),
        limit=max(6, min(max_nodes, 15)),
    )
    anchors: list[dict[str, Any]] = []
    for node in raw_search:
        if node["kind"] not in PREFERRED_ANCHOR_KINDS:
            continue
        detail = knowledge_queries.get_node(int(node["id"])) or node
        anchors.append(_compact_node(detail))
        if len(anchors) >= min(5, max_nodes):
            break

    impacted_by_id: dict[int, dict[str, Any]] = {}
    tests_by_id: dict[int, dict[str, Any]] = {}
    endpoints_by_id: dict[int, dict[str, Any]] = {}
    tables_by_id: dict[int, dict[str, Any]] = {}
    evidence_by_key: dict[tuple[Any, ...], dict[str, Any]] = {}
    truncated = len(raw_search) > len(anchors)
    for anchor in anchors:
        query = anchor.get("qualified_name") or anchor.get("name")
        if not query:
            continue
        result = knowledge_queries.impact(
            str(query),
            project_id=project_id,
            depth=depth,
        )
        for item in result.get("impacted", []):
            if item.get("id") == anchor.get("id"):
                continue
            impacted_by_id[int(item["id"])] = _compact_node(item)
        for item in result.get("impacted_tests", []):
            tests_by_id[int(item["id"])] = _compact_node(item)
        for item in result.get("impacted_endpoints", []):
            endpoints_by_id[int(item["id"])] = _compact_node(item)
        for item in result.get("impacted_tables", []):
            tables_by_id[int(item["id"])] = _compact_node(item)
        for evidence in anchor.get("evidence", []):
            key = (
                evidence.get("file_path"),
                evidence.get("line_start"),
                evidence.get("snippet"),
            )
            evidence_by_key[key] = evidence

    anchor_ids = {int(item["id"]) for item in anchors if item.get("id") is not None}
    impacted = [
        item
        for item in impacted_by_id.values()
        if int(item["id"]) not in anchor_ids
    ]
    impacted.sort(
        key=lambda item: (
            str(item.get("kind")) not in {"test", "endpoint", "db_table"},
            str(item.get("kind")),
            str(item.get("name")),
        )
    )
    remaining = max(0, max_nodes - len(anchors))
    truncated = truncated or len(impacted) > remaining
    impacted = impacted[:remaining]
    tests = list(tests_by_id.values())
    endpoints = list(endpoints_by_id.values())
    tables = list(tables_by_id.values())
    truncated = truncated or len(tests) > max_edges
    tests = tests[:max_edges]

    risks = list(warnings)
    if endpoints and not tests:
        risks.append("变更涉及接口但没有发现直接覆盖测试")
    if tables and not tests:
        risks.append("变更涉及数据库表但没有发现直接覆盖测试")
    if len(impacted) >= max_nodes - len(anchors):
        risks.append("影响范围达到 Context Pack 预算，执行前需要缩小任务范围")
    changed_files = _git_changed_files(root)
    return ChangeContextPack(
        task=task,
        project_root=str(root),
        project_id=project_id,
        graph_status=graph_status,
        anchors=anchors,
        impacted=impacted,
        affected_tests=tests,
        affected_endpoints=endpoints,
        affected_tables=tables,
        changed_files=changed_files,
        risks=risks,
        evidence=list(evidence_by_key.values()),
        truncated=truncated,
    )
