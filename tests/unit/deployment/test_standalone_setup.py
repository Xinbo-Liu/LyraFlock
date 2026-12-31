"""单机容器安装向导的输入、实例归属、首管创建与中断恢复，不启动 Docker 或数据库。"""

from __future__ import annotations

import asyncio
import getpass
import io
import os
import shutil
import sys
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes

from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.filesystem.runtime_volume_locks import OperationLockMode
from lyraflock_server.standalone_config import InstallationReceipt
from scripts.operations.workbench.initial_access import service_certificate
from scripts.operations.workbench_compose import database, setup

_COMMIT = "a" * 40
_SYSTEM = "7012345678901234567"
_PASSWORD = "fixture only 一次性安装口令"


def _input(monkeypatch: pytest.MonkeyPatch, raw: bytes, *, terminal: bool = False) -> None:
    """模拟有界二进制标准输入，交互模式仍由 getpass 取值。"""
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: terminal, buffer=io.BytesIO(raw)))


def test_setup_pins_port_and_full_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    for port in (1024, 8443, 65535):
        monkeypatch.setenv("LYFK_PORT", str(port))
        assert setup._port() == port
    for invalid in ("", "1023", "65536", "08443", "8443 ", "+8443", "8443\n", "0.0.0.0:8443"):
        monkeypatch.setenv("LYFK_PORT", invalid)
        with pytest.raises(ValueError, match="standalone_port_invalid"):
            setup._port()
    for invalid in ("latest", _COMMIT[:12], _COMMIT.upper(), _COMMIT + "0"):
        monkeypatch.setenv("LYRAFLOCK_AI_BUILD_COMMIT", invalid)
        with pytest.raises(ValueError, match="standalone_commit_invalid"):
            setup._commit()


def test_password_modes_are_distinct_and_interactive_confirmation_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = Mock(side_effect=[_PASSWORD, _PASSWORD, _PASSWORD, "different"])
    monkeypatch.setattr(getpass, "getpass", prompt)
    _input(monkeypatch, b"", terminal=True)
    with pytest.raises(ValueError, match="standalone_interactive_password_required"):
        setup._password(True)
    assert setup._password(False) == _PASSWORD
    with pytest.raises(ValueError, match="两次口令不一致"):
        setup._password(False)
    for text in ("x" * 15, _PASSWORD, "🔑" * 256):
        _input(monkeypatch, (text + "\n").encode())
        assert setup._password(True) == text
    with pytest.raises(ValueError):
        setup._password(False)
    assert prompt.call_count == 4


def test_invalid_stdin_never_reaches_cluster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """运行实际的安装前校验，覆盖空行、额外行、截断、编码错误和非法字符。"""
    monkeypatch.setattr(database, "_RECEIPT", tmp_path / "database.json")
    cluster = AsyncMock(side_effect=AssertionError("不得连接数据库"))
    monkeypatch.setattr(database, "cluster", cluster)
    for raw in (b"", b"x" * 14, b"x" * 257, b"x" * 4096, b"\xff" * 20, b"x" * 20 + b"\0",
                b"x" * 20 + b"\nmore\n", b"x" * 20 + b"\r\n"):
        _input(monkeypatch, raw)
        with pytest.raises(ValueError):
            asyncio.run(database.install(setup._password(True)))
    cluster.assert_not_awaited()


def test_prepare_rejects_partial_or_undersized_volumes_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("CONTROL", "_RUNTIME", "_ACCESS", "_LOCKS", "_PG", "_STATE"):
        root = tmp_path / name
        root.mkdir()
        monkeypatch.setattr(setup, name, root)
    free = 2 * 1024**3
    usage = Mock(return_value=SimpleNamespace(free=free - 1))
    monkeypatch.setattr(shutil, "disk_usage", usage)
    with pytest.raises(ValueError, match="standalone_volume_space_low"):
        setup._create()
    usage.return_value = SimpleNamespace(free=free)
    existing = setup._STATE / "existing"
    existing.write_bytes(b"preserve")
    with pytest.raises(ValueError, match="standalone_volume_set_not_empty"):
        setup._create()
    assert [path for path in tmp_path.rglob("*") if path.is_file()] == [existing]
    assert existing.read_bytes() == b"preserve"


@dataclass
class _Installation:
    """保留可观测的跨进程边界，文件和证书使用真实临时材料。"""

    config: OciWorkbenchConfiguration
    lease: Mock
    install: AsyncMock
    seal: AsyncMock


