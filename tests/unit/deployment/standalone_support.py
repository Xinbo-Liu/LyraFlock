"""单机安装与维护测试共享的隔离卷和首装事务替身。"""

import io
import secrets
import sys
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from scripts.operations.workbench.initial_access import service_certificate
from scripts.operations.workbench_compose import setup, volumes

COMMIT = "a" * 40
SYSTEM = "7012345678901234567"
PASSWORD = secrets.token_hex(16) + " 临时口令"


def set_input(monkeypatch: pytest.MonkeyPatch, raw: bytes, *, terminal: bool = False) -> None:
    """模拟有界二进制标准输入，交互模式仍由 getpass 取值。"""
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: terminal, buffer=io.BytesIO(raw)))


def mount_volumes(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """映射同一套卷名，首装与维护在同一份临时文件上验证。"""
    locations = {}
    for name in volumes.VOLUMES:
        path = root / name
        path.mkdir()
        locations[name] = path
        monkeypatch.setattr(volumes, name.replace("-", "_").upper(), path)
    monkeypatch.setattr(volumes, "VOLUMES", locations)
    monkeypatch.setattr(volumes, "APPLICATION_LOCK", volumes.LOCKS / "application.lock")


@dataclass
class Installation:
    """保留可观测的跨进程边界，文件和证书使用真实临时材料。"""

    config: OciWorkbenchConfiguration
    lease: Mock
    install: AsyncMock
    seal: AsyncMock


def prepare_installation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Installation:
    """准备一组同实例卷，替换 Linux 文件所有权、宿主镜像文件和数据库调用。"""
    monkeypatch.setenv("LYFK_PORT", "9443")
    monkeypatch.setenv("LYRAFLOCK_AI_BUILD_COMMIT", COMMIT)
    set_input(monkeypatch, (PASSWORD + "\n").encode())
    config = OciWorkbenchConfiguration(
        schema_version=1, storage_instance_id="lf-" + "1" * 24, database_id="database_test",
        storage_generation="generation_test", public_origin="https://127.0.0.1:9443", knowledge_network=None,
    )
    mount_volumes(tmp_path, monkeypatch)
    for path in ((volumes.STATE / ".lyfk-instance"), volumes.DB_ACCESS / "instance", volumes.LOCKS / "instance"):
        path.write_bytes(config.storage_instance_id.encode())
    (volumes.LOCKS / "cluster").write_bytes((SYSTEM + "\n").encode())
    (volumes.RUNTIME / "site.crt").write_bytes(service_certificate()[1])
    (volumes.DB_ACCESS / "owner").write_bytes(b"synthetic")
    (volumes.CONTROL / "instance.json").write_bytes(COMMIT.encode() + b"\n" + config.model_dump_json().encode())
    (volumes.DB_ACCESS / "guard.sh").write_bytes(b"guard")
    monkeypatch.setattr(volumes, "GUARD", tmp_path / "guard.sh")
    volumes.GUARD.write_bytes(b"guard")
    monkeypatch.setattr(OciWorkbenchConfiguration, "load", lambda: config)
    monkeypatch.setattr(setup, "read_secret", Path.read_bytes)
    monkeypatch.setattr(volumes, "read_secret", Path.read_bytes)
    monkeypatch.setattr(volumes, "read_exact_regular_file_v1", lambda path, **kw: path.read_bytes())
    monkeypatch.setattr(volumes, "read_trusted_root_regular_v1", lambda path, **kw: path.read_bytes())

    def create(path: Path, raw: bytes, *, mode: int = 0o600) -> None:
        """与正式发布一样只允许首次创建，防止重复安装默默覆盖。"""
        assert mode == (0o600 if path == (volumes.CONTROL / "installed.json") else 0o444)
        with path.open("xb") as stream:
            stream.write(raw)

    monkeypatch.setattr(setup, "private_file", create)
    monkeypatch.setattr(setup, "publish", create)
    monkeypatch.setattr(setup, "fsync_directory", Mock())
    state = Installation(config, Mock(return_value=nullcontext()), AsyncMock(return_value=SYSTEM), AsyncMock())
    monkeypatch.setattr(setup, "hold_bound_operation_lock", state.lease)
    monkeypatch.setattr(setup, "install", state.install)
    monkeypatch.setattr(setup, "seal_owner", state.seal)
    return state
