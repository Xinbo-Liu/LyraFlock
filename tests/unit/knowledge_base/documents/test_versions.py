"""验证发布身份选择的知识库版本与合同快照使用同一生产定义。"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.common.release_identity import ReleaseIdentitySnapshot
from scripts.docs.knowledge_base.documents import filesystem_snapshot
from scripts.docs.knowledge_base.schema.primitives import KnowledgePackageError
from tests.unit.knowledge_base.documents._checksum_fixtures import write_release_identity


def test_knowledge_release_selection_reuses_common_snapshot_and_detects_drift(tmp_path: Path) -> None:
    """知识库只投影公共发布身份，并把读取后的身份漂移转换为领域异常。"""

    write_release_identity(tmp_path, "v1.2.3")
    release_identity = filesystem_snapshot.snapshot_knowledge_release_identity(tmp_path)

    assert isinstance(release_identity, ReleaseIdentitySnapshot)
    assert filesystem_snapshot.selected_knowledge_version(release_identity) == "v1.2.3"
    filesystem_snapshot.require_knowledge_release_identity_unchanged(release_identity)

    write_release_identity(tmp_path, "v1.2.4")
    with pytest.raises(KnowledgePackageError, match="知识库发布身份"):
        filesystem_snapshot.require_knowledge_release_identity_unchanged(release_identity)


@pytest.mark.parametrize("invalid_kind", ("missing", "invalid_json"))
def test_knowledge_release_snapshot_translates_initial_input_failures(
    tmp_path: Path,
    invalid_kind: str,
) -> None:
    """发布身份缺失或格式错误都必须在知识库边界转换为同一领域异常。"""

    if invalid_kind == "invalid_json":
        release_path = tmp_path / "release/current.json"
        release_path.parent.mkdir(parents=True)
        release_path.write_text("{invalid\n", encoding="utf-8", newline="\n")

    with pytest.raises(KnowledgePackageError, match="release/current.json|知识库发布身份"):
        filesystem_snapshot.snapshot_knowledge_release_identity(tmp_path)
