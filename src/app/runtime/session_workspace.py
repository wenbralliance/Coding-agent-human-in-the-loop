from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import threading
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

from app.config import APP_HOME, settings
from app.db.connection import db_session
from app.knowledge.extractor import IGNORED_DIRECTORIES, is_excluded_path
from app.knowledge.indexer import _iter_project_files


def _contents_equivalent(left: bytes | None, right: bytes | None) -> bool:
    if left is None or right is None:
        return left is right
    if left == right:
        return True
    if b"\x00" in left or b"\x00" in right:
        return False
    return left.replace(b"\r\n", b"\n") == right.replace(b"\r\n", b"\n")


@dataclass
class SessionWorkspace:
    session_id: str
    base_workspace: str
    worktree_path: str
    branch_name: str
    base_revision: str | None
    status: str = "ready"

    def as_dict(self) -> dict:
        return asdict(self)


class SessionWorkspaceManager:
    def __init__(self, app_home: Path | None = None) -> None:
        self.app_home = (app_home or APP_HOME).resolve()
        self.root = self.app_home / "session_worktrees"
        self._lock = threading.RLock()

    def base_workspace(self) -> Path:
        configured = Path(settings.WORKSPACE_PATH)
        root = configured if configured.is_absolute() else self.app_home / configured
        root = root.expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _git_executable(self) -> str:
        configured_bash = settings.BASH_EXECUTABLE.strip()
        if configured_bash:
            git_root = Path(configured_bash).resolve().parent.parent
            for candidate in (
                git_root / "cmd" / "git.exe",
                git_root / "bin" / "git.exe",
                git_root / "mingw64" / "bin" / "git.exe",
            ):
                if candidate.is_file():
                    return str(candidate)
        git = shutil.which("git.exe") or shutil.which("git")
        if not git:
            raise RuntimeError("未找到 Git，无法创建会话 worktree")
        return git

    def _run_git(self, *arguments: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        command = [self._git_executable(), *arguments]
        result = subprocess.run(
            command,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"Git 命令失败 ({' '.join(arguments[:3])}): "
                f"{result.stderr.strip() or result.stdout.strip()}"
            )
        return result

    def _is_git_repo(self, path: Path) -> bool:
        if not (path / ".git").exists():
            return False
        result = subprocess.run(
            [self._git_executable(), "-C", str(path), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            check=False,
        )
        return result.returncode == 0 and result.stdout.strip() == "true"

    def _has_head(self, path: Path) -> bool:
        result = subprocess.run(
            [self._git_executable(), "-C", str(path), "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        return result.returncode == 0

    def _overlay_current_files(self, base: Path, target: Path) -> None:
        for relative_path, raw in _iter_project_files(base):
            destination = target / relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(raw)

    def _copy_non_git_workspace(self, base: Path, target: Path) -> None:
        target.mkdir(parents=True, exist_ok=True)
        for current, directories, files in os.walk(base, followlinks=False):
            directories[:] = [
                name for name in directories
                if name not in IGNORED_DIRECTORIES and name != ".git"
            ]
            current_path = Path(current)
            for filename in files:
                source = current_path / filename
                relative = source.relative_to(base).as_posix()
                if is_excluded_path(relative) or source.is_symlink():
                    continue
                destination = target / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)

    def _commit_snapshot(self, target: Path, message: str) -> None:
        self._run_git("-C", str(target), "add", "-A")
        status = self._run_git("-C", str(target), "status", "--porcelain")
        if not status.stdout.strip():
            return
        self._run_git(
            "-c",
            "user.name=Coding Agent",
            "-c",
            "user.email=coding-agent@local",
            "-C",
            str(target),
            "commit",
            "-m",
            message,
        )

    def _branch_name(self, session_id: str) -> str:
        readable = re.sub(r"[^A-Za-z0-9_-]+", "-", session_id).strip("-")[:28] or "session"
        digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:10]
        return f"agent/session-{readable}-{digest}"

    def get(self, session_id: str) -> SessionWorkspace | None:
        with db_session() as db:
            row = db.execute(
                "SELECT * FROM session_workspaces WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if not row:
            return None
        payload = dict(row)
        workspace = SessionWorkspace(
            session_id=payload["session_id"],
            base_workspace=payload["base_workspace"],
            worktree_path=payload["worktree_path"],
            branch_name=payload["branch_name"],
            base_revision=payload.get("base_revision"),
            status=payload.get("status") or "ready",
        )
        if not Path(workspace.worktree_path).is_dir():
            return None
        return workspace

    def ensure(self, session_id: str) -> SessionWorkspace:
        with self._lock:
            existing = self.get(session_id)
            if existing:
                with db_session() as db:
                    db.execute(
                        "UPDATE session_workspaces SET last_used_at = CURRENT_TIMESTAMP WHERE session_id = ?",
                        (session_id,),
                    )
                return existing
            base = self.base_workspace()
            self.root.mkdir(parents=True, exist_ok=True)
            safe_id = re.sub(r"[^A-Za-z0-9_-]+", "-", session_id)[:40] or "session"
            target = self.root / safe_id
            suffix = 1
            while target.exists():
                suffix += 1
                target = self.root / f"{safe_id}-{suffix}"
            branch = self._branch_name(session_id)
            base_revision: str | None = None
            use_worktree = self._is_git_repo(base) and self._has_head(base)
            if use_worktree:
                existing_branch = subprocess.run(
                    [self._git_executable(), "-C", str(base), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
                    check=False,
                )
                if existing_branch.returncode == 0:
                    branch = f"{branch}-{target.name[-8:]}"
                self._run_git(
                    "-C",
                    str(base),
                    "worktree",
                    "add",
                    "-b",
                    branch,
                    str(target),
                    "HEAD",
                )
                # Include the current working tree, including uncommitted changes,
                # as the isolated session's clean starting baseline.
                self._overlay_current_files(base, target)
                self._commit_snapshot(target, "chore: capture session starting workspace")
                base_revision = self._run_git(
                    "-C", str(target), "rev-parse", "HEAD"
                ).stdout.strip()
            else:
                self._copy_non_git_workspace(base, target)
                if not any(path.is_file() for path in target.rglob("*")):
                    (target / ".coding-agent-session-baseline").write_text(
                        "Baseline marker for an initially empty session workspace.\n",
                        encoding="utf-8",
                    )
                self._run_git("-C", str(target), "init")
                self._commit_snapshot(target, "chore: initialize isolated session workspace")
                base_revision = self._run_git("-C", str(target), "rev-parse", "HEAD").stdout.strip()
            workspace = SessionWorkspace(
                session_id=session_id,
                base_workspace=str(base),
                worktree_path=str(target),
                branch_name=branch,
                base_revision=base_revision,
            )
            with db_session() as db:
                db.execute(
                    """
                    INSERT OR REPLACE INTO session_workspaces
                        (session_id, base_workspace, worktree_path, branch_name,
                         base_revision, status)
                    VALUES (?, ?, ?, ?, ?, 'ready')
                    """,
                    (
                        session_id,
                        workspace.base_workspace,
                        workspace.worktree_path,
                        workspace.branch_name,
                        workspace.base_revision,
                    ),
                )
            return workspace

    def _git_bytes(self, cwd: Path, *arguments: str, timeout: int = 60):
        return subprocess.run(
            [self._git_executable(), "-C", str(cwd), *arguments],
            capture_output=True,
            timeout=timeout,
            check=False,
        )

    def _changed_paths_since(self, worktree: Path, baseline: str) -> list[str]:
        diff = self._git_bytes(
            worktree,
            "diff",
            "--name-only",
            "--no-renames",
            "-z",
            baseline,
        )
        if diff.returncode != 0:
            raise RuntimeError(
                "无法计算会话 worktree 差异: "
                + diff.stderr.decode("utf-8", errors="replace").strip()
            )
        untracked = self._git_bytes(
            worktree,
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
        )
        if untracked.returncode != 0:
            raise RuntimeError(
                "无法列出会话 worktree 新文件: "
                + untracked.stderr.decode("utf-8", errors="replace").strip()
            )
        paths: set[str] = set()
        for raw in (diff.stdout + b"\0" + untracked.stdout).split(b"\0"):
            if not raw:
                continue
            path = os.fsdecode(raw).replace("\\", "/")
            if path and path != ".coding-agent-session-baseline":
                paths.add(path)
        return sorted(paths)

    def _baseline_file_bytes(
        self,
        worktree: Path,
        baseline: str,
        relative_path: str,
    ) -> bytes | None:
        result = self._git_bytes(
            worktree,
            "show",
            f"{baseline}:{relative_path}",
            timeout=30,
        )
        return result.stdout if result.returncode == 0 else None

    def apply(self, session_id: str) -> dict:
        """Copy conflict-free session worktree changes back to the base workspace."""
        with self._lock:
            workspace = self.get(session_id)
            if not workspace:
                return {
                    "status": "not_found",
                    "session_id": session_id,
                    "applied_files": [],
                    "deleted_files": [],
                    "conflicts": [],
                }
            base = Path(workspace.base_workspace).resolve()
            worktree = Path(workspace.worktree_path).resolve()
            if not base.is_dir() or not worktree.is_dir():
                return {
                    "status": "not_found",
                    "session_id": session_id,
                    "base_workspace": str(base),
                    "applied_files": [],
                    "deleted_files": [],
                    "conflicts": [],
                }
            baseline = workspace.base_revision or self._run_git(
                "-C", str(worktree), "rev-parse", "HEAD"
            ).stdout.strip()
            baseline_check = self._git_bytes(
                worktree,
                "cat-file",
                "-e",
                f"{baseline}^{{commit}}",
                timeout=15,
            )
            if baseline_check.returncode != 0:
                baseline = self._run_git(
                    "-C", str(worktree), "rev-parse", "HEAD"
                ).stdout.strip()
            changed_paths = self._changed_paths_since(worktree, baseline)
            if not changed_paths:
                return {
                    "status": "no_changes",
                    "session_id": session_id,
                    "base_workspace": str(base),
                    "applied_files": [],
                    "deleted_files": [],
                    "conflicts": [],
                }

            applied: list[str] = []
            deleted: list[str] = []
            conflicts: list[str] = []
            for relative_path in changed_paths:
                path_parts = Path(relative_path).parts
                if (
                    relative_path.startswith("/")
                    or ".." in path_parts
                    or ".git" in path_parts
                ):
                    conflicts.append(relative_path)
                    continue
                worktree_file = (worktree / relative_path).resolve()
                base_file = (base / relative_path).resolve()
                if (
                    not worktree_file.is_relative_to(worktree)
                    or not base_file.is_relative_to(base)
                    or worktree_file.is_symlink()
                ):
                    conflicts.append(relative_path)
                    continue
                baseline_bytes = self._baseline_file_bytes(
                    worktree,
                    baseline,
                    relative_path,
                )
                if base_file.exists() and not base_file.is_file():
                    conflicts.append(relative_path)
                    continue
                base_bytes = base_file.read_bytes() if base_file.is_file() else None
                worktree_bytes = (
                    worktree_file.read_bytes()
                    if worktree_file.is_file()
                    else None
                )
                if _contents_equivalent(base_bytes, worktree_bytes):
                    continue
                if not _contents_equivalent(base_bytes, baseline_bytes):
                    conflicts.append(relative_path)
                    continue
                if worktree_file.is_file():
                    base_file.parent.mkdir(parents=True, exist_ok=True)
                    temporary = base_file.with_name(
                        f".{base_file.name}.sync_{uuid.uuid4().hex[:8]}"
                    )
                    temporary.write_bytes(worktree_bytes or b"")
                    os.replace(temporary, base_file)
                    applied.append(relative_path.replace("\\", "/"))
                elif not worktree_file.exists():
                    if base_file.is_file():
                        base_file.unlink()
                        deleted.append(relative_path.replace("\\", "/"))

            if not applied and not deleted and not conflicts:
                status = "no_changes"
            elif conflicts:
                status = "partial" if applied or deleted else "conflict"
            else:
                status = "applied"
            return {
                "status": status,
                "session_id": session_id,
                "base_workspace": str(base),
                "applied_files": sorted(applied),
                "deleted_files": sorted(deleted),
                "conflicts": sorted(conflicts),
            }

    def path_for(self, session_id: str) -> Path | None:
        workspace = self.get(session_id)
        return Path(workspace.worktree_path) if workspace else None

    def cleanup(self, session_id: str) -> dict:
        workspace = self.get(session_id)
        if not workspace:
            with db_session() as db:
                db.execute("DELETE FROM session_workspaces WHERE session_id = ?", (session_id,))
            return {"removed": False}
        base = Path(workspace.base_workspace)
        path = Path(workspace.worktree_path)
        branch = workspace.branch_name
        if self._is_git_repo(base):
            subprocess.run(
                [self._git_executable(), "-C", str(base), "worktree", "remove", "--force", str(path)],
                capture_output=True,
                text=True,
                check=False,
            )
            subprocess.run(
                [self._git_executable(), "-C", str(base), "worktree", "prune"],
                capture_output=True,
                text=True,
                check=False,
            )
            subprocess.run(
                [self._git_executable(), "-C", str(base), "branch", "-D", branch],
                capture_output=True,
                text=True,
                check=False,
            )
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        with db_session() as db:
            db.execute("DELETE FROM session_workspaces WHERE session_id = ?", (session_id,))
        return {"removed": True, "path": str(path), "branch": branch}


session_workspaces = SessionWorkspaceManager()
