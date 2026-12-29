"""验证合同快照的文件类型、路径身份与读后变化防护。"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.common.file_identity import is_filesystem_link_or_reparse_point
from scripts.docs.knowledge_base.documents import filesystem_snapshot
from scripts.docs.knowledge_base.documents.paths import FROZEN_DOCUMENT_MARKER
from scripts.docs.knowledge_base.schema.primitives import KnowledgePackageError
from tests.unit.knowledge_base.documents._checksum_fixtures import (
    FROZEN,
    write_generic_contract,
    write_manifest,
)


def test_contract_snapshot_accepts_flat_and_recursive_contracts(tmp_path: Path) -> None:
    """固定合同允许安全递归读取，嵌套目录仍必须声明职责 README。"""

    flat = tmp_path / "contract"
    nested = tmp_path / "nested-contract"
    write_generic_contract(flat)
    write_generic_contract(nested, nested=True)

    assert len(filesystem_snapshot.snapshot_contract(flat).content_files) == 2
    assert len(filesystem_snapshot.snapshot_contract(nested).content_files) == 5


@pytest.mark.parametrize("marker_count", (0, 2))
def test_contract_snapshot_requires_exactly_one_frozen_marker(tmp_path: Path, marker_count: int) -> None:
    """任意层级 Markdown 缺失或重复冻结标记时均失败关闭。"""

    contract_root = tmp_path / "contract"
    write_generic_contract(contract_root)
    source = (FROZEN_DOCUMENT_MARKER + "\n") * marker_count + "# 文档\n"
    (contract_root / "README.md").write_text(source, encoding="utf-8", newline="\n")
    write_manifest(contract_root)

    with pytest.raises(KnowledgePackageError, match="lifecycle marker"):
        filesystem_snapshot.snapshot_contract(contract_root)


def test_contract_snapshot_rejects_missing_nested_readme_and_utf8_bom(tmp_path: Path) -> None:
    """嵌套职责缺失或受治理文本带 BOM 都不能被摘要掩盖。"""

    contract_root = tmp_path / "contract"
    write_generic_contract(contract_root)
    (contract_root / "nested").mkdir()
    (contract_root / "nested/contract.txt").write_text("contract\n", encoding="utf-8", newline="\n")
    write_manifest(contract_root)
    with pytest.raises(KnowledgePackageError, match="职责 README"):
        filesystem_snapshot.snapshot_contract(contract_root)

    (contract_root / "nested/README.md").write_bytes(b"\xef\xbb\xbf" + FROZEN.encode())
    write_manifest(contract_root)
    with pytest.raises(KnowledgePackageError, match="BOM"):
        filesystem_snapshot.snapshot_contract(contract_root)


def test_contract_snapshot_rejects_simulated_reparse_point(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无特权测试也必须证明递归发现拒绝链接与 Windows reparse point。"""

    contract_root = tmp_path / "contract"
    write_generic_contract(contract_root, nested=True)
    unsafe_target = contract_root / "specifications/child/contract.txt"

    def simulated_probe(path: Path, *, metadata: os.stat_result) -> bool:
        """仅把选定测试文件模拟为 reparse point。"""

        return path == unsafe_target or is_filesystem_link_or_reparse_point(path, metadata=metadata)

    monkeypatch.setattr(filesystem_snapshot, "is_filesystem_link_or_reparse_point", simulated_probe)
    with pytest.raises(KnowledgePackageError, match="reparse point"):
        filesystem_snapshot.snapshot_contract(contract_root)


def test_contract_snapshot_rejects_hardlinked_file(tmp_path: Path) -> None:
    """合同快照拒绝实际多链接文件，链接准备失败时保留原始错误。"""

    contract_root = tmp_path / "contract"
    write_generic_contract(contract_root)
    os.link(contract_root / "README.md", contract_root / "linked.md")

    with pytest.raises(KnowledgePackageError, match="单链接"):
        filesystem_snapshot.snapshot_contract(contract_root, require_checksum=False)


def test_contract_snapshot_rejects_simulated_special_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """普通路径被换成 FIFO 等特殊类型时必须在读取内容前失败。"""

    contract_root = tmp_path / "contract"
    write_generic_contract(contract_root)
    unsafe_target = contract_root / "README.md"
    original_lstat = os.lstat

    def simulated_lstat(path: os.PathLike[str] | str) -> os.stat_result:
        """只把目标文件的模式位替换为 FIFO。"""

        metadata = original_lstat(path)
        if Path(path) != unsafe_target:
            return metadata
        fields = list(metadata)
        fields[0] = stat.S_IFIFO
        return os.stat_result(fields)

    def ordinary_probe(_path: Path, *, metadata: os.stat_result) -> bool:
        """隔离特殊类型断言，不让公共 reparse 探针读取模拟元数据扩展字段。"""

        return False

    monkeypatch.setattr(os, "lstat", simulated_lstat)
    monkeypatch.setattr(filesystem_snapshot, "is_filesystem_link_or_reparse_point", ordinary_probe)
    with pytest.raises(KnowledgePackageError, match="单链接普通文件"):
        filesystem_snapshot.snapshot_contract(contract_root, require_checksum=False)


def test_contract_snapshot_rejects_cross_platform_case_collision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """大小写敏感宿主上也必须拒绝跨平台会折叠成同一路径的两个文件。"""

    contract_root = tmp_path / "contract"
    write_generic_contract(contract_root)
    original_scandir = os.scandir

    class FakeScan:
        """为版本根追加一个只用于碰撞判断的虚拟目录项。"""

        def __enter__(self) -> list[object]:
            real_entries: list[object] = list(original_scandir(contract_root))
            real_entries.append(SimpleNamespace(name="readme.md", path=str(contract_root / "readme.md")))
            return real_entries

        def __exit__(self, *_arguments: object) -> None:
            return None

    def simulated_scandir(path: os.PathLike[str] | str) -> object:
        """只替换被测版本根的目录枚举。"""

        if Path(path) == contract_root:
            return FakeScan()
        return original_scandir(path)

    monkeypatch.setattr(os, "scandir", simulated_scandir)
    with pytest.raises(KnowledgePackageError, match="大小写冲突"):
        filesystem_snapshot.snapshot_contract(contract_root, require_checksum=False)


def test_snapshot_detects_file_added_after_stable_read(tmp_path: Path) -> None:
    """快照形成后的同目录新增文件也必须使后续 CAS 前复核失败。"""

    contract_root = tmp_path / "contract"
    write_generic_contract(contract_root)
    snapshot = filesystem_snapshot.snapshot_contract(contract_root)
    (contract_root / "late.txt").write_text("late\n", encoding="utf-8", newline="\n")

    with pytest.raises(KnowledgePackageError, match="变化"):
        snapshot.require_unchanged()


def test_snapshot_rejects_same_size_rewrite_with_restored_mtime(tmp_path: Path) -> None:
    """Windows 可恢复 mtime，最终核对仍必须按原始字节发现同长度原地改写。"""

    contract_root = tmp_path / "contract"
    write_generic_contract(contract_root)
    snapshot = filesystem_snapshot.snapshot_contract(contract_root)
    readme = contract_root / "README.md"
    original_metadata = os.stat(readme)
    original_payload = readme.read_bytes()
    rewritten_payload = original_payload.replace("文".encode(), "章".encode(), 1)
    assert len(rewritten_payload) == len(original_payload)
    readme.write_bytes(rewritten_payload)
    os.utime(
        readme,
        ns=(original_metadata.st_atime_ns, original_metadata.st_mtime_ns),
    )

    with pytest.raises((KnowledgePackageError, ValueError), match="变化"):
        snapshot.require_unchanged()
