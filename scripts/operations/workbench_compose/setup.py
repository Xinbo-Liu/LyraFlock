"""在命名卷中初始化单机工作台。已完成安装只做一致性复核，不重置原凭据。"""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import shutil
import sys
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes

from agent_contracts.observability.failure_location import write_failure_location_v1
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from host_filesystem.durability import fsync_directory
from lyraflock_server.standalone_config import InstallationReceipt, validate_installation
from scripts.operations.workbench.initial_access import read_password, service_certificate
from scripts.operations.workbench.instance import private_file
from scripts.operations.workbench_compose import maintenance, model, recovery
from scripts.operations.workbench_compose.cluster import CONTROL, SECRETS, WEB_UID, publish, read_secret, seal_owner
from scripts.operations.workbench_compose.database import install

_RUNTIME = SECRETS.parent
_ACCESS = Path("/db-access")
_LOCKS = Path("/run/lyfk-locks")
_LOCK = _LOCKS / "application.lock"
_STATE = Path("/app/.local_state")
_PG = Path("/var/lib/postgresql")
_PLAN = CONTROL / "instance.json"
_DONE = CONTROL / "installed.json"
_WEB_DONE = _RUNTIME / "installed.json"
_MARK = _STATE / ".lyfk-instance"
_HINTS = {
    "standalone_maintenance_pending": "有未完成的离线维护，请停机后用原参数重试。",
    "standalone_active_work": "还有运行中、排队或待补充的任务，请处理完成后再停库。",
    "standalone_not_installed": "请先在原目录运行 docker compose run --rm setup。",
    "两次口令不一致": "两次口令不一致，请重新执行安装命令。",
    "请使用 15～256 个字符的单行口令": "请使用 15～256 个字符的单行口令。",
    "standalone_admin_password_invalid": "请提供一行 15～256 个字符的管理员口令。",
    "standalone_interactive_password_required": (
        "请在终端运行 setup，或通过 -T setup --password-stdin 从私密标准输入读取口令。"
    ),
    "standalone_port_invalid": "请在首次安装前将 LYFK_PORT 设为 1024 至 65535 之间的空闲端口。",
    "standalone_release_or_port_changed": "请使用首次安装时的同一批镜像和 LYFK_PORT。",
    "standalone_volume_space_low": "请确认每个数据卷所在磁盘至少有 2 GiB 可用空间。",
    "standalone_initial_admin_mismatch": "创建管理员后安装曾中断，请使用首次输入的口令重试。",
}


def _port() -> int:
    value = os.environ["LYFK_PORT"]
    if not re.fullmatch(r"[1-9][0-9]{3,4}", value) or not 1024 <= int(value) <= 65535:
        raise ValueError("standalone_port_invalid")
    return int(value)


def _commit() -> str:
    value = os.environ["LYRAFLOCK_AI_BUILD_COMMIT"]
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("standalone_commit_invalid")
    return value


