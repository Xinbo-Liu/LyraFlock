"""单机状态与离线站点变更。两把进程锁覆盖校验和落盘，未提交时两个服务均拒绝启动。"""

from __future__ import annotations

import os
import re
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes

from agent_contracts.release_identity import APPLICATION_VERSION
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.schemas.common import StrictSchema
from host_filesystem.durability import fsync_directory
from lyraflock_server.standalone_config import InstallationReceipt, inspect_installation
from scripts.operations.workbench.initial_access import service_certificate
from scripts.operations.workbench.instance import private_file
from scripts.operations.workbench.pg_offline import require_stopped_postgres
from scripts.operations.workbench_compose.cluster import CONTROL, WEB_UID, publish, read_secret
from scripts.operations.workbench_compose.volume_snapshot import VOLUMES, require_mounts, stopped

_RUNTIME = VOLUMES["runtime"]
_ACCESS = VOLUMES["db-access"]
_LOCKS = VOLUMES["locks"]
_PENDING = _LOCKS / "maintenance.pending"


class _Operation(StrictSchema):
    """仅保存旧身份和显式变更意图，不在日志或锁卷中存放任何密钥。"""

    config: OciWorkbenchConfiguration
    receipt: InstallationReceipt
    args: list[str]


def _installed(config: OciWorkbenchConfiguration, commit: str, port: int) -> InstallationReceipt:
    raw = read_secret(CONTROL / "installed.json")
    receipt = inspect_installation(
        config, receipt=raw, certificate=(_RUNTIME / "site.crt").read_bytes(), commit=commit, port=port,
    )
    if (raw != (_RUNTIME / "installed.json").read_bytes()
            or receipt.system_identifier != (_ACCESS / "installed").read_text()
            or receipt.system_identifier != (_LOCKS / "cluster").read_text().strip()):
        raise ValueError("standalone_installation_mismatch")
    return receipt


def status(config: OciWorkbenchConfiguration, *, commit: str, port: int, model_state: str) -> None:
    """只读已登记的信息，不以离线快照推断在线健康。"""
    receipt = _installed(config, commit, port)
    print(f"安装记录  {APPLICATION_VERSION}  {commit[:12]}  {config.public_origin}")
    print(f"模型配置  {model_state}")
    print(f"站点证书 SHA-256  {receipt.certificate_sha256}")
    for label, name in (("站点", "site.crt"), ("数据库", "db-ca.crt")):
        expires = x509.load_pem_x509_certificate((_RUNTIME / name).read_bytes()).not_valid_after_utc
        print(f"{label}证书有效期至 {expires.isoformat()}")
        if expires <= datetime.now(UTC) + timedelta(days=30):
            print("请停机后执行 docker compose run --rm --no-deps maintenance renew。")


def _replace(path: Path, raw: bytes, *, owner: int = 0, mode: int = 0o444) -> None:
    """先在目标卷构造权限完整的文件，原子更名后再持久化目录。"""
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(12)}")
    try:
        private_file(temporary, raw, owner=owner, mode=mode)
        os.replace(temporary, path)
        fsync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _check_volumes(op: _Operation, *, commit: str, port: int) -> None:
    """断点续作也要重新核实各卷与物理数据库，不能把旧意图应用到另一实例。"""
    receipt = op.receipt
    if (receipt.commit != commit or receipt.port != port or receipt.instance_id != op.config.storage_instance_id
            or receipt.database_id != op.config.database_id
            or receipt.storage_generation != op.config.storage_generation):
        raise ValueError("standalone_release_or_port_changed")
    paths = (_LOCKS / "instance", _ACCESS / "instance", VOLUMES["pgdata"] / "capacity/instance",
             VOLUMES["state"] / ".lyfk-instance")
    if any(path.is_symlink() or path.read_text() != receipt.instance_id for path in paths):
        raise ValueError("standalone_volume_set_mismatch")
    for path in (CONTROL / "installed.json", _RUNTIME / "installed.json"):
        current = InstallationReceipt.model_validate_json(path.read_bytes())
        if (current.instance_id, current.commit, current.system_identifier) != (
            receipt.instance_id, commit, receipt.system_identifier,
        ):
            raise ValueError("standalone_installation_mismatch")
    require_stopped_postgres(VOLUMES["pgdata"] / "18/docker", receipt.system_identifier)


def _renew() -> str:
    """停机时同时轮换数据库和站点密钥对，数据库客户端仍固定校验服务名。"""
    key, cert = service_certificate(database=True)
    _replace(_ACCESS / "server.key", key, owner=999, mode=0o600)
    _replace(_ACCESS / "server.crt", cert)
    _replace(_RUNTIME / "db-ca.crt", cert)
    key, cert = service_certificate()
    _replace(_RUNTIME / "site.key", key, owner=WEB_UID, mode=0o600)
    _replace(_RUNTIME / "site.crt", cert)
    return x509.load_pem_x509_certificate(cert).fingerprint(hashes.SHA256()).hex()


def change(
    args: list[str], load_config: Callable[[], OciWorkbenchConfiguration], *, commit: str, port: int,
) -> None:
    """停机换端口或续签。若中断，只能用原端口、原参数继续，直到回读成功才开放启动。"""
    require_mounts(list(VOLUMES.values()), readonly=[])
    with stopped(_LOCKS):
        if _PENDING.exists():
            op = _Operation.model_validate_json(read_secret(_PENDING))
            if op.args != args:
                raise ValueError("standalone_maintenance_pending")
        else:
            config = load_config()
            op = _Operation(config=config, receipt=_installed(config, commit, port), args=args)
        _check_volumes(op, commit=commit, port=port)
        new_port = port
        if args != ["renew"]:
            if (len(args) != 2 or args[0] != "port" or not re.fullmatch(r"[1-9][0-9]{3,4}", args[1])
                    or not 1024 <= int(args[1]) <= 65535):
                raise ValueError("standalone_port_invalid")
            new_port = int(args[1])
        if not _PENDING.exists():
            publish(_PENDING, op.model_dump_json().encode())
        fingerprint = _renew() if args == ["renew"] else op.receipt.certificate_sha256
        config = op.config.model_copy(update={"public_origin": f"https://127.0.0.1:{new_port}"})
        receipt = op.receipt.model_copy(update={"port": new_port, "certificate_sha256": fingerprint})
        raw = config.model_dump_json().encode()
        if new_port != port:
            _replace(_RUNTIME / "workbench.json", raw)
            _replace(CONTROL / "instance.json", commit.encode() + b"\n" + raw, mode=0o600)
        _replace(CONTROL / "installed.json", receipt.model_dump_json().encode(), mode=0o600)
        _replace(_RUNTIME / "installed.json", receipt.model_dump_json().encode())
        if (OciWorkbenchConfiguration.load() != config or _installed(config, commit, new_port) != receipt
                or read_secret(CONTROL / "instance.json") != commit.encode() + b"\n" + raw):
            raise ValueError("standalone_installation_mismatch")
        _PENDING.unlink()
        fsync_directory(_LOCKS)
        if new_port != port:
            print(f"请在启动前将 .env 中的 LYFK_PORT 更新为 {new_port}。")
        print(f"站点 {config.public_origin}  证书 SHA-256  {fingerprint}")
