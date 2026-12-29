"""验证固定合同根快照的路径、版本和文件集合边界。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from scripts.common.file_identity import is_filesystem_link_or_reparse_point
from scripts.docs.knowledge_base.documents import filesystem_snapshot
from scripts.docs.knowledge_base.documents.paths import KNOWLEDGE_ROOT_RELATIVE_PATH
from scripts.docs.knowledge_base.schema.primitives import KnowledgePackageError
from tests.unit.knowledge_base._version_test_support import ALTERNATE_DOCUMENT_VERSION
from tests.unit.knowledge_base.documents._checksum_fixtures import (
    FIXTURE_DOCUMENT_VERSION,
    FROZEN,
    write_fixed_contract,
    write_manifest,
)


def test_root_snapshot_reads_only_the_fixed_contract(tmp_path: Path) -> None:
    """固定合同的任意同级目录内容不得进入根快照。"""

    contract_root = write_fixed_contract(tmp_path)
    unrelated = tmp_path / "docs/knowledge_base/unrelated"
    unrelated.mkdir(parents=True)
    (unrelated / "invalid.bin").write_bytes(b"ignored sibling payload")

    snapshot = filesystem_snapshot.validate_knowledge_root(
        tmp_path / KNOWLEDGE_ROOT_RELATIVE_PATH,
        repository_root=tmp_path,
    )

    assert snapshot.selected_snapshot.contract_root == contract_root
    assert snapshot.selected_snapshot.document_version == FIXTURE_DOCUMENT_VERSION
    snapshot.require_unchanged()


def test_root_snapshot_rejects_release_and_contract_version_mismatch(tmp_path: Path) -> None:
    """发布身份不得用版本值选择其他物理目录或接受内部版本漂移。"""

    contract_root = write_fixed_contract(tmp_path)
    (contract_root / "candidate-lock.json").write_text(
        f'{{"document_version":"{ALTERNATE_DOCUMENT_VERSION}"}}\n',
        encoding="utf-8",
        newline="\n",
    )
    write_manifest(contract_root)

    with pytest.raises(KnowledgePackageError, match="document_version"):
        filesystem_snapshot.validate_knowledge_root(
            tmp_path / KNOWLEDGE_ROOT_RELATIVE_PATH,
            repository_root=tmp_path,
        )


def test_root_snapshot_rejects_reparse_in_contract_parent_chain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """仓库根到固定合同的任一级链接化都必须阻断读取。"""

    write_fixed_contract(tmp_path)
    unsafe_parent = tmp_path / "docs"

    def simulated_probe(path: Path, *, metadata: os.stat_result) -> bool:
        """把仓库内 docs 父目录模拟成 junction/reparse point。"""

        return path == unsafe_parent or is_filesystem_link_or_reparse_point(path, metadata=metadata)

    monkeypatch.setattr(filesystem_snapshot, "is_filesystem_link_or_reparse_point", simulated_probe)

    with pytest.raises(KnowledgePackageError, match="父链"):
        filesystem_snapshot.validate_knowledge_root(
            tmp_path / KNOWLEDGE_ROOT_RELATIVE_PATH,
            repository_root=tmp_path,
        )


def test_fixed_contract_inventory_is_exact(tmp_path: Path) -> None:
    """固定合同只能包含内容清单声明的文件与摘要清单。"""

    contract_root = write_fixed_contract(tmp_path)
    (contract_root / "extra.md").write_text(FROZEN, encoding="utf-8", newline="\n")
    write_manifest(contract_root)

    with pytest.raises(KnowledgePackageError, match="文件固定集合不一致"):
        filesystem_snapshot.validate_knowledge_root(
            tmp_path / KNOWLEDGE_ROOT_RELATIVE_PATH,
            repository_root=tmp_path,
        )
