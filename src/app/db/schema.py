import sqlite3


def create_all_tables(db: sqlite3.Connection) -> None:
    """创建所有数据表、虚拟表、索引和触发器"""

    # ============================================================
    # 1. 普通关系表
    # ============================================================
    db.executescript("""
        -- 会话表
        CREATE TABLE IF NOT EXISTS sessions (
            id            TEXT PRIMARY KEY,
            title         TEXT,
            user_id       TEXT NOT NULL DEFAULT 'default_user',
            created_at    DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at    DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        -- 消息表（对话原文和工具摘要）
        CREATE TABLE IF NOT EXISTS messages (
            id            TEXT PRIMARY KEY,
            session_id    TEXT NOT NULL,
            role          TEXT NOT NULL,      -- user / assistant / tool
            content       TEXT NOT NULL,
            created_at    DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_messages_session
            ON messages(session_id, created_at);

        -- 长期记忆表
        CREATE TABLE IF NOT EXISTS memories (
            id                  TEXT PRIMARY KEY,
            user_id             TEXT NOT NULL DEFAULT 'default_user',
            type                TEXT NOT NULL,    -- preference / fact / event
            content             TEXT NOT NULL,
            importance          REAL DEFAULT 0.5,
            confidence          REAL DEFAULT 0.8,
            status              TEXT DEFAULT 'active',  -- active / superseded
            superseded_by       TEXT,
            valid_until         DATETIME,
            last_accessed_at    DATETIME,
            created_at          DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_memories_user_status
            ON memories(user_id, status);

        -- 记忆溯源表
        CREATE TABLE IF NOT EXISTS memory_sources (
            memory_id       TEXT NOT NULL,
            message_id      TEXT NOT NULL,
            PRIMARY KEY (memory_id, message_id)
        );

        -- 记忆事件日志
        CREATE TABLE IF NOT EXISTS memory_events (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            memory_id       TEXT NOT NULL,
            action          TEXT NOT NULL,    -- ADD / UPDATE / SUPERSEDE
            old_content     TEXT,
            new_content     TEXT,
            created_at      DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        -- Token 追踪表
        CREATE TABLE IF NOT EXISTS llm_calls (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id          TEXT,
            session_id      TEXT,
            call_type       TEXT NOT NULL,    -- main / extract / embed
            model           TEXT NOT NULL,
            input_tokens    INTEGER DEFAULT 0,
            output_tokens   INTEGER DEFAULT 0,
            cost_usd        REAL DEFAULT 0,
            created_at      DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        -- 单次 Agent 任务运行指标
        CREATE TABLE IF NOT EXISTS task_runs (
            id                  TEXT PRIMARY KEY,
            session_id          TEXT NOT NULL,
            workflow_version    TEXT NOT NULL,
            status              TEXT NOT NULL,
            termination_reason  TEXT,
            user_input_chars    INTEGER DEFAULT 0,
            tool_rounds         INTEGER DEFAULT 0,
            todo_total          INTEGER DEFAULT 0,
            todo_completed      INTEGER DEFAULT 0,
            loop_detected       INTEGER DEFAULT 0,
            input_tokens        INTEGER DEFAULT 0,
            output_tokens       INTEGER DEFAULT 0,
            cost_usd            REAL DEFAULT 0,
            duration_ms         INTEGER DEFAULT 0,
            started_at          DATETIME DEFAULT CURRENT_TIMESTAMP,
            finished_at         DATETIME
        );
        CREATE INDEX IF NOT EXISTS idx_task_runs_session
            ON task_runs(session_id, started_at);

        -- 工具调用、审批和审计事件
        CREATE TABLE IF NOT EXISTS tool_call_events (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id          TEXT,
            session_id      TEXT,
            tool_name       TEXT NOT NULL,
            args_hash       TEXT NOT NULL,
            attempt         INTEGER DEFAULT 1,
            status          TEXT NOT NULL,
            error_code      TEXT,
            duration_ms     INTEGER DEFAULT 0,
            created_at      DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_tool_events_created
            ON tool_call_events(created_at);

        CREATE TABLE IF NOT EXISTS approval_events (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            approval_id     TEXT NOT NULL,
            session_id      TEXT,
            run_id          TEXT,
            tool_name       TEXT NOT NULL,
            action_hash     TEXT NOT NULL,
            risk_level      TEXT NOT NULL,
            decision        TEXT NOT NULL,
            wait_seconds    REAL DEFAULT 0,
            created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
            decided_at      DATETIME
        );
        CREATE INDEX IF NOT EXISTS idx_approval_events_id
            ON approval_events(approval_id);

        CREATE TABLE IF NOT EXISTS audit_events (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id          TEXT,
            session_id      TEXT,
            actor           TEXT NOT NULL,
            action          TEXT NOT NULL,
            resource        TEXT,
            decision        TEXT NOT NULL,
            detail_json     TEXT,
            created_at      DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS alert_events (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            code            TEXT NOT NULL,
            severity        TEXT NOT NULL,
            message         TEXT NOT NULL,
            value           REAL,
            threshold       REAL,
            session_id      TEXT,
            acknowledged    INTEGER DEFAULT 0,
            created_at      DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        -- 项目知识图谱：项目、文件、节点、关系和可追溯证据
        CREATE TABLE IF NOT EXISTS kg_projects (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            root_path           TEXT NOT NULL UNIQUE,
            name                TEXT NOT NULL,
            repo_revision       TEXT,
            repo_dirty          INTEGER DEFAULT 0,
            schema_version      INTEGER NOT NULL DEFAULT 1,
            extractor_version   TEXT,
            status              TEXT NOT NULL DEFAULT 'never',
            file_count          INTEGER NOT NULL DEFAULT 0,
            node_count          INTEGER NOT NULL DEFAULT 0,
            edge_count          INTEGER NOT NULL DEFAULT 0,
            last_indexed_at     DATETIME,
            created_at          DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at          DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS kg_files (
            project_id          INTEGER NOT NULL,
            path                TEXT NOT NULL,
            language            TEXT NOT NULL,
            sha256              TEXT NOT NULL,
            size_bytes          INTEGER NOT NULL DEFAULT 0,
            extractor_version   TEXT,
            indexed_at          DATETIME DEFAULT CURRENT_TIMESTAMP,
            status              TEXT NOT NULL DEFAULT 'indexed',
            error_text          TEXT,
            PRIMARY KEY (project_id, path)
        );

        CREATE TABLE IF NOT EXISTS kg_nodes (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id          INTEGER NOT NULL,
            stable_key          TEXT NOT NULL,
            kind                TEXT NOT NULL,
            name                TEXT NOT NULL,
            qualified_name      TEXT,
            file_path           TEXT,
            line_start          INTEGER,
            line_end            INTEGER,
            language            TEXT,
            properties_json     TEXT NOT NULL DEFAULT '{}',
            updated_at          DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(project_id, stable_key)
        );
        CREATE INDEX IF NOT EXISTS idx_kg_nodes_project_kind
            ON kg_nodes(project_id, kind);
        CREATE INDEX IF NOT EXISTS idx_kg_nodes_file
            ON kg_nodes(project_id, file_path);

        CREATE TABLE IF NOT EXISTS kg_edges (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id          INTEGER NOT NULL,
            source_id           INTEGER NOT NULL,
            target_id           INTEGER NOT NULL,
            kind                TEXT NOT NULL,
            confidence          REAL NOT NULL DEFAULT 1.0,
            properties_json     TEXT NOT NULL DEFAULT '{}',
            created_at          DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_kg_edges_source
            ON kg_edges(project_id, source_id, kind);
        CREATE INDEX IF NOT EXISTS idx_kg_edges_target
            ON kg_edges(project_id, target_id, kind);

        CREATE TABLE IF NOT EXISTS kg_evidence (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id          INTEGER NOT NULL,
            subject_type        TEXT NOT NULL,
            subject_id          INTEGER NOT NULL,
            file_path           TEXT NOT NULL,
            line_start          INTEGER,
            line_end            INTEGER,
            snippet             TEXT,
            extractor           TEXT NOT NULL,
            confidence          REAL NOT NULL DEFAULT 1.0,
            content_hash        TEXT,
            created_at          DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_kg_evidence_subject
            ON kg_evidence(project_id, subject_type, subject_id);

        CREATE TABLE IF NOT EXISTS kg_index_runs (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id          INTEGER NOT NULL,
            mode                TEXT NOT NULL,
            status              TEXT NOT NULL,
            started_at          DATETIME DEFAULT CURRENT_TIMESTAMP,
            finished_at         DATETIME,
            scanned_files       INTEGER DEFAULT 0,
            changed_files       INTEGER DEFAULT 0,
            deleted_files       INTEGER DEFAULT 0,
            unchanged_files     INTEGER DEFAULT 0,
            node_count          INTEGER DEFAULT 0,
            edge_count          INTEGER DEFAULT 0,
            errors_json         TEXT NOT NULL DEFAULT '[]'
        );
        CREATE INDEX IF NOT EXISTS idx_kg_runs_project
            ON kg_index_runs(project_id, started_at);

        CREATE TABLE IF NOT EXISTS agent_plan_revisions (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id          TEXT NOT NULL,
            run_id              TEXT,
            version             INTEGER NOT NULL,
            reason              TEXT NOT NULL DEFAULT 'initial',
            plan_sha256         TEXT NOT NULL,
            items_json          TEXT NOT NULL,
            waves_json          TEXT NOT NULL,
            created_at          DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_plan_revisions_session
            ON agent_plan_revisions(session_id, version);

        CREATE TABLE IF NOT EXISTS verification_runs (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id          TEXT NOT NULL,
            run_id              TEXT,
            todo_id             TEXT NOT NULL,
            command             TEXT NOT NULL,
            command_hash        TEXT NOT NULL,
            code_hash           TEXT NOT NULL DEFAULT '',
            status              TEXT NOT NULL,
            exit_code           INTEGER,
            duration_ms         INTEGER DEFAULT 0,
            created_at          DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at          DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(session_id, todo_id, command_hash)
        );
        CREATE INDEX IF NOT EXISTS idx_verification_todo
            ON verification_runs(session_id, todo_id);

        CREATE TABLE IF NOT EXISTS workspace_snapshots (
            id                  TEXT PRIMARY KEY,
            session_id          TEXT,
            run_id              TEXT,
            todo_id             TEXT,
            label               TEXT NOT NULL,
            root_path           TEXT NOT NULL,
            snapshot_path       TEXT NOT NULL,
            file_count          INTEGER NOT NULL DEFAULT 0,
            total_bytes         INTEGER NOT NULL DEFAULT 0,
            manifest_json       TEXT NOT NULL,
            created_at          DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS repair_attempts (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id          TEXT,
            run_id              TEXT,
            todo_id             TEXT,
            failure_signature   TEXT NOT NULL,
            hypothesis          TEXT,
            snapshot_id         TEXT,
            status              TEXT NOT NULL,
            verification_id     INTEGER,
            created_at          DATETIME DEFAULT CURRENT_TIMESTAMP,
            finished_at         DATETIME
        );

        CREATE TABLE IF NOT EXISTS session_workspaces (
            session_id          TEXT PRIMARY KEY,
            base_workspace      TEXT NOT NULL,
            worktree_path       TEXT NOT NULL UNIQUE,
            branch_name         TEXT NOT NULL UNIQUE,
            base_revision       TEXT,
            status              TEXT NOT NULL DEFAULT 'ready',
            created_at          DATETIME DEFAULT CURRENT_TIMESTAMP,
            last_used_at        DATETIME DEFAULT CURRENT_TIMESTAMP
        );
    """)

    db.executescript("""
        CREATE VIRTUAL TABLE IF NOT EXISTS kg_nodes_fts USING fts5(
            project_id UNINDEXED,
            node_id UNINDEXED,
            stable_key,
            name,
            qualified_name,
            file_path,
            properties_text,
            tokenize='unicode61'
        );
    """)

    # Lightweight migrations for databases created by older releases.
    verification_columns = {
        row[1]
        for row in db.execute("PRAGMA table_info(verification_runs)").fetchall()
    }
    if verification_columns and "code_hash" not in verification_columns:
        db.execute(
            "ALTER TABLE verification_runs ADD COLUMN code_hash TEXT NOT NULL DEFAULT ''"
        )

    llm_columns = {
        row[1] for row in db.execute("PRAGMA table_info(llm_calls)").fetchall()
    }
    if "run_id" not in llm_columns:
        db.execute("ALTER TABLE llm_calls ADD COLUMN run_id TEXT")

    # ============================================================
    # 2. FTS5 全文检索虚拟表（用于混合检索）
    # ============================================================
    db.executescript("""
        CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
            content,
            memory_id UNINDEXED,
            tokenize='unicode61'
        );
    """)

    # ============================================================
    # 3. 向量虚拟表（sqlite-vec）
    # ============================================================
    # 注意：必须在加载 sqlite-vec 扩展后建
    db.executescript("""
        CREATE VIRTUAL TABLE IF NOT EXISTS memory_vectors USING vec0(
            memory_id TEXT PRIMARY KEY,
            embedding FLOAT[1024]
        );
    """)

    # ============================================================
    # 4. 触发器（同步 FTS5）
    # ============================================================
    db.executescript("""
        -- 新增记忆时，同步写入 FTS
        CREATE TRIGGER IF NOT EXISTS trg_memories_fts_insert
        AFTER INSERT ON memories
        BEGIN
            INSERT INTO memories_fts(content, memory_id)
            VALUES (new.content, new.id);
        END;

        -- 更新记忆时，更新 FTS
        CREATE TRIGGER IF NOT EXISTS trg_memories_fts_update
        AFTER UPDATE OF content ON memories
        BEGIN
            DELETE FROM memories_fts WHERE memory_id = old.id;
            INSERT INTO memories_fts(content, memory_id)
            VALUES (new.content, new.id);
        END;
    """)

    db.commit()

if __name__ == '__main__':
    from app.db.connection import get_db

    create_all_tables(get_db())
