"""单机容器的安装绑定、运行凭据、地址漂移、HTTPS 启动与探针测试，不连接外部服务。"""

from __future__ import annotations

import json
import os
import signal
import socket
import stat
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes

from agent_contracts.deployment.postgres_roles import ApplicationPostgresDomain
from agent_contracts.release_identity import APPLICATION_VERSION
from agent_contracts.runtime.readiness import PROCESS_HEALTH_PATH, STORAGE_READINESS_PATH
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.composition.workbench.runtime_binding import RuntimePostgresSecrets
from app.filesystem.runtime_volume_locks import OperationLockMode
from app.infrastructure.postgres import PostgresProfile, parse_postgres_profile
from lyraflock_server import combined_application
from lyraflock_server.oci import standalone
from lyraflock_server.standalone_config import InstallationReceipt, validate_installation
from safe_upstream import compose_database
from scripts.operations.workbench.initial_access import service_certificate

_COMMIT = "b" * 40
_DOMAINS: tuple[ApplicationPostgresDomain, ...] = ("app_core", "wb_identity", "wb_upload", "wb_ocr")
_CONFIG = OciWorkbenchConfiguration(
    schema_version=1, storage_instance_id="lyfk-example", database_id="db-example",
    storage_generation="generation_1", public_origin="https://127.0.0.1:9443", knowledge_network=None,
)


@pytest.fixture
def installation() -> tuple[InstallationReceipt, bytes]:
    """生成本机叶证书与匹配的公开安装回执。"""
    _, pem = service_certificate()
    leaf = x509.load_pem_x509_certificate(pem)
    receipt = InstallationReceipt(
        instance_id="lyfk-example", database_id="db-example", storage_generation="generation_1",
        system_identifier="1234567890", port=9443, commit=_COMMIT,
        certificate_sha256=leaf.fingerprint(hashes.SHA256()).hex(),
    )
    return receipt, pem


def test_installation_requires_matching_bindings(installation: tuple[InstallationReceipt, bytes]) -> None:
    receipt, pem = installation
    raw = receipt.model_dump_json().encode()
    assert validate_installation(_CONFIG, receipt=raw, certificate=pem, commit=_COMMIT, port=9443) == receipt
    for key, value in (
        ("port", 8443), ("commit", "a" * 40), ("database_id", "other"), ("storage_generation", "new"),
        ("system_identifier", str(2**64)), ("instance_id", "lyfk-other"), ("certificate_sha256", "0" * 64),
    ):
        invalid = json.dumps({**receipt.model_dump(), key: value}).encode()
        with pytest.raises(ValueError):
            validate_installation(_CONFIG, receipt=invalid, certificate=pem, commit=_COMMIT, port=9443)
    with pytest.raises(ValueError):
        validate_installation(_CONFIG, receipt=b'{"port":9443,' + raw[1:], certificate=pem, commit=_COMMIT, port=9443)


def test_compose_dns_only_accepts_one_private_ipv4(monkeypatch: pytest.MonkeyPatch) -> None:
    records = Mock()
    monkeypatch.setattr(socket, "getaddrinfo", records)
    for addresses in ([], ["127.0.0.1"], ["8.8.8.8"], ["169.254.1.1"], ["fd00::1"], ["10.0.0.2", "10.0.0.3"]):
        records.return_value = [(2, 1, 6, "", (ip, 5432)) for ip in addresses]
        with pytest.raises(ValueError):
            compose_database.resolve_database_address()
    records.return_value = [(2, 1, 6, "", ("172.19.1.2", 5432))] * 2
    assert compose_database.resolve_database_address() == "172.19.1.2"
    assert records.call_args.args == ("db", 5432)


@pytest.fixture
def projections(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, PostgresProfile]:
    """用可跨平台的临时目录替代容器挂载，仅替换文件读取边界。"""
    paths = RuntimePostgresSecrets.model_validate({
        "database_id": "db-example", **{d: tmp_path / f"{d}_postgres" for d in _DOMAINS},
    })
    monkeypatch.setattr(OciWorkbenchConfiguration, "application_postgres_secrets", paths)
    monkeypatch.setattr(OciWorkbenchConfiguration, "backup_key_file", tmp_path / "storage_backup_key")
    monkeypatch.setattr(standalone, "_ROOT", tmp_path / "runtime")
    monkeypatch.setattr(standalone, "read_private_bytes", lambda *_args, **_kwargs: b"x" * 32)
    profiles: dict[str, PostgresProfile] = {
        domain: PostgresProfile(
            instance_id="lyfk-example", database_id="db-example", storage_generation="generation_1",
            domain=domain, host="db", hostaddr="10.0.0.2", port=5432, dbname="lyraflock", user=domain,
            password="private", sslrootcert=str(tmp_path / "runtime/db-ca.crt"),
        )
        for domain in _DOMAINS
    }
    monkeypatch.setattr(standalone, "load_postgres_profile", lambda path: profiles[path.name.removesuffix("_postgres")])
    return profiles


def test_runtime_projection_changes_only_address_then_cleans_up(
    projections: dict[str, PostgresProfile], tmp_path: Path,
) -> None:
    with standalone._project_secrets(_CONFIG, "10.0.0.9"):
        for name, original in projections.items():
            path = tmp_path / (name + "_postgres")
            assert parse_postgres_profile(path.read_bytes()) == replace(original, hostaddr="10.0.0.9")
            assert original.hostaddr == "10.0.0.2"
            if os.name == "posix":
                assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert _CONFIG.backup_key_file.read_bytes() == b"x" * 32
    assert not list(tmp_path.iterdir())
    conflict = tmp_path / "wb_upload_postgres"
    conflict.write_bytes(b"preserve")
    with pytest.raises(FileExistsError), standalone._project_secrets(_CONFIG, "10.0.0.3"):
        pytest.fail("不得覆盖既有文件")
    assert list(tmp_path.iterdir()) == [conflict] and conflict.read_bytes() == b"preserve"


