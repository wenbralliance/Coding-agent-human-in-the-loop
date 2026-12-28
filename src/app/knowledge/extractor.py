from __future__ import annotations

import ast
import json
import re
import tomllib
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from app.knowledge.models import EvidenceDraft, FileFacts, NodeDraft


EXTRACTOR_VERSION = "kg-extractor-1.3"

LANGUAGE_BY_SUFFIX = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".json": "json",
    ".toml": "toml",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".sql": "sql",
    ".html": "html",
    ".css": "css",
    ".md": "markdown",
    ".ps1": "powershell",
    ".sh": "shell",
}

IGNORED_DIRECTORIES = {
    ".git",
    ".idea",
    ".venv",
    ".venv-ragas",
    ".uv-cache",
    ".kg-eval",
    "session_worktrees",
    "__pycache__",
    "node_modules",
    "dist",
    "logs",
    "data",
    "workspace",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "coverage",
    "htmlcov",
}

EXCLUDED_FILE_PATTERNS = (
    re.compile(r"^\.env(?:\.|$)"),
    re.compile(r"(?:^|/)(?:credentials?|secrets?)[^/]*$", re.IGNORECASE),
    re.compile(r"\.(?:pem|key|p12|pfx|odttf)$", re.IGNORECASE),
    re.compile(r"(?:^|/)id_(?:rsa|ed25519)(?:\.pub)?$", re.IGNORECASE),
)

SQL_TABLE_PATTERN = re.compile(
    r"CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?\s+[`\"\[]?([A-Za-z_]\w*)",
    re.IGNORECASE,
)
SQL_HINT_PATTERN = re.compile(
    r"\b(?:SELECT|INSERT\s+INTO|UPDATE|DELETE\s+FROM|CREATE\s+TABLE|ALTER\s+TABLE|DROP\s+TABLE)\b",
    re.IGNORECASE,
)
HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}


def detect_language(relative_path: str) -> str | None:
    filename = PurePosixPath(relative_path).name.lower()
    if filename in {"dockerfile", "containerfile"} or filename.startswith("dockerfile."):
        return "dockerfile"
    suffix = PurePosixPath(relative_path).suffix.lower()
    return LANGUAGE_BY_SUFFIX.get(suffix)


def is_excluded_path(relative_path: str) -> bool:
    normalized = relative_path.replace("\\", "/")
    return any(pattern.search(normalized) for pattern in EXCLUDED_FILE_PATTERNS)


def _line_snippet(lines: list[str], line: int | None) -> str:
    if line is None or line < 1 or line > len(lines):
        return ""
    return re.sub(r"\s+", " ", lines[line - 1].strip())[:240]


