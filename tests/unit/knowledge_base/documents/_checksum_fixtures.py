"""提供摘要测试共享的最小固定合同构造器。

本模块只创建输入夹具；不调用被测摘要渲染算法生成期望值。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from scripts.common.generated_documents import RELEASE_MANIFEST_PATH
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.docs.knowledge_base.documents.paths import (
    CONTRACT_RELATIVE_PATH,
    FROZEN_DOCUMENT_MARKER,
    GOVERNED_CONTRACT_CONTENT_FILES,
)
from tests.unit.knowledge_base._version_test_support import GENERIC_DOCUMENT_VERSION

FROZEN = FROZEN_DOCUMENT_MARKER + "\n\n# 文档\n"
FIXTURE_DOCUMENT_VERSION = GENERIC_DOCUMENT_VERSION


def write_release_identity(repository_root: Path, version: str) -> None:
    """写入选择固定知识库合同版本的最小合法发布身份。"""

    release_path = repository_root / "release/current.json"
    release_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.loads((REPOSITORY_ROOT / RELEASE_MANIFEST_PATH).read_bytes())
    if not isinstance(payload, dict) or not isinstance(payload.get("module_versions"), dict):
        raise AssertionError("仓库发布身份夹具结构无效")
    payload["module_versions"]["knowledge_base_contract"] = version
    release_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def write_manifest(contract_root: Path) -> None:
    """从测试合同现有普通文件写入稳定排序摘要，不复用被测渲染器。"""

    files = sorted(
        (
            path.relative_to(contract_root)
            for path in contract_root.rglob("*")
            if path.is_file() and path.name != "SHA256SUMS.txt"
        ),
        key=lambda path: path.as_posix(),
    )
    lines = [f"{hashlib.sha256((contract_root / path).read_bytes()).hexdigest()}  {path.as_posix()}" for path in files]
    (contract_root / "SHA256SUMS.txt").write_bytes(("\n".join(lines) + "\n").encode("utf-8"))


def write_generic_contract(contract_root: Path, *, nested: bool = False) -> None:
    """创建用于文件系统边界测试的最小固定合同。"""

    contract_root.mkdir(parents=True)
    (contract_root / "README.md").write_text(FROZEN, encoding="utf-8", newline="\n")
    (contract_root / "architecture_and_selection.md").write_text(FROZEN, encoding="utf-8", newline="\n")
    if nested:
        (contract_root / "specifications/child").mkdir(parents=True)
        (contract_root / "specifications/README.md").write_text(FROZEN, encoding="utf-8", newline="\n")
        (contract_root / "specifications/child/README.md").write_text(FROZEN, encoding="utf-8", newline="\n")
        (contract_root / "specifications/child/contract.txt").write_text("contract\n", encoding="utf-8", newline="\n")
    write_manifest(contract_root)


def write_fixed_contract(
    repository_root: Path,
    *,
    version: str = FIXTURE_DOCUMENT_VERSION,
) -> Path:
    """创建具备固定文件集合、发布身份和有效摘要的当前合同。"""

    contract_root = repository_root / CONTRACT_RELATIVE_PATH
    for relative_path in GOVERNED_CONTRACT_CONTENT_FILES:
        target = contract_root / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        source = f'{{"document_version":"{version}"}}\n' if target.name == "candidate-lock.json" else FROZEN
        target.write_text(source, encoding="utf-8", newline="\n")
    write_manifest(contract_root)
    write_release_identity(repository_root, version)
    return contract_root
