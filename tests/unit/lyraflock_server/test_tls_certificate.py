"""安装前核实证书覆盖工作台地址，检查有效期及私钥匹配关系。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import NameOID

from agent_contracts.observability.service_logs import project_caddy_metadata_v1
from deploy.workbench_host.tls_certificate import (
    installed_certificate_log_digest,
    verified_certificate_pem_bytes_v1,
    verified_private_key_pem,
    verified_private_key_pem_bytes_v1,
)
from scripts.common.repository_layout import REPOSITORY_ROOT
from tests.unit.lyraflock_server.installation_support import installation_for

_NOW = datetime(2026, 9, 25, tzinfo=UTC)


def _certificate(*, valid_until: datetime) -> tuple[bytes, Ed25519PrivateKey]:
    key = Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "workbench.lyraflock.internal")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(_NOW - timedelta(days=1))
        .not_valid_after(valid_until)
        .add_extension(x509.SubjectAlternativeName([
            x509.IPAddress(ip_address("192.0.2.20")),
            x509.IPAddress(ip_address("10.77.0.52")),
        ]), critical=False)
        .sign(key, algorithm=None)
    )
    return certificate.public_bytes(serialization.Encoding.PEM), key


def test_gateway_expiry_record_matches_only_the_installed_certificate() -> None:
    expiry = _NOW + timedelta(hours=3)
    raw, _ = _certificate(valid_until=expiry)
    digests = (installed_certificate_log_digest(raw.decode("ascii")),)
    event = {
        "level": "warn", "ts": _NOW.timestamp(), "logger": "tls", "msg": "unmanaged certificate expires within 1 day",
        "sans": ["workbench.lyraflock.internal", "192.0.2.20", "10.77.0.52"], "not_after": expiry.timestamp(),
    }
    assert project_caddy_metadata_v1(event, certificate_digests=digests) == {
        "event": "service_lifecycle", "parse_status": "registered", "level": "warning",
    }
    for change in ({"sans": ["unregistered.invalid"]}, {"not_after": expiry.timestamp() + 1},
                   {"request": "unregistered"}, {"ts": (_NOW - timedelta(days=2)).timestamp()}):
        with pytest.raises(ValueError, match="certificate_log_invalid"):
            project_caddy_metadata_v1({**event, **change}, certificate_digests=digests)
    with pytest.raises(ValueError, match="schema_unregistered"):
        project_caddy_metadata_v1(event)


def test_certificate_covers_installed_origin_and_is_current() -> None:
    """工作台只要求安装地址匹配，证书可含其他名称。"""
    raw, _ = _certificate(valid_until=_NOW + timedelta(days=30))
    origin = ("https://192.0.2.20:45443",)
    assert verified_certificate_pem_bytes_v1(raw, origins=origin, now=_NOW) == raw.decode("ascii")
    with pytest.raises(ValueError, match="SAN"):
        verified_certificate_pem_bytes_v1(raw, origins=("https://192.0.2.21:45443",), now=_NOW)
    with pytest.raises(ValueError, match="有效期"):
        verified_certificate_pem_bytes_v1(raw, origins=origin, now=_NOW + timedelta(days=31))


def test_certificate_checks_every_requested_name() -> None:
    """通用校验器不得仅匹配第一个地址就接受其他未签发的名称。"""
    raw, _ = _certificate(valid_until=_NOW + timedelta(days=30))
    expected = ("https://192.0.2.20:45443", "https://10.77.0.52:45402")
    assert verified_certificate_pem_bytes_v1(raw, origins=expected, now=_NOW) == raw.decode("ascii")
    with pytest.raises(ValueError, match="SAN"):
        verified_certificate_pem_bytes_v1(raw, origins=(expected[0], "https://10.77.0.53:45402"), now=_NOW)


def test_private_key_must_match_the_verified_certificate() -> None:
    """SAN 合法仍须核对私钥配对，避免安装到服务启动时才发现证书不可用。"""
    certificate, key = _certificate(valid_until=_NOW + timedelta(days=30))
    raw = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    )
    assert verified_private_key_pem_bytes_v1(certificate.decode("ascii"), raw) == raw.decode("ascii")
    mismatched = Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    )
    with pytest.raises(ValueError, match="workbench_tls_key_mismatch"):
        verified_private_key_pem_bytes_v1(certificate.decode("ascii"), mismatched)
    with pytest.raises(ValueError, match="workbench_tls_private_key_invalid"):
        verified_private_key_pem_bytes_v1(certificate.decode("ascii"), b"invalid private key")


@pytest.mark.skipif(sys.platform != "linux", reason="宿主安装器仅在 Linux 导入")
@pytest.mark.parametrize(("reason", "hint"), (
    ("workbench_frontend_artifact_invalid", "frontend-build-manifest.json"),
    ("workbench_caddy_version_mismatch", "Caddy"),
))
def test_static_preflight_explains_artifact_requirements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], reason: str, hint: str,
) -> None:
    """预检区分前端制品结构与网关构建身份错误，避免回显输入路径或底层异常。"""
    from deploy.workbench_host import install_linux
    from scripts.common.frontend_artifact import FrontendArtifactError

    installation = installation_for(tmp_path)
    monkeypatch.setattr(install_linux, "load_installation", lambda _path, **_kwargs: installation)
    preflight = create_autospec(install_linux.preflight_static)
    preflight.side_effect = (FrontendArtifactError("private/path") if "frontend" in reason else ValueError(reason))
    monkeypatch.setattr(install_linux, "preflight_static", preflight)
    monkeypatch.setattr(sys, "argv", ["install_linux", "--config", str(tmp_path / "input.json"),
                                    "--preflight-static"])
    assert install_linux.main() == 1
    diagnostic = json.loads(capsys.readouterr().err)
    assert diagnostic["status"] == "incomplete" and diagnostic["reason"] == reason
    assert hint in diagnostic["message"] and "private/path" not in str(diagnostic)


@pytest.mark.skipif(sys.platform != "linux", reason="宿主安装器仅在 Linux 导入")
def test_static_preflight_accepts_first_install_without_service_accounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首装无需已有 TLS 账户，仍执行完整静态预检。"""
    from deploy.workbench_host import install_linux

    installation = installation_for(tmp_path)
    installed = installation.installation_path
    installed.parent.mkdir(parents=True)
    monkeypatch.setattr(install_linux, "load_installation", lambda _path, **_kwargs: installation)
    preflight = create_autospec(install_linux.preflight_static)
    monkeypatch.setattr(install_linux, "preflight_static", preflight)
    monkeypatch.setattr(sys, "argv", ["install_linux", "--config", str(tmp_path / "input.json"),
                                  "--preflight-static"])
    assert install_linux.main() == 0
    preflight.assert_called_once_with(
        installation, inputs_only=False, projected_environment=None, frontend_artifact=None, candidate_wheel=None,
    )


