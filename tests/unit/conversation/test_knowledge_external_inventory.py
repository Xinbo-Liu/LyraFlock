"""外部观察绑定原运行实例；停止进程、过期观察和未知卷文件不能形成在线清退证明。"""

import hashlib
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from app.application.conversation.knowledge_external_inventory import (
    ApplicationExternalDeletionObservationV1,
    ApplicationRuntimeContainerInventoryV1,
)
from app.application.conversation.knowledge_maintenance import ApplicationKnowledgeDeletionBindingV1
from app.infrastructure.storage.knowledge_deletion import (
    ApplicationMaintenanceStorageV1,
    verify_application_state_files,
)

_REF = "0199abcd-0000-7000-8000-000000000001"
_BOOT = "aaaaaaaa-0000-4000-8000-000000000001"
_HASH = "sha256:" + "a" * 64
_NOW = datetime(2026, 9, 8, tzinfo=UTC)


def _observation() -> ApplicationExternalDeletionObservationV1:
    """构造显式宿主事实测试值，不把本测试当作真实 Docker 日志观察。"""
    containers = tuple(
        ApplicationRuntimeContainerInventoryV1(
            service,
            letter * 64,
            _HASH,
            _HASH,
            "sha256:" + hashlib.sha256(b"").hexdigest(),
            0,
            0,
            "running",
            10001,
            "complete_registered_metadata_only",
        )
        for service, letter in (("backend", "a"), ("gateway", "b"))
    )
    return ApplicationExternalDeletionObservationV1(
        _REF,
        _HASH,
        _REF,
        _HASH,
        _BOOT,
        "generation-test",
        "instance-test",
        "1",
        "2",
        containers[0],
        containers[1],
        _NOW,
    )


@pytest.mark.parametrize("defect", ("none", "volume", "boot", "generation", "expired", "stopped", "same_id"))
def test_external_inventory_binds_running_services_to_current_volume_and_window(defect: str) -> None:
    """形状正确仍须核原义务和实际卷、boot、窗口；新观察时间不改变稳定清单。"""
    observation = _observation()
    assert isinstance(observation.backend, ApplicationRuntimeContainerInventoryV1)
    assert isinstance(observation.gateway, ApplicationRuntimeContainerInventoryV1)
    binding = ApplicationKnowledgeDeletionBindingV1(
        _REF,
        _REF,
        _REF,
        "space",
        _REF,
        "grounded_answer",
        _REF,
        "committed_access_change",
        _REF,
        _HASH,
        2,
        _NOW,
        "space",
        _REF,
    )
    if defect in {"stopped", "same_id"}:
        with pytest.raises(KnowledgeContractError):
            if defect == "stopped":
                replace(observation.backend, state="exited", process_id=0)
            else:
                replace(
                    observation,
                    gateway=replace(
                        observation.gateway,
                        container_id=observation.backend.container_id,
                    ),
                )
        return

    def verify() -> None:
        observation.verify_for(
            binding,
            storage_generation="other-generation" if defect == "generation" else "generation-test",
            volume_device=1,
            volume_inode=3 if defect == "volume" else 2,
            host_boot_id="bbbbbbbb-0000-4000-8000-000000000001" if defect == "boot" else _BOOT,
            started_at=_NOW + timedelta(seconds=300 if defect == "expired" else 1),
        )

    if defect == "none":
        verify()
        fresh = replace(
            observation,
            observed_at=_NOW + timedelta(seconds=1),
            backend=replace(
                observation.backend,
                log_content_digest="sha256:" + "b" * 64,
                log_byte_count=80,
                log_record_count=1,
            ),
        )
        assert fresh.stable_inventory() == observation.stable_inventory()
    else:
        with pytest.raises(KnowledgeContractError):
            verify()


@pytest.mark.parametrize("path_form", (
    "canonical", "relative", "parent",
    pytest.param("double_anchor", marks=pytest.mark.skipif(os.name != "posix", reason="POSIX 双斜线锚点语义")),
))
def test_maintenance_storage_validates_paths_without_filesystem_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path_form: str,
) -> None:
    """维护声明只接受规范绝对路径，不读取当前执行身份可能无权访问的文件元数据。"""
    root = tmp_path / "state"
    if path_form == "relative":
        root = Path("state")
    elif path_form == "parent":
        root = tmp_path / "other" / ".." / "state"
    elif path_form == "double_anchor":
        root = Path("//" + root.as_posix().lstrip("/"))

    def reject_metadata(_path: Path) -> None:
        pytest.fail("构造维护声明不得读取文件元数据")

    with monkeypatch.context() as blocked:
        blocked.setattr(Path, "lstat", reject_metadata)
        if path_form == "canonical":
            storage = ApplicationMaintenanceStorageV1(tmp_path / "operation.lock", root, 0, 10001)
            assert storage.state_root == root
        else:
            with pytest.raises(KnowledgeContractError, match="application_maintenance_storage_invalid"):
                ApplicationMaintenanceStorageV1(tmp_path / "operation.lock", root, 0, 10001)


@pytest.mark.skipif(os.name != "posix", reason="实际 POSIX 文件模式与链接边界")
@pytest.mark.parametrize("defect", ("none", "export", "directory", "link", "hardlink", "wrong_mode", "root_redirect"))
def test_external_volume_inventory_rejects_unregistered_real_files(tmp_path: Path, defect: str) -> None:
    """实际磁盘枚举拒绝未登记正文、目录、链接或权限错配，且不删除这些文件。"""
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    key = root / "backup.key"
    key.write_bytes(b"synthetic-private-key")
    key.chmod(0o600)
    storage = ApplicationMaintenanceStorageV1(tmp_path / "operation.lock", root, 0, 10001, ("backup.key",))
    if defect == "export":
        (root / "answer-export.txt").write_bytes(b"retained answer")
    elif defect == "directory":
        (root / "diagnostics").mkdir()
    elif defect == "link":
        key.unlink()
        key.symlink_to(tmp_path / "unregistered-key")
    elif defect == "hardlink":
        os.link(key, tmp_path / "second-key")
    elif defect == "wrong_mode":
        key.chmod(0o644)
    elif defect == "root_redirect":
        relocated = tmp_path / "relocated-state"
        root.rename(relocated)
        root.symlink_to(relocated, target_is_directory=True)
    before = set(root.iterdir())
    if defect == "none":
        assert verify_application_state_files(storage).st_ino == root.stat().st_ino
    else:
        with pytest.raises(KnowledgeContractError,
                           match="application_external_volume_redirected" if defect == "root_redirect" else None):
            verify_application_state_files(storage)
    assert set(root.iterdir()) == before