def _create() -> None:
    """在独立空卷组上一次性建立实例身份。未完成的写入不得伪装成另一轮全新安装。"""
    for root in (_LOCKS, _RUNTIME, _ACCESS, CONTROL, _PG, _STATE):
        if any(root.iterdir()):
            raise ValueError("standalone_volume_set_not_empty")
        if shutil.disk_usage(root).free < 2 * 1024**3:
            raise ValueError("standalone_volume_space_low")
    config = OciWorkbenchConfiguration(
        schema_version=1, storage_instance_id="lf-" + secrets.token_hex(12),
        storage_generation="generation_" + secrets.token_hex(16),
        database_id="database_" + secrets.token_hex(16),
        public_origin=f"https://127.0.0.1:{_port()}", knowledge_network=None,
    )
    identity = config.storage_instance_id.encode("ascii")
    for root in (_LOCKS, _RUNTIME, _ACCESS, _PG):
        root.chmod(0o755)
    CONTROL.chmod(0o700)
    _STATE.chmod(0o700)
    os.chown(_STATE, WEB_UID, WEB_UID)
    SECRETS.mkdir(mode=0o700)
    os.chown(SECRETS, WEB_UID, WEB_UID)
    marker = _PG / "capacity"
    marker.mkdir()
    marker.chmod(0o755)
    for path in (_LOCKS / "instance", _ACCESS / "instance", marker / "instance", _MARK):
        private_file(path, identity, mode=0o444)
    private_file(_LOCK, b"", mode=0o640)
    os.chown(_LOCK, 0, WEB_UID)
    private_file(_LOCKS / "database.lock", b"")
    private_file(_ACCESS / "guard.sh", Path("/app/guard.sh").read_bytes(), mode=0o555)
    private_file(_ACCESS / "owner", secrets.token_urlsafe(48).encode("ascii"))
    private_file(_ACCESS / "pg_hba.conf", b"local all all peer\nhostssl all all samenet scram-sha-256\n", mode=0o444)
    db_key, db_cert = service_certificate(database=True)
    private_file(_ACCESS / "server.key", db_key, owner=999)
    private_file(_ACCESS / "server.crt", db_cert, mode=0o444)
    private_file(_RUNTIME / "db-ca.crt", db_cert, mode=0o444)
    site_key, site_cert = service_certificate()
    private_file(_RUNTIME / "site.key", site_key, owner=WEB_UID)
    private_file(_RUNTIME / "site.crt", site_cert, mode=0o444)
    key = secrets.token_bytes(32)
    publish(CONTROL / "storage_backup_key", key)
    publish(SECRETS / "storage_backup_key", key, owner=WEB_UID)
    raw = config.model_dump_json().encode()
    private_file(_RUNTIME / "workbench.json", raw, mode=0o444)
    for root in (marker, _PG, _STATE, SECRETS, _RUNTIME, _ACCESS, _LOCKS):
        fsync_directory(root)
    publish(_PLAN, _commit().encode() + b"\n" + raw)


def _config() -> OciWorkbenchConfiguration:
    """检查实例登记与各卷绑定，避免因丢卷而生成新凭据。"""
    if (_LOCKS / "maintenance.pending").exists():
        raise ValueError("standalone_maintenance_pending")
    config = OciWorkbenchConfiguration.load()
    if (config.public_origin != f"https://127.0.0.1:{_port()}"
            or read_secret(_PLAN) != _commit().encode() + b"\n" + config.model_dump_json().encode()):
        raise ValueError("standalone_release_or_port_changed")
    for path in (_MARK, _ACCESS / "instance", _LOCKS / "instance"):
        if path.is_symlink() or path.read_bytes() != config.storage_instance_id.encode():
            raise ValueError("standalone_volume_set_mismatch")
    if (_ACCESS / "guard.sh").read_bytes() != Path("/app/guard.sh").read_bytes():
        raise ValueError("standalone_guard_changed")
    return config


