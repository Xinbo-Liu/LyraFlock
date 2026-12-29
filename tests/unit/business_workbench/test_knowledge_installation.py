"""验证新环境安装区分缺少资源和 Docker 读取故障，避免跳过错误或覆盖其他实例。"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from agent_contracts.deployment.runtime_layout import (
    HOST_NVIDIA_CTK_EXECUTABLE_PATH,
    KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1,
)
from deploy.knowledge_base import install_linux
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES

if os.name != "nt":
    from deploy.knowledge_base import install_tasks


def _recovery_source_installer(run_root: Path) -> install_linux.LinuxKnowledgeInstaller:
    """只构造恢复来源预检会读取的安装器状态。"""
    installer = object.__new__(install_linux.LinuxKnowledgeInstaller)
    installer.resources = WORKBENCH_RESOURCES
    installer.run_root = run_root
    return installer


def _recovery_source_assets(root: Path) -> install_tasks.KnowledgeTaskAssets:
    """提供真实类型的资产输入；恢复来源失败时不能开始读取资产。"""
    return install_tasks.KnowledgeTaskAssets(
        python_runtime_root=root / "python",
        project_build_context=root / "build",
        image_verification_root=root / "verification",
        project_oci_root=root / "project-oci",
        docling_oci_root=root / "docling-oci",
        clamav_signature_files={},
        operator_account="lyraflock_workbench",
    )


@pytest.mark.parametrize("case", ("missing", "failed", "timeout", "other", "match"))
def test_embedding_gpu_requires_an_exact_cdi_device(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """只查询指定设备。工具缺失、执行失败、超时和前缀相同的设备都应明确拒绝。"""
    gpu = "GPU-11111111-2222-3333-4444-555555555555"

    def query(*args: str) -> str:
        assert args == (str(HOST_NVIDIA_CTK_EXECUTABLE_PATH), "cdi", "list")
        if case == "missing":
            raise FileNotFoundError("absent")
        if case == "failed":
            raise install_linux.KnowledgeInstallationError("installation_command_failed:nvidia-ctk")
        if case == "timeout":
            raise subprocess.TimeoutExpired(args, 30)
        return "nvidia.com/gpu=all\nnvidia.com/gpu=" + gpu + ("0" if case == "other" else "")

    monkeypatch.setattr(install_linux, "run_install_command", query)
    if case == "match":
        install_linux._require_embedding_gpu(gpu)
        return
    with pytest.raises(install_linux.KnowledgeInstallationError, match="^installation_gpu_cdi_unavailable$"):
        install_linux._require_embedding_gpu(gpu)


def test_installation_accepts_current_capacity_identity_and_rejects_unknown_input(tmp_path: Path) -> None:
    """安装输入只接受当前容量策略。"""
    document = {
        "source_root": str(tmp_path / "source"),
        "isolated_root": str(tmp_path / "isolated"),
        "run_ref": "019f0000-0000-7000-8000-000000000001",
        "source_commit": "a" * 40,
        "runtime_candidate_identity": None,
        "instance_resources": WORKBENCH_RESOURCES.to_json_object(),
        "image_references": {
            name: "example.invalid/image@sha256:" + "b" * 64
            for name in (*install_linux._IMAGE_COMPONENTS, "project-service")  # noqa: SLF001
        },
        "project_build_manifest": str(tmp_path / "manifest.json"),
        "protected_instances_file": str(tmp_path / "protected-instances.json"),
        "embedding_model_root": str(tmp_path / "model"),
        "embedding_gpu_uuid": "GPU-00000000-0000-0000-0000-000000000000",
        "storage_capacity_profile": "development_workbench",
    }
    source = tmp_path / "installation.json"
    source.write_text(json.dumps(document), encoding="utf-8")

    assert install_linux.KnowledgeInstallation.read(
        source,
    ).storage_capacity_profile is StorageCapacityProfileV1.DEVELOPMENT_WORKBENCH
    document["storage_capacity_profile"] = "unknown_profile"
    source.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(install_linux.KnowledgeInstallationError, match="installation_storage_capacity_profile_invalid"):
        install_linux.KnowledgeInstallation.read(source)
    assert json.loads(source.read_text(encoding="utf-8"))["storage_capacity_profile"] == "unknown_profile"


@pytest.mark.parametrize("name", ["task-broker-state", "task-input", "task-result"])
@pytest.mark.skipif(os.name == "nt", reason="任务安装器使用 Linux grp 与系统挂载")
def test_new_run_preflight_rejects_existing_task_recovery_bytes_before_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    """首次安装不能把旧或中断运行留下的任务恢复材料绑定进新实例。"""
    source = tmp_path / "state/lyraflock-kb" / name
    source.mkdir(parents=True, mode=0o700)
    source.chmod(0o700)
    (source / "existing.json").write_text("retained", encoding="utf-8")
    _root_owned_recovery_source_metadata(monkeypatch, source)
    installer = _recovery_source_installer(tmp_path)
    monkeypatch.setattr(install_tasks, "_preflight_operator_account", lambda _account, _plan: None)

    with pytest.raises(install_linux.KnowledgeInstallationError, match="task_recovery_source_not_empty"):
        install_tasks.preflight_task_runtime_assets(installer, _recovery_source_assets(tmp_path))
    assert (source / "existing.json").read_text(encoding="utf-8") == "retained"


@pytest.mark.skipif(os.name == "nt", reason="任务安装器使用 Linux grp 与系统挂载")
def test_task_recovery_source_preflight_allows_empty_new_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """新建空目录与尚未创建的恢复目录均可通过静态检查。"""
    installer = _recovery_source_installer(tmp_path)
    source = tmp_path / "state/lyraflock-kb/task-broker-state"
    source.mkdir(parents=True, mode=0o700)
    source.chmod(0o700)
    _root_owned_recovery_source_metadata(monkeypatch, source)

    install_tasks._require_task_recovery_sources(installer)
    assert not (tmp_path / "state/lyraflock-kb/task-input").exists()


@pytest.mark.skipif(os.name == "nt", reason="任务安装器使用 Linux grp 与系统挂载")
def test_new_run_preflight_rejects_redirected_recovery_parent_before_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """来源尚不存在时也不能沿符号链接父目录到另一运行的数据树。"""
    state = tmp_path / "state"
    state.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (state / "lyraflock-kb").symlink_to(elsewhere, target_is_directory=True)
    installer = _recovery_source_installer(tmp_path)
    monkeypatch.setattr(install_tasks, "_preflight_operator_account", lambda _account, _plan: None)

    with pytest.raises(install_linux.KnowledgeInstallationError, match="task_recovery_source_invalid"):
        install_tasks.preflight_task_runtime_assets(installer, _recovery_source_assets(tmp_path))
    assert not tuple(elsewhere.iterdir())


def _root_owned_recovery_source_metadata(monkeypatch: pytest.MonkeyPatch, source: Path) -> None:
    """仅模拟受管来源的 root 身份，保留真实目录内容用于预检。"""
    original_lstat = Path.lstat

    def metadata(path: Path) -> os.stat_result:
        value = original_lstat(path)
        if path == source:
            return os.stat_result((stat.S_IFDIR | 0o700, value.st_ino, value.st_dev,
                                   value.st_nlink, 0, 0, value.st_size,
                                   value.st_atime, value.st_mtime, value.st_ctime))
        return value

    monkeypatch.setattr(Path, "lstat", metadata)


def test_persistent_install_does_not_activate_target_before_task_mounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """挂载尚未就绪时只可启动持久服务。"""
    installer = object.__new__(install_linux.LinuxKnowledgeInstaller)
    installer.resources = WORKBENCH_RESOURCES
    candidate_path = Path(__file__).resolve().parents[3] / "docs/knowledge_base/contract/candidate-lock.json"
    installer.candidate = json.loads(candidate_path.read_text(encoding="utf-8"))
    installer.run_root = tmp_path / "run"
    installer.config = tmp_path / "config"
    installer.inputs = install_linux.KnowledgeInstallation(
        instance_resources=WORKBENCH_RESOURCES,
        source_root=tmp_path / "source", isolated_root=tmp_path / "isolated",
        run_ref="019f0000-0000-7000-8000-000000000001", source_commit="a" * 40,
        image_references={}, project_build_manifest=tmp_path / "manifest.json",
        embedding_model_root=tmp_path / "model",
        embedding_gpu_uuid="GPU-00000000-0000-0000-0000-000000000000",
    )
    installer.endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)
    (installer.config / "secrets").mkdir(parents=True)
    for name in ("qdrant_management_api_key", "qdrant_read_only_api_key"):
        (installer.config / "secrets" / name).write_text("placeholder", encoding="utf-8")
    services: dict[str, dict[str, object]] = {}
    monkeypatch.setattr(installer, "service", lambda code, _component, **kwargs: services.update({code: kwargs}))
    def directory(path: Path, **_kwargs: object) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        return path

    monkeypatch.setattr(install_linux, "ensure_directory", directory)
    monkeypatch.setattr(install_linux, "write_install_file", lambda *_args, **_kwargs: None)
    calls: list[tuple[str, ...]] = []

    def call(*args: str) -> str:
        calls.append(args)
        return ""

    monkeypatch.setattr(install_linux, "run_install_command", call)

    installer.start_services(tmp_path / "model")

    assert not any(KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1 in args for args in calls)
    options = services["qdrant"]["options"]
    assert isinstance(options, list)
    assert "QDRANT_INIT_FILE_PATH=/tmp/.qdrant-initialized" in options
    assert "/tmp:rw,nodev,nosuid,noexec,uid=1000,gid=1000,mode=0700,size=64m" in options


@pytest.mark.parametrize("becomes_ready", [True, False])
def test_postgres_start_waits_for_container_inside_existing_budget(
    monkeypatch: pytest.MonkeyPatch, becomes_ready: bool,
) -> None:
    """服务启动返回后容器可以暂不存在或尚未运行；只有预算到期才报告持续故障。"""
    installer = object.__new__(install_linux.LinuxKnowledgeInstaller)
    installer.resources = WORKBENCH_RESOURCES
    installer.endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)
    states = iter([None, {"Id": "postgres", "State": {"Running": False}},
                   {"Id": "postgres", "State": {"Running": becomes_ready,
                                               "StartedAt": "2026-10-16T16:29:28.659689913Z"}}])
    times = iter([0, 0, 1, 20])
    monkeypatch.setattr(install_linux, "_inspect", lambda *_args: next(states))
    monkeypatch.setattr(time, "monotonic", lambda: next(times))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    def probe(args: tuple[str, ...], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert "pg_isready" not in args
        return subprocess.CompletedProcess(args, 0, stdout=_postgres_ready_file())

    monkeypatch.setattr(subprocess, "run", probe)
    if becomes_ready:
        installer.wait_postgres()
    else:
        with pytest.raises(install_linux.KnowledgeInstallationError, match="installation_postgres_not_running"):
            installer.wait_postgres()


def _postgres_ready_file() -> bytes:
    """真实锁定版本的八行状态格式；空 socket 行和 ready 的填充空格均保留。"""
    return b"7\n/var/lib/postgresql/18/docker\n1792168168\n5432\n\n*\n7624400 0\nready   \n"


@pytest.mark.parametrize("replacement,value,ready", [
    (b"ready   ", b"ready   ", True),
    (b"ready   ", b"starting", False),
    (b"ready   ", b"stopping", False),
    (b"1792168168", b"1792168167", False),
    (b"7\n", b"-7\n", False),
    (b"5432", b"5433", False),
    (b"/var/lib/postgresql/18/docker", b"/elsewhere", False),
    (b"ready   \n", b"", False),
])
def test_postgres_ready_requires_current_startup_identity(replacement: bytes, value: bytes, ready: bool) -> None:
    """陈旧、残缺或停止中的 pidfile 不能替代当前容器的 ready 事实。"""
    state = {"State": {"StartedAt": "2026-10-16T16:29:28.659689913Z"}}
    raw = _postgres_ready_file().replace(replacement, value)
    assert install_linux._postgres_ready_identity(raw, state, 5432) is ready


@pytest.mark.parametrize("change", [
    "occupied", "replaced", "missing", "missing_marker", "run_ref", "mount", "extra_network", "volume", "environment",
])
def test_new_service_checks_created_container_and_preserves_existing_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    """拒绝同名资源，校验新容器标识、环境和挂载，不删除已有数据。"""
    installer = object.__new__(install_linux.LinuxKnowledgeInstaller)
    installer.resources = WORKBENCH_RESOURCES
    component = "qdrant-retrieval-1.20.0"
    installer.inputs = install_linux.KnowledgeInstallation(
        instance_resources=WORKBENCH_RESOURCES, source_root=tmp_path / "source", isolated_root=tmp_path / "isolated",
        run_ref="019f0000-0000-7000-8000-000000000001", source_commit="a" * 40,
        image_references={component: "image@sha256:fixed"}, project_build_manifest=tmp_path / "manifest.json",
        embedding_model_root=tmp_path / "model",
        embedding_gpu_uuid="GPU-00000000-0000-0000-0000-000000000000",
    )
    installer.images = {component: {"Id": "image-id", "Config": {"Env": ["PATH=/usr/bin"]}}}
    data = tmp_path / "storage"
    data.mkdir()
    (data / "retained").write_text("existing data", encoding="utf-8")
    marker = "QDRANT_INIT_FILE_PATH=/tmp/.qdrant-initialized"
    current: dict[str, Any] = {
        "Id": "original-container", "Image": "image-id",
        "State": {"Running": False, "Status": "created"},
        "Config": {"Labels": {install_linux._LABEL: installer.inputs.run_ref}, "User": "1000:1000",
                   "Cmd": [], "Entrypoint": ["/qdrant/qdrant"], "Env": ["PATH=/usr/bin", marker]},
        "HostConfig": {"NetworkMode": "owned-network", "Tmpfs": {}, "ReadonlyRootfs": True,
                       "CapDrop": ["ALL"], "CapAdd": [], "Privileged": False, "Devices": [], "DeviceRequests": [],
                       "SecurityOpt": ["no-new-privileges"], "Init": True, "PortBindings": {},
                       "NanoCpus": 2_000_000_000, "PidsLimit": 512, "Memory": 8 * 1024**3},
        "NetworkSettings": {"Networks": {"owned-network": {"IPAMConfig": {"IPv4Address": "172.30.1.11"}}}},
        "Mounts": [{"Type": "bind", "Source": str(data), "Destination": "/qdrant/storage", "RW": True}],
    }
    if change == "replaced":
        current["Id"] = "other-container"
    elif change == "missing_marker":
        current["Config"]["Env"].remove(marker)
    elif change == "run_ref":
        current["Config"]["Labels"][install_linux._LABEL] = "another-run"
    elif change == "mount":
        current["Mounts"][0]["Source"] = str(tmp_path / "elsewhere")
    elif change == "extra_network":
        current["NetworkSettings"]["Networks"]["another-instance"] = {}
    elif change == "volume":
        current["Mounts"].append({"Type": "volume", "Source": "another-volume", "Destination": "/extra", "RW": True})
    elif change == "environment":
        current["Config"]["Env"].append("QDRANT__SERVICE__HOST=elsewhere")
    states = iter([current] if change == "occupied" else [None, current])
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(install_linux, "_inspect", lambda *_args: next(states))
    def create(*args: str) -> str:
        calls.append(args)
        return "original-container"

    monkeypatch.setattr(install_linux, "run_install_command", create)
    monkeypatch.setattr(install_linux, "write_install_file", lambda *_args, **_kwargs: None)

    def configure() -> None:
        installer.service(
            "qdrant", component, user="1000:1000", cpu="2", memory="8g", pids=512,
            network="owned-network", address="172.30.1.11", mounts=[(data, "/qdrant/storage", False)],
            options=["--entrypoint", "/qdrant/qdrant", "--env", marker], arguments=[],
        )

    if change == "missing":
        configure()
    elif change == "occupied":
        with pytest.raises(install_linux.KnowledgeInstallationError, match="installation_service_name_in_use"):
            configure()
        assert not calls
    else:
        with pytest.raises(install_linux.KnowledgeInstallationError, match="service_configuration_conflict"):
            configure()
    if change != "occupied":
        assert len(calls) == 1 and calls[0][1] == "create" and marker in calls[0]
    assert (data / "retained").read_text(encoding="utf-8") == "existing data"


@pytest.mark.parametrize("error,missing", [
    ("Error response from daemon: network knowledge_data not found\n", True),
    ("Error response from daemon: No such network: knowledge_data\n", True),
    ("Error response from daemon: network unrelated not found\n", False),
    ("Cannot connect to the Docker daemon: No such file or directory\n", False),
])
def test_only_exact_missing_resource_is_an_empty_installation(
    monkeypatch: pytest.MonkeyPatch, error: str, missing: bool,
) -> None:
    """当前 Docker 的缺失网络格式可以建新实例，其他名称或连接失败仍需报告。"""
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, 1, "[]\n", error),
    )
    if missing:
        assert install_linux._inspect("network", "knowledge_data") is None
    else:
        with pytest.raises(install_linux.KnowledgeInstallationError, match="installation_docker_inspection_failed"):
            install_linux._inspect("network", "knowledge_data")
