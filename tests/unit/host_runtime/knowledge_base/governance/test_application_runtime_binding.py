"""应用维护只能消费本次安装记录和原代次，真实 FD 拒绝替换、链接及异常退出换绑。"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace

import pytest

from agent_contracts.deployment.container_application import (
    ContainerApplicationRuntimeBindingV4,
    WorkbenchContainerBindingV1,
    parse_container_application_binding_v1,
)
from agent_contracts.deployment.postgres_roles import application_domains
from agent_contracts.deployment.storage.generation import canonical_storage_generation_json_bytes
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.execution.deployment_paths import (
    PRODUCTION_DEPLOYMENT_PATHS_V1,
)
from knowledge_base.adapters.governance.application_binding import open_application_runtime_binding_v1
from tests.unit.host_runtime.knowledge_base.governance._application_runtime_binding_test_support import (
    _actual_layout,
    _installation,
    _state_bytes,
)

_POSIX_ROOT = os.name == "posix" and getattr(os, "geteuid", lambda: -1)() == 0


def test_workbench_record_requires_its_active_database_and_upload_volume() -> None:
    """同一 Compose 运行形态下，两种数据库代次和上传目录不能互换。"""
    formal = _installation()
    state = json.loads(_state_bytes())
    active = state["payload"]["active"]
    active["deployment_kind"] = "workbench"
    schema = active["schemas"]["app_core"]
    active["schemas"] = dict.fromkeys(application_domains("workbench"), schema)
    state["payload_sha256"] = hashlib.sha256(canonical_storage_generation_json_bytes(state["payload"])).hexdigest()
    raw = canonical_storage_generation_json_bytes(state)
    root = formal.application_root
    record = WorkbenchContainerBindingV1(
        deployment_run_ref=formal.deployment_run_ref, application_root=root, compose_project=formal.compose_project,
        backend_service="workbench-web", gateway_service="edge", gateway_config_target="/etc/caddy/site.json",
        gateway_server="workspace", gateway_upstream="172.19.0.2:8000",
        backend_container_id=formal.backend_container_id, gateway_container_id=formal.gateway_container_id,
        backend_image_id=formal.backend_image_id, backend_image_reference=formal.backend_image_reference,
        backend_configuration_digest=formal.backend_configuration_digest,
        gateway_configuration_digest=formal.gateway_configuration_digest,
        storage_state_digest="sha256:" + hashlib.sha256(raw).hexdigest(),
        storage_instance=active["instance_ref"], storage_generation=active["generation_ref"],
        database_id=active["database_id"], generation_state_file=root + "/control/generation.json",
        state_root=root + "/data/state", upload_root=root + "/data/uploads", operation_lock_path=root + "/control/lock",
        maintenance_configuration_digest=formal.maintenance_configuration_digest,
    )
    assert parse_container_application_binding_v1(json.loads(record.canonical_bytes())) == record
    assert record.require_storage_state(raw).deployment_kind == "workbench"
    with pytest.raises(ValueError, match="not_current_active"):
        replace(record, storage_state_digest=formal.storage_state_digest).require_storage_state(_state_bytes())
    with pytest.raises(ValueError, match="not_current_active"):
        replace(record, storage_instance="another-instance").require_storage_state(raw)
    with pytest.raises(ValueError, match="binding_invalid"):
        replace(record, upload_root="/srv/another-instance/data/uploads")






def test_installation_binds_original_state_and_has_no_production_fallback() -> None:
    """规范安装可读原活动代次；未认证状态或生产默认实例都不能成为维护对象。"""
    record = _installation()
    assert ContainerApplicationRuntimeBindingV4.from_bytes(record.canonical_bytes()) == record
    assert record.require_storage_state(_state_bytes()).instance_ref == "instance-test"
    with pytest.raises(ValueError, match="state_digest_mismatch"):
        record.require_storage_state(_state_bytes() + b"\n")
    with (
        pytest.raises(ValueError, match="run_capability_missing"),
        open_application_runtime_binding_v1(PRODUCTION_DEPLOYMENT_PATHS_V1),
    ):
        pytest.fail("不应交付生产默认实例")


@pytest.mark.parametrize(("field", "value"), (
    ("backend_container_id", "1" * 12), ("gateway_container_id", "1" * 64),
    ("backend_image_reference", "invalid image reference"),
    ("runtime_kind", "unknown"), ("application_root", "/srv/../other"), ("schema_version", 3),
    ("gateway_host_port", 24402),
    ("volume_path", "/srv/another-application"),
))
def test_installation_rejects_unbound_instance_or_arbitrary_path(field: str, value: object) -> None:
    """安装记录不能省略完整身份、跨环境或新增调用者提供的路径。"""
    fields = {**_installation().to_object(), field: value}
    with pytest.raises(ValueError):
        ContainerApplicationRuntimeBindingV4.from_bytes(canonical_json_bytes_v1(fields))




@pytest.mark.requires_root
@pytest.mark.skipif(not _POSIX_ROOT, reason="需要 POSIX root 的真实 UID、目录描述符和 NOFOLLOW")
def test_actual_binding_holds_original_volume_and_lock() -> None:
    """读取真实原状态与空锁；卷内正常数据变化不被误判为换代。"""
    with (
        _actual_layout() as (paths, _record, _state, lock, volume),
        open_application_runtime_binding_v1(paths) as bound,
    ):
        assert bound.volume_path == volume
        assert (bound.volume_device, bound.volume_inode) == (volume.stat().st_dev, volume.stat().st_ino)
        assert bound.operation_lock_path == lock
        (volume / "state-change-fixture").write_bytes(b"fixture")


@pytest.mark.requires_root
@pytest.mark.skipif(not _POSIX_ROOT, reason="需要 POSIX root 的真实 UID、目录描述符和 NOFOLLOW")
@pytest.mark.parametrize("target", ("installation", "state", "lock", "volume"))
def test_actual_binding_rejects_replacement_even_when_maintenance_raises(target: str) -> None:
    """维护失败也须核原对象；同名合法文件或目录不能替代原绑定。"""
    with _actual_layout() as (paths, record, state, lock, volume):
        selected = {"installation": record, "state": state, "lock": lock, "volume": volume}[target]
        with pytest.raises(ValueError, match="binding_changed"), open_application_runtime_binding_v1(paths):
            previous = selected.stat()
            selected.rename(selected.with_name(selected.name + "-old"))
            if target == "volume":
                selected.mkdir()
            else:
                selected.write_bytes(selected.with_name(selected.name + "-old").read_bytes())
            selected.chmod(previous.st_mode & 0o777)
            os.chown(selected, previous.st_uid, previous.st_gid)
            raise RuntimeError("维护失败不能跳过原绑定回读")


@pytest.mark.requires_root
@pytest.mark.skipif(not _POSIX_ROOT, reason="需要 POSIX root 的真实 UID、目录描述符和 NOFOLLOW")
@pytest.mark.parametrize("defect", ("link", "wrong_owner", "wrong_run", "nonempty_lock"))
def test_actual_binding_rejects_invalid_installation_before_yield(defect: str) -> None:
    """任何不可信成员必须在启动或停止容器前拒绝，不交付部分绑定。"""
    with _actual_layout() as (paths, record, _state, lock, volume):
        if defect == "link":
            detached = volume.with_name("other-volume")
            volume.rename(detached)
            volume.symlink_to(detached, target_is_directory=True)
        elif defect == "wrong_owner":
            os.chown(record, 10001, 10001)
        elif defect == "wrong_run":
            record.write_bytes(replace(
                _installation(), deployment_run_ref="0193d344-9a10-7000-8000-000000000002",
            ).canonical_bytes())
        else:
            lock.write_bytes(b"not empty")
        with pytest.raises((ValueError, OSError)), open_application_runtime_binding_v1(paths):
            pytest.fail("非法安装不得交付能力")
