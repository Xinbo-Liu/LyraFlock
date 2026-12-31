"""核对单机包的可选模型、网络授权、显式空配置与离线入门材料。"""

import argparse
import getpass
import hashlib
import json
import os
import shutil
import sys
import tempfile
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_contracts.release_identity import APPLICATION_VERSION
from app.infrastructure.postgres.connection import initialize_loopback_cluster
from app.infrastructure.postgres.contracts import PostgresError
from lyraflock_server.standalone_model import ChatService
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.operations.edge_security.local_bind import LocalEndpointBindError, loopback_port
from scripts.operations.workbench.initial_access import read_password
from scripts.operations.workbench.models import options, selection
from scripts.release.workbench_package import WORKBENCH_GUIDES, _command, _remove_console_scripts

pytestmark = pytest.mark.unit


def _choice(*args: str) -> ChatService | None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command")
    options(parser)
    service, credential = selection(parser.parse_args(args))
    assert credential is None
    return service


def test_password_entry_stops_before_echo_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    def fallback(prompt: str) -> str:
        warnings.warn("echo enabled", getpass.GetPassWarning, stacklevel=1)
        pytest.fail("不应继续读取明文口令")

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(getpass, "getpass", fallback)
    with pytest.raises(ValueError, match="隐藏输入"):
        read_password(None)


def test_no_inference_and_missing_configuration_are_distinct(tmp_path: Path) -> None:
    assert _choice("init") is None
    with pytest.raises(ValueError, match="须同时提供"):
        _choice("model")
    with pytest.raises(FileNotFoundError):
        ChatService.read(tmp_path)
    (tmp_path / "model.json").write_text("null", encoding="utf-8")
    assert ChatService.read(tmp_path) is None


def test_plain_chat_uses_the_selected_protocol_and_a_single_address() -> None:
    args = ("model", "--endpoint", "http://127.0.0.1:18422", "--model", "example-text")
    first = _choice(*args, "--provider", "ollama", "--timeout-seconds", "240")
    other = _choice(*args, "--provider", "vllm", "--context-length", "32768")
    assert first and other
    assert first.network == other.network == "127.0.0.1/32"
    assert first.timeout_seconds == 240 and other.context_length == 32768
    for service in (first, other):
        assert not service.tools and not service.structured_output
    assert "/api/chat" in first.settings(None)["model_gateway_provider_options"]
    assert "/v1/chat/completions" in other.settings(None)["model_gateway_provider_options"]


@pytest.mark.parametrize("endpoint,extra", [
    ("http://192.0.2.9:11434", ()),
    ("https://example.org", ()),
    ("https://192.0.2.9", ("--address", "192.0.2.10")),
    ("http://127.0.0.1:11434", ("--context-length", "2048")),
    ("http://127.0.0.1:11434", ("--timeout-seconds", "601")),
])
def test_denies_inconsistent_endpoint_or_provider_options(endpoint: str, extra: tuple[str, ...]) -> None:
    with pytest.raises(ValueError):
        _choice("check", "--provider", "ollama", "--endpoint", endpoint, "--model", "example-text", *extra)


def test_packaged_examples_are_linked_from_the_offline_guide() -> None:
    guide = REPOSITORY_ROOT / "docs/examples/README.md"
    content = guide.read_text("utf-8")
    for name in WORKBENCH_GUIDES:
        path = REPOSITORY_ROOT / name
        assert path.is_file() and path.stat().st_size
        if path.parent == guide.parent and path != guide:
            assert f"]({path.name})" in content


def test_offline_build_rejects_unregistered_executables(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="workbench_build_command_invalid"):
        _command(tmp_path, tmp_path / "uv", "build")