def _module_name(relative_path: str) -> str:
    parts = list(PurePosixPath(relative_path).parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    if parts and parts[-1] == "__init__.py":
        parts = parts[:-1]
    elif parts:
        parts[-1] = PurePosixPath(parts[-1]).stem
    return ".".join(part for part in parts if part not in {"", "."})


def _dotted_name(node: ast.AST | None) -> str:
    if node is None:
        return ""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    if isinstance(node, ast.Call):
        return _dotted_name(node.func)
    return ""


def _decorator_name(node: ast.AST) -> str:
    target = node.func if isinstance(node, ast.Call) else node
    return _dotted_name(target)


class _CallCollector(ast.NodeVisitor):
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        return

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        return

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        return

    def visit_Call(self, node: ast.Call) -> None:
        name = _dotted_name(node.func)
        if name:
            self.calls.append({"name": name, "line": getattr(node, "lineno", None)})
        self.generic_visit(node)


class _IdentifierCollector(ast.NodeVisitor):
    def __init__(self) -> None:
        self.names: set[str] = set()

    def visit_Name(self, node: ast.Name) -> None:
        if len(node.id) >= 3:
            self.names.add(node.id)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if len(node.attr) >= 3:
            self.names.add(node.attr)
        self.generic_visit(node)


def _calls_in_body(
    body: list[ast.stmt],
    lines: list[str],
) -> list[dict[str, Any]]:
    collector = _CallCollector()
    for statement in body:
        collector.visit(statement)
    for call in collector.calls:
        call["snippet"] = _line_snippet(lines, call.get("line"))
    return collector.calls


def _sql_refs_in_body(body: list[ast.stmt], lines: list[str]) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    seen: set[tuple[str, int | None]] = set()
    for statement in body:
        for node in ast.walk(statement):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            text = node.value
            if len(text) > 20_000 or not SQL_HINT_PATTERN.search(text):
                continue
            line = getattr(node, "lineno", None)
            key = (text[:500], line)
            if key in seen:
                continue
            seen.add(key)
            refs.append(
                {
                    "text": text[:20_000],
                    "line": line,
                    "snippet": _line_snippet(lines, line),
                }
            )
    return refs


def _extract_python(path: str, text: str, sha256: str, size_bytes: int) -> FileFacts:
    lines = text.splitlines()
    module = _module_name(path)
    file_key = f"file:{path}"
    try:
        tree = ast.parse(text, filename=path)
    except SyntaxError as exc:
        return FileFacts(
            path=path,
            language="python",
            sha256=sha256,
            size_bytes=size_bytes,
            extractor_version=EXTRACTOR_VERSION,
            nodes=[
                NodeDraft(
                    stable_key=file_key,
                    kind="file",
                    name=PurePosixPath(path).name,
                    qualified_name=module,
                    file_path=path,
                    line_start=1,
                    line_end=max(1, len(lines)),
                    language="python",
                    properties={"module": module, "parse_error": str(exc)},
                    evidence=[
                        EvidenceDraft(path, 1, 1, _line_snippet(lines, 1), "python-ast", 0.5)
                    ],
                )
            ],
            errors=[f"{path}:{exc.lineno}: {exc.msg}"],
        )

    imports: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(
                    {
                        "module": alias.name,
                        "imported": "",
                        "alias": alias.asname or alias.name.split(".")[0],
                        "level": 0,
                        "line": node.lineno,
                    }
                )
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imports.append(
                    {
                        "module": node.module or "",
                        "imported": alias.name,
                        "alias": alias.asname or alias.name,
                        "level": node.level,
                        "line": node.lineno,
                    }
                )

    table_matches = list(SQL_TABLE_PATTERN.finditer(text))
    tables_defined = sorted({match.group(1) for match in table_matches})
    table_definition_lines = [
        {
            "name": match.group(1),
            "line": text.count("\n", 0, match.start()) + 1,
        }
        for match in table_matches
    ]
    is_test_file = (
        PurePosixPath(path).name.startswith("test_")
        or "tests" in PurePosixPath(path).parts
    )
    file_node = NodeDraft(
        stable_key=file_key,
        kind="file",
        name=PurePosixPath(path).name,
        qualified_name=module,
        file_path=path,
        line_start=1,
        line_end=max(1, len(lines)),
        language="python",
        properties={
            "module": module,
            "line_count": len(lines),
            "imports": imports,
            "tables_defined": [] if is_test_file else tables_defined,
            "table_definition_lines": [] if is_test_file else table_definition_lines,
            "fixture_tables": tables_defined if is_test_file else [],
        },
        evidence=[
            EvidenceDraft(
                path,
                1,
                1,
                _line_snippet(lines, 1),
                "python-ast",
                1.0,
            )
        ],
    )
    nodes: list[NodeDraft] = [file_node]

    def add_symbol(
        node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
        scope: list[str],
    ) -> str:
        qualified = ".".join(part for part in [module, *scope, node.name] if part)
        stable_key = f"symbol:{qualified}"
        symbol_type = (
            "class"
            if isinstance(node, ast.ClassDef)
            else ("async_function" if isinstance(node, ast.AsyncFunctionDef) else "function")
        )
        if scope and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbol_type = "method" if len(scope) >= 1 else symbol_type
        decorators = [_decorator_name(item) for item in node.decorator_list]
        calls = (
            _calls_in_body(node.body, lines)
            if not isinstance(node, ast.ClassDef)
            else []
        )
        sql_refs = _sql_refs_in_body(node.body, lines)
        tested_names: list[str] = []
        is_test = is_test_file and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
        if is_test:
            identifiers = _IdentifierCollector()
            for statement in node.body:
                identifiers.visit(statement)
            tested_names = sorted(identifiers.names - {node.name})
        start = getattr(node, "lineno", 1)
        end = getattr(node, "end_lineno", start) or start
        namespace = scope[:-1] if scope and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else scope
        nodes.append(
            NodeDraft(
                stable_key=stable_key,
                kind="symbol",
                name=node.name,
                qualified_name=qualified,
                file_path=path,
                line_start=start,
                line_end=end,
                language="python",
                properties={
                    "symbol_type": symbol_type,
                    "parent": ".".join(part for part in [module, *namespace] if part),
                    "decorators": decorators,
                    "calls": calls,
                    "sql_refs": sql_refs,
                    "is_test": is_test,
                    "tested_names": tested_names,
                },
                evidence=[
                    EvidenceDraft(
                        path,
                        start,
                        min(end, start + 2),
                        _line_snippet(lines, start),
                        "python-ast",
                        1.0,
                    )
                ],
            )
        )

        if is_test:
            test_key = f"test:{qualified}"
            nodes.append(
                NodeDraft(
                    stable_key=test_key,
                    kind="test",
                    name=node.name,
                    qualified_name=qualified,
                    file_path=path,
                    line_start=start,
                    line_end=end,
                    language="python",
                    properties={"handler": stable_key, "tested_names": tested_names},
                    evidence=[
                        EvidenceDraft(
                            path,
                            start,
                            min(end, start + 2),
                            _line_snippet(lines, start),
                            "python-ast",
                            1.0,
                        )
                    ],
                )
            )

        for decorator in node.decorator_list:
            dotted = _decorator_name(decorator)
            base = dotted.rsplit(".", 1)[-1] if dotted else ""
            if base == "tool" and not is_test_file:
                tool_key = f"tool:{qualified}"
                nodes.append(
                    NodeDraft(
                        stable_key=tool_key,
                        kind="tool",
                        name=node.name,
                        qualified_name=qualified,
                        file_path=path,
                        line_start=getattr(decorator, "lineno", start),
                        line_end=getattr(decorator, "end_lineno", getattr(decorator, "lineno", start)),
                        language="python",
                        properties={"handler": stable_key, "decorator": dotted},
                        evidence=[
                            EvidenceDraft(
                                path,
                                getattr(decorator, "lineno", start),
                                getattr(decorator, "lineno", start),
                                _line_snippet(lines, getattr(decorator, "lineno", start)),
                                "python-tool-decorator",
                                1.0,
                            )
                        ],
                    )
                )
            if (
                base in HTTP_METHODS
                and isinstance(decorator, ast.Call)
                and decorator.args
                and isinstance(decorator.args[0], ast.Constant)
                and isinstance(decorator.args[0].value, str)
                and decorator.args[0].value.startswith("/")
            ):
                route = decorator.args[0].value
                method = base.upper()
                line = getattr(decorator, "lineno", start)
                endpoint_key = f"endpoint:{method}:{route}:{module}:{line}"
                nodes.append(
                    NodeDraft(
                        stable_key=endpoint_key,
                        kind="endpoint",
                        name=f"{method} {route}",
                        qualified_name=f"{module}:{method}:{route}",
                        file_path=path,
                        line_start=line,
                        line_end=line,
                        language="python",
                        properties={
                            "method": method,
                            "route": route,
                            "handler": stable_key,
                        },
                        evidence=[
                            EvidenceDraft(
                                path,
                                line,
                                line,
                                _line_snippet(lines, line),
                                "python-route-decorator",
                                1.0,
                            )
                        ],
                    )
                )
        return stable_key

    def discover(statements: list[ast.stmt], scope: list[str]) -> None:
        for statement in statements:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                add_symbol(statement, scope)
                discover(statement.body, [*scope, statement.name])
                continue
            for field_name in ("body", "orelse", "finalbody"):
                nested = getattr(statement, field_name, None)
                if isinstance(nested, list):
                    discover(nested, scope)
            if isinstance(statement, ast.Try):
                for handler in statement.handlers:
                    discover(handler.body, scope)

    discover(tree.body, [])
    return FileFacts(
        path=path,
        language="python",
        sha256=sha256,
        size_bytes=size_bytes,
        extractor_version=EXTRACTOR_VERSION,
        nodes=nodes,
    )


def _extract_javascript(path: str, text: str, sha256: str, size_bytes: int) -> FileFacts:
    lines = text.splitlines()
    file_key = f"file:{path}"
    nodes = [
        NodeDraft(
            stable_key=file_key,
            kind="file",
            name=PurePosixPath(path).name,
            qualified_name=path,
            file_path=path,
            line_start=1,
            line_end=max(1, len(lines)),
            language=detect_language(path) or "javascript",
            properties={"path": path, "line_count": len(lines)},
            evidence=[
                EvidenceDraft(path, 1, 1, _line_snippet(lines, 1), "js-regex", 0.7)
            ],
        )
    ]
    for index, line in enumerate(lines, 1):
        match = re.search(
            r"(?:^|\s)(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(",
            line,
        )
        symbol_type = "function"
        if not match:
            match = re.search(r"(?:^|\s)class\s+([A-Za-z_$][\w$]*)", line)
            symbol_type = "class"
        if match:
            name = match.group(1)
            qualified = f"{path}:{name}"
            nodes.append(
                NodeDraft(
                    stable_key=f"symbol:{qualified}",
                    kind="symbol",
                    name=name,
                    qualified_name=qualified,
                    file_path=path,
                    line_start=index,
                    line_end=index,
                    language=detect_language(path) or "javascript",
                    properties={"symbol_type": symbol_type, "calls": []},
                    evidence=[
                        EvidenceDraft(path, index, index, _line_snippet(lines, index), "js-regex", 0.7)
                    ],
                )
            )
    return FileFacts(
        path=path,
        language=detect_language(path) or "javascript",
        sha256=sha256,
        size_bytes=size_bytes,
        extractor_version=EXTRACTOR_VERSION,
        nodes=nodes,
    )


def _extract_package_json(path: str, text: str, sha256: str, size_bytes: int) -> FileFacts:
    lines = text.splitlines()
    dependencies: list[dict[str, str]] = []
    errors: list[str] = []
    try:
        payload = json.loads(text)
        for group in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            values = payload.get(group) or {}
            if isinstance(values, dict):
                dependencies.extend(
                    {"name": str(name), "version": str(version), "group": group}
                    for name, version in values.items()
                )
    except json.JSONDecodeError as exc:
        errors.append(f"{path}: {exc}")
    node = NodeDraft(
        stable_key=f"file:{path}",
        kind="config",
        name=PurePosixPath(path).name,
        qualified_name=path,
        file_path=path,
        line_start=1,
        line_end=max(1, len(lines)),
        language="json",
        properties={"declared_dependencies": dependencies},
        evidence=[
            EvidenceDraft(path, 1, 1, _line_snippet(lines, 1), "npm-manifest", 1.0)
        ],
    )
    return FileFacts(
        path=path,
        language="json",
        sha256=sha256,
        size_bytes=size_bytes,
        extractor_version=EXTRACTOR_VERSION,
        nodes=[node],
        errors=errors,
    )


def _dependency_name(specification: str) -> str:
    return re.split(r"[<>=!~;\[\s]", specification, maxsplit=1)[0].strip()


def _extract_pyproject(path: str, text: str, sha256: str, size_bytes: int) -> FileFacts:
    lines = text.splitlines()
    dependencies: list[dict[str, str]] = []
    errors: list[str] = []
    try:
        payload = tomllib.loads(text)
        project = payload.get("project") or {}
        for specification in project.get("dependencies") or []:
            name = _dependency_name(str(specification))
            if name:
                dependencies.append(
                    {"name": name, "version": str(specification), "group": "dependencies"}
                )
    except tomllib.TOMLDecodeError as exc:
        errors.append(f"{path}: {exc}")
    node = NodeDraft(
        stable_key=f"file:{path}",
        kind="config",
        name=PurePosixPath(path).name,
        qualified_name=path,
        file_path=path,
        line_start=1,
        line_end=max(1, len(lines)),
        language="toml",
        properties={"declared_dependencies": dependencies},
        evidence=[
            EvidenceDraft(path, 1, 1, _line_snippet(lines, 1), "pyproject", 1.0)
        ],
    )
    return FileFacts(
        path=path,
        language="toml",
        sha256=sha256,
        size_bytes=size_bytes,
        extractor_version=EXTRACTOR_VERSION,
        nodes=[node],
        errors=errors,
    )


def _yaml_key_line(lines: list[str], key: str, *, indent: int = 2) -> int:
    pattern = re.compile(rf"^\s{{{indent}}}{re.escape(key)}\s*:")
    for index, line in enumerate(lines, 1):
        if pattern.match(line):
            return index
    return 1


def _safe_environment_keys(value: Any) -> list[str]:
    if isinstance(value, dict):
        return sorted(str(key) for key in value)
    if isinstance(value, list):
        return sorted(
            str(item).split("=", 1)[0]
            for item in value
            if isinstance(item, str) and item.strip()
        )
    return []


def _extract_yaml_manifest(
    path: str,
    text: str,
    sha256: str,
    size_bytes: int,
) -> FileFacts:
    lines = text.splitlines()
    nodes: list[NodeDraft] = []
    errors: list[str] = []
    file_key = f"file:{path}"
    filename = PurePosixPath(path).name.lower()
    is_compose_name = filename in {"docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"}
    try:
        documents = list(yaml.safe_load_all(text))
    except yaml.YAMLError as exc:
        documents = []
        errors.append(f"{path}: {exc}")

    service_properties: dict[str, Any] = {}
    for document in documents:
        if not isinstance(document, dict):
            continue
        services = document.get("services")
        if is_compose_name and isinstance(services, dict):
            service_properties["manifest"] = "docker-compose"
            for service_name, service_config in services.items():
                if not isinstance(service_config, dict):
                    service_config = {}
                depends_on = service_config.get("depends_on") or []
                if isinstance(depends_on, dict):
                    dependencies = sorted(str(name) for name in depends_on)
                elif isinstance(depends_on, list):
                    dependencies = sorted(str(name) for name in depends_on)
                else:
                    dependencies = []
                line = _yaml_key_line(lines, str(service_name))
                nodes.append(
                    NodeDraft(
                        stable_key=f"service:compose:{service_name}",
                        kind="service",
                        name=str(service_name),
                        qualified_name=f"compose:{service_name}",
                        file_path=path,
                        line_start=line,
                        line_end=line,
                        language="yaml",
                        properties={
                            "source": "docker-compose",
                            "image": service_config.get("image"),
                            "build": service_config.get("build"),
                            "ports": service_config.get("ports") or [],
                            "depends_on": dependencies,
                            "environment_keys": _safe_environment_keys(
                                service_config.get("environment")
                            ),
                        },
                        evidence=[
                            EvidenceDraft(
                                path,
                                line,
                                line,
                                f"{service_name}:",
                                "docker-compose",
                                1.0,
                            )
                        ],
                    )
                )

        kind = str(document.get("kind") or "")
        metadata = document.get("metadata") or {}
        name = str(metadata.get("name") or "") if isinstance(metadata, dict) else ""
        if kind in {
            "Deployment",
            "StatefulSet",
            "DaemonSet",
            "Job",
            "CronJob",
            "Service",
            "Ingress",
        } and name:
            spec = document.get("spec") or {}
            containers: list[str] = []
            if isinstance(spec, dict):
                template = spec.get("template") or {}
                pod_spec = template.get("spec") or {} if isinstance(template, dict) else {}
                if isinstance(pod_spec, dict):
                    for container in pod_spec.get("containers") or []:
                        if isinstance(container, dict) and container.get("image"):
                            containers.append(str(container["image"]))
            line = _yaml_key_line(lines, name, indent=0)
            if line == 1:
                line = _yaml_key_line(lines, name, indent=2)
            namespace = str(metadata.get("namespace") or "default")
            nodes.append(
                NodeDraft(
                    stable_key=f"service:k8s:{kind}:{namespace}:{name}",
                    kind="service",
                    name=name,
                    qualified_name=f"kubernetes:{namespace}:{name}",
                    file_path=path,
                    line_start=line,
                    line_end=line,
                    language="yaml",
                    properties={
                        "source": "kubernetes",
                        "workload_kind": kind,
                        "namespace": namespace,
                        "images": sorted(set(containers)),
                    },
                    evidence=[
                        EvidenceDraft(
                            path,
                            line,
                            line,
                            f"{kind} {namespace}/{name}",
                            "kubernetes-manifest",
                            1.0,
                        )
                    ],
                )
            )

        if document.get("openapi") and isinstance(document.get("paths"), dict):
            for route, operations in document["paths"].items():
                if not isinstance(operations, dict):
                    continue
                for method in sorted(operations):
                    method_upper = str(method).upper()
                    if method_upper not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}:
                        continue
                    line = _yaml_key_line(lines, str(route), indent=2)
                    nodes.append(
                        NodeDraft(
                            stable_key=f"endpoint:{method_upper}:{route}:{path}",
                            kind="endpoint",
                            name=f"{method_upper} {route}",
                            qualified_name=f"openapi:{method_upper}:{route}",
                            file_path=path,
                            line_start=line,
                            line_end=line,
                            language="yaml",
                            properties={
                                "method": method_upper,
                                "route": str(route),
                                "source": "openapi",
                            },
                            evidence=[
                                EvidenceDraft(
                                    path,
                                    line,
                                    line,
                                    f"{method_upper} {route}",
                                    "openapi",
                                    1.0,
                                )
                            ],
                        )
                    )

    nodes.insert(
        0,
        NodeDraft(
            stable_key=file_key,
            kind="config",
            name=PurePosixPath(path).name,
            qualified_name=path,
            file_path=path,
            line_start=1,
            line_end=max(1, len(lines)),
            language="yaml",
            properties=service_properties,
            evidence=[
                EvidenceDraft(path, 1, 1, _line_snippet(lines, 1), "yaml-manifest", 0.9)
            ],
        ),
    )
    return FileFacts(
        path=path,
        language="yaml",
        sha256=sha256,
        size_bytes=size_bytes,
        extractor_version=EXTRACTOR_VERSION,
        nodes=nodes,
        errors=errors,
    )


