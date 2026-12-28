from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.db.connection import db_session
from app.db.schema import create_all_tables
from app.knowledge.models import EdgeDraft, EvidenceDraft, NodeDraft


def ensure_knowledge_schema() -> None:
    with db_session() as db:
        create_all_tables(db)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_or_create_project(
    root_path: str,
    *,
    name: str | None = None,
    repo_revision: str | None = None,
    repo_dirty: bool = False,
    extractor_version: str = "",
) -> int:
    normalized_root = str(Path(root_path).expanduser().resolve())
    project_name = name or Path(normalized_root).name
    with db_session() as db:
        row = db.execute(
            "SELECT id FROM kg_projects WHERE root_path = ?",
            (normalized_root,),
        ).fetchone()
        if row:
            db.execute(
                """
                UPDATE kg_projects
                SET name = ?,
                    repo_revision = ?,
                    repo_dirty = ?,
                    extractor_version = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    project_name,
                    repo_revision,
                    int(repo_dirty),
                    extractor_version,
                    row["id"],
                ),
            )
            return int(row["id"])
        cursor = db.execute(
            """
            INSERT INTO kg_projects
                (root_path, name, repo_revision, repo_dirty, extractor_version)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                normalized_root,
                project_name,
                repo_revision,
                int(repo_dirty),
                extractor_version,
            ),
        )
        return int(cursor.lastrowid)


def get_project(project_id: int) -> dict[str, Any] | None:
    with db_session() as db:
        row = db.execute(
            "SELECT * FROM kg_projects WHERE id = ?",
            (project_id,),
        ).fetchone()
    return dict(row) if row else None


def find_project(root_path: str) -> dict[str, Any] | None:
    normalized_root = str(Path(root_path).expanduser().resolve())
    with db_session() as db:
        row = db.execute(
            "SELECT * FROM kg_projects WHERE root_path = ?",
            (normalized_root,),
        ).fetchone()
    return dict(row) if row else None


def list_projects() -> list[dict[str, Any]]:
    with db_session() as db:
        rows = db.execute(
            """
            SELECT * FROM kg_projects
            ORDER BY last_indexed_at DESC, id DESC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def create_index_run(project_id: int, mode: str) -> int:
    with db_session() as db:
        db.execute(
            "UPDATE kg_projects SET status = 'indexing' WHERE id = ?",
            (project_id,),
        )
        cursor = db.execute(
            """
            INSERT INTO kg_index_runs(project_id, mode, status)
            VALUES (?, ?, 'running')
            """,
            (project_id, mode),
        )
        return int(cursor.lastrowid)


def finish_index_run(
    run_id: int,
    *,
    status: str,
    scanned_files: int,
    changed_files: int,
    deleted_files: int,
    unchanged_files: int,
    node_count: int,
    edge_count: int,
    errors: list[str],
) -> None:
    with db_session() as db:
        db.execute(
            """
            UPDATE kg_index_runs
            SET status = ?,
                finished_at = CURRENT_TIMESTAMP,
                scanned_files = ?,
                changed_files = ?,
                deleted_files = ?,
                unchanged_files = ?,
                node_count = ?,
                edge_count = ?,
                errors_json = ?
            WHERE id = ?
            """,
            (
                status,
                scanned_files,
                changed_files,
                deleted_files,
                unchanged_files,
                node_count,
                edge_count,
                json.dumps(errors, ensure_ascii=False),
                run_id,
            ),
        )


def existing_files(project_id: int) -> dict[str, dict[str, Any]]:
    with db_session() as db:
        rows = db.execute(
            "SELECT * FROM kg_files WHERE project_id = ?",
            (project_id,),
        ).fetchall()
    return {str(row["path"]): dict(row) for row in rows}


def _delete_file_nodes(db: sqlite3.Connection, project_id: int, paths: list[str]) -> None:
    for path in paths:
        node_ids = [
            int(row["id"])
            for row in db.execute(
                "SELECT id FROM kg_nodes WHERE project_id = ? AND file_path = ?",
                (project_id, path),
            ).fetchall()
        ]
        for node_id in node_ids:
            db.execute(
                """
                DELETE FROM kg_evidence
                WHERE project_id = ? AND subject_type = 'node' AND subject_id = ?
                """,
                (project_id, node_id),
            )
        db.execute(
            "DELETE FROM kg_nodes WHERE project_id = ? AND file_path = ?",
            (project_id, path),
        )


def remove_files(project_id: int, paths: list[str]) -> None:
    if not paths:
        return
    with db_session() as db:
        _delete_file_nodes(db, project_id, paths)
        for path in paths:
            db.execute(
                "DELETE FROM kg_files WHERE project_id = ? AND path = ?",
                (project_id, path),
            )


def _insert_evidence(
    db: sqlite3.Connection,
    project_id: int,
    subject_type: str,
    subject_id: int,
    evidence: EvidenceDraft,
) -> None:
    db.execute(
        """
        INSERT INTO kg_evidence
            (project_id, subject_type, subject_id, file_path, line_start,
             line_end, snippet, extractor, confidence)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            project_id,
            subject_type,
            subject_id,
            evidence.file_path,
            evidence.line_start,
            evidence.line_end,
            evidence.snippet,
            evidence.extractor,
            evidence.confidence,
        ),
    )


