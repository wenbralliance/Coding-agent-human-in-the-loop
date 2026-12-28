import os
import sys
from pathlib import Path
from pydantic import field_validator, model_validator, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.template import ENV_TEMPLATE


# 开发时读项目根，打包后读用户数据目录
_configured_home = os.environ.get("CODING_AGENT_HOME")
if _configured_home:
    APP_HOME = Path(_configured_home).expanduser().resolve()
elif getattr(sys, "frozen", False):
    APP_HOME = Path.home() / ".coding-agent"
else:
    APP_HOME = Path(__file__).resolve().parents[2]

APP_HOME.mkdir(parents=True, exist_ok=True)
ENV_PATH = APP_HOME / ".env"
if not ENV_PATH.exists():
    ENV_PATH.write_text(ENV_TEMPLATE, encoding="utf-8")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ENV_PATH),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ========== LLM ==========
    LLM_PROVIDER: str = "deepseek"
    LLM_API_KEY: str = ""
    LLM_BASE_URL: str = "https://api.deepseek.com"
    LLM_MODEL: str = "deepseek-chat"
    LLM_TEMPERATURE: float = 0.7
    LLM_MAX_TOKENS: int = 8192
    LLM_MAX_RETRIES: int = 3
    LLM_RETRY_BACKOFF: float = 1.0
    LLM_TIMEOUT: int = 60
    LLM_FALLBACK_MODEL: str = ""
    LLM_DAILY_COST_BUDGET_USD: float = 5.0
    LLM_BUDGET_DEGRADE_RATIO: float = 0.8
    LLM_INPUT_COST_PER_MILLION: float = 0.0
    LLM_OUTPUT_COST_PER_MILLION: float = 0.0
    LLM_CACHED_INPUT_COST_PER_MILLION: float = 0.0

    # ========== LangSmith ==========
    LANGSMITH_TRACING: bool = False
    LANGSMITH_API_KEY: str = ""
    LANGSMITH_PROJECT: str = "coding-agent"
    LANGSMITH_ENDPOINT: str = "https://api.smith.langchain.com"

    # ========== Embedding ==========
    EMBEDDING_API_KEY: str = ""
    EMBEDDING_BASE_URL: str = "https://dashscope.aliyuncs.com/api/v1"
    EMBEDDING_MODEL: str = "text-embedding-v3"
    EMBEDDING_DIM: int = 1024
    EMBEDDING_MAX_RETRIES: int = 3
    EMBEDDING_TIMEOUT: int = 30

    # ========== 其他配置（都有默认值） ==========
    DB_PATH: str = "data/coding_agent.db"
    CHECKPOINT_DB_PATH: str = "data/checkpoints.db"
    WORKSPACE_PATH: str = "workspace"
    PERMISSION_MODE: str = "strict"
    SANDBOX_MODE: str = "subprocess"
    SANDBOX_TIMEOUT: int = 10
    GUI_STARTUP_GRACE: float = 2.0
    TOOL_OUTPUT_MAX_CHARS: int = 6000
    TOOL_MAX_RETRIES: int = 2
    BASH_EXECUTABLE: str = ""
    BASH_TIMEOUT: int = 60
    BASH_OUTPUT_MAX_BYTES: int = 32_000
    BASH_BATCH_MAX_FILES: int = 40
    BASH_BATCH_MAX_CHARS: int = 200_000
    BASH_SESSION_IDLE_SECONDS: int = 600
    MAX_BASH_SESSIONS: int = 4
    MAX_PARALLEL_TOOLS: int = 4
    MAX_CONCURRENT_TASKS: int = 4
    TASK_QUEUE_TIMEOUT: float = 10.0
    LOOP_REPEAT_THRESHOLD: int = 3
    AGENT_MAX_ROUNDS: int = 64
    AGENT_MAX_TOTAL_ROUNDS: int = 128
    MAX_NO_PROGRESS_ROUNDS: int = 12
    MULTI_AGENT_ENABLED: bool = True
    REVIEW_AGENT_ENABLED: bool = True
    REVIEW_ONLY_IN_CANARY: bool = True
    MAX_REPAIR_PLANNER_ATTEMPTS: int = 3
    # 保留旧配置供 v1.1 对照评测读取；当前工作流使用 AGENT_MAX_ROUNDS。
    MAX_TOOL_ROUNDS: int = 12
    MAX_READ_FILES: int = 50
    MAX_READ_CHARS_PER_CALL: int = 100_000
    CIRCUIT_BREAKER_THRESHOLD: int = 5
    CIRCUIT_BREAKER_COOLDOWN: int = 60
    ALERT_TOOL_FAILURE_RATE: float = 0.2
    ALERT_TOOL_WINDOW_SIZE: int = 20
    ALERT_APPROVAL_WAIT_SECONDS: int = 600
    WORKFLOW_VERSION: str = "v1.3.2-project-intelligence"
    CANARY_VERSION: str = ""
    CANARY_PERCENT: int = 0
    MEMORY_CONFIDENCE_THRESHOLD: float = 0.6
    MEMORY_TOP_K: int = 5
    MEMORY_DECAY_EVENT: int = 3
    MEMORY_DECAY_PREFERENCE: int = 180
    MAX_HISTORY_MESSAGES: int = 10
    COMPRESS_THRESHOLD: float = 0.6

    # ========== 校验：必填非空 ==========
    @field_validator(
        "LLM_PROVIDER", "LLM_BASE_URL", "LLM_MODEL",
        "EMBEDDING_MODEL", "EMBEDDING_BASE_URL",
    )
    @classmethod
    def check_not_empty(cls, v, info):
        if not v or not v.strip():
            raise ValueError(f"{info.field_name} 不能为空")
        return v

    @field_validator("PERMISSION_MODE")
    @classmethod
    def validate_permission_mode(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in {"strict", "workspace", "full"}:
            raise ValueError("PERMISSION_MODE 只能是 strict、workspace 或 full")
        return normalized

    @model_validator(mode="after")
    def check_checkpoint_database_is_separate(self):
        def resolved(value: str) -> Path:
            path = Path(value).expanduser()
            if not path.is_absolute():
                path = APP_HOME / path
            return path.resolve()

        if resolved(self.DB_PATH) == resolved(self.CHECKPOINT_DB_PATH):
            raise ValueError(
                "CHECKPOINT_DB_PATH 必须与 DB_PATH 指向不同文件，"
                "避免异步 Checkpoint 与业务 SQLite 写锁互相阻塞"
            )
        return self

def upgrade_legacy_round_limits(path: Path = ENV_PATH) -> bool:
    """Upgrade the old template's 32-round default without touching custom values."""
    if not path.exists():
        return False
    lines = path.read_text(encoding="utf-8").splitlines()
    if any(line.strip().startswith("AGENT_MAX_TOTAL_ROUNDS=") for line in lines):
        return False
    upgraded = False
    new_lines: list[str] = []
    for line in lines:
        if line.strip() == "AGENT_MAX_ROUNDS=32":
            new_lines.append("AGENT_MAX_ROUNDS=64")
            upgraded = True
        else:
            new_lines.append(line)
    if not upgraded:
        return False
    new_lines.append("AGENT_MAX_TOTAL_ROUNDS=128")
    path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return True


upgrade_legacy_round_limits(ENV_PATH)
settings = Settings()

def load_settings() -> Settings | None:
    """加载配置。失败返回 None，并打印友好提示。"""
    try:
        return Settings()
    except ValidationError as e:
        print(f"配置文件有误：{ENV_PATH}\n")
        for err in e.errors():
            field = err["loc"][0] if err["loc"] else "未知"
            print(f"  - {field}: {err['msg']}")
        print("\n请修改配置文件后重启程序。")
        return None