def extract_file(relative_path: str, raw: bytes) -> FileFacts:
    import hashlib

    path = relative_path.replace("\\", "/")
    language = detect_language(path) or "text"
    sha256 = hashlib.sha256(raw).hexdigest()
    text = raw.decode("utf-8", errors="replace")
    if path.endswith(".py"):
        return _extract_python(path, text, sha256, len(raw))
    if path.endswith(".json") and PurePosixPath(path).name == "package.json":
        return _extract_package_json(path, text, sha256, len(raw))
    if path.endswith(".toml") and PurePosixPath(path).name == "pyproject.toml":
        return _extract_pyproject(path, text, sha256, len(raw))
    if detect_language(path) == "yaml":
        return _extract_yaml_manifest(path, text, sha256, len(raw))
    if detect_language(path) in {"javascript", "typescript"}:
        return _extract_javascript(path, text.replace("\\", "/"), sha256, len(raw))

    lines = text.splitlines()
    tables = sorted({match.group(1) for match in SQL_TABLE_PATTERN.finditer(text)})
    kind = "config" if language in {"json", "toml", "yaml"} else "file"
    node = NodeDraft(
        stable_key=f"file:{path}",
        kind=kind,
        name=PurePosixPath(path).name,
        qualified_name=path,
        file_path=path,
        line_start=1,
        line_end=max(1, len(lines)),
        language=language,
        properties={
            "line_count": len(lines),
            "tables_defined": tables if language == "sql" else [],
        },
        evidence=[
            EvidenceDraft(path, 1, 1, _line_snippet(lines, 1), "text-file", 0.8)
        ],
    )
    return FileFacts(
        path=path,
        language=language,
        sha256=sha256,
        size_bytes=len(raw),
        extractor_version=EXTRACTOR_VERSION,
        nodes=[node],
    )
