from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class EvidenceDraft:
    file_path: str
    line_start: int | None
    line_end: int | None
    snippet: str
    extractor: str
    confidence: float = 1.0


@dataclass
class NodeDraft:
    stable_key: str
    kind: str
    name: str
    qualified_name: str | None = None
    file_path: str | None = None
    line_start: int | None = None
    line_end: int | None = None
    language: str | None = None
    properties: dict[str, Any] = field(default_factory=dict)
    evidence: list[EvidenceDraft] = field(default_factory=list)


@dataclass(frozen=True)
class EdgeDraft:
    source_key: str
    target_key: str
    kind: str
    confidence: float = 1.0
    properties: dict[str, Any] = field(default_factory=dict)
    evidence_file: str | None = None
    evidence_line: int | None = None
    evidence_snippet: str = ""


@dataclass
class FileFacts:
    path: str
    language: str
    sha256: str
    size_bytes: int
    extractor_version: str
    nodes: list[NodeDraft] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class IndexReport:
    project_id: int
    root_path: str
    status: str
    scanned_files: int = 0
    changed_files: int = 0
    deleted_files: int = 0
    unchanged_files: int = 0
    node_count: int = 0
    edge_count: int = 0
    errors: list[str] = field(default_factory=list)
    duration_ms: int = 0
    run_id: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)
