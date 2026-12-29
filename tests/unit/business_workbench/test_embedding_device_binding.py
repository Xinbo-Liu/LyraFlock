"""验证嵌入服务只在所选设备上创建一次，同名容器与模型数据保持原状。"""
from pathlib import Path

import pytest

from deploy.knowledge_base import install_linux
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES


@pytest.mark.parametrize("change", [None, "running", "foreign_gpu", "image", "mount", "environment",
                                   "extra_network", "occupied", "stopped"])
def test_tei_installation_only_claims_the_approved_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str | None,
) -> None:
    """按 Docker CDI 请求校验设备、容器状态、模型挂载及网络隔离。"""
    component = "tei-embedding-runtime-1.9.4"
    new_gpu = "nvidia.com/gpu=GPU-new"
    model = tmp_path / "model"
    model.mkdir()
    (model / "weights").write_bytes(b"unchanged")
    installer = object.__new__(install_linux.LinuxKnowledgeInstaller)
    installer.resources = WORKBENCH_RESOURCES
    installer.inputs = install_linux.KnowledgeInstallation(
        source_root=tmp_path / "source", isolated_root=tmp_path / "isolated", run_ref="owned-run",
        source_commit="a" * 40, image_references={component: "frozen-image"},
        project_build_manifest=tmp_path / "manifest.json", embedding_model_root=model,
        embedding_gpu_uuid="GPU-new", instance_resources=WORKBENCH_RESOURCES,
    )
    installer.images = {component: {"Id": "frozen-image-id", "Config": {
        "Entrypoint": ["embedding"], "Env": ["PATH=/usr/bin"]}}}

    def devices(gpu: str) -> list[dict[str, object]]:
        """构造 Docker CDI 设备请求，保持可逐项修改的真实响应形状。"""
        return [{"Driver": "cdi", "Count": 0, "DeviceIDs": [gpu], "Capabilities": None, "Options": None}]

    environment = ["PATH=/usr/bin", "HF_HUB_OFFLINE=1"]
    networks: dict[str, object] = {"embedding-network": {"IPAMConfig": {"IPv4Address": "172.30.2.30"}}}
    mount: dict[str, object] = {"Type": "bind", "Source": str(model), "Destination": "/model", "RW": False}
    host_config: dict[str, object] = {"NetworkMode": "embedding-network", "Tmpfs": {}, "ReadonlyRootfs": True,
                       "CapDrop": ["ALL"], "CapAdd": [], "Privileged": False, "Devices": [],
                       "DeviceRequests": devices(new_gpu), "SecurityOpt": ["no-new-privileges"],
                       "Init": True, "PortBindings": {}, "NanoCpus": 2_000_000_000,
                       "PidsLimit": 512, "Memory": 8 * 1024**3}
    current: dict[str, object] = {
        "Id": "new-container", "Image": "frozen-image-id", "State": {"Running": False, "Status": "created"},
        "Config": {"Labels": {install_linux._LABEL: "owned-run"}, "User": "10023:10023", "Cmd": [],
                   "Entrypoint": ["embedding"], "Env": environment},
        "HostConfig": host_config, "NetworkSettings": {"Networks": networks}, "Mounts": [mount],
    }
    if change == "running":
        current["State"] = {"Running": True, "Status": "running"}
    elif change == "foreign_gpu":
        host_config["DeviceRequests"] = devices("nvidia.com/gpu=GPU-foreign")
    elif change == "image":
        current["Image"] = "other-image"
    elif change == "mount":
        mount["RW"] = True
    elif change == "environment":
        environment.append("UNDECLARED=1")
    elif change == "extra_network":
        networks["other"] = {}
    elif change == "stopped":
        current["State"] = {"Running": False, "Status": "exited"}
    states = iter([current] if change == "occupied" else [None, current])
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(install_linux, "_inspect", lambda *_args: next(states))

    def create(*args: str) -> str:
        calls.append(args)
        return "new-container"

    monkeypatch.setattr(install_linux, "run_install_command", create)
    monkeypatch.setattr(install_linux, "write_install_file", lambda *_args, **_kwargs: None)

    def configure() -> None:
        """用声明的 GPU 和只读模型初始化服务。"""
        installer.service("tei", component, user="10023:10023", cpu="2", memory="8g", pids=512,
                          network="embedding-network", address="172.30.2.30", mounts=[(model, "/model", True)],
                          options=["--device", new_gpu, "--env", "HF_HUB_OFFLINE=1"], arguments=[])

    if change is None:
        configure()
    elif change == "occupied":
        with pytest.raises(install_linux.KnowledgeInstallationError, match="service_name_in_use"):
            configure()
        assert not calls
    else:
        with pytest.raises(install_linux.KnowledgeInstallationError, match="service_configuration_conflict"):
            configure()
    if change != "occupied":
        assert len(calls) == 1 and calls[0][1] == "create" and new_gpu in calls[0]
    assert (model / "weights").read_bytes() == b"unchanged"
