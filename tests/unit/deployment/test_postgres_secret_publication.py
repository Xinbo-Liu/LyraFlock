"""验证 PostgreSQL 凭据及治理密钥的发布权限、职责绑定与正式部署消费边界。"""

import os
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from agent_contracts.deployment.configuration import DEPLOYMENT_SECRET_BINDINGS
from app.filesystem.private_files import read_private_bytes
from app.infrastructure.postgres.credentials import parse_postgres_profile
from deploy.application_postgres import _validate_profile_files
from deploy.control_plane.contracts import DeploymentControlError
from deploy.control_plane.planning import host_file_contract_preflight
from scripts.operations.runtime.application_postgres import (
    plan_application_roles,
    publish_application_governance_key,
    write_application_role_secrets,
)

pytestmark = [
    pytest.mark.requires_root,
    pytest.mark.skipif(
        sys.platform != "linux" or getattr(os, "geteuid", lambda: -1)() != 0,
        reason="验证真实 Linux root 文件生成与容器 Secret 的 owner/mode 合同",
    ),
]


@pytest.fixture
def private_root() -> Iterator[Path]:
    """只在独立临时目录创建虚构凭据，不连接数据库。"""
    with tempfile.TemporaryDirectory(prefix="lyraflock-pg-publication-", dir="/run") as directory:
        yield Path(directory)


@pytest.mark.parametrize("defect", (None, "runtime_name", "shared_parent", "existing_runtime_file", "owner"))
def test_generated_runtime_profiles_satisfy_deployment_consumer_without_repair(
    private_root: Path, defect: str | None,
) -> None:
    """实际生成与实际宿主预检闭环；路径或所有者错配必须在产生任何秘密前失败。"""
    plan = plan_application_roles(
        deployment_kind="production", instance_id="instance_synthetic", database_id="database_synthetic",
        storage_generation="generation_synthetic", database_name="application_synthetic",
        host="localhost", hostaddr="127.0.0.1", port=25432, sslmode="disable",
    )
    bindings = tuple(binding for binding in DEPLOYMENT_SECRET_BINDINGS if binding.postgres_profile_role is not None)
    runtime = bindings[0].host_path(instance_root=private_root).parent
    control = private_root / "control"
    runtime.mkdir(mode=0o700, parents=True)
    control.mkdir(mode=0o700)
    paths = {key: control / (key + ".json") for key in plan.profiles}
    for binding in bindings:
        assert binding.postgres_profile_role is not None
        paths[binding.postgres_profile_role] = runtime / binding.canonical_file_name
    first = bindings[0]
    assert first.postgres_profile_role is not None
    if defect == "runtime_name":
        paths[first.postgres_profile_role] = runtime / "misbound.json"
    elif defect == "shared_parent":
        paths[first.postgres_profile_role] = control / first.canonical_file_name
    elif defect == "existing_runtime_file":
        (runtime / "unrelated").write_text("synthetic", encoding="utf-8")
    uid = first.owner_uid + (1 if defect == "owner" else 0)
    if defect is not None:
        with pytest.raises(ValueError, match="postgres_runtime_secret_"):
            write_application_role_secrets(plan, paths, runtime_uid=uid, runtime_gid=first.owner_gid)
        assert not any(path.exists() for path in paths.values())
        return
    write_application_role_secrets(plan, paths, runtime_uid=uid, runtime_gid=first.owner_gid)
    # 管理源与运行发布保持不同属主，但密钥材料一致；重复发布必须拒绝覆盖。
    governance = control / "governance.key"
    material = bytes(range(32))
    governance.write_bytes(material)
    governance.chmod(0o600)
    published = publish_application_governance_key(governance, instance_root=private_root)
    from app.infrastructure.storage.keys import load_backup_key

    assert load_backup_key(governance) == load_backup_key(published, expected_owner_uid=uid) == material
    with pytest.raises(FileExistsError):
        publish_application_governance_key(governance, instance_root=private_root)
    key_binding = next(item for item in DEPLOYMENT_SECRET_BINDINGS if item.content_kind == "backup_key")
    environment = {
        binding.host_environment_name: str(paths[binding.postgres_profile_role])
        for binding in bindings if binding.postgres_profile_role is not None
    }
    environment[key_binding.host_environment_name] = str(published)
    assert host_file_contract_preflight(environment, secret_bindings=(*bindings, key_binding), tls_bindings=[]) == {
        "secret_files": len(bindings) + 1, "tls_files": 0,
    }
    identity = {key: getattr(plan.profiles["migration"], key)
                for key in ("instance_id", "database_id", "storage_generation")}
    identity.update(runtime_uid=uid, runtime_gid=first.owner_gid, postgres_port=25432,
                    postgres_bind_address="127.0.0.1")
    _validate_profile_files(paths, identity, "production")
    for key, path in paths.items():
        profile = parse_postgres_profile(read_private_bytes(
            path, purpose="虚构 PG 安装测试", expected_owner_uid=uid if plan.profiles[key].purpose == "runtime" else 0,
        ))
        assert (profile.domain, profile.purpose) == (plan.profiles[key].domain, plan.profiles[key].purpose)
        if profile.purpose != "runtime":
            assert (path.stat().st_uid, path.stat().st_gid, path.stat().st_mode & 0o777) == (0, 0, 0o600)
    assert control.stat().st_mode & 0o777 == 0o700
    # 宿主绑定承认未发布的私密材料，正式发布消费者仍拒绝过宽的运行权限。
    paths[first.postgres_profile_role].chmod(0o600)
    _validate_profile_files(paths, identity, "production")
    with pytest.raises(DeploymentControlError) as error:
        host_file_contract_preflight(environment, secret_bindings=bindings, tls_bindings=[])
    assert any(issue.code == "HOST_SECRET_FILE_CONTRACT_INVALID" for issue in error.value.diagnostics)
