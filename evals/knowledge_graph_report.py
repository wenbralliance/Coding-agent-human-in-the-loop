from __future__ import annotations

import argparse
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description="生成项目知识图谱工程指标报告")
    parser.add_argument("--root", default=".")
    parser.add_argument("--output-dir", default="evals")
    args = parser.parse_args()

    root = Path(args.root).expanduser().resolve()
    output_dir = Path(args.output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="coding-agent-kg-report-") as temp_dir:
        os.environ["CODING_AGENT_HOME"] = temp_dir
        os.environ["DB_PATH"] = str(Path(temp_dir) / "knowledge.db")
        os.environ["LANGSMITH_TRACING"] = "false"
        os.environ["WORKSPACE_PATH"] = str(root)

        from app.db.connection import db_session
        from app.knowledge.indexer import knowledge_indexer
        from app.knowledge.query import knowledge_queries

        first = knowledge_indexer.index(root, force=True)
        second = knowledge_indexer.index(root)
        architecture = knowledge_queries.architecture(root_path=str(root))
        search_results = knowledge_queries.search(
            "bash_exec",
            root_path=str(root),
            kinds=["symbol", "tool"],
            limit=10,
        )
        impact = knowledge_queries.impact(
            "bash_exec",
            root_path=str(root),
            depth=3,
        )
        trace = knowledge_queries.trace(
            "chat_endpoint",
            root_path=str(root),
            depth=4,
        )

        with db_session() as db:
            evidence_nodes = int(
                db.execute(
                    """
                    SELECT COUNT(DISTINCT n.id)
                    FROM kg_nodes n
                    JOIN kg_evidence e
                      ON e.project_id = n.project_id
                     AND e.subject_type = 'node'
                     AND e.subject_id = n.id
                    WHERE n.project_id = ?
                    """,
                    (first.project_id,),
                ).fetchone()[0]
            )
            evidence_edges = int(
                db.execute(
                    """
                    SELECT COUNT(DISTINCT e.id)
                    FROM kg_edges e
                    JOIN kg_evidence v
                      ON v.project_id = e.project_id
                     AND v.subject_type = 'edge'
                     AND v.subject_id = e.id
                    WHERE e.project_id = ?
                    """,
                    (first.project_id,),
                ).fetchone()[0]
            )

        trace_pairs = {
            (edge["source"]["name"], edge["kind"], edge["target"]["name"])
            for edge in trace["edges"]
        }
        checks = {
            "bash_exec_found_with_evidence": any(
                node["name"] == "bash_exec" and node.get("evidence")
                for node in search_results
            ),
            "impact_finds_tests": bool(impact.get("impacted_tests")),
            "trace_reaches_streaming": any(
                source == "chat_endpoint" and target == "_streaming_response"
                for source, _kind, target in trace_pairs
            ),
            "endpoints_extracted": bool(architecture["endpoints"]),
            "database_tables_extracted": bool(architecture["database_tables"]),
            "tools_extracted": bool(architecture["tools"]),
            "incremental_no_change": second.changed_files == 0
            and second.unchanged_files == second.scanned_files,
            "all_nodes_have_evidence": evidence_nodes == first.node_count,
            "all_edges_have_evidence": evidence_edges == first.edge_count,
        }
        report = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "root": str(root),
            "index": {
                "scanned_files": first.scanned_files,
                "node_count": first.node_count,
                "edge_count": first.edge_count,
                "node_evidence_coverage": round(evidence_nodes / first.node_count, 4)
                if first.node_count
                else 0.0,
                "edge_evidence_coverage": round(evidence_edges / first.edge_count, 4)
                if first.edge_count
                else 0.0,
                "incremental_changed_files": second.changed_files,
                "incremental_unchanged_files": second.unchanged_files,
                "duration_ms": first.duration_ms,
            },
            "node_counts": architecture["node_counts"],
            "edge_counts": architecture["edge_counts"],
            "components": [item["name"] for item in architecture["components"]],
            "endpoint_count": len(architecture["endpoints"]),
            "services": [
                item["name"] for item in architecture.get("services", [])
            ],
            "tool_names": [item["name"] for item in architecture["tools"]],
            "database_tables": [
                item["name"] for item in architecture["database_tables"]
            ],
            "external_packages": [
                item["name"] for item in architecture["external_packages"]
            ],
            "sample_impact": {
                "query": "bash_exec",
                "risk": impact["risk"],
                "counts": impact["impact_counts"],
                "impacted_tests": [
                    item["name"] for item in impact["impacted_tests"]
                ],
            },
            "checks": checks,
        }
        json_path = output_dir / "knowledge_graph_report.json"
        markdown_path = output_dir / "knowledge_graph_report.md"
        json_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        markdown_path.write_text(
            _render_markdown(report),
            encoding="utf-8",
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        print(f"json={json_path}")
        print(f"markdown={markdown_path}")
        if not all(checks.values()):
            raise SystemExit(1)


def _render_markdown(report: dict) -> str:
    checks = report["checks"]
    rows = "\n".join(
        f"| {name} | {'通过' if passed else '失败'} |"
        for name, passed in checks.items()
    )
    tables = "、".join(report["database_tables"])
    return f"""# 项目知识图谱工程报告

生成时间：{report["generated_at"]}

## 索引结果

| 指标 | 结果 |
|---|---:|
| 扫描文件 | {report["index"]["scanned_files"]} |
| 图谱节点 | {report["index"]["node_count"]} |
| 图谱关系 | {report["index"]["edge_count"]} |
| 节点证据覆盖率 | {report["index"]["node_evidence_coverage"]:.1%} |
| 关系证据覆盖率 | {report["index"]["edge_evidence_coverage"]:.1%} |
| 二次索引解析文件 | {report["index"]["incremental_changed_files"]} |
| 二次索引复用文件 | {report["index"]["incremental_unchanged_files"]} |
| 首次索引耗时 | {report["index"]["duration_ms"]} ms |

## 架构提取

- 组件：{", ".join(report["components"])}
- 接口：{report["endpoint_count"]} 个
- 服务：{", ".join(report["services"]) or "未发现 Compose/Kubernetes 服务清单"}
- 工具：{", ".join(report["tool_names"])}
- 数据库表：{tables}
- 外部包：{", ".join(report["external_packages"])}
- 节点类型：{json.dumps(report["node_counts"], ensure_ascii=False)}
- 关系类型：{json.dumps(report["edge_counts"], ensure_ascii=False)}

## 样例影响分析

查询 `bash_exec` 得到风险等级 `{report["sample_impact"]["risk"]}`，影响分类为：
`{json.dumps(report["sample_impact"]["counts"], ensure_ascii=False)}`。

识别到的相关测试：{", ".join(report["sample_impact"]["impacted_tests"])}。

## 验证检查

| 检查 | 结果 |
|---|---|
{rows}
"""


if __name__ == "__main__":
    main()