@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="安装预检需要 Linux root")
@pytest.mark.requires_root
@pytest.mark.parametrize("inputs_only", (False, True), ids=("complete", "inputs"))
@pytest.mark.parametrize("broken_link", (False, True))
def test_preflight_refuses_occupied_installation_before_resource_access(
    tmp_path: Path, inputs_only: bool, broken_link: bool,
) -> None:
    """同名登记与失效链接都不是可交付的首装位置。"""
    from deploy.workbench_host import install_linux

    installation = installation_for(tmp_path)
    path = installation.installation_path
    path.parent.mkdir(parents=True)
    if broken_link:
        path.symlink_to(tmp_path / "unavailable")
    else:
        path.write_bytes(b"registered")
    with pytest.raises(ValueError, match="workbench_install_requires_new_instance"):
        install_linux.preflight_static(installation, inputs_only=inputs_only)
    assert path.is_symlink() if broken_link else path.read_bytes() == b"registered"
    assert not installation.data_root.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="宿主安装器仅在 Linux 导入")
def test_install_rejects_venv_based_on_shared_host_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """即使路径伪装为专用 venv，安装器也不能污染宿主基座。"""
    from deploy.workbench_host.install_linux import _require_dedicated_python_environment
    installation = installation_for(tmp_path)
    root = installation.python_environment_root
    monkeypatch.setattr(sys, "prefix", str(root))
    monkeypatch.setattr(sys, "base_prefix", "/usr")
    monkeypatch.setattr(sys, "executable", str(root / "bin/python"))
    monkeypatch.setattr("sysconfig.get_path", lambda _name: str(root / "lib/python3.12/site-packages"))
    with pytest.raises(ValueError, match="workbench_python_environment_not_dedicated"):
        _require_dedicated_python_environment(installation)


