"""验证摘要清单的解析、排序、固定集合与路径安全边界。"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.docs.knowledge_base.documents.checksum_manifest import parse_checksum_manifest
from scripts.docs.knowledge_base.documents.filesystem_snapshot import snapshot_contract
from scripts.docs.knowledge_base.schema.primitives import KnowledgePackageError
from tests.unit.knowledge_base.documents._checksum_fixtures import (
    write_generic_contract,
)


@pytest.mark.parametrize("failure_kind", ("missing", "extra", "digest"))
def test_contract_snapshot_rejects_manifest_file_set_drift(tmp_path: Path, failure_kind: str) -> None:
    """漏登记、未登记文件与错误摘要都不能形成冻结的完整文件集。"""

    contract_root = tmp_path / "contract"
    write_generic_contract(contract_root)
    checksum_path = contract_root / "SHA256SUMS.txt"
    lines = checksum_path.read_text(encoding="utf-8").splitlines()
    if failure_kind == "missing":
        checksum_path.write_text(lines[0] + "\n", encoding="utf-8", newline="\n")
    elif failure_kind == "extra":
        (contract_root / "unlisted.txt").write_text("unexpected\n", encoding="utf-8", newline="\n")
    else:
        lines[0] = "0" * 64 + lines[0][64:]
        checksum_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    with pytest.raises(KnowledgePackageError):
        snapshot_contract(contract_root)


@pytest.mark.parametrize(
    "unsafe_path",
    (
        "../escape.md",
        "/absolute.md",
        "C:/absolute.md",
        "nested\\document.md",
        "nested//document.md",
        "nested/./document.md",
        "nested/../document.md",
        "SHA256SUMS.txt",
    ),
)
def test_manifest_parser_rejects_unsafe_paths(unsafe_path: str) -> None:
    """摘要路径不得逃逸、使用平台分隔符或登记清单自身。"""

    with pytest.raises(KnowledgePackageError):
        parse_checksum_manifest(f"{'0' * 64}  {unsafe_path}\n")


def test_manifest_parser_rejects_duplicate_unsorted_bom_and_crlf() -> None:
    """清单必须唯一、POSIX 排序、无 BOM 并只使用 LF。"""

    a = f"{'0' * 64}  a.md"
    b = f"{'1' * 64}  b.md"
    for source in (f"{b}\n{a}\n", f"{a}\n{a}\n", f"\ufeff{a}\n", f"{a}\r\n", f"{a}\n\n"):
        with pytest.raises(KnowledgePackageError):
            parse_checksum_manifest(source)
