"""容量采样安装只使用实例登记的资源，首采失败不会启用无效定时器。"""

import hashlib
import json
import os
import shlex
import sys
from pathlib import Path

import pytest

from agent_contracts.deployment import runtime_layout
from deploy.workbench_host.install_source_layout import read_workbench_install_source_layout
from scripts.common.repository_layout import REPOSITORY_ROOT
from tests.unit.lyraflock_server.installation_support import installation_for


@pytest.mark.skipif(sys.platform != "linux", reason="工作台原生安装器只在 Linux 运行")
@pytest.mark.parametrize("sample_fails", (False, True))
def test_capacity_installation_binds_instance_and_samples_before_enabling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sample_fails: bool,
) -> None:
    from deploy.workbench_host import install_linux

    installation = installation_for(tmp_path, storage_instance_id="restored-storage")
    monkeypatch.setattr(runtime_layout, "SYSTEMD_UNIT_ROOT_PATH", tmp_path / "units")
    resources = installation.application_instance_resources
    written: dict[Path, tuple[str, int]] = {}
    commands: list[tuple[str, ...]] = []
    owners: list[tuple[Path, int, int]] = []

    def write(path: Path, content: str, *, mode: int = 0o644) -> None:
        written[path] = content, mode

    async def sample(path: Path, *, expected_digest: str) -> None:
        assert path == resources.capacity_binding
        raw, mode = written[path]
        assert mode == 0o600 and hashlib.sha256(raw.encode()).hexdigest() == expected_digest
        assert not any("enable" in command for command in commands)
        value = json.loads(raw)
        assert value == {
            "format": "lyraflockPostgresCapacity/v1", "instance_id": installation.storage_instance_id,
            "database_id": installation.application_postgres_secrets.database_id,
            "storage_generation": installation.storage_generation,
            "profile_file": str(installation.application_postgres_secrets.core_maintenance),
            "pgdata": str(resources.postgres_data_root),
            "device": resources.postgres_data_device, "inode": resources.postgres_data_inode,
        }
        if sample_fails:
            raise ValueError("sample_identity_invalid")

    monkeypatch.setattr(install_linux, "_write", write)
    monkeypatch.setattr(install_linux, "sample_capacity", sample)
    monkeypatch.setattr(install_linux, "_run_host", lambda *args: commands.append(args))
    monkeypatch.setattr(os, "chown", lambda path, uid, gid: owners.append((path, uid, gid)), raising=False)
    layout = read_workbench_install_source_layout(REPOSITORY_ROOT)
    if sample_fails:
        with pytest.raises(ValueError, match="sample_identity_invalid"):
            install_linux.install_capacity_sampling(installation, source_layout=layout)
        assert not any("enable" in command for command in commands)
    else:
        install_linux.install_capacity_sampling(installation, source_layout=layout)
        assert commands[-1][1:] == ("enable", "--now", resources.capacity_timer.name)
    assert {path: mode for path, (_, mode) in written.items()} == {
        resources.capacity_binding: 0o600, resources.capacity_helper: 0o750,
        resources.capacity_service: 0o644, resources.capacity_timer: 0o644,
    }
    assert owners == [(path, 0, 0) for path in written]
    assert resources.instance_id in resources.capacity_timer.name
    assert resources.capacity_timer.stem == resources.capacity_service.stem
    assert "OnUnitActiveSec=30s" in written[resources.capacity_timer][0]
    assert "if len(sys.argv) != 1" in written[resources.capacity_helper][0]
    assert written[resources.capacity_helper][0].startswith("#!")
    command = shlex.split(written[resources.capacity_helper][0], comments=True)
    program = command[command.index("-c") + 1]
    assert repr(str(REPOSITORY_ROOT / "src")) not in program
    assert f"sys.path[:0] = [{str(REPOSITORY_ROOT)!r}]" in program
