from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path


_KNOWLEDGE_TEST_HOME = Path(tempfile.mkdtemp(prefix="coding-agent-kg-tests-"))
os.environ.setdefault("CODING_AGENT_HOME", str(_KNOWLEDGE_TEST_HOME))
os.environ.setdefault("LANGSMITH_TRACING", "false")


from fastapi.testclient import TestClient

from app.api.main import app
from app.knowledge.context import build_context_pack
from app.knowledge.indexer import knowledge_indexer
from app.knowledge.query import knowledge_queries
from app.tools.file import get_workspace_dir


class KnowledgeGraphIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workspace = get_workspace_dir()
        self.project_name = f"kg_fixture_{uuid.uuid4().hex[:8]}"
        self.root = self.workspace / self.project_name
        (self.root / "pkg").mkdir(parents=True)
        (self.root / "tests").mkdir()
        (self.root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (self.root / "pkg" / "db.py").write_text(
            """
SCHEMA = \"\"\"CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL
)\"\"\"
""".strip()
            + "\n",
            encoding="utf-8",
        )
        (self.root / "pkg" / "core.py").write_text(
            """
def helper():
    return "ok"

def run(db):
    save_item(db)
    return helper()

def save_item(db):
    return db.execute("INSERT INTO items(id, title) VALUES (2, 'second')")
""".strip()
            + "\n",
            encoding="utf-8",
        )
        (self.root / "pkg" / "api.py").write_text(
            """
from fastapi import APIRouter
from pkg.core import run

router = APIRouter()

@router.get("/items")
def list_items(db):
    return run(db)

@tool
def inspect_items(db):
    return save_item(db)
""".strip()
            + "\n",
            encoding="utf-8",
        )
        (self.root / "tests" / "test_core.py").write_text(
            """
from pkg.core import helper

def test_helper():
    assert helper() == "ok"
""".strip()
            + "\n",
            encoding="utf-8",
        )
        (self.root / "package.json").write_text(
            json.dumps({"dependencies": {"left-pad": "1.3.0"}}),
            encoding="utf-8",
        )
        (self.root / "docker-compose.yml").write_text(
            """
services:
  api:
    image: example/api:latest
    depends_on:
      - db
    environment:
      DATABASE_URL: should-not-be-stored
  db:
    image: postgres:16
""".strip()
            + "\n",
            encoding="utf-8",
        )
        (self.root / "openapi.yaml").write_text(
            """
openapi: 3.0.0
paths:
  /health:
    get:
      responses:
        "200":
          description: ok
""".strip()
            + "\n",
            encoding="utf-8",
        )
        (self.root / "worker.yaml").write_text(
            """
apiVersion: apps/v1
kind: Deployment
metadata:
  name: worker
  namespace: prod
spec:
  template:
    spec:
      containers:
        - name: worker
          image: example/worker:1.0
""".strip()
            + "\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        if self.root.exists():
            shutil.rmtree(self.root)

    def test_index_extract_evidence_relations_impact_and_incremental_update(self) -> None:
        report = knowledge_indexer.index(self.root, force=True)
        self.assertGreater(report.node_count, 10)
        self.assertGreater(report.edge_count, 10)
        self.assertEqual(report.status, "ok")

        helper_results = knowledge_queries.search(
            "helper",
            root_path=str(self.root),
            kinds=["symbol"],
        )
        self.assertTrue(helper_results)
        helper = helper_results[0]
        self.assertEqual(helper["qualified_name"], "pkg.core.helper")
        self.assertTrue(helper["evidence"])
        self.assertEqual(helper["evidence"][0]["file_path"], "pkg/core.py")
        self.assertGreaterEqual(helper["evidence"][0]["line_start"], 1)

        architecture = knowledge_queries.architecture(root_path=str(self.root))
        self.assertIn(
            "GET /items",
            {item["name"] for item in architecture["endpoints"]},
        )
        self.assertIn(
            "items",
            {item["name"] for item in architecture["database_tables"]},
        )
        self.assertIn(
            "inspect_items",
            {item["name"] for item in architecture["tools"]},
        )
        self.assertIn(
            "left-pad",
            {item["name"] for item in architecture["external_packages"]},
        )
        self.assertEqual(
            {"api", "db", "worker"},
            {item["name"] for item in architecture["services"]},
        )
        api_service = next(
            item for item in architecture["services"] if item["name"] == "api"
        )
        self.assertEqual(
            ["DATABASE_URL"],
            api_service["properties"]["environment_keys"],
        )
        self.assertIn(
            "GET /health",
            {item["name"] for item in architecture["endpoints"]},
        )

        trace = knowledge_queries.trace(
            "list_items",
            root_path=str(self.root),
            depth=4,
        )
        edge_names = {
            (edge["source"]["name"], edge["kind"], edge["target"]["name"])
            for edge in trace["edges"]
        }
        self.assertIn(("list_items", "calls", "run"), edge_names)

        impact = knowledge_queries.impact(
            "helper",
            root_path=str(self.root),
            depth=2,
        )
        self.assertTrue(impact["impacted_tests"])
        self.assertIn(
            "test_helper",
            {item["name"] for item in impact["impacted_tests"]},
        )

        unchanged = knowledge_indexer.index(self.root)
        self.assertEqual(unchanged.changed_files, 0)
        self.assertGreater(unchanged.unchanged_files, 0)

        core = self.root / "pkg" / "core.py"
        core.write_text(
            core.read_text(encoding="utf-8")
            + "\ndef helper_two():\n    return helper()\n",
            encoding="utf-8",
        )
        changed = knowledge_indexer.index(self.root)
        self.assertEqual(changed.changed_files, 1)
        self.assertTrue(
            knowledge_queries.search(
                "helper_two",
                root_path=str(self.root),
                kinds=["symbol"],
            )
        )

    def test_tools_and_api_expose_knowledge_graph(self) -> None:
        with TestClient(app) as client:
            index_response = client.post(
                "/api/knowledge/index",
                json={"root": self.project_name, "force": True},
            )
            self.assertEqual(index_response.status_code, 200)
            self.assertGreater(index_response.json()["node_count"], 0)

            architecture = client.get(
                "/api/knowledge/architecture",
                params={"root": self.project_name},
            )
            self.assertEqual(architecture.status_code, 200)
            self.assertTrue(architecture.json()["database_tables"])

            search = client.get(
                "/api/knowledge/search",
                params={"root": self.project_name, "q": "helper"},
            )
            self.assertEqual(search.status_code, 200)
            self.assertTrue(search.json()["results"])

            node_id = search.json()["results"][0]["id"]
            node = client.get(f"/api/knowledge/nodes/{node_id}")
            self.assertEqual(node.status_code, 200)
            self.assertTrue(node.json()["evidence"])

            impact = client.get(
                "/api/knowledge/impact",
                params={"root": self.project_name, "q": "helper"},
            )
            self.assertEqual(impact.status_code, 200)
            self.assertTrue(impact.json()["impacted_tests"])

    def test_context_pack_is_bounded_and_contains_impact_and_tests(self) -> None:
        pack = build_context_pack(
            "修改 helper 并补充验证",
            self.root,
            max_nodes=10,
            max_edges=12,
            depth=2,
        )
        self.assertEqual(pack.graph_status, "ok")
        self.assertTrue(pack.anchors)
        self.assertLessEqual(len(pack.anchors) + len(pack.impacted), 10)
        self.assertTrue(pack.evidence)
        self.assertTrue(pack.affected_tests)
        payload = json.loads(pack.untrusted_context_json())
        self.assertEqual(payload["graph_status"], "ok")

    def test_index_rejects_paths_outside_workspace(self) -> None:
        with TestClient(app) as client:
            response = client.post(
                "/api/knowledge/index",
                json={"root": str(self.root.parent.parent)},
            )
        self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main(verbosity=2)
