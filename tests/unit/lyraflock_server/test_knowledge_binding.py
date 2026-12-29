"""同版知识接入必须保留原主体、存储与引用，预览不落盘，失败不覆盖原入口。"""

from __future__ import annotations

import os
import sys
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.composition.workbench.installation import WorkbenchInstallation
from tests.unit.lyraflock_server.installation_support import installation_for

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="受管宿主使用 Linux 权限和 systemd")


def test_suspension_keeps_application_and_requires_original_knowledge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from deploy.workbench_host import knowledge_binding as kb

    full = installation_for(tmp_path)
    monkeypatch.setattr(kb, "require_application_reconciliation_complete", lambda *_: None)
    monkeypatch.setattr(kb, "_fingerprint", lambda *_: "1" * 64)
    paused = kb._suspend(full)
    assert paused.knowledge_service_endpoints is None
    assert paused.application_instance_resources == full.application_instance_resources
    assert paused.application_postgres_secrets == full.application_postgres_secrets
    assert paused.storage_generation == full.storage_generation
    with pytest.raises(ValueError, match="action_invalid"):
        kb._suspend(paused)
    with pytest.raises(ValueError, match="binding_incomplete"):
        WorkbenchInstallation.model_validate({**full.model_dump(), "suspended_knowledge_digest": "1" * 64})
    inputs = SimpleNamespace(isolated_root=full.knowledge_root, run_ref=full.knowledge_run_ref,
                             instance_resources=full.knowledge_resources)
    from deploy.knowledge_base.install_linux import KnowledgeInstallation

    monkeypatch.setattr(KnowledgeInstallation, "read_installed", lambda *_: inputs)
    monkeypatch.setattr(kb, "_validate_inputs", lambda *_: object())
    assert kb._attach(paused, tmp_path / "knowledge")[0] == full
    with pytest.raises(ValueError, match="binding_invalid"):
        kb._attach(paused, tmp_path / "unrelated")
    monkeypatch.setattr(kb, "_fingerprint", lambda *_: "2" * 64)
    with pytest.raises(ValueError, match="binding_invalid"):
        kb._attach(paused, tmp_path / "knowledge")


def test_knowledge_change_requires_confirmation_and_drained_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from deploy.workbench_host import install_linux
    from deploy.workbench_host import knowledge_binding as kb

    current = installation_for(tmp_path)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(kb, "load_bound_installation", lambda _: current)
    monkeypatch.setattr(kb, "hold_bound_operation_lock", lambda *args, **kw: nullcontext())
    monkeypatch.setattr(kb, "_fingerprint", lambda _: "f" * 64)
    monkeypatch.setattr(kb, "require_application_reconciliation_complete", lambda *_: None)
    monkeypatch.setattr(install_linux, "_check_workbench_protection", lambda *_: None)
    idle = AsyncMock(side_effect=ValueError("maintenance_knowledge_pending"))
    monkeypatch.setattr(kb, "_require_drained", idle)
    write = MagicMock(side_effect=AssertionError("不得发布"))
    monkeypatch.setattr(install_linux, "_write", write)
    assert kb.switch_knowledge(current, root=None, confirm=False)["status"] == "preview"
    idle.assert_not_called()
    with pytest.raises(ValueError, match="knowledge_pending"):
        kb.switch_knowledge(current, root=None, confirm=True)
    idle.assert_awaited_once()
    write.assert_not_called()


def test_interrupted_activation_restores_original_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from deploy.workbench_host import install_linux
    from host_filesystem import trusted_posix_path

    original = tmp_path / "installation.json"
    helper = tmp_path / "new-helper"
    original.write_text("original", encoding="utf-8")
    monkeypatch.setattr(trusted_posix_path, "read_trusted_root_regular_v1", lambda path, **kw: path.read_bytes())
    with pytest.raises(RuntimeError, match="failed"), ExitStack() as rollback:
        install_linux._write(original, "new", rollback=rollback)
        install_linux._write(helper, "new", mode=0o750, rollback=rollback)
        raise RuntimeError("failed")
    assert original.read_text(encoding="utf-8") == "original" and not helper.exists()
    assert list(tmp_path.iterdir()) == [original]
