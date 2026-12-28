from __future__ import annotations

import json
import re
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any

from app.db.connection import db_session
from app.knowledge.store import ensure_knowledge_schema, find_project, get_project


def _loads(value: str | None) -> dict[str, Any]:
    try:
        parsed = json.loads(value or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _parse_node(row: Any) -> dict[str, Any]:
    node = dict(row)
    node["properties"] = _loads(node.pop("properties_json", None))
    return node


class KnowledgeQueryService:
    def __init__(self) -> None:
        self._schema_ready = False

    def _ensure(self) -> None:
        if not self._schema_ready:
            ensure_knowledge_schema()
            self._schema_ready = True

    def _project_id(self, project_id: int | None = None, root_path: str | None = None) -> int:
        self._ensure()
        if project_id is not None:
            project = get_project(project_id)
            if not project:
                raise ValueError(f"知识图谱项目不存在: {project_id}")
            return int(project["id"])
        if root_path is not None:
            project = find_project(str(Path(root_path).expanduser().resolve()))
            if not project:
                raise ValueError(f"项目尚未建立知识图谱: {root_path}")
            return int(project["id"])
        with db_session() as db:
            row = db.execute(
                "SELECT id FROM kg_projects ORDER BY last_indexed_at DESC, id DESC LIMIT 1"
            ).fetchone()
        if not row:
            raise ValueError("尚未建立任何项目知识图谱")
        return int(row["id"])

    def status(
        self,
        project_id: int | None = None,
        root_path: str | None = None,
    ) -> dict[str, Any]:
        self._ensure()
        if project_id is None and root_path is None:
            with db_session() as db:
                rows = db.execute(
                    "SELECT * FROM kg_projects ORDER BY last_indexed_at DESC, id DESC"
                ).fetchall()
            return {
                "projects": [dict(row) for row in rows],
                "count": len(rows),
            }
        resolved_id = self._project_id(project_id, root_path)
        with db_session() as db:
            project = db.execute(
                "SELECT * FROM kg_projects WHERE id = ?",
                (resolved_id,),
            ).fetchone()
            run = db.execute(
                """
                SELECT * FROM kg_index_runs
                WHERE project_id = ?
                ORDER BY id DESC LIMIT 1
                """,
                (resolved_id,),
            ).fetchone()
        result = dict(project) if project else {}
        if run:
            latest = dict(run)
            latest["errors"] = json.loads(latest.pop("errors_json", "[]") or "[]")
            result["latest_run"] = latest
        return result

    def search(
        self,
        query: str,
        *,
        project_id: int | None = None,
        root_path: str | None = None,
        kinds: list[str] | None = None,
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        self._ensure()
        resolved_id = self._project_id(project_id, root_path)
        normalized = query.strip()
        if not normalized:
            return []
        limit = max(1, min(int(limit), 50))
        tokens = re.findall(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+", normalized)
        with db_session() as db:
            rows: list[Any] = []
            if tokens:
                fts_query = " OR ".join(
                    f'"{token.replace(chr(34), "")}"'
                    for token in tokens[:10]
                )
                try:
                    rows = db.execute(
                        """
                        SELECT n.*
                        FROM kg_nodes_fts f
                        JOIN kg_nodes n ON n.id = CAST(f.node_id AS INTEGER)
                        WHERE f.project_id = ?
                          AND kg_nodes_fts MATCH ?
                        LIMIT ?
                        """,
                        (resolved_id, fts_query, limit * 4),
                    ).fetchall()
                except Exception:
                    rows = []
            if not rows:
                pattern = f"%{normalized.lower()}%"
                rows = db.execute(
                    """
                    SELECT * FROM kg_nodes
                    WHERE project_id = ?
                      AND (
                        lower(name) LIKE ?
                        OR lower(coalesce(qualified_name, '')) LIKE ?
                        OR lower(coalesce(file_path, '')) LIKE ?
                        OR lower(properties_json) LIKE ?
                      )
                    LIMIT ?
                    """,
                    (resolved_id, pattern, pattern, pattern, pattern, limit * 4),
                ).fetchall()
            kind_set = set(kinds or [])
            nodes = [
                _parse_node(row)
                for row in rows
                if not kind_set or row["kind"] in kind_set
            ]

            def score(node: dict[str, Any]) -> tuple[int, int, str]:
                name = str(node["name"]).lower()
                qualified = str(node.get("qualified_name") or "").lower()
                needle = normalized.lower()
                exact = 0 if name == needle else (1 if qualified == needle else 2)
                contains = 0 if needle in name else (1 if needle in qualified else 2)
                return exact, contains, str(node.get("file_path") or "")

            nodes.sort(key=score)
            nodes = nodes[:limit]
            for node in nodes:
                evidence = db.execute(
                    """
                    SELECT file_path, line_start, line_end, snippet, extractor, confidence
                    FROM kg_evidence
                    WHERE project_id = ?
                      AND subject_type = 'node'
                      AND subject_id = ?
                    ORDER BY confidence DESC, id
                    LIMIT 3
                    """,
                    (resolved_id, node["id"]),
                ).fetchall()
                node["evidence"] = [dict(item) for item in evidence]
        return nodes

    def get_node(self, node_id: int) -> dict[str, Any] | None:
        self._ensure()
        with db_session() as db:
            row = db.execute(
                "SELECT * FROM kg_nodes WHERE id = ?",
                (int(node_id),),
            ).fetchone()
            if not row:
                return None
            node = _parse_node(row)
            evidence = db.execute(
                """
                SELECT file_path, line_start, line_end, snippet, extractor, confidence
                FROM kg_evidence
                WHERE project_id = ? AND subject_type = 'node' AND subject_id = ?
                ORDER BY confidence DESC, id
                """,
                (row["project_id"], node_id),
            ).fetchall()
            outgoing = db.execute(
                """
                SELECT e.id, e.kind, e.confidence, e.properties_json,
                       n.id AS node_id, n.stable_key, n.kind AS node_kind,
                       n.name, n.qualified_name, n.file_path, n.line_start
                FROM kg_edges e
                JOIN kg_nodes n ON n.id = e.target_id
                WHERE e.project_id = ? AND e.source_id = ?
                ORDER BY e.kind, n.name
                """,
                (row["project_id"], node_id),
            ).fetchall()
            incoming = db.execute(
                """
                SELECT e.id, e.kind, e.confidence, e.properties_json,
                       n.id AS node_id, n.stable_key, n.kind AS node_kind,
                       n.name, n.qualified_name, n.file_path, n.line_start
                FROM kg_edges e
                JOIN kg_nodes n ON n.id = e.source_id
                WHERE e.project_id = ? AND e.target_id = ?
                ORDER BY e.kind, n.name
                """,
                (row["project_id"], node_id),
            ).fetchall()

        def edge_dict(edge: Any) -> dict[str, Any]:
            payload = dict(edge)
            payload["properties"] = _loads(payload.pop("properties_json", None))
            return payload

        node["evidence"] = [dict(item) for item in evidence]
        node["outgoing"] = [edge_dict(item) for item in outgoing]
        node["incoming"] = [edge_dict(item) for item in incoming]
        return node

    def architecture(
        self,
        *,
        project_id: int | None = None,
        root_path: str | None = None,
    ) -> dict[str, Any]:
        self._ensure()
        resolved_id = self._project_id(project_id, root_path)
        with db_session() as db:
            project = dict(
                db.execute(
                    "SELECT * FROM kg_projects WHERE id = ?",
                    (resolved_id,),
                ).fetchone()
            )
            node_rows = db.execute(
                """
                SELECT kind, name, stable_key, file_path, line_start, properties_json
                FROM kg_nodes
                WHERE project_id = ?
                ORDER BY kind, name
                """,
                (resolved_id,),
            ).fetchall()
            edge_counts = db.execute(
                """
                SELECT kind, COUNT(*) AS count
                FROM kg_edges
                WHERE project_id = ?
                GROUP BY kind
                ORDER BY count DESC, kind
                """,
                (resolved_id,),
            ).fetchall()
        by_kind: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in node_rows:
            by_kind[row["kind"]].append(
                {
                    "stable_key": row["stable_key"],
                    "name": row["name"],
                    "file_path": row["file_path"],
                    "line_start": row["line_start"],
                    "properties": _loads(row["properties_json"]),
                }
            )
        return {
            "project": project,
            "node_counts": dict(Counter(row["kind"] for row in node_rows)),
            "edge_counts": {row["kind"]: int(row["count"]) for row in edge_counts},
            "components": by_kind.get("component", []),
            "endpoints": by_kind.get("endpoint", []),
            "tools": by_kind.get("tool", []),
            "services": by_kind.get("service", []),
            "database_tables": by_kind.get("db_table", []),
            "external_packages": by_kind.get("external_package", []),
            "tests": by_kind.get("test", []),
        }

    def impact(
        self,
        query: str,
        *,
        project_id: int | None = None,
        root_path: str | None = None,
        depth: int = 2,
    ) -> dict[str, Any]:
        self._ensure()
        resolved_id = self._project_id(project_id, root_path)
        seeds = self.search(
            query,
            project_id=resolved_id,
            limit=5,
        )
        if not seeds:
            return {
                "query": query,
                "project_id": resolved_id,
                "seeds": [],
                "impacted": [],
                "message": "未找到匹配节点",
            }
        depth = max(1, min(int(depth), 5))
        with db_session() as db:
            node_rows = db.execute(
                """
                SELECT id, stable_key, kind, name, qualified_name, file_path,
                       line_start, properties_json
                FROM kg_nodes WHERE project_id = ?
                """,
                (resolved_id,),
            ).fetchall()
            edge_rows = db.execute(
                """
                SELECT source_id, target_id, kind, confidence
                FROM kg_edges WHERE project_id = ?
                """,
                (resolved_id,),
            ).fetchall()
        node_map = {
            int(row["id"]): {
                **dict(row),
                "properties": _loads(row["properties_json"]),
            }
            for row in node_rows
        }
        incoming: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for edge in edge_rows:
            incoming[int(edge["target_id"])].append(dict(edge))

        seed_ids = [int(seed["id"]) for seed in seeds]
        distances = {node_id: 0 for node_id in seed_ids}
        queue = deque(seed_ids)
        parent: dict[int, tuple[int, str]] = {}
        while queue:
            target_id = queue.popleft()
            if distances[target_id] >= depth:
                continue
            for edge in incoming.get(target_id, []):
                if edge["kind"] in {"contains", "defines"}:
                    continue
                source_id = int(edge["source_id"])
                if source_id in distances:
                    continue
                distances[source_id] = distances[target_id] + 1
                parent[source_id] = (target_id, edge["kind"])
                queue.append(source_id)

        impacted = []
        for node_id, distance in sorted(
            distances.items(),
            key=lambda item: (item[1], node_map[item[0]]["kind"], node_map[item[0]]["name"]),
        ):
            node = node_map[node_id]
            path = []
            cursor = node_id
            while cursor in parent:
                next_id, edge_kind = parent[cursor]
                path.append(
                    {
                        "from": node_map[cursor]["name"],
                        "relation": edge_kind,
                        "to": node_map[next_id]["name"],
                    }
                )
                cursor = next_id
            impacted.append(
                {
                    "id": node_id,
                    "stable_key": node["stable_key"],
                    "kind": node["kind"],
                    "name": node["name"],
                    "qualified_name": node["qualified_name"],
                    "file_path": node["file_path"],
                    "line_start": node["line_start"],
                    "distance": distance,
                    "paths": path,
                }
            )
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in impacted:
            grouped[item["kind"]].append(item)
        tests = grouped.get("test", [])
        endpoints = grouped.get("endpoint", [])
        tables = grouped.get("db_table", [])
        external = grouped.get("external_package", [])
        risk = "low"
        if (endpoints or tables) and not tests:
            risk = "high"
        elif endpoints or tables or external or len(impacted) >= 10:
            risk = "medium"
        return {
            "query": query,
            "project_id": resolved_id,
            "depth": depth,
            "seeds": [
                {
                    "id": node["id"],
                    "stable_key": node["stable_key"],
                    "kind": node["kind"],
                    "name": node["name"],
                    "file_path": node.get("file_path"),
                    "line_start": node.get("line_start"),
                }
                for node in seeds
            ],
            "impact_counts": {kind: len(values) for kind, values in grouped.items()},
            "impacted": impacted,
            "impacted_tests": tests,
            "impacted_endpoints": endpoints,
            "impacted_tables": tables,
            "risk": risk,
        }

    def trace(
        self,
        query: str,
        *,
        project_id: int | None = None,
        root_path: str | None = None,
        depth: int = 3,
        max_edges: int = 200,
        max_nodes: int = 80,
    ) -> dict[str, Any]:
        self._ensure()
        resolved_id = self._project_id(project_id, root_path)
        seeds = self.search(query, project_id=resolved_id, limit=3)
        if not seeds:
            return {"query": query, "seeds": [], "nodes": [], "edges": []}
        depth = max(1, min(int(depth), 6))
        seed_ids = [int(seed["id"]) for seed in seeds]
        with db_session() as db:
            nodes = {
                int(row["id"]): dict(row)
                for row in db.execute(
                    "SELECT id, stable_key, kind, name, qualified_name, file_path, line_start FROM kg_nodes WHERE project_id = ?",
                    (resolved_id,),
                ).fetchall()
            }
            edges = [
                dict(row)
                for row in db.execute(
                    """
                    SELECT source_id, target_id, kind, confidence
                    FROM kg_edges WHERE project_id = ?
                    """,
                    (resolved_id,),
                ).fetchall()
            ]
        outgoing: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for edge in edges:
            outgoing[int(edge["source_id"])].append(edge)
        visited = set(seed_ids)
        queue = deque((node_id, 0) for node_id in seed_ids)
        selected_edges: list[dict[str, Any]] = []
        truncated = False
        while queue:
            source_id, distance = queue.popleft()
            if distance >= depth:
                continue
            for edge in outgoing.get(source_id, []):
                if edge["kind"] in {"contains", "defines"}:
                    continue
                if len(selected_edges) >= max_edges:
                    truncated = True
                    break
                target_id = int(edge["target_id"])
                selected_edges.append(
                    {
                        "source": nodes[source_id],
                        "target": nodes[target_id],
                        "kind": edge["kind"],
                        "confidence": edge["confidence"],
                        "distance": distance + 1,
                    }
                )
                if target_id not in visited:
                    if len(visited) < max_nodes:
                        visited.add(target_id)
                        queue.append((target_id, distance + 1))
                    else:
                        truncated = True
            if truncated:
                break
        return {
            "query": query,
            "project_id": resolved_id,
            "seeds": [
                {
                    "id": seed["id"],
                    "stable_key": seed["stable_key"],
                    "kind": seed["kind"],
                    "name": seed["name"],
                    "file_path": seed.get("file_path"),
                    "line_start": seed.get("line_start"),
                }
                for seed in seeds
            ],
            "nodes": [nodes[node_id] for node_id in sorted(visited)],
            "edges": selected_edges,
            "truncated": truncated,
            "limits": {"max_edges": max_edges, "max_nodes": max_nodes},
        }


knowledge_queries = KnowledgeQueryService()