@pytest.fixture
def installation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Installation:
    """准备一组同实例卷，替换 Linux 文件所有权、宿主镜像文件和数据库调用。"""
    monkeypatch.setenv("LYFK_PORT", "9443")
    monkeypatch.setenv("LYRAFLOCK_AI_BUILD_COMMIT", _COMMIT)
    _input(monkeypatch, (_PASSWORD + "\n").encode())
    config = OciWorkbenchConfiguration(
        schema_version=1, storage_instance_id="lf-" + "1" * 24, database_id="database_test",
        storage_generation="generation_test", public_origin="https://127.0.0.1:9443", knowledge_network=None,
    )
    for name in ("CONTROL", "_RUNTIME", "_ACCESS", "_LOCKS", "_PG", "_STATE"):
        root = tmp_path / name
        root.mkdir()
        monkeypatch.setattr(setup, name, root)
    monkeypatch.setattr(setup, "_LOCK", setup._LOCKS / "application.lock")
    monkeypatch.setattr(setup, "_PLAN", tmp_path / "CONTROL/instance.json")
    monkeypatch.setattr(setup, "_DONE", tmp_path / "CONTROL/installed.json")
    monkeypatch.setattr(setup, "_WEB_DONE", setup._RUNTIME / "installed.json")
    monkeypatch.setattr(setup, "_MARK", setup._STATE / ".lyfk-instance")
    for path in (setup._MARK, setup._ACCESS / "instance", setup._LOCKS / "instance"):
        path.write_bytes(config.storage_instance_id.encode())
    (setup._LOCKS / "cluster").write_bytes((_SYSTEM + "\n").encode())
    (setup._RUNTIME / "site.crt").write_bytes(service_certificate()[1])
    (setup._ACCESS / "owner").write_bytes(b"synthetic")
    setup._PLAN.write_bytes(_COMMIT.encode() + b"\n" + config.model_dump_json().encode())
    (setup._ACCESS / "guard.sh").write_bytes(b"guard")
    read = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda path: b"guard" if path == Path("/app/guard.sh") else read(path))
    monkeypatch.setattr(OciWorkbenchConfiguration, "load", lambda: config)
    monkeypatch.setattr(setup, "read_secret", lambda path: path.read_bytes())

    def create(path: Path, raw: bytes, *, mode: int = 0o600) -> None:
        """与正式发布一样只允许首次创建，防止重复安装默默覆盖。"""
        assert mode == (0o600 if path == setup._DONE else 0o444)
        with path.open("xb") as stream:
            stream.write(raw)

    monkeypatch.setattr(setup, "private_file", create)
    monkeypatch.setattr(setup, "publish", create)
    monkeypatch.setattr(setup, "fsync_directory", Mock())
    state = _Installation(config, Mock(return_value=nullcontext()), AsyncMock(return_value=_SYSTEM), AsyncMock())
    monkeypatch.setattr(setup, "hold_bound_operation_lock", state.lease)
    monkeypatch.setattr(setup, "install", state.install)
    monkeypatch.setattr(setup, "seal_owner", state.seal)
    return state


def test_first_install_and_repeat_preserve_admin_and_receipt(
    installation: _Installation, capsys: pytest.CaptureFixture[str],
) -> None:
    asyncio.run(setup._setup(stdin=True))
    raw = setup._DONE.read_bytes()
    assert raw == setup._WEB_DONE.read_bytes() and _PASSWORD.encode() not in raw
    assert (setup._ACCESS / "installed").read_bytes() == _SYSTEM.encode()
    assert not (setup._ACCESS / "owner").exists()
    leaf = x509.load_pem_x509_certificate((setup._RUNTIME / "site.crt").read_bytes())
    config = installation.config
    assert InstallationReceipt.model_validate_json(raw) == InstallationReceipt(
        instance_id=config.storage_instance_id, database_id=config.database_id, storage_generation="generation_test",
        commit=_COMMIT, port=9443, system_identifier=_SYSTEM,
        certificate_sha256=leaf.fingerprint(hashes.SHA256()).hex(),
    )
    asyncio.run(setup._setup(stdin=False))
    assert installation.install.await_args_list == [call(_PASSWORD), call(None)]
    installation.seal.assert_awaited_once_with()
    assert [item.kwargs["mode"] for item in installation.lease.call_args_list] == [
        OperationLockMode.EXCLUSIVE_MAINTENANCE, OperationLockMode.SHARED_RUNTIME,
    ]
    assert setup._DONE.read_bytes() == setup._WEB_DONE.read_bytes() == raw
    output = capsys.readouterr()
    assert config.public_origin in output.out and _PASSWORD not in output.out + output.err