def _prepare() -> None:
    """在第一把应用锁尚不存在时，先用独立卷根的目录锁串行化新建。"""
    import fcntl

    roots = (_LOCKS, _RUNTIME, _ACCESS, CONTROL, _PG, _STATE)
    mounts = {line.split()[4] for line in Path("/proc/self/mountinfo").read_bytes().splitlines()}
    if not all(os.fsencode(root) in mounts for root in roots):
        raise ValueError("standalone_volume_mount_required")
    fd = os.open(_LOCKS, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not _PLAN.exists():
            _create()
        with hold_bound_operation_lock(_LOCK, mode=OperationLockMode.SHARED_RUNTIME, expected_effective_uid=0):
            config = _config()
            marker = _PG / "capacity" / "instance"
            if marker.read_bytes() != config.storage_instance_id.encode():
                raise ValueError("standalone_postgres_volume_mismatch")
    finally:
        os.close(fd)


def _password(stdin: bool) -> str:
    """自动化安装仅从非终端标准输入读取一行口令，禁止在参数和环境中放置明文。"""
    if not stdin:
        if not sys.stdin.isatty():
            raise ValueError("standalone_interactive_password_required")
        return read_password(None)
    if sys.stdin.isatty():
        raise ValueError("standalone_interactive_password_required")
    raw = sys.stdin.buffer.read(1026)
    return raw.removesuffix(b"\n").decode("utf-8")


def _publish_once(path: Path, raw: bytes) -> None:
    """重复发布只接受同一事务的相同内容。"""
    if not path.exists():
        publish(path, raw, mode=0o444)
    if path.is_symlink() or path.read_bytes() != raw:
        raise ValueError("standalone_installation_conflict")


async def _setup(*, stdin: bool) -> None:
    """先核对存储和管理员，再封闭集群首装权限，最后交付只读运行回执。"""
    done = _DONE.exists()
    mode = OperationLockMode.SHARED_RUNTIME if done else OperationLockMode.EXCLUSIVE_MAINTENANCE
    with hold_bound_operation_lock(_LOCK, mode=mode, expected_effective_uid=0):
        config = _config()
        cert = (_RUNTIME / "site.crt").read_bytes()
        if not done and _WEB_DONE.exists():
            raise ValueError("standalone_control_receipt_missing")
        password = None if done or (CONTROL / "database.json").exists() else _password(stdin)
        system_id = await install(password)
        if (_LOCKS / "cluster").read_text().strip() != system_id:
            raise ValueError("standalone_system_id_mismatch")
        raw = InstallationReceipt(
            instance_id=config.storage_instance_id, database_id=config.database_id,
            storage_generation=config.storage_generation, commit=_commit(), system_identifier=system_id,
            certificate_sha256=x509.load_pem_x509_certificate(cert).fingerprint(hashes.SHA256()).hex(),
            port=_port(),
        ).model_dump_json().encode()
        receipt = validate_installation(config, receipt=raw, certificate=cert, commit=_commit(), port=_port())
        if not done:
            await seal_owner()
            (_ACCESS / "owner").unlink(missing_ok=True)
            _publish_once(_ACCESS / "installed", system_id.encode())
            publish(_DONE, raw)
        if read_secret(_DONE) != raw or (_ACCESS / "installed").read_bytes() != system_id.encode():
            raise ValueError("standalone_installation_mismatch")
        _publish_once(_WEB_DONE, raw)
        print(f"安装核验成功。启动后访问 {config.public_origin}，管理员 admin。")
        print(f"站点证书 SHA-256  {receipt.certificate_sha256}")


def _run(args: list[str]) -> int:
    """隔离只读查询、需数据库的安装操作和停机维护。维护服务没有网络或服务依赖。"""
    if os.environ.get("LYFK_OFFLINE") == "1":
        if args in (["backup"], ["restore"]):
            return recovery.main(args)
        if args == ["renew"] or (len(args) == 2 and args[0] == "port"):
            maintenance.change(args, _config, commit=_commit(), port=_port())
            return 0
        return 2
    if args == ["prepare"]:
        _prepare()
    elif args in ([], ["--password-stdin"]):
        asyncio.run(_setup(stdin=bool(args)))
    elif args[:1] == ["model"]:
        return model.main(args[1:])
    elif args in (["status"], ["inspect"]):
        if not _DONE.is_file():
            raise ValueError("standalone_not_installed")
        mode = OperationLockMode.SHARED_RUNTIME if args == ["status"] else OperationLockMode.EXCLUSIVE_MAINTENANCE
        with hold_bound_operation_lock(_LOCK, mode=mode, expected_effective_uid=0):
            config = _config()
            maintenance.status(config, commit=_commit(), port=_port(), model_state=model.status())
            if args == ["inspect"]:
                _, busy = asyncio.run(model.inspect_usage(config))
                if busy:
                    raise ValueError("standalone_active_work")
                print("工作台已停，未发现待处理任务。可以停止数据库。")
    else:
        return 2
    return 0


def main() -> int:
    """拒绝运行未经声明的管理动作。失败不回显输入或数据库连接信息。"""
    if os.geteuid() != 0:
        return 2
    try:
        return _run(sys.argv[1:])
    except Exception as exc:
        write_failure_location_v1(exc)
        hint = _HINTS.get(str(exc)) if isinstance(exc, ValueError) else None
        print("单机操作未完成。" + (hint or "请检查卷组、锁、镜像与端口，保留原有数据。"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
