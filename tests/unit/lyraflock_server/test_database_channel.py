"""数据库代理固定使用宿主回环与登记端点，移除动作不接管无归属文件。"""

import subprocess
from pathlib import Path

import pytest

from deploy.workbench_host import database_channel
from tests.unit.deployment._instance_test_support import WORKBENCH_ENDPOINTS
from tests.unit.lyraflock_server.installation_support import installation_for


def test_database_channel_preserves_client_endpoint_and_control_address(tmp_path: Path) -> None:
    """安装输出使用同一端点的直连目标、精确 HBA 与原客户端监听，不启动 Docker 中转。"""
    installation = installation_for(tmp_path)
    socket, service_name = installation.application_instance_resources.database_units
    units = database_channel.render_units(installation)
    assert "ListenStream=127.0.0.1:15433" in units[socket]
    service = units[service_name]
    assert f"{WORKBENCH_ENDPOINTS.postgres_hostaddr}:{WORKBENCH_ENDPOINTS.postgres_port}" in service
    assert WORKBENCH_ENDPOINTS.control_container_network_address[1] not in service
    assert "docker" not in service and "ExecStartPre" not in service
    assert ("knowledge_base", "kb_migrator", "172.28.241.1/32") in WORKBENCH_ENDPOINTS.postgres_hba_source_bindings
    assert ("knowledge_base", "kb_migrator", "172.28.241.80/32") in WORKBENCH_ENDPOINTS.postgres_hba_source_bindings


def test_database_channel_start_stop_and_remove_only_owned_units(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """先核全部文件归属再停用和移除，失败不能留下只删除一半的其他服务。"""
    installation = installation_for(tmp_path)
    socket, service_name = installation.application_instance_resources.database_units
    units = database_channel.render_units(installation)
    monkeypatch.setattr(database_channel, "SYSTEMD_UNIT_ROOT_PATH", tmp_path)
    commands: list[tuple[str, ...]] = []

    def command(arguments: tuple[str, ...], **_options: object) -> subprocess.CompletedProcess[str]:
        """记录本用例有界的宿主命令，不改变实际 systemd 状态。"""
        commands.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, stdout="")

    monkeypatch.setattr("deploy.workbench_host.database_channel.subprocess.run", command)
    monkeypatch.setattr(database_channel, "read_trusted_root_regular_v1",
                        lambda path, **_options: path.read_bytes())
    for name in installation.application_instance_resources.database_units:
        (tmp_path / name).write_text(units[name], encoding="utf-8", newline="\n")
    unrelated = tmp_path / "other.service"
    unrelated.write_text("unrelated", encoding="utf-8")
    database_channel.manage_channel("start", installation=installation)
    assert commands[-1][1:] == ("enable", "--now", socket)
    database_channel.manage_channel("stop", installation=installation)
    assert commands[-1][1:] == ("disable", "--now", *installation.application_instance_resources.database_units)
    (tmp_path / service_name).write_text("unmanaged", encoding="utf-8")
    before = len(commands)
    with pytest.raises(ValueError, match="not_owned"):
        database_channel.manage_channel("remove", installation=installation)
    assert len(commands) == before and (tmp_path / socket).exists()
    (tmp_path / service_name).write_text(
        units[service_name], encoding="utf-8", newline="\n",
    )
    database_channel.manage_channel("remove", installation=installation)
    assert unrelated.read_text(encoding="utf-8") == "unrelated"
    assert all(not (tmp_path / name).exists() for name in installation.application_instance_resources.database_units)
    assert commands[-1][1:] == ("daemon-reload",)
    before = len(commands)
    assert database_channel.manage_channel("stop", installation=installation)["output"] == "not_installed"
    assert database_channel.manage_channel("remove", installation=installation)["output"] == "not_installed"
    assert len(commands) == before