def test_retry_after_seal_failure_never_reissues_a_password(installation: _Installation) -> None:
    """库已提交、封闭引导失败时，禁止发布 Web 凭据。重试依赖原库回执。"""
    installation.seal.side_effect = [RuntimeError("interrupted"), None]
    with pytest.raises(RuntimeError, match="interrupted"):
        asyncio.run(setup._setup(stdin=True))
    assert not setup._WEB_DONE.exists() and not setup._DONE.exists()
    assert not (setup._ACCESS / "installed").exists()
    assert (setup._ACCESS / "owner").read_bytes() == b"synthetic"
    (setup._DONE.parent / "database.json").write_bytes(b"database-receipt")
    asyncio.run(setup._setup(stdin=False))
    assert installation.install.await_args_list == [call(_PASSWORD), call(None)]
    assert setup._DONE.read_bytes() == setup._WEB_DONE.read_bytes()
    assert not (setup._ACCESS / "owner").exists()


def test_preflight_rejects_drift_before_database_access(
    installation: _Installation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in (("LYFK_PORT", "9444"), ("LYRAFLOCK_AI_BUILD_COMMIT", "b" * 40)):
        with monkeypatch.context() as patch:
            patch.setenv(name, value)
            with pytest.raises(ValueError, match="standalone_release_or_port_changed"):
                asyncio.run(setup._setup(stdin=True))
    for path in (setup._MARK, setup._LOCKS / "instance", setup._ACCESS / "instance", setup._ACCESS / "guard.sh"):
        original = path.read_bytes()
        path.write_bytes(b"other")
        with pytest.raises(ValueError, match="standalone_(volume_set_mismatch|guard_changed)"):
            asyncio.run(setup._setup(stdin=True))
        path.write_bytes(original)
    setup._WEB_DONE.write_bytes(b"unexpected")
    with pytest.raises(ValueError, match="standalone_control_receipt_missing"):
        asyncio.run(setup._setup(stdin=True))
    installation.install.assert_not_awaited()
    installation.seal.assert_not_awaited()
    assert not setup._DONE.exists()


def test_database_identity_mismatch_blocks_publication(installation: _Installation) -> None:
    installation.install.return_value = "8000000000000000000"
    with pytest.raises(ValueError, match="standalone_system_id_mismatch"):
        asyncio.run(setup._setup(stdin=True))
    installation.seal.assert_not_awaited()
    assert not setup._DONE.exists() and not setup._WEB_DONE.exists()


def test_interrupted_publication_can_only_repair_a_missing_web_receipt(installation: _Installation) -> None:
    asyncio.run(setup._setup(stdin=True))
    initial = setup._DONE.read_bytes()
    setup._WEB_DONE.unlink()
    asyncio.run(setup._setup(stdin=False))
    assert setup._WEB_DONE.read_bytes() == initial
    for path in (setup._DONE, setup._ACCESS / "installed", setup._WEB_DONE):
        original = path.read_bytes()
        path.write_bytes(b"mismatch")
        with pytest.raises(ValueError, match="standalone_installation_(mismatch|conflict)"):
            asyncio.run(setup._setup(stdin=False))
        assert path.read_bytes() == b"mismatch"
        path.write_bytes(original)
    installation.seal.assert_awaited_once()


def test_cli_refuses_unprivileged_or_cleartext_arguments_and_redacts_failures(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    failed = AsyncMock(side_effect=RuntimeError(_PASSWORD))
    monkeypatch.setattr(setup, "_setup", failed)
    monkeypatch.setattr(os, "geteuid", lambda: 10001, raising=False)
    monkeypatch.setattr(sys, "argv", ["setup"])
    assert setup.main() == 2
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(sys, "argv", ["setup", "--password", _PASSWORD])
    assert setup.main() == 2
    failed.assert_not_awaited()
    monkeypatch.setattr(sys, "argv", ["setup", "--password-stdin"])
    assert setup.main() == 1
    failed.assert_awaited_once_with(stdin=True)
    output = capsys.readouterr()
    assert output.err and _PASSWORD not in output.out + output.err
