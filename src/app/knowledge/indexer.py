from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path, PurePosixPath
from typing import Any

from app.knowledge.extractor import (
    EXTRACTOR_VERSION,
    IGNORED_DIRECTORIES,
    detect_language,
    extract_file,
    is_excluded_path,
)
from app.knowledge.models import EdgeDraft, EvidenceDraft, IndexReport, NodeDraft
from app.knowledge.store import (
    clear_derived_nodes,
    clear_edges,
    create_index_run,
    ensure_knowledge_schema,
    existing_files,
    finish_index_run,
    get_or_create_project,
    insert_edges,
    load_nodes,
    mark_project_failed,
    rebuild_fts,
    remove_files,
    replace_file_facts,
    update_project_stats,
    upsert_derived_node,
)


MAX_INDEXABLE_FILE_BYTES = 2_000_000
PACKAGE_IMPORT_ALIASES = {
    "yaml": "pyyaml",
    "pil": "pillow",
    "cv2": "opencv-python",
    "sklearn": "scikit-learn",
}


def _normalize_package_name(name: str) -> str:
    normalized = re.sub(r"[-_.]+", "-", name.strip().lower())
    return PACKAGE_IMPORT_ALIASES.get(normalized, normalized)


def _git_metadata(root: Path) -> tuple[str | None, bool]:
    try:
        revision = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        status = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return (
            revision.stdout.strip() or None if revision.returncode == 0 else None,
            bool(status.stdout.strip()) if status.returncode == 0 else False,
        )
    except (OSError, subprocess.SubprocessError):
        return None, False


def _iter_project_files(root: Path) -> list[tuple[str, bytes]]:
    files: list[tuple[str, bytes]] = []
    root = root.resolve()
    for current_root, directories, filenames in os.walk(root, followlinks=False):
        directories[:] = sorted(
            directory
            for directory in directories
            if directory not in IGNORED_DIRECTORIES
        )
        for filename in sorted(filenames):
            absolute = Path(current_root) / filename
            try:
                relative = absolute.relative_to(root).as_posix()
            except ValueError:
                continue
            if is_excluded_path(relative) or detect_language(relative) is None:
                continue
            try:
                if absolute.is_symlink():
                    continue
                if absolute.stat().st_size > MAX_INDEXABLE_FILE_BYTES:
                    continue
                raw = absolute.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:4096]:
                continue
            files.append((relative, raw))
    return files


def _component_for_path(path: str) -> str:
    parts = list(PurePosixPath(path).parts)
    if len(parts) >= 4 and parts[:2] == ["src", "app"]:
        return f"app.{parts[2]}"
    if parts and parts[0] == "tests":
        return "tests"
    if len(parts) > 1:
        return parts[0]
    return "root"


def _requested_module(import_item: dict[str, Any], current_module: str, is_package: bool) -> tuple[str, str]:
    module = str(import_item.get("module") or "")
    imported = str(import_item.get("imported") or "")
    level = int(import_item.get("level") or 0)
    if level <= 0:
        return module, module
    package_parts = current_module.split(".") if is_package else current_module.split(".")[:-1]
    ascend = max(0, level - 1)
    if ascend:
        package_parts = package_parts[:-ascend]
    base = ".".join([*package_parts, module] if module else package_parts)
    full = f"{base}.{imported}" if imported and imported != "*" else base
    return base, full


def _node_ref(node: dict[str, Any], evidence_line: int | None = None) -> dict[str, Any]:
    return {
        "id": int(node["id"]),
        "stable_key": node["stable_key"],
        "kind": node["kind"],
        "name": node["name"],
        "qualified_name": node.get("qualified_name"),
        "file_path": node.get("file_path"),
        "line_start": evidence_line or node.get("line_start"),
    }