def _upsert_node(
    db: sqlite3.Connection,
    project_id: int,
    node: NodeDraft,
) -> int:
    db.execute(
        """
        INSERT INTO kg_nodes
            (project_id, stable_key, kind, name, qualified_name, file_path,
             line_start, line_end, language, properties_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(project_id, stable_key) DO UPDATE SET
            kind = excluded.kind,
            name = excluded.name,
            qualified_name = excluded.qualified_name,
            file_path = excluded.file_path,
            line_start = excluded.line_start,
            line_end = excluded.line_end,
            language = excluded.language,
            properties_json = excluded.properties_json,
            updated_at = CURRENT_TIMESTAMP
        """,
        (
            project_id,
            node.stable_key,
            node.kind,
            node.name,
            node.qualified_name,
            node.file_path,
            node.line_start,
            node.line_end,
            node.language,
            json.dumps(node.properties, ensure_ascii=False, sort_keys=True),
        ),
    )
    row = db.execute(
        "SELECT id FROM kg_nodes WHERE project_id = ? AND stable_key = ?",
        (project_id, node.stable_key),
    ).fetchone()
    node_id = int(row["id"])
    db.execute(
        """
        DELETE FROM kg_evidence
        WHERE project_id = ? AND subject_type = 'node' AND subject_id = ?
        """,
        (project_id, node_id),
    )
    for evidence in node.evidence:
        _insert_evidence(db, project_id, "node", node_id, evidence)
    return node_id


def replace_file_facts(
    project_id: int,
    file_facts,
) -> None:
    with db_session() as db:
        _delete_file_nodes(db, project_id, [file_facts.path])
        for node in file_facts.nodes:
            _upsert_node(db, project_id, node)
        db.execute(
            """
            INSERT INTO kg_files
                (project_id, path, language, sha256, size_bytes,
                 extractor_version, status, error_text)
            VALUES (?, ?, ?, ?, ?, ?, 'indexed', ?)
            ON CONFLICT(project_id, path) DO UPDATE SET
                language = excluded.language,
                sha256 = excluded.sha256,
                size_bytes = excluded.size_bytes,
                extractor_version = excluded.extractor_version,
                indexed_at = CURRENT_TIMESTAMP,
                status = excluded.status,
                error_text = excluded.error_text
            """,
            (
                project_id,
                file_facts.path,
                file_facts.language,
                file_facts.sha256,
                file_facts.size_bytes,
                file_facts.extractor_version,
                "\n".join(file_facts.errors) if file_facts.errors else None,
            ),
        )


def update_unchanged_file_timestamp(project_id: int, path: str) -> None:
    with db_session() as db:
        db.execute(
            """
            UPDATE kg_files
            SET indexed_at = CURRENT_TIMESTAMP
            WHERE project_id = ? AND path = ?
            """,
            (project_id, path),
        )


def load_nodes(project_id: int) -> list[dict[str, Any]]:
    with db_session() as db:
        rows = db.execute(
            """
            SELECT * FROM kg_nodes
            WHERE project_id = ?
            ORDER BY id
            """,
            (project_id,),
        ).fetchall()
    nodes: list[dict[str, Any]] = []
    for row in rows:
        node = dict(row)
        try:
            node["properties"] = json.loads(node.get("properties_json") or "{}")
        except json.JSONDecodeError:
            node["properties"] = {}
        nodes.append(node)
    return nodes


def upsert_derived_node(project_id: int, node: NodeDraft) -> int:
    with db_session() as db:
        return _upsert_node(db, project_id, node)


