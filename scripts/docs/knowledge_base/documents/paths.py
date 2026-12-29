"""定义文档检查器使用的稳定包内路径；不保存正文或候选值。"""

from __future__ import annotations

from pathlib import Path
from typing import Final

SPECIFICATIONS_INDEX_PATH: Final[Path] = Path("specifications/README.md")
CANDIDATE_LOCK_PATH: Final[Path] = Path("candidate-lock.json")
KNOWLEDGE_ROOT_RELATIVE_PATH: Final[Path] = Path("docs/knowledge_base")
CONTRACT_RELATIVE_PATH: Final[Path] = KNOWLEDGE_ROOT_RELATIVE_PATH / "contract"
CHECKSUM_RELATIVE_PATH: Final[Path] = Path("SHA256SUMS.txt")
FROZEN_DOCUMENT_MARKER: Final[str] = "<!-- document-lifecycle: frozen -->"
GOVERNED_CONTRACT_CONTENT_FILES: Final[frozenset[Path]] = frozenset(
    {
        Path("README.md"),
        Path("architecture_and_selection.md"),
        Path("candidate-lock.json"),
        Path("specifications/README.md"),
        Path("specifications/control_plane.md"),
        Path("specifications/delivery_and_operations.md"),
        Path("specifications/evaluation.md"),
        Path("specifications/governance.md"),
        Path("specifications/query_and_answers.md"),
        Path("specifications/import_and_build.md"),
        Path("specifications/recovery.md"),
    }
)