class KnowledgeIndexer:
    def __init__(self) -> None:
        self._lock = threading.RLock()

    def index(
        self,
        root_path: str | Path,
        *,
        force: bool = False,
        mode: str = "incremental",
    ) -> IndexReport:
        root = Path(root_path).expanduser().resolve()
        if not root.is_dir():
            raise ValueError(f"项目根目录不存在或不是目录: {root}")
        if force:
            mode = "full"
        started = time.monotonic()
        warnings: list[str] = []
        with self._lock:
            ensure_knowledge_schema()
            revision, dirty = _git_metadata(root)
            project_id = get_or_create_project(
                str(root),
                repo_revision=revision,
                repo_dirty=dirty,
                extractor_version=EXTRACTOR_VERSION,
            )
            run_id = create_index_run(project_id, mode)
            try:
                files = _iter_project_files(root)
                existing = existing_files(project_id)
                current_paths = {path for path, _raw in files}
                deleted_paths = sorted(set(existing) - current_paths)
                if deleted_paths:
                    remove_files(project_id, deleted_paths)

                changed_files = 0
                unchanged_files = 0
                for relative_path, raw in files:
                    digest = hashlib.sha256(raw).hexdigest()
                    old = existing.get(relative_path)
                    unchanged = (
                        not force
                        and old is not None
                        and old.get("sha256") == digest
                        and old.get("extractor_version") == EXTRACTOR_VERSION
                    )
                    if unchanged:
                        unchanged_files += 1
                        continue
                    changed_files += 1
                    try:
                        facts = extract_file(relative_path, raw)
                        replace_file_facts(project_id, facts)
                        warnings.extend(facts.errors)
                    except Exception as exc:
                        warnings.append(f"{relative_path}: {type(exc).__name__}: {exc}")

                edge_count = self._rebuild_graph(project_id, root)
                rebuild_fts(project_id)
                _, node_count, edge_count_actual = update_project_stats(project_id)
                status = "partial" if warnings else "ok"
                finish_index_run(
                    run_id,
                    status=status,
                    scanned_files=len(files),
                    changed_files=changed_files,
                    deleted_files=len(deleted_paths),
                    unchanged_files=unchanged_files,
                    node_count=node_count,
                    edge_count=edge_count_actual,
                    errors=warnings,
                )
                return IndexReport(
                    project_id=project_id,
                    root_path=str(root),
                    status=status,
                    scanned_files=len(files),
                    changed_files=changed_files,
                    deleted_files=len(deleted_paths),
                    unchanged_files=unchanged_files,
                    node_count=node_count,
                    edge_count=edge_count_actual,
                    errors=warnings,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    run_id=run_id,
                )
            except Exception as exc:
                warnings.append(f"{type(exc).__name__}: {exc}")
                finish_index_run(
                    run_id,
                    status="failed",
                    scanned_files=0,
                    changed_files=0,
                    deleted_files=0,
                    unchanged_files=0,
                    node_count=0,
                    edge_count=0,
                    errors=warnings,
                )
                mark_project_failed(project_id)
                raise

    def _rebuild_graph(self, project_id: int, root: Path) -> int:
        clear_edges(project_id)
        clear_derived_nodes(project_id)
        nodes = load_nodes(project_id)
        node_by_key = {node["stable_key"]: node for node in nodes}
        file_nodes = [
            node for node in nodes
            if node.get("file_path")
            and node["stable_key"] == f"file:{node['file_path']}"
        ]
        component_names = sorted({_component_for_path(node["file_path"]) for node in file_nodes})
        component_evidence: dict[str, dict[str, Any]] = {}
        for file_node in file_nodes:
            component = _component_for_path(file_node["file_path"])
            component_evidence.setdefault(component, file_node)
        project_key = f"project:{root.name}"
        readme = root / "README.md"
        project_evidence = (
            [
                EvidenceDraft(
                    "README.md",
                    1,
                    1,
                    "README.md",
                    "project-root",
                    1.0,
                )
            ]
            if readme.exists()
            else []
        )
        component_keys = {
            component: f"component:{component}" for component in component_names
        }
        upsert_derived_node(
            project_id,
            NodeDraft(
                stable_key=project_key,
                kind="project",
                name=root.name,
                qualified_name=str(root),
                properties={"root_path": str(root), "component_count": len(component_names)},
                evidence=project_evidence,
            ),
        )
        for component in component_names:
            source_node = component_evidence[component]
            source_path = source_node["file_path"]
            upsert_derived_node(
                project_id,
                NodeDraft(
                    stable_key=component_keys[component],
                    kind="component",
                    name=component,
                    qualified_name=component,
                    properties={},
                    evidence=[
                        EvidenceDraft(
                            source_path,
                            source_node.get("line_start") or 1,
                            source_node.get("line_start") or 1,
                            f"component {component}",
                            "component-inference",
                            0.9,
                        )
                    ],
                ),
            )

        module_to_file: dict[str, str] = {}
        for file_node in file_nodes:
            module = str(file_node.get("properties", {}).get("module") or "")
            if module:
                module_to_file[module] = file_node["stable_key"]

        edges: list[EdgeDraft] = []
        external_nodes: dict[str, dict[str, Any]] = {}
        stdlib_nodes: dict[str, dict[str, Any]] = {}
        for file_node in file_nodes:
            path = str(file_node["file_path"])
            component = _component_for_path(path)
            component_key = component_keys[component]
            component_source = component_evidence[component]
            edges.append(
                EdgeDraft(
                    project_key,
                    component_key,
                    "contains",
                    evidence_file=component_source["file_path"],
                    evidence_line=component_source.get("line_start") or 1,
                    evidence_snippet=f"component {component}",
                )
            )
            edges.append(
                EdgeDraft(
                    component_key,
                    file_node["stable_key"],
                    "contains",
                    evidence_file=path,
                    evidence_line=1,
                )
            )
            properties = file_node.get("properties", {})
            for dependency in properties.get("declared_dependencies", []):
                name = _normalize_package_name(str(dependency.get("name") or ""))
                if not name:
                    continue
                external_nodes.setdefault(
                    name,
                    {
                        "name": name,
                        "managers": set(),
                        "versions": set(),
                        "import_names": set(),
                        "evidence": [],
                    },
                )["managers"].add(str(dependency.get("group") or "dependency"))
                external_nodes[name]["versions"].add(str(dependency.get("version") or ""))
                external_nodes[name]["evidence"].append(
                    EvidenceDraft(
                        path,
                        1,
                        1,
                        f"{dependency.get('name')}={dependency.get('version')}",
                        "dependency-manifest",
                        1.0,
                    )
                )

            current_module = str(properties.get("module") or "")
            is_package = path.endswith("/__init__.py") or path == "__init__.py"
            for import_item in properties.get("imports", []):
                base_module, requested = _requested_module(
                    import_item,
                    current_module,
                    is_package,
                )
                target_key = module_to_file.get(requested) or module_to_file.get(base_module)
                line = import_item.get("line")
                if target_key:
                    edges.append(
                        EdgeDraft(
                            file_node["stable_key"],
                            target_key,
                            "imports",
                            0.95,
                            {"module": requested},
                            path,
                            line,
                            f"{requested}",
                        )
                    )
                    continue
                if int(import_item.get("level") or 0) > 0:
                    continue
                root_module = str(import_item.get("module") or "").split(".", 1)[0]
                if not root_module:
                    continue
                if root_module in sys.stdlib_module_names:
                    stable = f"stdlib:{root_module}"
                    stdlib_nodes.setdefault(
                        root_module,
                        {"stable": stable, "evidence": []},
                    )["evidence"].append(
                        EvidenceDraft(
                            path,
                            line,
                            line,
                            f"import {root_module}",
                            "python-import",
                            0.95,
                        )
                    )
                    edges.append(
                        EdgeDraft(
                            file_node["stable_key"],
                            stable,
                            "imports",
                            0.95,
                            {"stdlib": root_module},
                            path,
                            line,
                            f"import {root_module}",
                        )
                    )
                    continue
                normalized = _normalize_package_name(root_module)
                external_nodes.setdefault(
                    normalized,
                    {
                        "name": normalized,
                        "managers": set(),
                        "versions": set(),
                        "import_names": set(),
                        "evidence": [],
                    },
                )["import_names"].add(root_module)
                external_nodes[normalized]["evidence"].append(
                    EvidenceDraft(
                        path,
                        line,
                        line,
                        f"import {root_module}",
                        "python-import",
                        0.9,
                    )
                )

        for name, payload in stdlib_nodes.items():
            upsert_derived_node(
                project_id,
                NodeDraft(
                    stable_key=payload["stable"],
                    kind="stdlib_module",
                    name=name,
                    qualified_name=name,
                    language="python",
                    properties={"library_type": "standard_library"},
                    evidence=payload["evidence"][:5],
                ),
            )
        for name, payload in external_nodes.items():
            stable = f"external:{name}"
            upsert_derived_node(
                project_id,
                NodeDraft(
                    stable_key=stable,
                    kind="external_package",
                    name=name,
                    qualified_name=name,
                    properties={
                        "managers": sorted(payload["managers"]),
                        "versions": sorted(value for value in payload["versions"] if value),
                        "import_names": sorted(payload["import_names"]),
                    },
                    evidence=payload["evidence"][:5],
                ),
            )
            for file_node in file_nodes:
                properties = file_node.get("properties", {})
                names = {
                    _normalize_package_name(
                        str(item.get("name") or "")
                    )
                    for item in properties.get("declared_dependencies", [])
                }
                import_roots = {
                    _normalize_package_name(str(item.get("module") or "").split(".", 1)[0])
                    for item in properties.get("imports", [])
                    if int(item.get("level") or 0) == 0 and item.get("module")
                }
                if name in names or name in import_roots:
                    edges.append(
                        EdgeDraft(
                            file_node["stable_key"],
                            stable,
                            "depends_on",
                            0.9,
                            {"package": name},
                            file_node["file_path"],
                            1,
                            name,
                        )
                    )

        # Derived table nodes and definition edges.
        table_definitions: dict[str, list[tuple[dict[str, Any], int | None]]] = defaultdict(list)
        for file_node in file_nodes:
            properties = file_node.get("properties", {})
            for definition in properties.get("table_definition_lines", []):
                table_definitions[str(definition["name"])].append(
                    (file_node, definition.get("line"))
                )
            for table_name in properties.get("tables_defined", []):
                if table_name not in table_definitions:
                    table_definitions[str(table_name)].append((file_node, None))
        for table_name, definitions in table_definitions.items():
            stable = f"db_table:{table_name}"
            upsert_derived_node(
                project_id,
                NodeDraft(
                    stable_key=stable,
                    kind="db_table",
                    name=table_name,
                    qualified_name=table_name,
                    properties={"defined_in": sorted({item[0]["file_path"] for item in definitions})},
                    evidence=[
                        EvidenceDraft(
                            file_node["file_path"],
                            line or file_node.get("line_start") or 1,
                            line or file_node.get("line_start") or 1,
                            f"CREATE TABLE {table_name}",
                            "sql-schema",
                            0.98,
                        )
                        for file_node, line in definitions[:5]
                    ],
                ),
            )
            for file_node, line in definitions:
                edges.append(
                    EdgeDraft(
                        file_node["stable_key"],
                        stable,
                        "defines_table",
                        0.98,
                        {"table": table_name},
                        file_node["file_path"],
                        line,
                        f"CREATE TABLE {table_name}",
                    )
                )

        # File containment and handler edges.
        for node in nodes:
            path = node.get("file_path")
            if not path:
                continue
            file_key = f"file:{path}"
            if file_key not in node_by_key:
                continue
            if node["kind"] in {"symbol", "endpoint", "tool", "test", "service"}:
                edges.append(
                    EdgeDraft(
                        file_key,
                        node["stable_key"],
                        "defines",
                        evidence_file=path,
                        evidence_line=node.get("line_start"),
                    )
                )
            properties = node.get("properties", {})
            handler = properties.get("handler")
            if handler:
                relation = {
                    "endpoint": "routes_to",
                    "tool": "implemented_by",
                    "test": "targets",
                }.get(node["kind"])
                if relation:
                    edges.append(
                        EdgeDraft(
                            node["stable_key"],
                            str(handler),
                            relation,
                            evidence_file=path,
                            evidence_line=node.get("line_start"),
                        )
                    )
            if node["kind"] == "service":
                for dependency in properties.get("depends_on", []):
                    edges.append(
                        EdgeDraft(
                            node["stable_key"],
                            f"service:compose:{dependency}",
                            "depends_on",
                            1.0,
                            {"dependency": dependency},
                            path,
                            node.get("line_start"),
                            f"depends_on: {dependency}",
                        )
                    )

        # Resolve call references to symbols.
        symbols = [node for node in nodes if node["kind"] == "symbol"]
        by_qualified = {
            str(node.get("qualified_name")): node
            for node in symbols
            if node.get("qualified_name")
        }
        by_simple: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for node in symbols:
            by_simple[node["name"]].append(node)
        file_by_path = {node["file_path"]: node for node in file_nodes}
        file_aliases: dict[str, dict[str, str]] = {}
        for file_node in file_nodes:
            aliases: dict[str, str] = {}
            current_module = str(file_node.get("properties", {}).get("module") or "")
            is_package = str(file_node["file_path"]).endswith("/__init__.py") or file_node["file_path"] == "__init__.py"
            for import_item in file_node.get("properties", {}).get("imports", []):
                base, requested = _requested_module(import_item, current_module, is_package)
                alias = str(import_item.get("alias") or "")
                imported = str(import_item.get("imported") or "")
                if alias:
                    aliases[alias] = f"{base}.{alias}" if imported else requested
            file_aliases[str(file_node["file_path"])] = aliases

        def resolve_call(
            source: dict[str, Any],
            callee: str,
        ) -> tuple[dict[str, Any] | None, float]:
            qualified = str(source.get("qualified_name") or "")
            module = str(
                file_by_path.get(str(source.get("file_path")), {})
                .get("properties", {})
                .get("module")
                or ""
            )
            parts = callee.split(".")
            aliases = file_aliases.get(str(source.get("file_path")), {})
            candidates: list[str] = []
            if parts[0] in {"self", "cls"}:
                scope = qualified.rsplit(".", 1)[0]
                candidates.append(f"{scope}.{'.'.join(parts[1:])}")
            elif parts[0] in aliases:
                candidates.append(f"{aliases[parts[0]]}.{'.'.join(parts[1:])}" if len(parts) > 1 else aliases[parts[0]])
            elif len(parts) > 1:
                candidates.append(f"{module}.{callee}")
            else:
                candidates.append(f"{module}.{callee}")
                scope = qualified.rsplit(".", 1)[0] if "." in qualified else module
                candidates.append(f"{scope}.{callee}")
            for candidate in candidates:
                target = by_qualified.get(candidate)
                if target and target["id"] != source["id"]:
                    return target, 0.95
            simple = parts[-1]
            matches = [
                node for node in by_simple.get(simple, [])
                if not node.get("properties", {}).get("is_test")
            ]
            if len(matches) == 1 and matches[0]["id"] != source["id"]:
                return matches[0], 0.65
            return None, 0.0

        for source in symbols:
            for call in source.get("properties", {}).get("calls", []):
                target, confidence = resolve_call(source, str(call.get("name") or ""))
                if target:
                    edges.append(
                        EdgeDraft(
                            source["stable_key"],
                            target["stable_key"],
                            "calls",
                            confidence,
                            {"callee": call.get("name")},
                            source.get("file_path"),
                            call.get("line"),
                            str(call.get("snippet") or ""),
                        )
                    )

            sql_refs = source.get("properties", {}).get("sql_refs", [])
            for table_name in table_definitions:
                pattern = re.compile(rf"\b{re.escape(table_name)}\b", re.IGNORECASE)
                match_ref = next(
                    (
                        ref
                        for ref in sql_refs
                        if pattern.search(str(ref.get("text") or ""))
                    ),
                    None,
                )
                if match_ref:
                    edges.append(
                        EdgeDraft(
                            source["stable_key"],
                            f"db_table:{table_name}",
                            "accesses_table",
                            0.85,
                            {"table": table_name},
                            source.get("file_path"),
                            match_ref.get("line"),
                            str(match_ref.get("snippet") or ""),
                        )
                    )

        # Resolve test coverage from identifier names in test functions.
        for test_node in [node for node in nodes if node["kind"] == "test"]:
            for name in test_node.get("properties", {}).get("tested_names", []):
                matches = [
                    node
                    for node in by_simple.get(str(name), [])
                    if not node.get("properties", {}).get("is_test")
                    and node.get("file_path") != test_node.get("file_path")
                ]
                for target in matches[:5]:
                    edges.append(
                        EdgeDraft(
                            test_node["stable_key"],
                            target["stable_key"],
                            "covers",
                            0.7,
                            {"identifier": name},
                            test_node.get("file_path"),
                            test_node.get("line_start"),
                            str(name),
                        )
                    )

        # Add db_table nodes to node lookup and store all edges.
        insert_edges(project_id, edges)
        return len(edges)


knowledge_indexer = KnowledgeIndexer()