def clear_derived_nodes(project_id: int) -> None:
    derived_kinds = (
        "project",
        "component",
        "external_package",
        "stdlib_module",
        "db_table",
    )
    with db_session() as db:
        rows = db.execute(
            """
            SELECT id FROM kg_nodes
            WHERE project_id = ?
              AND kind IN ('project', 'component', 'external_package',
                           'stdlib_module', 'db_table')
            """,
            (project_id,),
        ).fetchall()
        for row in rows:
            db.execute(
                """
                DELETE FROM kg_evidence
                WHERE project_id = ? AND subject_type = 'node' AND subject_id = ?
                """,
                (project_id, int(row["id"])),
            )
        placeholders = ",".join("?" for _ in derived_kinds)
        db.execute(
            f"DELETE FROM kg_nodes WHERE project_id = ? AND kind IN ({placeholders})",
            (project_id, *derived_kinds),
        )


def clear_edges(project_id: int) -> None:
    with db_session() as db:
        db.execute(
            """
            DELETE FROM kg_evidence
            WHERE project_id = ? AND subject_type = 'edge'
            """,
            (project_id,),
        )
        db.execute("DELETE FROM kg_edges WHERE project_id = ?", (project_id,))


def insert_edges(project_id: int, edges: list[EdgeDraft]) -> int:
    if not edges:
        return 0
    with db_session() as db:
        id_by_key = {
            str(row["stable_key"]): int(row["id"])
            for row in db.execute(
                "SELECT id, stable_key FROM kg_nodes WHERE project_id = ?",
                (project_id,),
            ).fetchall()
        }
        inserted = 0
        seen: set[tuple[int, int, str, str | None, int | None]] = set()
        for edge in edges:
            source_id = id_by_key.get(edge.source_key)
            target_id = id_by_key.get(edge.target_key)
            if source_id is None or target_id is None:
                continue
            key = (
                source_id,
                target_id,
                edge.kind,
                edge.evidence_file,
                edge.evidence_line,
            )
            if key in seen:
                continue
            seen.add(key)
            cursor = db.execute(
                """
                INSERT INTO kg_edges
                    (project_id, source_id, target_id, kind, confidence, properties_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    source_id,
                    target_id,
                    edge.kind,
                    edge.confidence,
                    json.dumps(edge.properties, ensure_ascii=False, sort_keys=True),
                ),
            )
            edge_id = int(cursor.lastrowid)
            if edge.evidence_file:
                _insert_evidence(
                    db,
                    project_id,
                    "edge",
                    edge_id,
                    EvidenceDraft(
                        edge.evidence_file,
                        edge.evidence_line,
                        edge.evidence_line,
                        edge.evidence_snippet,
                        "kg-resolver",
                        edge.confidence,
                    ),
                )
            inserted += 1
        return inserted


def rebuild_fts(project_id: int) -> None:
    with db_session() as db:
        db.execute("DELETE FROM kg_nodes_fts WHERE project_id = ?", (project_id,))
        rows = db.execute(
            """
            SELECT id, stable_key, name, qualified_name, file_path, properties_json
            FROM kg_nodes WHERE project_id = ?
            """,
            (project_id,),
        ).fetchall()
        db.executemany(
            """
            INSERT INTO kg_nodes_fts
                (project_id, node_id, stable_key, name, qualified_name,
                 file_path, properties_text)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    project_id,
                    int(row["id"]),
                    row["stable_key"] or "",
                    row["name"] or "",
                    row["qualified_name"] or "",
                    row["file_path"] or "",
                    row["properties_json"] or "",
                )
                for row in rows
            ],
        )


def update_project_stats(project_id: int) -> tuple[int, int, int]:
    with db_session() as db:
        file_count = int(
            db.execute(
                "SELECT COUNT(*) FROM kg_files WHERE project_id = ?",
                (project_id,),
            ).fetchone()[0]
        )
        node_count = int(
            db.execute(
                "SELECT COUNT(*) FROM kg_nodes WHERE project_id = ?",
                (project_id,),
            ).fetchone()[0]
        )
        edge_count = int(
            db.execute(
                "SELECT COUNT(*) FROM kg_edges WHERE project_id = ?",
                (project_id,),
            ).fetchone()[0]
        )
        db.execute(
            """
            UPDATE kg_projects
            SET status = 'ready',
                file_count = ?,
                node_count = ?,
                edge_count = ?,
                last_indexed_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (file_count, node_count, edge_count, project_id),
        )
    return file_count, node_count, edge_count


def mark_project_failed(project_id: int, status: str = "failed") -> None:
    with db_session() as db:
        db.execute(
            "UPDATE kg_projects SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (status, project_id),
        )
