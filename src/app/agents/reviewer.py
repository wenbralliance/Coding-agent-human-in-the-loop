from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path

from langchain_core.messages import SystemMessage
from langgraph.types import StreamWriter

from app.config import settings
from app.graph.state import AgentState
from app.llm.client import chat_async
from app.tools.file import get_workspace_dir


logger = logging.getLogger(__name__)


def review_enabled(workflow_version: str) -> bool:
    if not settings.REVIEW_AGENT_ENABLED:
        return False
    if not settings.REVIEW_ONLY_IN_CANARY:
        return True
    canary = settings.CANARY_VERSION.strip()
    return bool(canary and workflow_version == canary)


def _workspace_diff(root: Path, limit: int = 24_000) -> str:
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "diff",
                "--no-ext-diff",
                "--unified=3",
                "HEAD",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout[-limit:]


def deterministic_security_findings(diff: str) -> list[dict]:
    findings: list[dict] = []
    rules = [
        ("dangerous_eval", "高危", re.compile(r"\b(?:eval|exec)\s*\(")),
        ("shell_injection", "高危", re.compile(r"shell\s*=\s*True")),
        ("os_system", "高危", re.compile(r"\bos\.system\s*\(")),
        ("hardcoded_secret", "高危", re.compile(r"(?:api[_-]?key|password)\s*=\s*['\"][^'\"]{8,}", re.I)),
    ]
    for code, severity, pattern in rules:
        if pattern.search(diff):
            findings.append(
                {
                    "code": code,
                    "severity": severity,
                    "message": "Reviewer 静态规则检测到高风险写法",
                }
            )
    return findings


async def reviewer_node(state: AgentState, writer: StreamWriter) -> dict:
    """Read-only final reviewer; enabled as a real canary behavior."""
    version = str(state.get("workflow_version") or "")
    if not review_enabled(version):
        return {"review_status": "approved", "review_findings": []}
    workspace = get_workspace_dir().resolve()
    diff = _workspace_diff(workspace)
    if not diff.strip():
        return {"review_status": "approved", "review_findings": []}
    findings = deterministic_security_findings(diff)
    approval = {"approved": not findings, "findings": findings}
    if not findings:
        prompt = f"""你是只读 Reviewer Agent。审查以下代码变更，只输出 JSON：
{{"approved":true或false,"findings":[{{"severity":"高|中|低","message":"..."}}]}}
只检查功能回归、安全边界、错误处理和验证缺口，不修改代码。

Verifier 结果：
{json.dumps(state.get("verification_result") or {}, ensure_ascii=False)}

代码变更：
{diff}
"""
        try:
            response = await chat_async(
                [{"role": "user", "content": prompt}],
                session_id=state["session_id"],
                call_type="review_agent",
            )
            raw = response.get("content", "").strip()
            if raw.startswith("```"):
                raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
            parsed = json.loads(raw)
            approval = {
                "approved": bool(parsed.get("approved")),
                "findings": parsed.get("findings") or [],
            }
        except Exception as exc:
            logger.warning("Reviewer LLM 失败，保留确定性安全检查结果: %s", exc)
            writer(
                {
                    "type": "warning",
                    "content": "Reviewer 模型不可用，已使用确定性安全审查。",
                }
            )
    attempts = int(state.get("review_attempts", 0)) + 1
    if approval["approved"]:
        return {
            "review_status": "approved",
            "review_attempts": attempts,
            "review_findings": [],
        }
    return {
        "messages": [
            SystemMessage(
                content="[Reviewer Agent] 审查未通过："
                + json.dumps(approval["findings"], ensure_ascii=False)
            )
        ],
        "review_status": "changes_requested",
        "review_attempts": attempts,
        "review_findings": approval["findings"],
    }