@pytest.mark.skipif(sys.platform != "linux", reason="宿主安装器仅在 Linux 导入")
def test_install_rejects_different_source_checkout(tmp_path: Path) -> None:
    """首装包装脚本的实际代码检出须与安装 JSON 指向的检出相同。"""
    from deploy.workbench_host.install_linux import _verify_install_source

    with pytest.raises(ValueError, match="workbench_source_checkout_mismatch"):
        _verify_install_source(tmp_path, installation=installation_for(tmp_path))


@pytest.mark.skipif(sys.platform != "linux", reason="宿主安装器仅在 Linux 导入")
def test_source_preflight_checks_existing_service_account_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """现有账户须与 systemd 的同名 User/Group 一致；首装不猜测将来组号。"""
    from deploy.workbench_host import install_linux

    installation = installation_for(tmp_path)

    def missing_account(_name: str) -> None:
        raise KeyError

    monkeypatch.setattr("deploy.workbench_host.install_linux.pwd.getpwnam", missing_account)
    assert not install_linux._runtime_source_account_exists(installation)

    monkeypatch.setattr("deploy.workbench_host.install_linux.pwd.getpwnam", lambda _name: object())
    monkeypatch.setattr(
        install_linux, "_account",
        lambda _name, *, uid, gid, create=False: SimpleNamespace(pw_name="lyraflock_workbench", pw_gid=42_424),
    )
    monkeypatch.setattr(
        "deploy.workbench_host.install_linux.grp.getgrnam", lambda _name: SimpleNamespace(gr_gid=42_424),
    )
    assert install_linux._runtime_source_account_exists(installation)

    monkeypatch.setattr(
        "deploy.workbench_host.install_linux.grp.getgrnam", lambda _name: SimpleNamespace(gr_gid=42_426),
    )
    with pytest.raises(ValueError, match="workbench_system_account_conflict"):
        install_linux._runtime_source_account_exists(installation)


