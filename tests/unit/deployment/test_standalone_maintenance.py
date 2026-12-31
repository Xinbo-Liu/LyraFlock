"""单机停机维护的端口切换、证书续签与断点恢复。复用首装测试的实例卷与真实回执。"""

import asyncio
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from lyraflock_server.standalone_config import InstallationReceipt
from scripts.operations.workbench_compose import maintenance, setup, volumes
from tests.unit.deployment.standalone_support import SYSTEM, prepare_installation


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> InstallationReceipt:
    """沿用首装后的卷组，只替代 Linux 挂载、进程锁、数据库工具与权限调用。"""
    config = prepare_installation(tmp_path, monkeypatch).config
    asyncio.run(setup._setup(stdin=True))
    (volumes.PGDATA / "capacity").mkdir()
    (volumes.PGDATA / "capacity/instance").write_bytes(config.storage_instance_id.encode())
    (volumes.RUNTIME / "workbench.json").write_bytes(config.model_dump_json().encode())
    monkeypatch.setattr(maintenance, "require_mounts", Mock())
    monkeypatch.setattr(volumes, "stopped", Mock(return_value=nullcontext()))
    monkeypatch.setattr(maintenance, "require_stopped_postgres", Mock())
    monkeypatch.setattr(maintenance, "read_secret", lambda path: path.read_bytes())
    monkeypatch.setattr(maintenance, "fsync_directory", Mock())

    def create(path: Path, raw: bytes, *, replace: bool = False, **kwargs: int) -> None:
        with path.open("wb" if replace else "xb") as stream:
            stream.write(raw)

    def load() -> OciWorkbenchConfiguration:
        return OciWorkbenchConfiguration.model_validate_json((volumes.RUNTIME / "workbench.json").read_bytes())

    monkeypatch.setattr(volumes, "publish", create)
    monkeypatch.setattr(OciWorkbenchConfiguration, "load", load)
    return InstallationReceipt.model_validate_json((volumes.CONTROL / "installed.json").read_bytes())


def _change(*args: str) -> None:
    maintenance.change(list(args))


