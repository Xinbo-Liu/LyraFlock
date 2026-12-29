"""验证知识库治理脚本的独立帮助入口、固定合同快照与摘要输出。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.docs.knowledge_base import check_contracts, sync_checksums
from scripts.docs.knowledge_base.documents import filesystem_snapshot, markdown
from tests.unit.knowledge_base._version_test_support import GENERIC_DOCUMENT_VERSION

_REPOSITORY_ROOT = Path(__file__).resolve().parents[3]


def test_two_cli_entrypoints_show_help_without_runtime_dependencies() -> None:
    """直接路径和模块入口的帮助只解析参数，不加载合同实现或已安装依赖。"""

    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    environment.pop("PYTHONSAFEPATH", None)
    environment["PYTHONIOENCODING"] = "utf-8"
    commands = (
        [sys.executable, "-S", "scripts/docs/knowledge_base/check_contracts.py", "--help"],
        [sys.executable, "-S", "-m", "scripts.docs.knowledge_base.check_contracts", "--help"],
        [sys.executable, "-S", "scripts/docs/knowledge_base/sync_checksums.py", "--help"],
        [sys.executable, "-S", "-m", "scripts.docs.knowledge_base.sync_checksums", "--help"],
    )
    for command in commands:
        result = subprocess.run(
            command,
            cwd=_REPOSITORY_ROOT,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert result.returncode == 0, result.stderr
        assert "ModuleNotFoundError" not in result.stderr
        assert "固定知识库合同" in result.stdout


def test_contract_cli_validates_only_the_fixed_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """合同入口必须只消费固定合同根快照。"""

    received: list[object] = []
    snapshot = SimpleNamespace(document_version=GENERIC_DOCUMENT_VERSION)

    class RootSnapshotStub:
        """记录 CLI 对不可拆分根快照的消费与最终复核。"""

        selected_snapshot = snapshot

        def __init__(self) -> None:
            self.require_count = 0

        def require_unchanged(self) -> None:
            """记录一次根级复核。"""

            self.require_count += 1

    root_snapshot = RootSnapshotStub()

    def validate_root(*args: object, **kwargs: object) -> object:
        """记录 CLI 只建立一次固定根快照。"""

        received.append((args, kwargs))
        return root_snapshot

    monkeypatch.setattr(filesystem_snapshot, "validate_knowledge_root", validate_root)
    contract_roots: list[object] = []

    def validate_candidate_snapshot(received_root: object) -> tuple[str, ...]:
        """记录固定合同校验消费的不可拆分根快照。"""

        contract_roots.append(received_root)
        return ("owner",)

    monkeypatch.setattr(markdown, "validate_contract_snapshot", validate_candidate_snapshot)

    assert check_contracts.main([]) == 0
    assert len(received) == 1
    assert contract_roots == [root_snapshot]
    assert root_snapshot.require_count == 0


def test_checksum_check_reports_only_fixed_contract_digest_coverage(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """摘要入口不得把固定合同认证误报为 Git 冻结历史检查。"""

    selected_snapshot = SimpleNamespace(document_version=GENERIC_DOCUMENT_VERSION)
    root_snapshot = SimpleNamespace(selected_snapshot=selected_snapshot)
    monkeypatch.setattr(
        filesystem_snapshot,
        "validate_knowledge_root",
        lambda *_args, **_kwargs: root_snapshot,
    )

    assert sync_checksums.main(["--check"]) == 0
    output = capsys.readouterr().out
    assert "固定合同摘要完整" in output
    assert "冻结历史" not in output
