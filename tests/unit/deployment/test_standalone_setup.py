"""单机容器安装向导的输入、实例归属、首管创建与中断恢复，不启动 Docker 或数据库。"""

from __future__ import annotations

import asyncio
import getpass
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes

from app.filesystem.runtime_volume_locks import OperationLockMode
from lyraflock_server.standalone_config import InstallationReceipt, build_commit, installation_port
from scripts.operations.workbench_compose import database, setup, volumes
from tests.unit.deployment.standalone_support import (
    COMMIT,
    PASSWORD,
    SYSTEM,
    Installation,
    mount_volumes,
    prepare_installation,
    set_input,
)


@pytest.fixture
def installation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Installation:
    """每个测试各自准备一套卷，首装命令由用例执行。"""
    return prepare_installation(tmp_path, monkeypatch)


def test_setup_pins_port_and_full_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    for port in (1024, 8443, 65535):
        monkeypatch.setenv("LYFK_PORT", str(port))
        assert installation_port() == port
    for invalid in ("", "1023", "65536", "08443", "8443 ", "+8443", "8443\n", "0.0.0.0:8443"):
        monkeypatch.setenv("LYFK_PORT", invalid)
        with pytest.raises(ValueError, match="standalone_port_invalid"):
            installation_port()
    for invalid in ("latest", COMMIT[:12], COMMIT.upper(), COMMIT + "0"):
        monkeypatch.setenv("LYRAFLOCK_AI_BUILD_COMMIT", invalid)
        with pytest.raises(ValueError, match="standalone_commit_invalid"):
            build_commit()


def test_password_modes_are_distinct_and_interactive_confirmation_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = Mock(side_effect=[PASSWORD, PASSWORD, PASSWORD, "different"])
    monkeypatch.setattr(getpass, "getpass", prompt)
    set_input(monkeypatch, b"", terminal=True)
    with pytest.raises(ValueError, match="standalone_interactive_password_required"):
        setup._password(True)
    assert setup._password(False) == PASSWORD
    with pytest.raises(ValueError, match="两次口令不一致"):
        setup._password(False)
    for text in ("x" * 15, PASSWORD, "🔑" * 256):
        set_input(monkeypatch, (text + "\n").encode())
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
        set_input(monkeypatch, raw)
        with pytest.raises(ValueError):
            asyncio.run(database.install(Mock(), setup._password(True)))
    cluster.assert_not_awaited()


def test_prepare_rejects_partial_or_undersized_volumes_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mount_volumes(tmp_path, monkeypatch)
    free = 2 * 1024**3
    usage = Mock(return_value=SimpleNamespace(free=free - 1))
    monkeypatch.setattr(shutil, "disk_usage", usage)
    with pytest.raises(ValueError, match="standalone_volume_space_low"):
        setup._create()
    usage.return_value = SimpleNamespace(free=free)
    existing = volumes.STATE / "existing"
    existing.write_bytes(b"preserve")
    with pytest.raises(ValueError, match="standalone_volume_set_not_empty"):
        setup._create()
    assert [path for path in tmp_path.rglob("*") if path.is_file()] == [existing]
    assert existing.read_bytes() == b"preserve"


def test_first_install_and_repeat_preserve_admin_and_receipt(
    installation: Installation, capsys: pytest.CaptureFixture[str],
) -> None:
    asyncio.run(setup._setup(stdin=True))
    raw = (volumes.CONTROL / "installed.json").read_bytes()
    assert raw == (volumes.RUNTIME / "installed.json").read_bytes() and PASSWORD.encode() not in raw
    assert (volumes.DB_ACCESS / "installed").read_bytes() == SYSTEM.encode()
    assert not (volumes.DB_ACCESS / "owner").exists()
    leaf = x509.load_pem_x509_certificate((volumes.RUNTIME / "site.crt").read_bytes())
    config = installation.config
    assert InstallationReceipt.model_validate_json(raw) == InstallationReceipt(
        instance_id=config.storage_instance_id, database_id=config.database_id, storage_generation="generation_test",
        commit=COMMIT, port=9443, system_identifier=SYSTEM,
        certificate_sha256=leaf.fingerprint(hashes.SHA256()).hex(),
    )
    asyncio.run(setup._setup(stdin=False))
    assert installation.install.await_args_list == [
        call(installation.config, PASSWORD), call(installation.config, None),
    ]
    installation.seal.assert_awaited_once_with(installation.config)
    assert [item.kwargs["mode"] for item in installation.lease.call_args_list] == [
        OperationLockMode.EXCLUSIVE_MAINTENANCE, OperationLockMode.SHARED_RUNTIME,
    ]
    assert (volumes.CONTROL / "installed.json").read_bytes() == (volumes.RUNTIME / "installed.json").read_bytes() == raw
    output = capsys.readouterr()
    assert config.public_origin in output.out and PASSWORD not in output.out + output.err