@pytest.mark.skipif(sys.platform != "linux", reason="宿主安装器仅在 Linux 导入")
def test_source_access_probe_drops_identity_inside_isolated_interpreter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """隔离解释器先加载标准库再降权，候选资产私有性不能被误判为源码访问失败。"""
    from deploy.workbench_host import install_linux

    installation = installation_for(tmp_path)
    paths = {Path("/opt/example"): "d", Path("/opt/example/module.py"): "f"}
    runtime_python = Path(sys.executable).resolve()
    private_environment = tmp_path / "private-environment"
    private_environment.mkdir(mode=0o700)
    candidate_python = private_environment / "python"
    candidate_python.symlink_to(runtime_python)
    monkeypatch.setattr(sys, "executable", str(candidate_python))
    calls: list[tuple[tuple[str, ...], dict[str, object]]] = []

    def run(arguments: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((arguments, kwargs))
        return subprocess.CompletedProcess(arguments, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    install_linux._probe_runtime_source_access(paths, installation=installation)
    assert len(calls) == 1
    arguments, kwargs = calls[0]
    assert arguments[:5] == (str(candidate_python), "-I", "-S", "-B", "-c")
    assert arguments[-1] == installation.application_instance_resources.service("backend")[1]
    assert json.loads(str(kwargs["input"])) == [["d", "/opt/example"], ["f", "/opt/example/module.py"]]
    assert kwargs["capture_output"] is True and kwargs["timeout"] == 30

    def fail(*_args: object, **_kwargs: object) -> None:
        raise subprocess.CalledProcessError(1, "runuser")

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(ValueError, match="workbench_executable_source_unreadable"):
        install_linux._probe_runtime_source_access(paths, installation=installation)


@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="真实访问裁决需要 Linux root")
@pytest.mark.requires_root
def test_source_access_probe_really_denies_root_only_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """固定子进程降权后能读公开源码，但不能借安装器 root 身份读取私有源码。"""
    import pwd

    from deploy.workbench_host import install_linux

    account = next((candidate for candidate in pwd.getpwall() if candidate.pw_uid > 0 and candidate.pw_gid > 0), None)
    assert account is not None, "宿主没有可用于真实降权的非 root 账户"
    from app.composition.workbench.application_resources import WorkbenchInstanceResources
    monkeypatch.setattr(WorkbenchInstanceResources, "service", lambda self, role: ("fixture.service", account.pw_name))
    with tempfile.TemporaryDirectory(prefix="lyraflock-source-access-", dir="/tmp") as directory:
        root = Path(directory)
        installation = installation_for(root)
        root.chmod(0o755)
        source = root / "module.py"
        source.write_text("# synthetic source\n", encoding="utf-8")
        source.chmod(0o644)
        install_linux._probe_runtime_source_access({root: "d", source: "f"}, installation=installation)
        source.chmod(0o600)
        with pytest.raises(ValueError, match="workbench_executable_source_unreadable"):
            install_linux._probe_runtime_source_access({root: "d", source: "f"}, installation=installation)


@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="源码信任检查需要 Linux root")
@pytest.mark.parametrize("site", ("installed", "internal/site", "lib/python3.12/site-packages"))
@pytest.mark.requires_root
def test_install_checks_all_imported_source_files_and_parent_directories(
    monkeypatch: pytest.MonkeyPatch, site: str,
) -> None:
    """工作台组合入口和 root 管理包均不可由其他账户改写，前端构建目录不参与扫描。"""
    from deploy.workbench_host import install_linux

    with tempfile.TemporaryDirectory(prefix="lyraflock-workbench-source-", dir="/run") as directory:
        enclosing = Path(directory)
        installation = installation_for(enclosing)
        enclosing.chmod(0o755)
        root = enclosing / "source"
        root.mkdir(mode=0o755)
        root.chmod(0o755)
        installed_root = root / site
        server = installed_root / "lyraflock_server"
        workbench = installed_root / "business_workbench"
        host = root / "deploy/workbench_host"
        configuration = root / "pyproject.toml"
        configuration.write_bytes((REPOSITORY_ROOT / "pyproject.toml").read_bytes())
        configuration.chmod(0o644)
        plugin_sources = (
            root / "deploy/plugin_management.py",
            root / "scripts/operations/runtime/plugin_management.py",
        )
        files = (
            installed_root / "agent_contracts/__init__.py",
            server / "__init__.py",
            workbench / "__init__.py",
            host / "install_linux.py",
            server / "combined_application.py",
            root / "deploy/__init__.py",
            root / "deploy/application_postgres.py",
            root / "deploy/host_file_security.py",
            root / "deploy/knowledge_base/install_linux.py",
            host / "manage_linux.py",
            root / "scripts/__init__.py",
            root / "scripts/common/__init__.py",
            root / "scripts/install_knowledge_linux.py",
            root / "scripts/install_workbench_linux.py",
            root / "scripts/operations/__init__.py",
            root / "scripts/operations/evaluation_postgres.py",
            root / "scripts/operations/runtime/__init__.py",
            root / "scripts/operations/runtime/application_postgres_capacity.py",
            *plugin_sources,
        )
        for path in files:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# fixture\n", encoding="utf-8")
            path.chmod(0o644)
            for parent in path.parents:
                if parent == root:
                    break
                parent.chmod(0o755)
        web = root / "frontend/node_modules"
        web.mkdir(parents=True)
        workbench.chmod(0o755)
        web.chmod(0o777)
        monkeypatch.setattr(
            install_linux, "__file__", str(host / "install_linux.py"),
        )
        monkeypatch.setattr(install_linux, "REPOSITORY_ROOT", root)
        monkeypatch.setattr(install_linux, "_runtime_source_account_exists", lambda selected: False)
        source_layout = install_linux._verify_install_source(
            root, installation=installation, installed_root=installed_root)
        assert source_layout.import_roots == (root,)
        assert installed_root not in source_layout.import_roots
        for path in plugin_sources:
            for mode, error in (
                (0o666, "workbench_executable_source_not_root_owned"),
                (0o600, "workbench_executable_source_unreadable"),
            ):
                path.chmod(mode)
                with pytest.raises(ValueError, match=error):
                    install_linux._verify_install_source(
                        root, installation=installation, installed_root=installed_root)
                path.chmod(0o644)
        with monkeypatch.context() as wrong_source:
            wrong_source.setattr(
                install_linux, "__file__", str(root / "other/deploy/workbench_host/install_linux.py"),
            )
            with pytest.raises(ValueError, match="workbench_source_checkout_mismatch"):
                install_linux._verify_install_source(root, installation=installation, installed_root=installed_root)

        enclosing.chmod(0o700)
        with pytest.raises(ValueError, match="workbench_executable_source_unreadable"):
            install_linux._verify_install_source(root, installation=installation, installed_root=installed_root)
        enclosing.chmod(0o755)

        root.chmod(0o700)
        with pytest.raises(ValueError, match="workbench_executable_source_unreadable"):
            install_linux._verify_install_source(root, installation=installation, installed_root=installed_root)
        root.chmod(0o755)

        package = installed_root / "agent_contracts"
        package.chmod(0o700)
        with pytest.raises(ValueError, match="workbench_executable_source_unreadable"):
            install_linux._verify_install_source(root, installation=installation, installed_root=installed_root)
        package.chmod(0o755)

        package_file = package / "__init__.py"
        package_file.chmod(0o600)
        with pytest.raises(ValueError, match="workbench_executable_source_unreadable"):
            install_linux._verify_install_source(root, installation=installation, installed_root=installed_root)
        package_file.chmod(0o644)

        runtime_gid = 42_424
        observed: list[dict[Path, str]] = []
        monkeypatch.setattr(install_linux, "_runtime_source_account_exists", lambda selected: True)
        monkeypatch.setattr(install_linux, "_probe_runtime_source_access",
                            lambda paths, *, installation: observed.append(paths))
        os.chown(root, 0, runtime_gid)
        root.chmod(0o750)
        os.chown(package_file, 0, runtime_gid)
        package_file.chmod(0o640)
        install_linux._verify_install_source(root, installation=installation, installed_root=installed_root)
        assert observed[0][root] == "d" and observed[0][package_file] == "f"
        assert observed[0][server / "combined_application.py"] == "f"
        assert all(observed[0][path] == "f" for path in plugin_sources)
        assert not any(path.is_relative_to(root / "frontend") for path in observed[0])
        monkeypatch.setattr(install_linux, "_runtime_source_account_exists", lambda selected: False)
        with pytest.raises(ValueError, match="workbench_executable_source_unreadable"):
            install_linux._verify_install_source(root, installation=installation, installed_root=installed_root)
        root.chmod(0o755)
        package_file.chmod(0o644)

        combined = server / "combined_application.py"
        combined.chmod(0o666)
        with pytest.raises(ValueError, match="workbench_executable_source_not_root_owned"):
            install_linux._verify_install_source(root, installation=installation, installed_root=installed_root)
        combined.chmod(0o644)

        linked = server / "redirected"
        linked.symlink_to(installed_root, target_is_directory=True)
        with pytest.raises(ValueError, match="workbench_executable_source_directory_not_root_owned"):
            install_linux._verify_install_source(root, installation=installation, installed_root=installed_root)
        linked.unlink()

        configuration.chmod(0o666)
        with pytest.raises(ValueError, match="workbench_executable_source_not_root_owned"):
            install_linux._verify_install_source(root, installation=installation, installed_root=installed_root)
        configuration.chmod(0o644)

        deployment = root / "deploy/knowledge_base"
        deployment.chmod(0o777)
        with pytest.raises(ValueError, match="workbench_executable_source_directory_not_root_owned"):
            install_linux._verify_install_source(root, installation=installation, installed_root=installed_root)
        deployment.chmod(0o755)

        for module in ("evaluation_postgres.py", "runtime/application_postgres_capacity.py"):
            helper = root / "scripts/operations" / module
            helper.chmod(0o666)
            with pytest.raises(ValueError, match="workbench_executable_source_not_root_owned"):
                install_linux._verify_install_source(root, installation=installation, installed_root=installed_root)
            helper.chmod(0o644)

        wrapper = root / "scripts/install_workbench_linux.py"
        wrapper.chmod(0o666)
        with pytest.raises(ValueError, match="workbench_executable_source_not_root_owned"):
            install_linux._verify_install_source(root, installation=installation, installed_root=installed_root)


@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="需要 Linux root 验证真实文件身份")
@pytest.mark.requires_root
def test_private_key_source_requires_private_mode_and_trusted_parent() -> None:
    """私钥读取拒绝公开权限及可由其他用户改写的父目录。"""
    with tempfile.TemporaryDirectory(prefix="lyraflock-workbench-tls-", dir="/root") as directory:
        root = Path(directory)
        os.chown(root, 0, 0)
        certificate, key = _certificate(valid_until=_NOW + timedelta(days=30))
        private_key = root / "private-key.pem"
        private_key.write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        ))
        os.chown(private_key, 0, 0)
        private_key.chmod(0o600)
        assert verified_private_key_pem(certificate.decode("ascii"), private_key).startswith("-----BEGIN")

        private_key.chmod(0o644)
        with pytest.raises(ValueError, match="workbench_tls_private_key_invalid"):
            verified_private_key_pem(certificate.decode("ascii"), private_key)
        private_key.chmod(0o600)

        root.chmod(0o770)
        with pytest.raises(ValueError, match="workbench_tls_private_key_invalid"):
            verified_private_key_pem(certificate.decode("ascii"), private_key)
