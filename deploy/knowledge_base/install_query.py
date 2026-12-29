"""安装查询资料，按实例的共用设置冻结任务模型和独立凭据。"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from agent_contracts.deployment.configuration import RUNTIME_CONFIG_ENVIRONMENT_PREFIX
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_BINDING_PROBE_PATH,
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    KNOWLEDGE_CANONICAL_ROOT_PATH,
    KNOWLEDGE_QUERY_READER_MOUNTS_PATH,
    KNOWLEDGE_STATIC_SECRET_ROOT_PATH,
    MODEL_RESOURCE_LOCK_DIRECTORY_PATH,
    TASK_MODEL_CONFIGURATION_MAX_BYTES,
    TASK_MODEL_CONFIGURATION_PATH,
    TASK_MODEL_CREDENTIAL_ID,
    TASK_MODEL_CREDENTIALS_MAX_BYTES,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from deploy.application_identity import ApplicationAccountPlan, application_identity
from deploy.bounded_subprocess import BoundedProcessExecutable, run_bounded_process
from deploy.control_plane.contracts import DeploymentControlError
from deploy.control_plane.local_io import parse_env_file
from deploy.knowledge_base import KnowledgeInstallationError
from deploy.knowledge_base import installation_path as _path

if TYPE_CHECKING:
    from deploy.knowledge_base.install_linux import LinuxKnowledgeInstaller

from deploy.knowledge_base.install_support import (
    ensure_directory,
    require_trusted_input,
    write_install_file,
)
from deploy.model_projection import PROJECTION_INPUT, PROJECTION_OUTPUT_MAX_BYTES
from host_filesystem.file_identity import set_posix_access_permissions_v1
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.execution.deployment_paths import (
    DeploymentPathsV1,
    bind_isolated_deployment_paths_v1,
)
from knowledge_base.adapters.filesystem.backend_binding_files import (
    _backend_acl_bytes_v1,
    require_backend_binding_acl_v1,
)
from knowledge_base.adapters.filesystem.canonical_evidence import install_canonical_root_reader_acl_v1
from knowledge_base.adapters.filesystem.query_installation import query_reader_mount_sources_v1
from knowledge_base.adapters.filesystem.query_verification import query_deployment_identity_bytes_v1
from runtime_control.capacity import resource_capacity_files, resource_lock_path
from runtime_control.resource_files import enable_capacity
from scripts.common.repository_layout import REPOSITORY_ROOT

_PROJECTION_CHILD = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from deploy.model_projection import project_task_model; "
    "sys.exit(project_task_model())"
)


def _query_model_projection(
    environment: dict[str, str], *, application_root: Path, application_account: str | None,
    application_account_plan: ApplicationAccountPlan | None = None,
) -> tuple[bytes, bytes]:
    """子进程只接收任务需要的应用环境，按应用身份读模型凭据。"""
    raw = json.dumps({"environment": {key: item for key, item in environment.items()
                                       if key.startswith(RUNTIME_CONFIG_ENVIRONMENT_PREFIX)},
                      "application_root": str(application_root),
                      "application_account": application_account,
                      "application_account_plan": (
                          None if application_account_plan is None else asdict(application_account_plan)
                      )}, ensure_ascii=True)
    if len(raw.encode("ascii")) > 65_536:
        raise ValueError("query_task_model_input_too_large")
    result = run_bounded_process(
        BoundedProcessExecutable.CURRENT_PYTHON,
        ("-IB", "-c", _PROJECTION_CHILD, str(REPOSITORY_ROOT)),
        cwd=None, env={PROJECTION_INPUT: raw, "PYTHONDONTWRITEBYTECODE": "1"},
        timeout_seconds=15, maximum_stdout_bytes=PROJECTION_OUTPUT_MAX_BYTES, maximum_stderr_bytes=0,
    )
    if (result.returncode or result.timed_out or not result.capture_complete
            or result.stdout_truncated or result.stderr_truncated):
        raise ValueError("query_task_model_child_failed")
    value = json.loads(result.stdout)
    if (not isinstance(value, dict) or set(value) != {"configuration", "credential"}
            or not all(isinstance(item, str) for item in value.values())):
        raise ValueError("query_task_model_projection_invalid")
    try:
        configuration = base64.b64decode(value["configuration"], validate=True)
        credential = base64.b64decode(value["credential"], validate=True)
    except ValueError:
        raise ValueError("query_task_model_projection_invalid") from None
    if (not 0 < len(configuration) <= TASK_MODEL_CONFIGURATION_MAX_BYTES
            or len(credential) > TASK_MODEL_CREDENTIALS_MAX_BYTES):
        raise ValueError("query_task_model_projection_invalid")
    return configuration, credential


@dataclass(frozen=True, slots=True)
class KnowledgeQueryAssets:
    """声明受管时区资产与包含任务模型配置的正式应用环境文件。"""

    task_model_environment: Path
    timezone_wheel: Path

    @classmethod
    def read(cls, value: object) -> KnowledgeQueryAssets:
        """读取完整安装项；上传请求不能提供这些路径或传输配置。"""
        if not isinstance(value, dict) or set(value) != set(cls.__dataclass_fields__):
            raise KnowledgeInstallationError("query_installation_fields_invalid")
        return cls(_path(value["task_model_environment"]), _path(value["timezone_wheel"]))


def _reader_access(path: Path, *, uid: int, mode: int, access: int) -> None:
    """复用唯一 POSIX ACL 算法，只授当前应用和已有评测读者读取或遍历权限。"""
    require_trusted_input(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        set_posix_access_permissions_v1(
            descriptor, mode=mode, acl=_backend_acl_bytes_v1(mode, access, application_uid=uid),
        )
        require_backend_binding_acl_v1(descriptor, access=access, application_uid=uid)
    finally:
        os.close(descriptor)


def preflight_query_runtime_assets(
    installer: LinuxKnowledgeInstaller, assets: KnowledgeQueryAssets, *, application_account: str | None,
    application_account_plan: ApplicationAccountPlan | None = None,
) -> tuple[bytes, bytes, bytes]:
    """从同一正式环境读取当前模型并核时区；输出配置与凭据分别进入受管目标。"""

    candidate = installer.candidate
    try:
        require_trusted_input(assets.task_model_environment)
        model_configuration, model_credential = _query_model_projection(
            parse_env_file(assets.task_model_environment, label="当前任务模型应用环境"),
            application_root=assets.task_model_environment.parent, application_account=application_account,
            application_account_plan=application_account_plan)
    except (OSError, ValueError, DeploymentControlError):
        raise KnowledgeInstallationError("query_task_model_configuration_invalid") from None
    try:
        model_value = json.loads(model_configuration)
        if model_value["application"]["model_resource_lock_directory"] != str(MODEL_RESOURCE_LOCK_DIRECTORY_PATH):
            raise ValueError("model_resource_lock_directory_invalid")
        for resource in {entry["resource_ref"] for entry in model_value["models"].values()}:
            resource_capacity_files(resource_lock_path(Path(MODEL_RESOURCE_LOCK_DIRECTORY_PATH), resource),
                                    resource, model_value["application"]["model_gateway_max_concurrency"])
    except (ValueError, KeyError, TypeError):
        raise KnowledgeInstallationError("query_task_model_capacity_binding_invalid") from None
    require_trusted_input(assets.timezone_wheel)
    fixed = candidate.get("fixed_policies")
    processing = fixed.get("import_package_processing") if isinstance(fixed, dict) else None
    timezone = processing.get("tzdb") if isinstance(processing, dict) else None
    if not isinstance(timezone, dict):
        raise KnowledgeInstallationError("query_timezone_policy_invalid")
    wheel_size, wheel_digest, runtime_path = (
        timezone.get("wheel_size_bytes"), timezone.get("wheel_sha256"), timezone.get("runtime_wheel_path")
    )
    if (
        not isinstance(wheel_size, int) or isinstance(wheel_size, bool) or wheel_size <= 0
        or not isinstance(wheel_digest, str) or len(wheel_digest) != 64
        or any(char not in "0123456789abcdef" for char in wheel_digest)
        or not isinstance(runtime_path, str) or not runtime_path.startswith("/")
    ):
        raise KnowledgeInstallationError("query_timezone_policy_invalid")
    if assets.timezone_wheel.stat().st_size != wheel_size:
        raise KnowledgeInstallationError("query_timezone_size_invalid")
    wheel = assets.timezone_wheel.read_bytes()
    if hashlib.sha256(wheel).hexdigest() != wheel_digest:
        raise KnowledgeInstallationError("query_timezone_digest_invalid")
    return model_configuration, model_credential, wheel


def publish_query_binding_probe_identity_v1(
    paths: DeploymentPathsV1,
    *,
    application_uid: int,
    replace_existing: bool,
) -> bytes:
    """发布已安装 probe 的摘要和读取 ACL，并核对写回内容；替换遵循安装更新策略。"""

    records = paths.host_path(Path(KNOWLEDGE_BINDING_RECORD_ROOT_PATH))
    _reader_access(records, uid=application_uid, mode=0o750, access=1)
    probe = paths.host_path(Path(KNOWLEDGE_BINDING_PROBE_PATH))
    _reader_access(probe.parent, uid=application_uid, mode=0o750, access=1)
    _reader_access(probe, uid=application_uid, mode=0o750, access=4)
    probe_raw = read_trusted_root_regular_v1(probe, mode=0o750, maximum_bytes=16_777_216)
    deployment_record = records / "query-deployment-identity.json"
    expected = query_deployment_identity_bytes_v1(
        paths, provider_entrypoint_sha256="sha256:" + hashlib.sha256(probe_raw).hexdigest(),
    )
    write_install_file(deployment_record, expected, mode=0o440, replace_existing=replace_existing)
    _reader_access(deployment_record, uid=application_uid, mode=0o440, access=4)
    for record in records.glob("*.json"):
        if record != deployment_record:
            _reader_access(record, uid=application_uid, mode=0o440, access=4)
    installed = read_trusted_root_regular_v1(deployment_record, mode=0o440, maximum_bytes=8192)
    if installed != expected:
        raise KnowledgeInstallationError("query_binding_identity_publication_mismatch")
    return expected


def install_query_runtime(
    installer: LinuxKnowledgeInstaller, assets: KnowledgeQueryAssets, *, application_account: str | None,
) -> None:
    """复核安装输入后发布同一实例的读取映射，模型地址取自已确认的安装输入。"""

    candidate = installer.candidate
    model_configuration, model_credential, wheel = preflight_query_runtime_assets(
        installer, assets, application_account=application_account,
    )
    model_value = json.loads(model_configuration)
    lock_directory = Path(MODEL_RESOURCE_LOCK_DIRECTORY_PATH)
    ensure_directory(lock_directory.parent, mode=0o755)
    ensure_directory(lock_directory, mode=0o755)
    for resource in {entry["resource_ref"] for entry in model_value["models"].values()}:
        enable_capacity(
            lock_directory, resource, model_value["application"]["model_gateway_max_concurrency"]
        )
    timezone = candidate["fixed_policies"]["import_package_processing"]["tzdb"]
    subnet, gateway, _address = installer.endpoints.application_network_plan
    installer.ensure_network(installer.resources.application_network, subnet=subnet, gateway=gateway, internal=False)
    uid, _gid = application_identity(application_account)
    with bind_isolated_deployment_paths_v1(
        approved_test_root=installer.inputs.isolated_root, run_ref=installer.inputs.run_ref,
        instance_resources=installer.resources,
    ) as paths:
        timezone_target = Path(timezone["runtime_wheel_path"])
        for target, raw in ((Path(TASK_MODEL_CONFIGURATION_PATH), model_configuration), (timezone_target, wheel)):
            source = paths.host_path(target)
            ensure_directory(source.parent)
            write_install_file(source, raw)
        credential_target = paths.host_path(Path(KNOWLEDGE_STATIC_SECRET_ROOT_PATH) / TASK_MODEL_CREDENTIAL_ID)
        ensure_directory(credential_target.parent, mode=0o700)
        write_install_file(credential_target, model_credential, mode=0o400)
        canonical = paths.host_path(Path(KNOWLEDGE_CANONICAL_ROOT_PATH))
        require_trusted_input(canonical)
        install_canonical_root_reader_acl_v1(canonical, application_uid=uid)
        publish_query_binding_probe_identity_v1(
            paths, application_uid=uid, replace_existing=False,
        )
        mounts = query_reader_mount_sources_v1(candidate, paths)
        write_install_file(installer.host_path(KNOWLEDGE_QUERY_READER_MOUNTS_PATH), canonical_json_bytes_v1(mounts),
               replace_existing=False)
