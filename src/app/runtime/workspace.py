from __future__ import annotations

import hashlib
import asyncio
import json
import os
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from contextlib import asynccontextmanager

from app.config import APP_HOME
from app.db.connection import db_session
from app.knowledge.indexer import _iter_project_files
from app.observability import get_run_context


SNAPSHOT_ROOT = APP_HOME / "workspace_snapshots"


@dataclass
class SnapshotResult:
    snapshot_id: str
    root_path: str
    file_count: int
    total_bytes: int

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class WorkspaceSnapshotManager:
    def create(
        self,
        root_path: str | Path,
        *,
        label: str,
        session_id: str | None = None,
        todo_id: str | None = None,
    ) -> SnapshotResult:
        root = Path(root_path).expanduser().resolve()
        if not root.is_dir():
            raise ValueError(f"workspace 不存在: {root}")
        snapshot_id = f"snap_{uuid.uuid4().hex[:16]}"
        snapshot_dir = SNAPSHOT_ROOT / snapshot_id
        files_dir = snapshot_dir / "files"
        files_dir.mkdir(parents=True, exist_ok=False)
        files: dict[str, dict[str, Any]] = {}
        total_bytes = 0
        for relative_path, raw in _iter_project_files(root):
            target = files_dir / relative_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            files[relative_path] = {
                "sha256": hashlib.sha256(raw).hexdigest(),
                "size": len(raw),
            }
            total_bytes += len(raw)
        context = get_run_context()
        manifest = {
            "snapshot_id": snapshot_id,
            "root_path": str(root),
            "label": label,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "files": files,
        }
        (snapshot_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        with db_session() as db:
            db.execute(
                """
                INSERT INTO workspace_snapshots
                    (id, session_id, run_id, todo_id, label, root_path,
                     snapshot_path, file_count, total_bytes, manifest_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snapshot_id,
                    session_id or (context.session_id if context else None),
                    context.run_id if context else None,
                    todo_id,
                    label[:500],
                    str(root),
                    str(snapshot_dir),
                    len(files),
                    total_bytes,
                    json.dumps(manifest, ensure_ascii=False),
                ),
            )
        return SnapshotResult(
            snapshot_id=snapshot_id,
            root_path=str(root),
            file_count=len(files),
            total_bytes=total_bytes,
        )

    def get(self, snapshot_id: str) -> dict[str, Any] | None:
        with db_session() as db:
            row = db.execute(
                "SELECT * FROM workspace_snapshots WHERE id = ?",
                (snapshot_id,),
            ).fetchone()
        if not row:
            return None
        payload = dict(row)
        payload["manifest"] = json.loads(payload.pop("manifest_json"))
        return payload

    def restore(self, snapshot_id: str) -> dict[str, Any]:
        snapshot = self.get(snapshot_id)
        if not snapshot:
            raise ValueError(f"快照不存在: {snapshot_id}")
        snapshot_dir = Path(snapshot["snapshot_path"]).resolve()
        root = Path(snapshot["root_path"]).resolve()
        if not snapshot_dir.is_relative_to(SNAPSHOT_ROOT.resolve()):
            raise ValueError("快照路径不在受控目录内")
        if not root.is_dir():
            raise ValueError(f"原项目目录不存在: {root}")
        manifest = snapshot["manifest"]
        original_files: dict[str, dict[str, Any]] = manifest.get("files", {})
        source_dir = snapshot_dir / "files"
        restored: list[str] = []
        for relative_path in sorted(original_files):
            source = (source_dir / relative_path).resolve()
            target = (root / relative_path).resolve()
            if not source.is_relative_to(source_dir) or not target.is_relative_to(root):
                raise ValueError(f"快照包含非法路径: {relative_path}")
            if not source.is_file():
                raise ValueError(f"快照文件缺失: {relative_path}")
            raw = source.read_bytes()
            expected_hash = str(original_files[relative_path].get("sha256") or "")
            if expected_hash and hashlib.sha256(raw).hexdigest() != expected_hash:
                raise ValueError(f"快照文件哈希校验失败: {relative_path}")
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(f".{target.name}.rollback_{uuid.uuid4().hex[:8]}")
            temporary.write_bytes(raw)
            os.replace(temporary, target)
            restored.append(relative_path)
        current_paths = {path for path, _raw in _iter_project_files(root)}
        created_after_snapshot = sorted(current_paths - set(original_files))
        removed: list[str] = []
        for relative_path in created_after_snapshot:
            target = (root / relative_path).resolve()
            if target.is_relative_to(root) and target.is_file():
                target.unlink()
                removed.append(relative_path)
        return {
            "snapshot_id": snapshot_id,
            "root_path": str(root),
            "restored_files": restored,
            "removed_new_files": removed,
        }


workspace_snapshots = WorkspaceSnapshotManager()


class WorkspaceWriteCoordinator:
    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._guard = asyncio.Lock()

    async def _lock_for(self, root: Path) -> asyncio.Lock:
        key = str(root.resolve()).lower()
        async with self._guard:
            return self._locks.setdefault(key, asyncio.Lock())

    @asynccontextmanager
    async def write_guard(self, root: Path):
        async with await self._lock_for(root):
            yield


workspace_write_coordinator = WorkspaceWriteCoordinator()


def should_snapshot_assessment(assessment) -> bool:
    codes = {finding.code for finding in assessment.findings}
    return bool(
        codes
        & {
            "redirection_write",
            "workspace_write",
            "destructive",
            "destructive_git_or_rewrite",
        }
    )