def test_mismatched_runtime_roles_never_reach_database(projections: dict[str, PostgresProfile]) -> None:
    profile = projections["wb_identity"]
    for invalid in (
        replace(profile, purpose="maintenance"), replace(profile, domain="wb_upload"), replace(profile, user="wb_ocr"),
        replace(profile, host="alternate"), replace(profile, sslmode="disable"), replace(profile, database_id="other"),
    ):
        projections["wb_identity"] = invalid
        with pytest.raises(ValueError, match="standalone_database_binding_invalid"):
            standalone._runtime_secrets(_CONFIG, "10.0.0.9")


@pytest.mark.parametrize("changed", ["10.0.0.3", OSError("no address")])
def test_drift_requests_orderly_restart(monkeypatch: pytest.MonkeyPatch, changed: str | OSError) -> None:
    stopped, terminate = Mock(), Mock()
    stopped.wait.return_value = stopped.is_set.return_value = False
    monkeypatch.setattr(standalone, "resolve_database_address", Mock(side_effect=["10.0.0.2", changed]))
    monkeypatch.setattr(os, "kill", terminate)
    standalone._watch_database("10.0.0.2", stopped)
    assert stopped.wait.call_count == 2
    stopped.set.assert_called_once_with()
    terminate.assert_called_once_with(os.getpid(), signal.SIGTERM)


def test_web_requires_setup_and_serves_only_verified_site(
    installation: tuple[InstallationReceipt, bytes], projections: dict[str, PostgresProfile],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    receipt, pem = installation
    run, lease = Mock(), Mock(return_value=nullcontext())
    monkeypatch.setattr(standalone, "_CAPACITY", tmp_path / "capacity")
    monkeypatch.setattr(standalone, "_LOCK", tmp_path / "locks/application.lock")
    monkeypatch.setattr(standalone, "hold_bound_operation_lock", lease)
    monkeypatch.setattr(standalone, "_check_mounts", Mock())
    monkeypatch.setattr(standalone, "resolve_database_address", lambda: "10.0.0.9")
    monkeypatch.setattr(standalone, "read_exact_regular_file_v1", Mock(return_value=receipt.instance_id.encode()))
    monkeypatch.setattr(standalone, "read_trusted_root_regular_v1", lambda path, **_kwargs: path.read_bytes())
    monkeypatch.setattr(OciWorkbenchConfiguration, "load", lambda: _CONFIG)
    monkeypatch.setattr(combined_application, "serve_application", run)
    monkeypatch.setattr(os, "environ", {"LYRAFLOCK_AI_BUILD_COMMIT": _COMMIT, "LYFK_PORT": "9443"})
    assert standalone.main([]) == 1
    assert "docker compose run --rm setup" in capsys.readouterr().err
    run.assert_not_called()
    mount = tmp_path / "runtime"
    mount.mkdir()
    (mount / "installed.json").write_text(receipt.model_dump_json(), encoding="utf-8")
    (mount / "site.crt").write_bytes(pem)
    (mount / "db-ca.crt").write_bytes(pem)
    for name in ("capacity", "locks"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "instance").write_bytes(receipt.instance_id.encode())
    marker = tmp_path / "locks/cluster"
    marker.write_bytes(b"99999\n")
    assert standalone.main([]) == 1
    run.assert_not_called()
    marker.write_bytes(receipt.system_identifier.encode() + b"\n")
    assert standalone.main([]) == 0
    assert lease.call_args.kwargs["mode"] is OperationLockMode.SHARED_RUNTIME
    assert run.call_args.args == (_CONFIG,)
    arguments = run.call_args.kwargs
    assert (arguments["host"], arguments["port"]) == ("0.0.0.0", 8443)
    assert arguments["tls"] == (mount / "site.crt", mount / "site.key")
    assert arguments["local_postgres_volume"] == tmp_path / "capacity"
    assert not _CONFIG.backup_key_file.exists()
    assert "private" not in str(os.environ)


def test_health_requires_matching_build_and_all_stores(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("LYRAFLOCK_AI_BUILD_COMMIT", _COMMIT)
    health = json.dumps({
        "service": "lyraflock", "version": APPLICATION_VERSION, "build_commit": _COMMIT[:12], "status": "ok",
    }).encode()
    checks = [{"check_ref": ref, "status": "ready", "required": True, "reason_code": "ready"}
              for ref in ("storage", "accounts", "uploads", "ocr_records")]
    checks.append({"check_ref": "model", "status": "degraded", "required": False, "reason_code": "missing"})
    ready = json.dumps({"status": "degraded", "checks": checks}).encode()
    probe = Mock(side_effect=[(200, health), (200, ready)])
    monkeypatch.setattr(standalone, "read_workbench_probe", probe)
    assert standalone.main(["health"]) == 0
    assert [item.args[0] for item in probe.call_args_list] == [PROCESS_HEALTH_PATH, STORAGE_READINESS_PATH]
    assert probe.call_args.kwargs == {"port": 8443, "certificate": Path("/run/lyraflock/site.crt")}
    for status, body in ((503, ready), (200, b"private"), (200, json.dumps({
        "status": "degraded", "checks": checks[1:],
    }).encode())):
        probe.side_effect = [(200, health), (status, body)]
        assert standalone.main(["health"]) == 1
    monkeypatch.setenv("LYRAFLOCK_AI_BUILD_COMMIT", "a" * 40)
    probe.side_effect = [(200, health), (200, ready)]
    assert standalone.main(["health"]) == 1
    assert "private" not in capsys.readouterr().err
