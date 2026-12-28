from __future__ import annotations

import atexit
import asyncio
import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch


_TEST_HOME = Path(tempfile.mkdtemp(prefix="coding-agent-v12-tests-"))
os.environ["CODING_AGENT_HOME"] = str(_TEST_HOME)
os.environ["WORKSPACE_PATH"] = str(_TEST_HOME / "workspace")
os.environ["DB_PATH"] = str(_TEST_HOME / "coding_agent.db")
os.environ["LANGSMITH_TRACING"] = "false"


def _cleanup_test_home() -> None:
    if _TEST_HOME.exists():
        shutil.rmtree(_TEST_HOME, ignore_errors=True)


atexit.register(_cleanup_test_home)


from fastapi.testclient import TestClient
import aiosqlite
from langchain_core.messages import AIMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import StateGraph, START, END
from pydantic import BaseModel

from app.api.main import app, _delete_checkpoint_thread
from app.api.main import graph as agent_graph
from app.agents.verifier import verifier_node
from app.config import settings
from app.db.connection import db_session
from app.db.schema import create_all_tables
from app.graph.nodes import tools_node
from app.graph.todo import (
    TodoItem,
    TodoPlanError,
    build_execution_waves,
    todo_registry,
    validate_todo_items,
)
from app.security import assess_bash_command
from app.runtime.workspace import workspace_snapshots
from app.runtime.session_workspace import SessionWorkspaceManager
from app.tools import registry
from app.tools.base import ToolRegistry, tool
from app.tools.bash import (
    BashResult,
    BashSessionManager,
    PersistentBashSession,
    bash_sessions,
    find_bash_executable,
)
from app.tools.file import get_workspace_dir
from app.tools.process_manager import tool_session


class _NoArgs(BaseModel):
    pass