def test_port_updates_both_receipts_and_preserves_identity(
    installed: InstallationReceipt, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """端口只改站点入口，原证书、实例、数据库代次和物理标识都保持不变。"""
    check = Mock()
    monkeypatch.setattr(maintenance, "require_stopped_postgres", check)
    _change("port", "10443")
    check.assert_called_once_with(volumes.PGDATA / "18/docker", SYSTEM)
    assert not (volumes.LOCKS / "maintenance.pending").exists()
    assert (volumes.CONTROL / "installed.json").read_bytes() == (volumes.RUNTIME / "installed.json").read_bytes()
    receipt = InstallationReceipt.model_validate_json((volumes.CONTROL / "installed.json").read_bytes())
    assert receipt == installed.model_copy(update={"port": 10443})
    with pytest.raises(ValueError, match="standalone_release_or_port_changed"):
        volumes.load_config()
    monkeypatch.setenv("LYFK_PORT", "10443")
    assert volumes.load_config().public_origin == "https://127.0.0.1:10443"


def _interrupt_port_write(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    """模拟端口维护提交指定文件前被中断。"""
    publish = volumes.publish

    def interrupt(path: Path, raw: bytes, *, replace: bool = False, **kwargs: int) -> None:
        if path == target:
            raise OSError("interrupted")
        publish(path, raw, replace=replace, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(volumes, "publish", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            _change("port", "10443")


def test_partial_port_change_only_resumes_original_operation(
    installed: InstallationReceipt, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """控制回执已提交而运行回执未更新时，原命令能续作，启动和改派意图都被阻止。"""
    _interrupt_port_write(monkeypatch, volumes.RUNTIME / "installed.json")
    assert (volumes.CONTROL / "installed.json").read_bytes() != (volumes.RUNTIME / "installed.json").read_bytes()
    for args in (("renew",), ("port", "11443")):
        with pytest.raises(ValueError, match="standalone_maintenance_pending"):
            _change(*args)
    with monkeypatch.context() as patch, pytest.raises(ValueError, match="standalone_release_or_port_changed"):
        patch.setenv("LYFK_PORT", "10443")
        _change("port", "10443")
    with pytest.raises(ValueError, match="standalone_maintenance_pending"):
        volumes.load_config()
    web = volumes.RUNTIME / "installed.json"
    original = web.read_bytes()
    web.write_bytes(installed.model_copy(update={"database_id": "other"}).model_dump_json().encode())
    with pytest.raises(ValueError, match="standalone_installation_mismatch"):
        _change("port", "10443")
    assert (volumes.LOCKS / "maintenance.pending").exists()
    web.write_bytes(original)
    _change("port", "10443")
    assert not (volumes.LOCKS / "maintenance.pending").exists()
    assert (volumes.CONTROL / "installed.json").read_bytes() == (volumes.RUNTIME / "installed.json").read_bytes()
    assert InstallationReceipt.model_validate_json((volumes.CONTROL / "installed.json").read_bytes()).port == 10443


def test_port_resume_checks_each_configuration_before_writing(
    installed: InstallationReceipt, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """运行配置已切换、控制登记尚未切换时，任何一份漂移都必须原样保留。"""
    control = volumes.CONTROL / "instance.json"
    runtime = volumes.RUNTIME / "workbench.json"
    pending = volumes.LOCKS / "maintenance.pending"
    _interrupt_port_write(monkeypatch, control)
    changed = OciWorkbenchConfiguration.load().model_copy(update={"database_id": "unrelated"})
    for path, wrong in ((control, volumes.instance_record(changed, installed.commit)),
                        (runtime, changed.model_dump_json().encode())):
        original = path.read_bytes()
        path.write_bytes(wrong)
        with monkeypatch.context() as patch, pytest.raises(ValueError, match="standalone_installation_mismatch"):
            patch.setattr(volumes, "publish", Mock(side_effect=AssertionError("不得覆盖漂移配置")))
            _change("port", "10443")
        assert pending.exists() and path.read_bytes() == wrong
        path.write_bytes(original)
    _change("port", "10443")
    assert not pending.exists()
    assert control.read_bytes() == installed.commit.encode() + b"\n" + runtime.read_bytes()


def test_renew_keeps_start_blocked_until_readback_succeeds(
    installed: InstallationReceipt, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """证书写入后的回读失败必须保留维护标记，重试还要再次检查原实例卷。"""
    with monkeypatch.context() as patch:
        record = volumes.CONTROL / "instance.json"
        patch.setattr(maintenance, "read_secret", lambda path: b"wrong" if path == record else path.read_bytes())
        with pytest.raises(ValueError, match="standalone_installation_mismatch"):
            _change("renew")
    with pytest.raises(ValueError, match="standalone_maintenance_pending"):
        volumes.load_config()
    (volumes.STATE / ".lyfk-instance").write_bytes(b"other")
    with pytest.raises(ValueError, match="standalone_volume_set_mismatch"):
        _change("renew")
    assert (volumes.LOCKS / "maintenance.pending").exists()
    (volumes.STATE / ".lyfk-instance").write_bytes(installed.instance_id.encode())
    _change("renew")
    assert not (volumes.LOCKS / "maintenance.pending").exists()
    assert (volumes.DB_ACCESS / "server.crt").read_bytes() == (volumes.RUNTIME / "db-ca.crt").read_bytes()
    renewed = InstallationReceipt.model_validate_json((volumes.CONTROL / "installed.json").read_bytes())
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
    assert not (volumes.LOCKS / "maintenance.pending").exists()
    for root in (volumes.CONTROL, volumes.RUNTIME):
        assert (root / "installed.json").read_bytes() == installed.model_dump_json().encode()
    assert volumes.load_config().public_origin == "https://127.0.0.1:9443"