def test_retry_after_seal_failure_never_reissues_a_password(installation: Installation) -> None:
    """库已提交、封闭引导失败时，禁止发布 Web 凭据。重试依赖原库回执。"""
    installation.seal.side_effect = [RuntimeError("interrupted"), None]
    with pytest.raises(RuntimeError, match="interrupted"):
        asyncio.run(setup._setup(stdin=True))
    assert not (volumes.RUNTIME / "installed.json").exists() and not (volumes.CONTROL / "installed.json").exists()
    assert not (volumes.DB_ACCESS / "installed").exists()
    assert (volumes.DB_ACCESS / "owner").read_bytes() == b"synthetic"
    (volumes.CONTROL / "database.json").write_bytes(b"database-receipt")
    asyncio.run(setup._setup(stdin=False))
    assert installation.install.await_args_list == [
        call(installation.config, PASSWORD), call(installation.config, None),
    ]
    assert (volumes.CONTROL / "installed.json").read_bytes() == (volumes.RUNTIME / "installed.json").read_bytes()
    assert not (volumes.DB_ACCESS / "owner").exists()


def test_preflight_rejects_drift_before_database_access(
    installation: Installation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in (("LYFK_PORT", "9444"), ("LYRAFLOCK_AI_BUILD_COMMIT", "b" * 40)):
        with monkeypatch.context() as patch:
            patch.setenv(name, value)
            with pytest.raises(ValueError, match="standalone_release_or_port_changed"):
                asyncio.run(setup._setup(stdin=True))
    for path in (
        volumes.STATE / ".lyfk-instance", volumes.LOCKS / "instance",
        volumes.DB_ACCESS / "instance", volumes.DB_ACCESS / "guard.sh",
    ):
        original = path.read_bytes()
        path.write_bytes(b"other")
        with pytest.raises(ValueError, match="standalone_(volume_set_mismatch|guard_changed)"):
            asyncio.run(setup._setup(stdin=True))
        path.write_bytes(original)
    (volumes.RUNTIME / "installed.json").write_bytes(b"unexpected")
    with pytest.raises(ValueError, match="standalone_control_receipt_missing"):
        asyncio.run(setup._setup(stdin=True))
    installation.install.assert_not_awaited()
    installation.seal.assert_not_awaited()
    assert not (volumes.CONTROL / "installed.json").exists()


def test_database_identity_mismatch_blocks_publication(installation: Installation) -> None:
    installation.install.return_value = "8000000000000000000"
    with pytest.raises(ValueError, match="standalone_system_id_mismatch"):
        asyncio.run(setup._setup(stdin=True))
    installation.seal.assert_not_awaited()
    assert not (volumes.CONTROL / "installed.json").exists() and not (volumes.RUNTIME / "installed.json").exists()


def test_interrupted_publication_can_only_repair_a_missing_web_receipt(installation: Installation) -> None:
    asyncio.run(setup._setup(stdin=True))
    initial = (volumes.CONTROL / "installed.json").read_bytes()
    (volumes.RUNTIME / "installed.json").unlink()
    asyncio.run(setup._setup(stdin=False))
    assert (volumes.RUNTIME / "installed.json").read_bytes() == initial
    for path in (
        volumes.CONTROL / "installed.json", volumes.DB_ACCESS / "installed", volumes.RUNTIME / "installed.json",
    ):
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
    failed = AsyncMock(side_effect=RuntimeError(PASSWORD))
    monkeypatch.setattr(setup, "_setup", failed)
    monkeypatch.setattr(os, "geteuid", lambda: 10001, raising=False)
    monkeypatch.setattr(sys, "argv", ["setup"])
    assert setup.main() == 2
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(sys, "argv", ["setup", "--password", PASSWORD])
    assert setup.main() == 2
    failed.assert_not_awaited()
    monkeypatch.setattr(sys, "argv", ["setup", "--password-stdin"])
    assert setup.main() == 1
    failed.assert_awaited_once_with(stdin=True)
    output = capsys.readouterr()
    assert output.err and PASSWORD not in output.out + output.err


def test_port_error_explains_registered_and_interrupted_values(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """换端口后按当前登记启动，未完成的维护则必须沿用原端口。"""
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(setup, "_run", Mock(side_effect=ValueError("standalone_release_or_port_changed")))
    assert setup.main() == 1
    message = capsys.readouterr().err
    assert "LYFK_PORT" in message and "当前登记" in message and "变更前" in message