class V12IntegrationTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with db_session() as db:
            create_all_tables(db)

    def setUp(self) -> None:
        workspace = get_workspace_dir()
        workspace.mkdir(parents=True, exist_ok=True)
        for path in workspace.iterdir():
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()

    def test_registry_uses_todo_and_bash_not_write_tools(self) -> None:
        names = set(registry.tools)
        self.assertIn("todo_write", names)
        self.assertIn("bash_exec", names)
        self.assertNotIn("write_file", names)
        self.assertNotIn("write_files", names)
        self.assertNotIn("apply_edit_batch", names)
        self.assertNotIn("edit_file", names)

    def test_todo_dependency_waves_and_cycle_detection(self) -> None:
        items = [
            TodoItem(id="a", title="A"),
            TodoItem(id="b", title="B"),
            TodoItem(id="c", title="C", depends_on=["a", "b"]),
        ]
        self.assertEqual(build_execution_waves(items), [["a", "b"], ["c"]])
        cyclic = [
            TodoItem(id="a", title="A", depends_on=["b"]),
            TodoItem(id="b", title="B", depends_on=["a"]),
        ]
        with self.assertRaises(TodoPlanError):
            validate_todo_items(cyclic)

    def test_risk_analysis_matches_destructive_and_blocked_commands(self) -> None:
        workspace = get_workspace_dir()
        safe = assess_bash_command("pwd && ls", workspace, workspace)
        self.assertFalse(safe.needs_approval)
        destructive = assess_bash_command("rm -rf build", workspace, workspace)
        self.assertTrue(destructive.needs_approval)
        self.assertEqual(destructive.risk_level, "critical")
        blocked = assess_bash_command("sudo rm -rf build", workspace, workspace)
        self.assertTrue(blocked.blocked)

    async def test_rejected_bash_approval_does_not_execute(self) -> None:
        marker = get_workspace_dir() / "must-not-exist.txt"
        marker.write_text("protected", encoding="utf-8")
        command = f"rm -rf '{marker.as_posix()}'"
        with patch(
            "app.tools.bash.interrupt",
            return_value={"action": "reject"},
        ):
            with tool_session("approval-reject"):
                result = await registry.execute(
                    "bash_exec",
                    json.dumps(
                        {
                            "command": command,
                            "todo_id": "modify",
                        }
                    ),
                )
        self.assertEqual(json.loads(result)["status"], "rejected")
        self.assertTrue(marker.exists())
        self.assertEqual(marker.read_text(encoding="utf-8"), "protected")

    async def test_bash_batch_writes_multiple_files_in_one_tool_call(self) -> None:
        with tool_session("batch-files"):
            result = await registry.execute(
                "bash_exec",
                json.dumps(
                    {
                        "files": [
                            {"path": "pkg/a.py", "content": "VALUE = 1\n"},
                            {
                                "path": "pkg/nested/b.py",
                                "content": "print('batch 中文')\n",
                            },
                            {"path": "README.md", "content": "# Demo"},
                        ],
                        "todo_id": "create-project",
                    }
                ),
            )
        payload = json.loads(result)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["batch_file_count"], 3)
        self.assertEqual(len(payload["files_written"]), 3)
        workspace = get_workspace_dir()
        self.assertEqual((workspace / "pkg" / "a.py").read_text(encoding="utf-8"), "VALUE = 1\n")
        self.assertEqual(
            (workspace / "pkg" / "nested" / "b.py").read_text(encoding="utf-8"),
            "print('batch 中文')\n",
        )
        self.assertEqual((workspace / "README.md").read_text(encoding="utf-8"), "# Demo\n")

    async def test_bash_batch_rejects_workspace_escape(self) -> None:
        with tool_session("batch-escape"):
            result = await registry.execute(
                "bash_exec",
                json.dumps(
                    {
                        "files": [{"path": "../escape.py", "content": "bad"}],
                        "todo_id": "unsafe",
                    }
                ),
            )
        payload = json.loads(result)
        self.assertEqual(payload["status"], "invalid_arguments")
        self.assertFalse((get_workspace_dir().parent / "escape.py").exists())

    async def test_bash_batch_snapshot_can_restore_workspace(self) -> None:
        with tool_session("snapshot-test"):
            first = json.loads(
                await registry.execute(
                    "bash_exec",
                    json.dumps(
                        {
                            "files": [{"path": "app.py", "content": "VALUE = 1\n"}],
                            "todo_id": "build",
                        }
                    ),
                )
            )
            self.assertEqual(first["status"], "completed")
            self.assertTrue(first.get("snapshot_id"))
            second = json.loads(
                await registry.execute(
                    "bash_exec",
                    json.dumps(
                        {
                            "files": [
                                {"path": "app.py", "content": "VALUE = 2\n"},
                                {"path": "created.py", "content": "NEW = True\n"},
                            ],
                            "todo_id": "build",
                        }
                    ),
                )
            )
        self.assertEqual(second["status"], "completed")
        snapshot = workspace_snapshots.get(second["snapshot_id"])
        self.assertIsNotNone(snapshot)
        restored = workspace_snapshots.restore(second["snapshot_id"])
        workspace = get_workspace_dir()
        self.assertEqual((workspace / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")
        self.assertFalse((workspace / "created.py").exists())
        self.assertIn("created.py", restored["removed_new_files"])

    async def test_completed_todo_requires_real_passed_verification(self) -> None:
        session_id = "verification-gate"
        base_item = {
            "id": "verify",
            "title": "运行验证",
            "goal": "确认命令成功",
            "acceptance_criteria": ["退出码为 0"],
            "evidence_node_ids": [1],
            "verification_commands": ["printf verified"],
        }
        with tool_session(session_id):
            planned = json.loads(
                await registry.execute(
                    "todo_write",
                    json.dumps({"reason": "plan", "items": [base_item]}),
                )
            )
            self.assertEqual(planned["status"], "updated")
            blocked = json.loads(
                await registry.execute(
                    "todo_write",
                    json.dumps(
                        {
                            "reason": "try complete before verification",
                            "items": [{**base_item, "status": "completed"}],
                        }
                    ),
                )
            )
            self.assertEqual(blocked["status"], "invalid_arguments")
            executed = json.loads(
                await registry.execute(
                    "bash_exec",
                    json.dumps(
                        {
                            "command": "printf verified",
                            "todo_id": "verify",
                        }
                    ),
                )
            )
            self.assertEqual(executed["status"], "completed")
            completed = json.loads(
                await registry.execute(
                    "todo_write",
                    json.dumps(
                        {
                            "reason": "verification passed",
                            "items": [{**base_item, "status": "completed"}],
                        }
                    ),
                )
            )
        self.assertEqual(completed["status"], "updated")
        self.assertEqual(completed["version"], 2)

    async def test_independent_verifier_executes_and_completes_todo(self) -> None:
        session_id = "independent-verifier"
        todo_registry.set(
            session_id,
            [
                TodoItem(
                    id="verify-agent",
                    title="验证多 Agent 闭环",
                    goal="执行真实验证命令",
                    acceptance_criteria=["退出码为 0"],
                    evidence_node_ids=[1],
                    verification_commands=["printf verifier-ok"],
                )
            ],
            reason="test setup",
        )
        with patch(
            "app.agents.verifier.interrupt",
            return_value={"action": "approve"},
        ):
            update = await verifier_node(
                {
                    "session_id": session_id,
                    "verification_todo_id": "verify-agent",
                    "repair_attempts": 0,
                },
                lambda _event: None,
            )
        self.assertEqual(update["verification_status"], "passed")
        self.assertEqual(todo_registry.get(session_id)[0].status, "completed")
        self.assertEqual(
            update["verification_result"]["results"][0]["status"],
            "passed",
        )
        graph_nodes = set(agent_graph.get_graph().nodes)
        self.assertIn("planner", graph_nodes)
        self.assertIn("agent", graph_nodes)
        self.assertIn("verifier", graph_nodes)
        self.assertIn("repair_planner", graph_nodes)
        self.assertIn("reviewer", graph_nodes)

    async def test_todo_revisions_persist_and_resume(self) -> None:
        session_id = "plan-revision-test"
        with tool_session(session_id):
            first = await registry.execute(
                "todo_write",
                json.dumps(
                    {
                        "reason": "initial plan",
                        "items": [
                            {
                                "id": "step-1",
                                "title": "实现模块",
                                "goal": "生成多个文件",
                                "acceptance_criteria": ["测试通过"],
                                "evidence_node_ids": [1],
                                "verification_commands": ["python -m unittest"],
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
            )
            second = await registry.execute(
                "todo_write",
                json.dumps(
                    {
                        "reason": "验证失败后调整计划",
                        "items": [
                            {
                                "id": "step-1",
                                "title": "实现模块",
                                "goal": "生成多个文件",
                                "acceptance_criteria": ["测试通过"],
                                "evidence_node_ids": [1],
                                "verification_commands": ["python -m unittest"],
                                "status": "in_progress",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
            )
        self.assertEqual(json.loads(first)["version"], 1)
        self.assertEqual(json.loads(second)["version"], 2)
        todo_registry.clear(session_id)
        resumed = todo_registry.load_latest(session_id)
        self.assertEqual(len(resumed), 1)
        self.assertEqual(resumed[0].status, "in_progress")
        with db_session() as db:
            row = db.execute(
                """
                SELECT reason, version FROM agent_plan_revisions
                WHERE session_id = ? ORDER BY version DESC LIMIT 1
                """,
                (session_id,),
            ).fetchone()
        self.assertEqual(row["reason"], "验证失败后调整计划")
        self.assertEqual(row["version"], 2)

    def test_persistent_bash_keeps_directory_and_environment(self) -> None:
        workspace = get_workspace_dir()
        session = PersistentBashSession(workspace)
        try:
            first = session.execute(
                "mkdir -p nested && cd nested && export CA_TEST_VALUE=kept",
                timeout=10,
            )
            second = session.execute(
                'printf "%s|%s" "$CA_TEST_VALUE" "$(basename "$PWD")"',
                timeout=10,
            )
        finally:
            session.close()
        self.assertEqual(first.status, "completed")
        self.assertEqual(second.stdout, "kept|nested")

    def test_retryable_tool_recovers_transient_exception(self) -> None:
        attempts = {"count": 0}

        @tool(_NoArgs, "flaky test tool", retryable=True)
        def flaky_tool() -> str:
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise OSError("temporary filesystem failure")
            return json.dumps({"status": "completed", "attempts": attempts["count"]})

        local_registry = ToolRegistry()
        local_registry.register(flaky_tool)
        result = asyncio_run(
            local_registry.execute("flaky_tool", "{}")
        )
        self.assertEqual(json.loads(result)["status"], "completed")
        self.assertEqual(attempts["count"], 3)

    async def test_todo_is_required_before_other_tools(self) -> None:
        message = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "bash_exec",
                    "args": {"command": "pwd", "todo_id": "inspect"},
                    "id": "call_plan",
                    "type": "tool_call",
                }
            ],
        )
        state = {
            "session_id": "todo-required",
            "messages": [message],
            "tool_rounds": 0,
            "todos": [],
            "recent_tool_signatures": [],
            "loop_detected": False,
        }
        update = await tools_node(state)
        self.assertEqual(update["termination_reason"], "todo_required")
        self.assertIn("TODO_REQUIRED", update["messages"][0].content)

    async def test_repeated_tool_signature_stops_at_threshold(self) -> None:
        session_id = "loop-test"
        todo_registry.set(
            session_id,
            [TodoItem(id="inspect", title="检查目录")],
        )
        previous: list[str] = []
        update: dict = {}
        recovery_count = 0
        for index in range(settings.LOOP_REPEAT_THRESHOLD + 1):
            message = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "bash_exec",
                        "args": {
                            "command": "pwd",
                            "todo_id": "inspect",
                        },
                        "id": f"call_loop_{index}",
                        "type": "tool_call",
                    }
                ],
            )
            update = await tools_node(
                {
                    "session_id": session_id,
                    "messages": [message],
                    "tool_rounds": index,
                    "todos": [{"id": "inspect", "status": "pending", "depends_on": [], "parallelizable": True}],
                    "recent_tool_signatures": previous,
                    "loop_detected": False,
                    "loop_recovery_count": recovery_count,
                }
            )
            previous = update["recent_tool_signatures"]
            recovery_count = update.get("loop_recovery_count", recovery_count)
        self.assertTrue(update["loop_detected"])
        self.assertEqual(update["termination_reason"], "loop_detected")
        self.assertIn("LOOP_DETECTED", update["messages"][0].content)

    def test_api_health_and_metrics(self) -> None:
        with TestClient(app) as client:
            health = client.get("/api/health")
            self.assertEqual(health.status_code, 200)
            payload = health.json()
            self.assertEqual(payload["version"], settings.WORKFLOW_VERSION)
            self.assertTrue(payload["bash"]["available"])
            self.assertEqual(payload["checkpoint"]["backend"], "sqlite")
            metrics = client.get("/api/metrics")
            self.assertEqual(metrics.status_code, 200)
            self.assertIn("tasks", metrics.json())

    async def test_sqlite_checkpoint_survives_new_connection(self) -> None:
        checkpoint_db = _TEST_HOME / "reopen-checkpoint.db"
        config = {"configurable": {"thread_id": "persistent-thread"}}

        async def build_and_run(connection):
            saver = AsyncSqliteSaver(connection)
            await saver.setup()
            builder = StateGraph(dict)
            builder.add_node("done", lambda state: {"value": "saved"})
            builder.add_edge(START, "done")
            builder.add_edge("done", END)
            compiled = builder.compile(checkpointer=saver)
            return compiled, saver

        connection = await aiosqlite.connect(str(checkpoint_db))
        graph, saver = await build_and_run(connection)
        await graph.ainvoke({"value": "initial"}, config=config)
        await connection.close()

        connection = await aiosqlite.connect(str(checkpoint_db))
        try:
            graph, saver = await build_and_run(connection)
            snapshot = await graph.aget_state(config)
            self.assertEqual(snapshot.values.get("value"), "saved")
        finally:
            await connection.close()

    async def test_different_sessions_can_execute_bash_concurrently(self) -> None:
        manager = BashSessionManager()
        barrier = threading.Barrier(2, timeout=2.0)

        class ConcurrentSession:
            alive = True
            last_used = 10**20

            def execute(self, command, timeout):
                barrier.wait()
                return BashResult(
                    status="completed",
                    exit_code=0,
                    cwd=str(get_workspace_dir()),
                    stdout=command,
                    stderr="",
                    duration_ms=1,
                )

            def close(self):
                self.alive = False

        manager._sessions["concurrent-a"] = ConcurrentSession()
        manager._sessions["concurrent-b"] = ConcurrentSession()
        results = await asyncio.gather(
            asyncio.to_thread(
                manager.execute,
                session_id="concurrent-a",
                command="A",
                workspace=get_workspace_dir(),
                parallel=False,
                timeout=5,
            ),
            asyncio.to_thread(
                manager.execute,
                session_id="concurrent-b",
                command="B",
                workspace=get_workspace_dir(),
                parallel=False,
                timeout=5,
            ),
        )
        self.assertEqual([result.stdout for result in results], ["A", "B"])

    def test_git_worktree_isolation_per_session(self) -> None:
        import subprocess

        base = _TEST_HOME / "worktree-base"
        base.mkdir()
        git = lambda *args: subprocess.run(
            ["git", "-C", str(base), *args],
            capture_output=True,
            text=True,
            check=True,
        )
        subprocess.run(["git", "-C", str(base), "init"], capture_output=True, check=True)
        (base / "shared.py").write_text("VALUE = 'base'\n", encoding="utf-8")
        git("add", "shared.py")
        git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "base")
        manager = SessionWorkspaceManager(app_home=_TEST_HOME / "isolated-home")
        old_workspace = settings.WORKSPACE_PATH
        settings.WORKSPACE_PATH = str(base)
        try:
            first = manager.ensure("session-a")
            second = manager.ensure("session-b")
            self.assertNotEqual(first.worktree_path, second.worktree_path)
            self.assertNotEqual(first.branch_name, second.branch_name)
            (Path(first.worktree_path) / "shared.py").write_text(
                "VALUE = 'session-a'\n",
                encoding="utf-8",
            )
            self.assertEqual(
                (Path(second.worktree_path) / "shared.py").read_text(encoding="utf-8"),
                "VALUE = 'base'\n",
            )
            self.assertEqual(
                (base / "shared.py").read_text(encoding="utf-8"),
                "VALUE = 'base'\n",
            )
            manager.cleanup("session-a")
            manager.cleanup("session-b")
        finally:
            settings.WORKSPACE_PATH = old_workspace

    async def test_empty_workspace_creates_valid_session_baseline(self) -> None:
        base = _TEST_HOME / "empty-workspace"
        base.mkdir(exist_ok=True)
        manager = SessionWorkspaceManager(app_home=_TEST_HOME / "empty-isolated-home")
        old_workspace = settings.WORKSPACE_PATH
        settings.WORKSPACE_PATH = str(base)
        try:
            workspace = manager.ensure("empty-session")
            self.assertTrue(Path(workspace.worktree_path, ".git").exists())
            self.assertTrue(workspace.base_revision)
            self.assertTrue(
                Path(workspace.worktree_path, ".coding-agent-session-baseline").is_file()
            )
            manager.cleanup("empty-session")
        finally:
            settings.WORKSPACE_PATH = old_workspace

    async def test_lifespan_uses_async_checkpoint_and_thread_deletion(self) -> None:
        import app.api.main as main_module

        async with app.router.lifespan_context(app):
            self.assertIsInstance(main_module.memory, AsyncSqliteSaver)
            self.assertIs(main_module.graph.checkpointer, main_module.memory)
            await _delete_checkpoint_thread("thread-that-does-not-exist")


def asyncio_run(coroutine):
    import asyncio

    return asyncio.run(coroutine)


if __name__ == "__main__":
    unittest.main(verbosity=2)