@pytest.mark.platform_linux
@pytest.mark.requires_root
@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="需要 root 私有路径和真实 FIFO")
@pytest.mark.parametrize("invalid", ["archive", "key"])
def test_restore_rejects_fifo_before_any_blocking_read(invalid: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """带摘要恢复时先检查两份输入，不能等待写端或发布数据。"""
    from scripts.operations.workbench.recovery import restore

    with tempfile.TemporaryDirectory(dir="/run", prefix="lyraflock-restore-") as directory:
        parent = Path(directory)
        for name in ("archive", "key"):
            if name == invalid:
                os.mkfifo(parent / name, 0o600)
            else:
                (parent / name).touch(mode=0o600)
        target = parent / "target"
        with monkeypatch.context() as guard:
            # /run 可能是小容量 tmpfs，固定可用空间以单独验证 FIFO 拒绝路径。
            guard.setattr(shutil, "disk_usage", lambda _path: SimpleNamespace(free=2 * 1024**3))
            guard.setattr(Path, "open", lambda *_args, **_kwargs: pytest.fail("输入核验前尝试阻塞读取"))
            with pytest.raises(ValueError, match="单链接普通文件"):
                restore(target, parent / "archive", parent / "key", "0" * 64)
        assert not target.exists()
        assert not list(parent.glob(".restore-*"))


@pytest.mark.platform_linux
@pytest.mark.requires_root
@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="需要 root 持有的安装目录")
@pytest.mark.parametrize("restricted,mode", [
    (".", 0o700), ("python", 0o750), ("python/bin/python3.12", 0o744),
    ("postgres/bin/initdb", 0o744), ("site/index.html", 0o640),
])
def test_package_check_rejects_inaccessible_runtime_before_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restricted: str, mode: int,
) -> None:
    """即使 root 可以读取并验证清单，服务身份仍须能访问和执行安装材料。"""
    from scripts.operations.workbench import setup

    package = tmp_path / "package"
    package.mkdir()
    package.chmod(0o755)
    files = {}
    for name in ("python/bin/python3.12", "postgres/bin/initdb", "site/index.html"):
        item = package / name
        item.parent.mkdir(parents=True)
        item.write_bytes(b"content")
        item.chmod(0o644 if name.endswith(".html") else 0o755)
        files[name] = hashlib.sha256(item.read_bytes()).hexdigest()
    for directory in package.rglob("*"):
        if directory.is_dir():
            directory.chmod(0o755)
    manifest = {"commit": "1" * 40, "version": APPLICATION_VERSION, "files": files}
    (package / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(setup, "PACKAGE", package)
    assert setup.verify_package() == manifest["commit"]
    (package / restricted).chmod(mode)
    with pytest.raises(ValueError, match="服务身份"):
        setup.verify_package()


def test_unverified_cluster_cannot_receive_bootstrap_writes(tmp_path: Path) -> None:
    with pytest.raises(PostgresError, match="postgres_bootstrap_binding_invalid"):
        initialize_loopback_cluster(
            port=25432, password="test", database="postgres", data_directory=tmp_path, major="18",
            system_id=None, statements=("CREATE DATABASE lyraflock",),
        )


@pytest.mark.parametrize("port", [-1, 443, 65536, True])
def test_loopback_binding_rejects_invalid_or_privileged_ports(port: int) -> None:
    with pytest.raises(LocalEndpointBindError, match="非特权"):
        loopback_port(port)


def test_removed_console_wrappers_have_no_host_dependent_install_records(tmp_path: Path) -> None:
    """只移除随构建目录变化的命令摘要，保留带逗号的同名模块和元数据。"""
    commands = tmp_path / "bin"
    commands.mkdir()
    record = tmp_path / "reader.dist-info/RECORD"
    record.parent.mkdir()
    retained = '"reader/a,b.py",sha256=abc,3\nreader.dist-info/RECORD,,\n'
    for build in ("one", "two"):
        (commands / "reader").write_text(f"#!/{build}/python", encoding="utf-8")
        record.write_text(f"bin/reader,sha256={build},13\n{retained}", encoding="utf-8")
        _remove_console_scripts(tmp_path)
        assert not (commands / "reader").exists()
        assert record.read_text(encoding="utf-8") == retained
