"""单机停机维护的端口切换、证书续签与断点恢复。复用首装测试的实例卷与真实回执。"""

import asyncio
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from lyraflock_server.standalone_config import InstallationReceipt
from scripts.operations.workbench_compose import maintenance, setup
from tests.unit.deployment import test_standalone_setup as base

_setup_installation = base.installation


@pytest.fixture
def installed(_setup_installation: base._Installation, monkeypatch: pytest.MonkeyPatch) -> InstallationReceipt:
    """沿用首装后的卷组，只替代 Linux 挂载、进程锁、数据库工具与权限调用。"""
    asyncio.run(setup._setup(stdin=True))
    config = _setup_installation.config
    (setup._PG / "capacity").mkdir()
    (setup._PG / "capacity/instance").write_bytes(config.storage_instance_id.encode())
    (setup._RUNTIME / "workbench.json").write_bytes(config.model_dump_json().encode())
    for name in ("_LOCKS", "_RUNTIME", "_ACCESS"):
        monkeypatch.setattr(maintenance, name, getattr(setup, name))
    monkeypatch.setattr(maintenance, "CONTROL", setup._DONE.parent)
    monkeypatch.setattr(maintenance, "_PENDING", setup._LOCKS / "maintenance.pending")
    monkeypatch.setattr(maintenance, "VOLUMES", {"pgdata": setup._PG, "state": setup._STATE})
    monkeypatch.setattr(maintenance, "require_mounts", Mock())
    monkeypatch.setattr(maintenance, "stopped", Mock(return_value=nullcontext()))
    monkeypatch.setattr(maintenance, "require_stopped_postgres", Mock())
    monkeypatch.setattr(maintenance, "read_secret", lambda path: path.read_bytes())
    monkeypatch.setattr(maintenance, "fsync_directory", Mock())

    def create(path: Path, raw: bytes, **kwargs: int) -> None:
        with path.open("xb") as stream:
            stream.write(raw)

    def load() -> OciWorkbenchConfiguration:
        return OciWorkbenchConfiguration.model_validate_json((setup._RUNTIME / "workbench.json").read_bytes())

    monkeypatch.setattr(maintenance, "private_file", create)
    monkeypatch.setattr(maintenance, "publish", create)
    monkeypatch.setattr(OciWorkbenchConfiguration, "load", load)
    return InstallationReceipt.model_validate_json(setup._DONE.read_bytes())


def _change(*args: str, port: int = 9443) -> None:
    maintenance.change(list(args), setup._config, commit=base._COMMIT, port=port)


def test_port_updates_both_receipts_and_preserves_identity(
    installed: InstallationReceipt, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """端口只改站点入口，原证书、实例、数据库代次和物理标识都保持不变。"""
    check = Mock()
    monkeypatch.setattr(maintenance, "require_stopped_postgres", check)
    _change("port", "10443")
    check.assert_called_once_with(setup._PG / "18/docker", base._SYSTEM)
    assert not maintenance._PENDING.exists()
    assert setup._DONE.read_bytes() == setup._WEB_DONE.read_bytes()
    assert InstallationReceipt.model_validate_json(setup._DONE.read_bytes()) == installed.model_copy(
        update={"port": 10443},
    )
    with pytest.raises(ValueError, match="standalone_release_or_port_changed"):
        setup._config()
    monkeypatch.setenv("LYFK_PORT", "10443")
    assert setup._config().public_origin == "https://127.0.0.1:10443"


def test_partial_port_change_only_resumes_original_operation(
    installed: InstallationReceipt, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """控制回执已提交而运行回执未更新时，原命令能续作，启动和改派意图都被阻止。"""
    replace = maintenance._replace

    def interrupt(path: Path, raw: bytes, **kwargs: int) -> None:
        if path == setup._WEB_DONE:
            raise OSError("interrupted")
        replace(path, raw, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(maintenance, "_replace", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            _change("port", "10443")
    assert setup._DONE.read_bytes() != setup._WEB_DONE.read_bytes()
    for args in (("renew",), ("port", "11443")):
        with pytest.raises(ValueError, match="standalone_maintenance_pending"):
            _change(*args)
    with pytest.raises(ValueError, match="standalone_release_or_port_changed"):
        _change("port", "10443", port=10443)
    with pytest.raises(ValueError, match="standalone_maintenance_pending"):
        setup._config()
    _change("port", "10443")
    assert not maintenance._PENDING.exists()
    assert setup._DONE.read_bytes() == setup._WEB_DONE.read_bytes()
    assert InstallationReceipt.model_validate_json(setup._DONE.read_bytes()).port == 10443


def test_renew_keeps_start_blocked_until_readback_succeeds(
    installed: InstallationReceipt, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """证书写入后的回读失败必须保留维护标记，重试还要再次检查原实例卷。"""
    with monkeypatch.context() as patch:
        patch.setattr(maintenance, "read_secret", lambda path: b"wrong" if path == setup._PLAN else path.read_bytes())
        with pytest.raises(ValueError, match="standalone_installation_mismatch"):
            _change("renew")
    with pytest.raises(ValueError, match="standalone_maintenance_pending"):
        setup._config()
    setup._MARK.write_bytes(b"other")
    with pytest.raises(ValueError, match="standalone_volume_set_mismatch"):
        _change("renew")
    assert maintenance._PENDING.exists()
    setup._MARK.write_bytes(installed.instance_id.encode())
    _change("renew")
    assert not maintenance._PENDING.exists()
    assert (setup._ACCESS / "server.crt").read_bytes() == (setup._RUNTIME / "db-ca.crt").read_bytes()
    renewed = InstallationReceipt.model_validate_json(setup._DONE.read_bytes())
    assert renewed.certificate_sha256 != installed.certificate_sha256
    assert renewed == installed.model_copy(update={"certificate_sha256": renewed.certificate_sha256})


def test_invalid_port_and_live_database_never_start_change(
    installed: InstallationReceipt, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """前置检查不通过时，原回执与端口不动，也不创建未完成标记。"""
    for value in ("1023", "65536", "09443", "9443\n"):
        with pytest.raises(ValueError, match="standalone_port_invalid"):
            _change("port", value)
    monkeypatch.setattr(maintenance, "require_stopped_postgres", Mock(side_effect=ValueError("running")))
    with pytest.raises(ValueError, match="running"):
        _change("port", "10443")
    assert not maintenance._PENDING.exists()
    assert setup._DONE.read_bytes() == setup._WEB_DONE.read_bytes() == installed.model_dump_json().encode()
    assert setup._config().public_origin == "https://127.0.0.1:9443"
