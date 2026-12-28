# 项目知识图谱工程报告

生成时间：2026-12-28T12:54:08.661759+00:00

## 索引结果

| 指标 | 结果 |
|---|---:|
| 扫描文件 | 107 |
| 图谱节点 | 764 |
| 图谱关系 | 2550 |
| 节点证据覆盖率 | 100.0% |
| 关系证据覆盖率 | 100.0% |
| 二次索引解析文件 | 0 |
| 二次索引复用文件 | 107 |
| 首次索引耗时 | 937 ms |

## 架构提取

- 组件：.github, app.agents, app.api, app.db, app.graph, app.knowledge, app.llm, app.memory, app.runtime, app.tools, app.web, electron, evals, packaging, root, scripts, src, tests
- 接口：24 个
- 服务：未发现 Compose/Kubernetes 服务清单
- 工具：analyze_code, bash_exec, bash_reset, grep_content, knowledge_architecture, knowledge_impact, knowledge_index, knowledge_search, knowledge_status, knowledge_trace, list_files, read_file, read_files, request_verification, review_code, run_file, todo_read, todo_write, workspace_rollback, workspace_snapshot
- 数据库表：agent_plan_revisions、alert_events、approval_events、audit_events、kg_edges、kg_evidence、kg_files、kg_index_runs、kg_nodes、kg_projects、llm_calls、memories、memory_events、memory_sources、messages、repair_attempts、session_workspaces、sessions、task_runs、tool_call_events、verification_runs、workspace_snapshots
- 外部包：aiosqlite, electron, fastapi, httpx, langchain-core, langchain-deepseek, langgraph, langgraph-checkpoint-sqlite, langsmith, pydantic, pydantic-settings, pyyaml, sqlite-vec, uvicorn
- 节点类型：{"component": 18, "config": 7, "db_table": 22, "endpoint": 24, "external_package": 14, "file": 100, "project": 1, "stdlib_module": 34, "symbol": 499, "test": 25, "tool": 20}
- 关系类型：{"calls": 915, "defines": 568, "imports": 516, "accesses_table": 144, "covers": 127, "contains": 125, "depends_on": 64, "targets": 25, "routes_to": 24, "defines_table": 22, "implemented_by": 20}

## 样例影响分析

查询 `bash_exec` 得到风险等级 `medium`，影响分类为：
`{"symbol": 7, "tool": 1, "test": 2}`。

识别到的相关测试：test_repeated_tool_signature_stops_at_threshold, test_todo_is_required_before_other_tools。

## 验证检查

| 检查 | 结果 |
|---|---|
| bash_exec_found_with_evidence | 通过 |
| impact_finds_tests | 通过 |
| trace_reaches_streaming | 通过 |
| endpoints_extracted | 通过 |
| database_tables_extracted | 通过 |
| tools_extracted | 通过 |
| incremental_no_change | 通过 |
| all_nodes_have_evidence | 通过 |
| all_edges_have_evidence | 通过 |
