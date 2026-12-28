from __future__ import annotations

import argparse
import json
from pathlib import Path

from app.knowledge.indexer import knowledge_indexer
from app.knowledge.query import knowledge_queries


def _print(payload) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="Coding Agent 项目知识图谱")
    subparsers = parser.add_subparsers(dest="command", required=True)

    index_parser = subparsers.add_parser("index", help="增量建立项目知识图谱")
    index_parser.add_argument("root")
    index_parser.add_argument("--force", action="store_true")

    status_parser = subparsers.add_parser("status", help="查看索引状态")
    status_parser.add_argument("root")

    search_parser = subparsers.add_parser("search", help="检索节点")
    search_parser.add_argument("root")
    search_parser.add_argument("query")
    search_parser.add_argument("--kind", action="append", default=[])
    search_parser.add_argument("--limit", type=int, default=12)

    impact_parser = subparsers.add_parser("impact", help="分析修改影响范围")
    impact_parser.add_argument("root")
    impact_parser.add_argument("query")
    impact_parser.add_argument("--depth", type=int, default=2)

    trace_parser = subparsers.add_parser("trace", help="追踪调用和依赖链")
    trace_parser.add_argument("root")
    trace_parser.add_argument("query")
    trace_parser.add_argument("--depth", type=int, default=3)

    architecture_parser = subparsers.add_parser("architecture", help="查看系统架构摘要")
    architecture_parser.add_argument("root")

    args = parser.parse_args()
    root = str(Path(args.root).expanduser().resolve())
    if args.command == "index":
        _print(knowledge_indexer.index(root, force=args.force).as_dict())
    elif args.command == "status":
        _print(knowledge_queries.status(root_path=root))
    elif args.command == "search":
        _print(
            knowledge_queries.search(
                args.query,
                root_path=root,
                kinds=args.kind or None,
                limit=args.limit,
            )
        )
    elif args.command == "impact":
        _print(
            knowledge_queries.impact(
                args.query,
                root_path=root,
                depth=args.depth,
            )
        )
    elif args.command == "trace":
        _print(
            knowledge_queries.trace(
                args.query,
                root_path=root,
                depth=args.depth,
            )
        )
    elif args.command == "architecture":
        _print(knowledge_queries.architecture(root_path=root))


if __name__ == "__main__":
    main()
