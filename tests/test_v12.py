from __future__ import annotations

import atexit
import asyncio
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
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
from app.config import settings, upgrade_legacy_round_limits
from app.db.checkpoint_migration import migrate_legacy_checkpoints
from app.db.connection import db_session
from app.db.schema import create_all_tables
from app.graph.edges import route_after_agent
from app.graph.nodes import tools_node
from app.graph.todo import (
    TodoItem,
    TodoPlanError,
    build_execution_waves,
    todo_registry,
    validate_todo_items,
)
from app.llm.budget import (
    BudgetExceededError,
    enforce_budget,
    get_budget_snapshot,
)
from app.security import assess_bash_command, requires_manual_approval
from app.runtime.workspace import workspace_snapshots
from app.runtime.session_workspace import SessionWorkspaceManager
from app.tools import registry
from app.tools.base import ToolRegistry, tool
from app.tools.bash import (
    BashResult,
    BashSessionManager,
    PersistentBashSession,
    _approve_if_needed,
    _workspace_changed_file_snapshot,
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

    def test_legacy_env_round_default_is_upgraded_once(self) -> None:
        legacy = _TEST_HOME / "legacy-rounds.env"
        legacy.write_text(
            "LLM_MODEL=test-model\nAGENT_MAX_ROUNDS=32\n",
            encoding="utf-8",
        )
        self.assertTrue(upgrade_legacy_round_limits(legacy))
        content = legacy.read_text(encoding="utf-8")
        self.assertIn("AGENT_MAX_ROUNDS=64", content)
        self.assertIn("AGENT_MAX_TOTAL_ROUNDS=128", content)
        self.assertFalse(upgrade_legacy_round_limits(legacy))

        custom = _TEST_HOME / "custom-rounds.env"
        custom.write_text("AGENT_MAX_ROUNDS=40\n", encoding="utf-8")
        self.assertFalse(upgrade_legacy_round_limits(custom))
        self.assertIn("AGENT_MAX_ROUNDS=40", custom.read_text(encoding="utf-8"))

    def test_total_tool_round_cap_is_independent_from_effective_rounds(self) -> None:
        message = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "bash_exec",
                    "args": {"command": "pwd", "todo_id": "inspect"},
                    "id": "call_cap",
                    "type": "tool_call",
                }
            ],
        )
        with patch.object(settings, "AGENT_MAX_ROUNDS", 64), patch.object(
            settings, "AGENT_MAX_TOTAL_ROUNDS", 128
        ):
            self.assertEqual(
                route_after_agent(
                    {
                        "messages": [message],
                        "tool_rounds": 63,
                        "total_tool_rounds": 127,
                    }
                ),
                "tools",
            )
            self.assertEqual(
                route_after_agent(
                    {
                        "messages": [message],
                        "tool_rounds": 0,
                        "total_tool_rounds": 128,
                    }
                ),
                "limit",
            )
            self.assertEqual(
                route_after_agent(
                    {
                        "messages": [message],
                        "tool_rounds": 64,
                        "total_tool_rounds": 10,
                    }
                ),
                "limit",
            )

    async def test_bash_exec_invalid_parameters_are_rejected_before_execution(self) -> None:
        result = await registry.execute("bash_exec", "{}")
        payload = json.loads(result)
        self.assertEqual(payload["status"], "invalid_arguments")
        self.assertEqual(payload["error_code"], "INVALID_ARGUMENT")
        self.assertFalse(payload["retryable"])

    async def test_runtime_error_result_is_recorded_as_tool_failure(self) -> None:
        @tool(_NoArgs, "runtime failure probe")
        def runtime_failure_probe() -> str:
            return json.dumps(
                {
                    "status": "runtime_error",
                    "exit_code": 7,
                    "message": "command returned non-zero",
                }
            )

        local_registry = ToolRegistry()
        local_registry.register(runtime_failure_probe)
        with db_session() as db:
            db.execute(
                "DELETE FROM tool_call_events WHERE tool_name = 'runtime_failure_probe'"
            )
        try:
            result = await local_registry.execute("runtime_failure_probe", "{}")
            self.assertEqual(json.loads(result)["status"], "runtime_error")
            with db_session() as db:
                row = db.execute(
                    """
                    SELECT status, error_code
                    FROM tool_call_events
                    WHERE tool_name = 'runtime_failure_probe'
                    ORDER BY id DESC LIMIT 1
                    """
                ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], "error")
            self.assertEqual(row["error_code"], "RUNTIME_ERROR")
        finally:
            with db_session() as db:
                db.execute(
                    "DELETE FROM tool_call_events WHERE tool_name = 'runtime_failure_probe'"
                )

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

    def test_permission_modes_control_which_operations_need_manual_approval(self) -> None:
        workspace = get_workspace_dir()
        project_test = assess_bash_command("python -m unittest", workspace, workspace)
        self.assertTrue(project_test.needs_approval)
        self.assertTrue(requires_manual_approval(project_test, "strict"))
        self.assertFalse(requires_manual_approval(project_test, "workspace"))
        self.assertFalse(requires_manual_approval(project_test, "full"))

        network = assess_bash_command("curl https://example.com/file", workspace, workspace)
        self.assertTrue(requires_manual_approval(network, "workspace"))
        self.assertFalse(requires_manual_approval(network, "full"))

        destructive = assess_bash_command("rm -rf build", workspace, workspace)
        self.assertTrue(requires_manual_approval(destructive, "workspace"))
        self.assertFalse(requires_manual_approval(destructive, "full"))

        temp_cleanup = assess_bash_command(
            'tmp=$(mktemp -d); python -m unittest > "$tmp/out.txt"; rm -rf "$tmp"',
            workspace,
            workspace,
        )
        self.assertTrue(requires_manual_approval(temp_cleanup, "strict"))
        self.assertFalse(requires_manual_approval(temp_cleanup, "workspace"))

        dangerous_mix = assess_bash_command(
            'tmp=$(mktemp -d); rm -rf build; rm -rf "$tmp"',
            workspace,
            workspace,
        )
        self.assertTrue(requires_manual_approval(dangerous_mix, "workspace"))

        blocked = assess_bash_command("sudo rm -rf build", workspace, workspace)
        self.assertTrue(blocked.blocked)
        self.assertFalse(requires_manual_approval(blocked, "full"))

    async def test_workspace_permission_mode_auto_approves_project_execution(self) -> None:
        workspace = get_workspace_dir()
        assessment = assess_bash_command("python -m unittest", workspace, workspace)
        old_mode = settings.PERMISSION_MODE
        settings.PERMISSION_MODE = "workspace"
        try:
            allowed, decision = await _approve_if_needed(assessment)
        finally:
            settings.PERMISSION_MODE = old_mode
        self.assertTrue(allowed)
        self.assertEqual(decision, "automatic_policy:workspace")

    def test_session_tokens_are_tracked_without_session_token_limit(self) -> None:
        session_id = "token-budget-removed"
        with db_session() as db:
            db.execute("DELETE FROM llm_calls WHERE session_id = ?", (session_id,))
            db.execute(
                """
                INSERT INTO llm_calls
                    (session_id, call_type, model, input_tokens, output_tokens, cost_usd)
                VALUES (?, 'main', 'test-model', 1500000, 500000, 0)
                """,
                (session_id,),
            )
        self.assertFalse(hasattr(settings, "LLM_SESSION_TOKEN_BUDGET"))
        snapshot = get_budget_snapshot(session_id)
        self.assertEqual(snapshot.session_tokens, 2_000_000)
        enforce_budget(session_id)

        old_daily_budget = settings.LLM_DAILY_COST_BUDGET_USD
        settings.LLM_DAILY_COST_BUDGET_USD = 1.0
        try:
            with db_session() as db:
                db.execute(
                    """
                    INSERT INTO llm_calls
                        (session_id, call_type, model, input_tokens,
                         output_tokens, cost_usd)
                    VALUES (?, 'main', 'test-model', 100, 100, 100.0)
                    """,
                    (session_id,),
                )
            with self.assertRaises(BudgetExceededError) as raised:
                enforce_budget(session_id)
            self.assertIn("今日模型成本预算已用尽", str(raised.exception))
        finally:
            settings.LLM_DAILY_COST_BUDGET_USD = old_daily_budget
            with db_session() as db:
                db.execute("DELETE FROM llm_calls WHERE session_id = ?", (session_id,))

    def test_settings_permission_mode_hot_updates(self) -> None:
        old_mode = settings.PERMISSION_MODE
        try:
            with TestClient(app) as client:
                response = client.post(
                    "/api/settings",
                    json={"permission_mode": "workspace"},
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(settings.PERMISSION_MODE, "workspace")
                self.assertEqual(
                    client.get("/api/settings").json()["PERMISSION_MODE"],
                    "workspace",
                )
        finally:
            settings.PERMISSION_MODE = old_mode
            with TestClient(app) as client:
                client.post(
                    "/api/settings",
                    json={"permission_mode": old_mode},
                )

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

    async def test_completed_todo_routes_to_independent_verification(self) -> None:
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
            pending = json.loads(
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
            self.assertEqual(pending["status"], "verification_required")
            self.assertEqual(pending["error_code"], "VERIFICATION_REQUIRED")
            self.assertEqual(pending["verification_todo_id"], "verify")
            self.assertEqual(pending["items"][0]["status"], "in_progress")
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
        self.assertEqual(completed["version"], 3)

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

    async def test_verifier_auto_approves_workspace_tests_in_workspace_mode(self) -> None:
        session_id = "verifier-workspace-policy"
        todo_registry.set(
            session_id,
            [
                TodoItem(
                    id="verify-auto",
                    title="工作区信任模式自动验证",
                    goal="执行工作区测试命令",
                    acceptance_criteria=["退出码为 0"],
                    evidence_node_ids=[1],
                    verification_commands=["python -m unittest"],
                    status="in_progress",
                )
            ],
            reason="test setup",
        )
        fake_result = BashResult(
            status="completed",
            exit_code=0,
            cwd=str(get_workspace_dir()),
            stdout="ok",
            stderr="",
            duration_ms=1,
        )
        old_mode = settings.PERMISSION_MODE
        settings.PERMISSION_MODE = "workspace"
        try:
            with patch(
                "app.agents.verifier.interrupt",
                side_effect=AssertionError("workspace 模式不应请求人工审批"),
            ), patch.object(bash_sessions, "execute", return_value=fake_result):
                update = await verifier_node(
                    {
                        "session_id": session_id,
                        "verification_todo_id": "verify-auto",
                        "repair_attempts": 0,
                    },
                    lambda _event: None,
                )
        finally:
            settings.PERMISSION_MODE = old_mode
        self.assertEqual(update["verification_status"], "passed")
        self.assertEqual(todo_registry.get(session_id)[0].status, "completed")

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

    def test_persistent_bash_uses_backend_python_runtime(self) -> None:
        import sys

        workspace = get_workspace_dir()
        session = PersistentBashSession(workspace)
        try:
            result = session.execute(
                'python -c "import sys; print(sys.executable)"',
                timeout=10,
            )
        finally:
            session.close()
        self.assertEqual(result.status, "completed", result.stderr)
        self.assertEqual(
            Path(result.stdout.strip()).resolve(),
            Path(sys.executable).resolve(),
        )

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

    async def test_tool_round_counting_excludes_bookkeeping_and_preblocked_rounds(self) -> None:
        session_id = "round-counting-test"
        todo_registry.clear(session_id)
        todo_message = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "todo_write",
                    "args": {
                        "reason": "initial",
                        "items": [
                            {
                                "id": "work",
                                "title": "执行任务",
                                "goal": "验证轮次统计",
                                "acceptance_criteria": ["完成"],
                                "evidence_node_ids": [1],
                                "verification_commands": ["printf ok"],
                            }
                        ],
                    },
                    "id": "call_todo_count",
                    "type": "tool_call",
                }
            ],
        )
        todo_update = await tools_node(
            {
                "session_id": session_id,
                "messages": [todo_message],
                "tool_rounds": 0,
                "total_tool_rounds": 0,
                "todos": [],
                "recent_tool_signatures": [],
                "loop_detected": False,
                "loop_recovery_count": 0,
            }
        )
        self.assertEqual(todo_update["tool_rounds"], 0)
        self.assertEqual(todo_update["total_tool_rounds"], 1)
        self.assertEqual(todo_update["todos"][0]["id"], "work")

        blocked_message = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "bash_exec",
                    "args": {"command": "printf blocked", "todo_id": "later"},
                    "id": "call_blocked_count",
                    "type": "tool_call",
                }
            ],
        )
        blocked_update = await tools_node(
            {
                "session_id": session_id,
                "messages": [blocked_message],
                "tool_rounds": 0,
                "total_tool_rounds": 1,
                "todos": [
                    {"id": "work", "status": "pending", "depends_on": []},
                    {"id": "later", "status": "pending", "depends_on": ["work"]},
                ],
                "recent_tool_signatures": [],
                "loop_detected": False,
                "loop_recovery_count": 0,
            }
        )
        self.assertEqual(blocked_update["tool_rounds"], 0)
        self.assertEqual(blocked_update["total_tool_rounds"], 2)
        self.assertIn(
            "TODO_DEPENDENCY_NOT_READY",
            blocked_update["messages"][0].content,
        )

        work_message = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "bash_exec",
                    "args": {"command": "printf round-ok", "todo_id": "work"},
                    "id": "call_work_count",
                    "type": "tool_call",
                }
            ],
        )
        work_update = await tools_node(
            {
                "session_id": session_id,
                "messages": [work_message],
                "tool_rounds": 0,
                "total_tool_rounds": 2,
                "todos": [
                    {"id": "work", "status": "pending", "depends_on": [], "parallelizable": True}
                ],
                "recent_tool_signatures": [],
                "loop_detected": False,
                "loop_recovery_count": 0,
            }
        )
        self.assertEqual(work_update["tool_rounds"], 1)
        self.assertEqual(work_update["total_tool_rounds"], 3)
        self.assertEqual(
            work_update["messages"][0].artifact["arguments"]["command"],
            "printf round-ok",
        )
        self.assertEqual(
            json.loads(work_update["messages"][0].content)["status"],
            "completed",
        )

    async def test_loop_detection_allows_retesting_after_an_edit(self) -> None:
        session_id = "loop-interleaved-edit-test"
        todo_registry.set(
            session_id,
            [TodoItem(id="inspect", title="迭代修复并重跑测试")],
            reason="test setup",
        )
        previous_signatures: list[str] = []
        work_rounds = 0
        total_rounds = 0
        for index, command in enumerate(
            ("printf test", "printf edit", "printf test", "printf edit", "printf test")
        ):
            message = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "bash_exec",
                        "args": {"command": command, "todo_id": "inspect"},
                        "id": f"call_retry_{index}",
                        "type": "tool_call",
                    }
                ],
            )
            update = await tools_node(
                {
                    "session_id": session_id,
                    "messages": [message],
                    "tool_rounds": work_rounds,
                    "total_tool_rounds": total_rounds,
                    "todos": [
                        {
                            "id": "inspect",
                            "status": "pending",
                            "depends_on": [],
                            "parallelizable": True,
                        }
                    ],
                    "recent_tool_signatures": previous_signatures,
                    "loop_detected": False,
                    "loop_recovery_count": 0,
                }
            )
            self.assertFalse(update.get("loop_detected", False))
            self.assertNotEqual(update.get("termination_reason"), "loop_detected")
            payload = json.loads(update["messages"][0].content)
            self.assertEqual(payload["status"], "completed")
            previous_signatures = update["recent_tool_signatures"]
            work_rounds = update["tool_rounds"]
            total_rounds = update["total_tool_rounds"]
        self.assertEqual(work_rounds, 5)

    async def test_no_progress_guard_pauses_repeated_probing(self) -> None:
        from app.graph.edges import route_after_tools
        from app.graph.nodes import tool_limit

        session_id = "no-progress-probe-test"
        todo_registry.set(
            session_id,
            [TodoItem(id="inspect", title="检查项目")],
            reason="test setup",
        )
        previous_signatures: list[str] = []
        work_rounds = 0
        total_rounds = 0
        no_progress = 0
        state: dict = {}
        with patch.object(settings, "MAX_NO_PROGRESS_ROUNDS", 2):
            for index, command in enumerate(("printf probe-a", "printf probe-b")):
                message = AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "bash_exec",
                            "args": {"command": command, "todo_id": "inspect"},
                            "id": f"call_probe_{index}",
                            "type": "tool_call",
                        }
                    ],
                )
                update = await tools_node(
                    {
                        "session_id": session_id,
                        "messages": [message],
                        "tool_rounds": work_rounds,
                        "total_tool_rounds": total_rounds,
                        "no_progress_rounds": no_progress,
                        "todos": [
                            {
                                "id": "inspect",
                                "status": "pending",
                                "depends_on": [],
                                "parallelizable": True,
                            }
                        ],
                        "recent_tool_signatures": previous_signatures,
                        "loop_detected": False,
                        "loop_recovery_count": 0,
                    }
                )
                previous_signatures = update["recent_tool_signatures"]
                work_rounds = update["tool_rounds"]
                total_rounds = update["total_tool_rounds"]
                no_progress = update["no_progress_rounds"]
                state = update
            self.assertEqual(no_progress, 2)
            self.assertEqual(update["termination_reason"], "no_progress")
            self.assertEqual(route_after_tools(update), "limit")
            events = []
            await tool_limit(update, events.append)
            self.assertIn("没有文件修改", events[-1]["content"])

    async def test_todo_completion_request_auto_routes_to_verifier(self) -> None:
        from app.graph.edges import route_after_tools

        session_id = "todo-auto-verify-route"
        item = {
            "id": "verify-auto",
            "title": "实现并验证模块",
            "goal": "完成模块",
            "acceptance_criteria": ["导入成功"],
            "evidence_node_ids": [1],
            "verification_commands": ["printf auto-verify-ok"],
            "status": "pending",
            "depends_on": [],
            "parallelizable": True,
        }
        message = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "todo_write",
                    "args": {
                        "reason": "尝试完成",
                        "items": [{**item, "status": "completed"}],
                    },
                    "id": "call_auto_verify",
                    "type": "tool_call",
                }
            ],
        )
        update = await tools_node(
            {
                "session_id": session_id,
                "messages": [message],
                "tool_rounds": 0,
                "total_tool_rounds": 0,
                "no_progress_rounds": 0,
                "todos": [item],
                "recent_tool_signatures": [],
                "loop_detected": False,
                "loop_recovery_count": 0,
            }
        )
        payload = json.loads(update["messages"][0].content)
        self.assertEqual(payload["status"], "verification_required")
        self.assertEqual(payload["verification_todo_id"], "verify-auto")
        self.assertEqual(update["todos"][0]["status"], "in_progress")
        self.assertEqual(update["verification_todo_id"], "verify-auto")
        self.assertEqual(route_after_tools(update), "verify")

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
            self.assertEqual(payload["permission_mode"], settings.PERMISSION_MODE)
            self.assertTrue(payload["bash"]["available"])
            self.assertEqual(payload["checkpoint"]["backend"], "sqlite")
            self.assertTrue(payload["checkpoint"]["dedicated"])
            metrics = client.get("/api/metrics")
            self.assertEqual(metrics.status_code, 200)
            self.assertIn("tasks", metrics.json())

    def test_legacy_checkpoints_migrate_once_to_dedicated_database(self) -> None:
        root = _TEST_HOME / "legacy-checkpoint-migration"
        root.mkdir(exist_ok=True)
        legacy_db = root / "legacy.db"
        checkpoint_db = root / "checkpoints.db"

        source = sqlite3.connect(legacy_db)
        try:
            source.executescript(
                """
                CREATE TABLE checkpoints (
                    thread_id TEXT NOT NULL,
                    checkpoint_ns TEXT NOT NULL DEFAULT '',
                    checkpoint_id TEXT NOT NULL,
                    parent_checkpoint_id TEXT,
                    type TEXT,
                    checkpoint BLOB,
                    metadata BLOB,
                    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
                );
                CREATE TABLE writes (
                    thread_id TEXT NOT NULL,
                    checkpoint_ns TEXT NOT NULL DEFAULT '',
                    checkpoint_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    idx INTEGER NOT NULL,
                    channel TEXT NOT NULL,
                    type TEXT,
                    value BLOB,
                    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
                );
                """
            )
            source.execute(
                """
                INSERT INTO checkpoints
                    (thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id,
                     type, checkpoint, metadata)
                VALUES ('legacy-thread', '', 'cp-1', NULL, 'json', ?, ?)
                """,
                (b'{"value":1}', b'{"source":"test"}'),
            )
            source.execute(
                """
                INSERT INTO writes
                    (thread_id, checkpoint_ns, checkpoint_id, task_id, idx,
                     channel, type, value)
                VALUES ('legacy-thread', '', 'cp-1', 'task-1', 0, 'value', 'json', ?)
                """,
                (b'{"pending":true}',),
            )
            source.commit()
        finally:
            source.close()

        first = migrate_legacy_checkpoints(legacy_db, checkpoint_db)
        self.assertEqual(first.copied_checkpoints, 1)
        self.assertEqual(first.copied_writes, 1)

        target = sqlite3.connect(checkpoint_db)
        try:
            write_columns = {
                row[1] for row in target.execute("PRAGMA table_info(writes)").fetchall()
            }
            self.assertIn("task_path", write_columns)
            self.assertEqual(
                target.execute(
                    """
                    SELECT thread_id, checkpoint_id, task_id, task_path
                    FROM writes
                    """
                ).fetchone(),
                ("legacy-thread", "cp-1", "task-1", ""),
            )
            target.execute("DELETE FROM checkpoints")
            target.execute("DELETE FROM writes")
            target.commit()
        finally:
            target.close()

        second = migrate_legacy_checkpoints(legacy_db, checkpoint_db)
        self.assertEqual(second.copied_checkpoints, 0)
        self.assertEqual(second.copied_writes, 0)
        self.assertEqual(second.skipped_reason, "already_migrated")

        target = sqlite3.connect(checkpoint_db)
        try:
            self.assertEqual(
                target.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0],
                0,
            )
            self.assertEqual(
                target.execute("SELECT COUNT(*) FROM writes").fetchone()[0],
                0,
            )
        finally:
            target.close()

    async def test_checkpoint_write_lock_does_not_block_business_database(self) -> None:
        import app.api.main as main_module

        self.assertNotEqual(
            main_module.checkpoint_path.resolve(),
            main_module.business_db_path.resolve(),
        )
        async with app.router.lifespan_context(app):
            connection = main_module.checkpoint_connection
            self.assertIsNotNone(connection)
            await connection.execute("BEGIN IMMEDIATE")
            await connection.execute(
                """
                INSERT OR REPLACE INTO checkpoints
                    (thread_id, checkpoint_ns, checkpoint_id)
                VALUES ('lock-regression', '', 'cp-1')
                """
            )
            try:
                started = time.monotonic()
                with db_session() as db:
                    db.execute(
                        """
                        INSERT OR REPLACE INTO sessions (id, title)
                        VALUES ('checkpoint-isolation-test', '隔离回归测试')
                        """
                    )
                elapsed = time.monotonic() - started
                self.assertLess(
                    elapsed,
                    1.0,
                    "Checkpoint 写事务不应阻塞业务数据库写入",
                )
            finally:
                await connection.rollback()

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

    def test_workspace_change_snapshot_tracks_edited_files(self) -> None:
        import subprocess

        repo = _TEST_HOME / "change-snapshot-repo"
        if repo.exists():
            shutil.rmtree(repo)
        repo.mkdir()
        git = lambda *args: subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=True,
        )
        subprocess.run(["git", "-C", str(repo), "init"], capture_output=True, check=True)
        (repo / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
        git("add", "a.py")
        git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "base")
        (repo / "a.py").write_text("VALUE = 2\n", encoding="utf-8")
        (repo / "tests").mkdir()
        (repo / "tests" / "test_new.py").write_text("def test_ok(): pass\n", encoding="utf-8")
        snapshot = _workspace_changed_file_snapshot(repo)
        self.assertIn("a.py", snapshot)
        self.assertIn("tests/test_new.py", snapshot)

    def test_session_worktree_applies_changes_and_preserves_conflicts(self) -> None:
        base = _TEST_HOME / "apply-workspace-base"
        if base.exists():
            shutil.rmtree(base)
        base.mkdir()
        (base / "shared.txt").write_text("base\n", encoding="utf-8")
        old_workspace = settings.WORKSPACE_PATH
        settings.WORKSPACE_PATH = str(base)
        manager = SessionWorkspaceManager(app_home=_TEST_HOME / "apply-manager-home")
        try:
            workspace = manager.ensure("apply-policy-session")
            worktree = Path(workspace.worktree_path)
            (worktree / "shared.txt").write_text("session\n", encoding="utf-8")
            (worktree / "docflow.py").write_text("VALUE = 1\n", encoding="utf-8")

            applied = manager.apply("apply-policy-session")
            self.assertEqual(applied["status"], "applied")
            self.assertEqual(
                set(applied["applied_files"]),
                {"docflow.py", "shared.txt"},
            )
            self.assertEqual(
                (base / "shared.txt").read_text(encoding="utf-8"),
                "session\n",
            )
            self.assertEqual(
                (base / "docflow.py").read_text(encoding="utf-8"),
                "VALUE = 1\n",
            )
            self.assertEqual(
                manager.apply("apply-policy-session")["status"],
                "no_changes",
            )

            (worktree / "shared.txt").write_text("session-2\n", encoding="utf-8")
            (worktree / "new_module.py").write_text("NEW = True\n", encoding="utf-8")
            (base / "shared.txt").write_text("external\n", encoding="utf-8")
            conflicted = manager.apply("apply-policy-session")
            self.assertEqual(conflicted["status"], "partial")
            self.assertEqual(conflicted["conflicts"], ["shared.txt"])
            self.assertEqual(
                (base / "shared.txt").read_text(encoding="utf-8"),
                "external\n",
            )
            self.assertTrue((base / "new_module.py").is_file())
            manager.cleanup("apply-policy-session")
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
            self.assertNotEqual(
                main_module.checkpoint_path.resolve(),
                main_module.business_db_path.resolve(),
            )
            await _delete_checkpoint_thread("thread-that-does-not-exist")


def asyncio_run(coroutine):
    import asyncio

    return asyncio.run(coroutine)


if __name__ == "__main__":
    unittest.main(verbosity=2)
