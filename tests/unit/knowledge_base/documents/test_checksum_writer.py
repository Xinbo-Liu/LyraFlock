"""验证固定合同摘要写入的幂等、CAS 与失败回滚边界。"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.docs.knowledge_base.documents import checksum_writer
from scripts.docs.knowledge_base.schema.primitives import KnowledgePackageError
from tests.unit.knowledge_base._version_test_support import ALTERNATE_DOCUMENT_VERSION
from tests.unit.knowledge_base.documents._checksum_fixtures import write_fixed_contract


@pytest.mark.parametrize("line_ending", (b"\r\n", b"\r"))
def test_checksum_sync_rejects_source_bytes_that_git_would_change(
    tmp_path: Path, line_ending: bytes,
) -> None:
    """不能给非 LF 原文发布自洽却在提交后失效的摘要，拒绝时保留原清单。"""
    contract_root = write_fixed_contract(tmp_path)
    readme, manifest = contract_root / "README.md", contract_root / "SHA256SUMS.txt"
    previous = manifest.read_bytes()
    readme.write_bytes(readme.read_bytes().replace(b"\n", line_ending))
    with pytest.raises(KnowledgePackageError, match="LF"):
        checksum_writer.synchronize_contract_checksum(tmp_path)
    assert manifest.read_bytes() == previous


def test_fixed_contract_checksum_sync_is_byte_idempotent(tmp_path: Path) -> None:
    """首次同步修复陈旧清单，第二次必须保持零字节变化。"""

    contract_root = write_fixed_contract(tmp_path)
    manifest = contract_root / "SHA256SUMS.txt"
    (contract_root / "README.md").write_text(
        "<!-- document-lifecycle: frozen -->\n\n# 已更新合同\n",
        encoding="utf-8",
        newline="\n",
    )
    before = manifest.read_bytes()

    assert checksum_writer.synchronize_contract_checksum(tmp_path) is True
    after = manifest.read_bytes()
    assert after != before
    assert checksum_writer.synchronize_contract_checksum(tmp_path) is False
    assert manifest.read_bytes() == after
    manifest_paths = [line.split("  ", 1)[1] for line in after.decode("utf-8").splitlines()]
    assert manifest_paths == sorted(manifest_paths)


def test_fixed_contract_checksum_sync_rejects_release_version_drift(tmp_path: Path) -> None:
    """发布身份与候选锁内部版本不一致时不得写入清单。"""

    contract_root = write_fixed_contract(tmp_path)
    manifest = contract_root / "SHA256SUMS.txt"
    before = manifest.read_bytes()
    (contract_root / "candidate-lock.json").write_text(
        f'{{"document_version":"{ALTERNATE_DOCUMENT_VERSION}"}}\n',
        encoding="utf-8",
        newline="\n",
    )

    with pytest.raises(KnowledgePackageError, match="document_version"):
        checksum_writer.synchronize_contract_checksum(tmp_path)

    assert manifest.read_bytes() == before


def test_fixed_contract_checksum_sync_preserves_competing_cas_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """清单在发布前被第三方替换时不得覆盖竞争写入。"""

    contract_root = write_fixed_contract(tmp_path)
    manifest = contract_root / "SHA256SUMS.txt"
    (contract_root / "README.md").write_text(
        "<!-- document-lifecycle: frozen -->\n\n# 已更新合同\n",
        encoding="utf-8",
        newline="\n",
    )
    competing = b"competing\n"
    original_publish = checksum_writer._publish_checksum

    def competing_publish(
        repository_root: Path,
        output_path: Path,
        rendered: str,
        current_payload: bytes | None,
    ) -> None:
        """在被测 CAS 之前写入第三方字节。"""

        manifest.write_bytes(competing)
        original_publish(repository_root, output_path, rendered, current_payload)

    monkeypatch.setattr(checksum_writer, "_publish_checksum", competing_publish)

    with pytest.raises(ValueError, match="变化|CAS|预期"):
        checksum_writer.synchronize_contract_checksum(tmp_path)

    assert manifest.read_bytes() == competing


def test_fixed_contract_checksum_sync_rolls_back_when_source_drifts_after_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """写后复核发现合同字节变化时恢复原清单并保留现场。"""

    contract_root = write_fixed_contract(tmp_path)
    manifest = contract_root / "SHA256SUMS.txt"
    readme = contract_root / "README.md"
    readme.write_text(
        "<!-- document-lifecycle: frozen -->\n\n# 待发布合同\n",
        encoding="utf-8",
        newline="\n",
    )
    previous_manifest = manifest.read_bytes()
    original_publish = checksum_writer._publish_checksum

    def drifting_publish(
        repository_root: Path,
        output_path: Path,
        rendered: str,
        current_payload: bytes | None,
    ) -> None:
        """在真实发布完成后模拟合同正文漂移。"""

        original_publish(repository_root, output_path, rendered, current_payload)
        readme.write_text(
            "<!-- document-lifecycle: frozen -->\n\n# 并发变化\n",
            encoding="utf-8",
            newline="\n",
        )

    monkeypatch.setattr(checksum_writer, "_publish_checksum", drifting_publish)

    with pytest.raises(KnowledgePackageError, match="摘要|变化"):
        checksum_writer.synchronize_contract_checksum(tmp_path)

    assert manifest.read_bytes() == previous_manifest
    assert "并发变化" in readme.read_text(encoding="utf-8")
