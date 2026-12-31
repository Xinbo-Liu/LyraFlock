"""单机状态与离线站点变更。两把进程锁覆盖校验和落盘，未提交时两个服务均拒绝启动。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from cryptography import x509
from cryptography.hazmat.primitives import hashes

from agent_contracts.release_identity import APPLICATION_VERSION
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.schemas.common import StrictSchema
from host_filesystem.durability import fsync_directory
from lyraflock_server.standalone_config import (
    InstallationReceipt,
    build_commit,
    installation_port,
    require_mounts,
)
from scripts.operations.workbench.initial_access import service_certificate
from scripts.operations.workbench.pg_offline import require_stopped_postgres
from scripts.operations.workbench_compose import volumes
from scripts.operations.workbench_compose.volumes import PG_UID, WEB_UID, read_secret


class _Operation(StrictSchema):
    """仅保存旧身份和显式变更意图，不在日志或锁卷中存放任何密钥。"""

    config: OciWorkbenchConfiguration
    receipt: InstallationReceipt
    args: list[str]


def status(config: OciWorkbenchConfiguration, *, model_state: str) -> None:
    """只读已登记的信息，不以离线快照推断在线健康。"""
    receipt = volumes.installed_receipt(config, installation_port(), allow_expired=True)
    print(f"安装记录  {APPLICATION_VERSION}  {receipt.commit[:12]}  {config.public_origin}")
    print(f"模型配置  {model_state}")
    print(f"站点证书 SHA-256  {receipt.certificate_sha256}")
    for label, name in (("站点", "site.crt"), ("数据库", "db-ca.crt")):
        expires = x509.load_pem_x509_certificate((volumes.RUNTIME / name).read_bytes()).not_valid_after_utc
        print(f"{label}证书有效期至 {expires.isoformat()}")
        if expires <= datetime.now(UTC) + timedelta(days=30):
            print("请停机后执行 docker compose run --rm --no-deps maintenance renew。")


def _check_volumes(op: _Operation, port: int, new_port: int) -> None:
    """断点续作也要重新核实各卷与物理数据库，不能把旧意图应用到另一实例。"""
    receipt = op.receipt
    if (receipt.commit != build_commit() or receipt.port != port
            or op.config.public_origin != f"https://127.0.0.1:{port}" or op.config.knowledge_network is not None
            or receipt.instance_id != op.config.storage_instance_id
            or receipt.database_id != op.config.database_id
            or receipt.storage_generation != op.config.storage_generation):
        raise ValueError("standalone_release_or_port_changed")
    paths = volumes.instance_markers(volumes.VOLUMES, postgres=True)
    if any(path.is_symlink() or path.read_text() != receipt.instance_id for path in paths):
        raise ValueError("standalone_volume_set_mismatch")
    for path in (volumes.CONTROL / "installed.json", volumes.RUNTIME / "installed.json"):
        current = InstallationReceipt.model_validate_json(path.read_bytes())
        # 中断时两份回执可能分别处在变更前后。只能容许本次命令要更改的字段有差异。
        if op.args == ["renew"]:
            current = current.model_copy(update={"certificate_sha256": receipt.certificate_sha256})
        elif current.port == new_port:
            current = current.model_copy(update={"port": receipt.port})
        if current != receipt:
            raise ValueError("standalone_installation_mismatch")
    require_stopped_postgres(volumes.PGDATA / "18/docker", receipt.system_identifier)


def _renew() -> str:
    """停机时同时轮换数据库和站点密钥对，数据库客户端仍固定校验服务名。"""
    key, cert = service_certificate(database=True)
    volumes.publish(volumes.DB_ACCESS / "server.key", key, owner=PG_UID, replace=True)
    volumes.publish(volumes.DB_ACCESS / "server.crt", cert, mode=0o444, replace=True)
    volumes.publish(volumes.RUNTIME / "db-ca.crt", cert, mode=0o444, replace=True)
    key, cert = service_certificate()
    volumes.publish(volumes.RUNTIME / "site.key", key, owner=WEB_UID, replace=True)
    volumes.publish(volumes.RUNTIME / "site.crt", cert, mode=0o444, replace=True)
    return x509.load_pem_x509_certificate(cert).fingerprint(hashes.SHA256()).hex()


def change(args: list[str]) -> None:
    """停机换端口或续签。若中断，只能用原端口、原参数继续，直到回读成功才开放启动。"""
    port = installation_port()
    if args == ["renew"]:
        new_port = port
    elif len(args) == 2 and args[0] == "port":
        new_port = installation_port(args[1])
    else:
        raise ValueError("standalone_port_invalid")
    require_mounts(list(volumes.VOLUMES.values()), readonly=[])
    pending = volumes.LOCKS / "maintenance.pending"
    with volumes.stopped(volumes.LOCKS):
        resume = pending.exists()
        if resume:
            op = _Operation.model_validate_json(read_secret(pending))
            if op.args != args:
                raise ValueError("standalone_maintenance_pending")
        else:
            config = volumes.load_config()
            prior = volumes.installed_receipt(config, port, allow_expired=True)
            op = _Operation(config=config, receipt=prior, args=args)
        _check_volumes(op, port, new_port)
        config = op.config.model_copy(update={"public_origin": f"https://127.0.0.1:{new_port}"})
        record = volumes.instance_record(config, op.receipt.commit)
        # 两份配置分卷提交。续作允许各自停留在本次变更前或变更后，禁止覆盖无关修改。
        if resume and (
            OciWorkbenchConfiguration.load() not in (op.config, config)
            or read_secret(volumes.CONTROL / "instance.json") not in (
                volumes.instance_record(op.config, op.receipt.commit), record,
            )
        ):
            raise ValueError("standalone_installation_mismatch")
        if not resume:
            volumes.publish(pending, op.model_dump_json().encode())
        fingerprint = _renew() if args == ["renew"] else op.receipt.certificate_sha256
        receipt = op.receipt.model_copy(update={"port": new_port, "certificate_sha256": fingerprint})
        if new_port != port:
            volumes.publish(
                volumes.RUNTIME / "workbench.json", config.model_dump_json().encode(), mode=0o444, replace=True,
            )
            volumes.publish(volumes.CONTROL / "instance.json", record, replace=True)
        raw = receipt.model_dump_json().encode()
        volumes.publish(volumes.CONTROL / "installed.json", raw, replace=True)
        volumes.publish(volumes.RUNTIME / "installed.json", raw, mode=0o444, replace=True)
        if (OciWorkbenchConfiguration.load() != config
                or volumes.installed_receipt(config, new_port, allow_expired=True) != receipt
                or read_secret(volumes.CONTROL / "instance.json") != record):
            raise ValueError("standalone_installation_mismatch")
        pending.unlink()
        fsync_directory(volumes.LOCKS)
        if new_port != port:
            print(f"请在启动前将 .env 中的 LYFK_PORT 更新为 {new_port}。")
        print(f"站点 {config.public_origin}  证书 SHA-256  {fingerprint}")
