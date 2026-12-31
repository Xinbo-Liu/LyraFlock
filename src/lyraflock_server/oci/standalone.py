"""单机容器工作台与本机健康检查入口。运行进程不接触建库凭据或 Docker 引擎。"""

from __future__ import annotations

import os
import re
import signal
import stat
import sys
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from threading import Event, Thread

from agent_contracts.deployment.postgres_roles import application_runtime_domains
from agent_contracts.deployment.runtime_layout import RUNTIME_GID, RUNTIME_UID, WORKBENCH_OCI_CONFIG_PATH
from agent_contracts.foundation.strict_json import canonical_json_bytes, loads_strict_json
from agent_contracts.observability.failure_location import write_failure_location_v1
from agent_contracts.release_identity import APPLICATION_VERSION
from agent_contracts.runtime.readiness import PROCESS_HEALTH_PATH, STORAGE_READINESS_PATH
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.filesystem.private_files import read_private_bytes
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from app.infrastructure.postgres import load_postgres_profile
from app.schemas.health import HealthData, ReadinessData, ReadinessStatus
from host_filesystem.file_identity import read_exact_regular_file_v1
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from lyraflock_server.local_runtime import LocalDiagnostics, storage_environment
from lyraflock_server.standalone_config import InstallationReceipt, validate_installation
from safe_upstream.compose_database import resolve_database_address
from safe_upstream.loopback_probe import read_workbench_probe

_ROOT = Path(WORKBENCH_OCI_CONFIG_PATH).parent
_LOCK = Path("/run/lyfk-locks/application.lock")
_CAPACITY = Path("/run/pg-capacity")
_PORT = 8443


def _check_volume_identity(installed: InstallationReceipt, state: Path) -> None:
    """核对应用卷、数据库卷、共享锁所属实例和数据库进程启动时确认的物理集群。"""
    marker = read_exact_regular_file_v1(
        state / ".lyfk-instance", owner_uid=0, owner_gid=0, mode=0o444, maximum_bytes=64,
    )
    if marker != installed.instance_id.encode("ascii"):
        raise ValueError("standalone_application_volume_invalid")
    for path, expected in (
        (_CAPACITY / "instance", installed.instance_id),
        (_LOCK.parent / "instance", installed.instance_id),
        (_LOCK.parent / "cluster", installed.system_identifier),
    ):
        value = read_trusted_root_regular_v1(path, mode=0o444, maximum_bytes=128)
        if value.removesuffix(b"\n") != expected.encode("ascii"):
            raise ValueError("standalone_volume_binding_invalid")


def _check_mounts(config: OciWorkbenchConfiguration) -> None:
    """只接受独立的可写私密内存盘、应用盘以及只读配置卷和数据库容量标记。"""
    mounts = Path("/proc/self/mountinfo").read_bytes().splitlines()
    private = config.backup_key_file.parent
    for path in (private, config.data_root, _ROOT, _CAPACITY):
        mount, = [line for line in mounts if line.split()[4] == os.fsencode(path)]
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("standalone_mount_invalid")
        options = mount.split()[5].split(b",")
        if path in (private, config.data_root):
            if (b"rw" not in options or info.st_uid != RUNTIME_UID or info.st_gid != RUNTIME_GID
                    or stat.S_IMODE(info.st_mode) != 0o700):
                raise ValueError("standalone_private_directory_invalid")
        elif b"ro" not in options:
            raise ValueError("standalone_read_only_mount_required")
        if path == private and mount.partition(b" - ")[2].split()[0] != b"tmpfs":
            raise ValueError("standalone_private_tmpfs_required")


def _runtime_secrets(config: OciWorkbenchConfiguration, address: str) -> dict[Path, bytes]:
    """检查模板的 TLS、职责和逻辑身份。只允许数据库地址随本次解析改变。"""
    templates = _ROOT / "secrets"
    key = read_private_bytes(templates / config.backup_key_file.name, purpose="存储治理密钥", max_bytes=32)
    if len(key) != 32:
        raise ValueError("standalone_storage_key_invalid")
    result = {config.backup_key_file: key}
    paths = config.application_postgres_secrets
    users: set[str] = set()
    for domain in application_runtime_domains("workbench"):
        target: Path = getattr(paths, domain)
        profile = load_postgres_profile(templates / target.name)
        if (profile.instance_id != config.storage_instance_id or profile.database_id != config.database_id
                or profile.storage_generation != config.storage_generation or profile.domain != domain
                or profile.purpose != "runtime" or profile.user in users or profile.dbname != "lyraflock"
                or profile.host != "db" or profile.port != 5432 or profile.sslmode != "verify-full"
                or profile.sslrootcert != str(_ROOT / "db-ca.crt")):
            raise ValueError("standalone_database_binding_invalid")
        users.add(profile.user)
        result[target] = canonical_json_bytes({
            "format": "lyraflock-application-postgres-v1", **asdict(replace(profile, hostaddr=address)),
        })
    return result


@contextmanager
def _project_secrets(config: OciWorkbenchConfiguration, address: str) -> Iterator[None]:
    """只在空的容器私有 tmpfs 上创建文件。中途失败和运行结束都清理本次创建的文件。"""
    with ExitStack() as cleanup:
        for target, content in _runtime_secrets(config, address).items():
            fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            cleanup.callback(target.unlink, missing_ok=True)
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
        yield


def _watch_database(address: str, stopped: Event) -> None:
    """发现解析变化或无法确认目标时请求 Uvicorn 正常关闭，由容器重启后重新绑定。"""
    while not stopped.wait(5):
        try:
            if resolve_database_address() == address:
                continue
        except (OSError, ValueError):
            pass
        if not stopped.is_set():
            stopped.set()
            print("数据库地址变化或无法确认，工作台将退出并重新绑定。", file=sys.stderr)
            os.kill(os.getpid(), signal.SIGTERM)
        return


def _serve() -> None:
    """在共享运行租约内完成安装核验、临时凭据投影和整个 HTTPS 生命周期。"""
    from lyraflock_server.combined_application import serve_application
    from lyraflock_server.oci.standalone_model import project_model
    from lyraflock_server.workbench_composition import WorkbenchPlatformPorts

    with hold_bound_operation_lock(_LOCK, mode=OperationLockMode.SHARED_RUNTIME):
        if (_LOCK.parent / "maintenance.pending").exists():
            raise ValueError("standalone_maintenance_pending")
        receipt = _ROOT / "installed.json"
        if not receipt.is_file():
            print("工作台尚未完成安装，请在原目录执行 docker compose run --rm setup。", file=sys.stderr)
            raise ValueError("standalone_not_installed")
        config = OciWorkbenchConfiguration.load()
        _check_mounts(config)
        certificate, key = _ROOT / "site.crt", _ROOT / "site.key"
        installed = validate_installation(
            config, receipt=read_trusted_root_regular_v1(receipt, mode=0o444, maximum_bytes=4096),
            certificate=read_trusted_root_regular_v1(certificate, mode=0o444, maximum_bytes=16384),
            commit=os.environ["LYRAFLOCK_AI_BUILD_COMMIT"], port=int(os.environ["LYFK_PORT"]),
        )
        _check_volume_identity(installed, config.data_root)
        read_private_bytes(key, purpose="站点私钥")
        read_trusted_root_regular_v1(_ROOT / "db-ca.crt", mode=0o444, maximum_bytes=16384)
        address = resolve_database_address()
        os.environ.update(storage_environment(config))
        with _project_secrets(config, address), project_model(config, _ROOT / "secrets/model.json"):
            diagnostics = LocalDiagnostics(config.storage_instance_id, "web")
            stopped = Event()
            watcher = Thread(target=_watch_database, args=(address, stopped), name="database-address", daemon=True)
            watcher.start()
            try:
                serve_application(
                    config, platform=WorkbenchPlatformPorts(diagnostics=diagnostics),
                    host="0.0.0.0", port=_PORT, tls=(certificate, key), local_postgres_volume=_CAPACITY,
                )
                # PID 1 可能在 Uvicorn 优雅停机后正常返回，地址漂移仍需触发 on-failure 重启。
                if stopped.is_set():
                    raise RuntimeError("standalone_database_rebind_required")
            finally:
                stopped.set()
                watcher.join(timeout=1)


def _probe(path: str) -> bytes:
    """只使用本实例的站点证书在当前容器内直连探针，拒绝非成功或含重复字段的响应。"""
    code, body = read_workbench_probe(path, port=_PORT, certificate=_ROOT / "site.crt")
    if code != 200:
        raise ValueError("standalone_probe_failed")
    loads_strict_json(body.decode("utf-8"))
    return body


def _health() -> None:
    """核对镜像身份及四类存储，未配置模型等非必需能力降级不影响登录。"""
    health = HealthData.model_validate_json(_probe(PROCESS_HEALTH_PATH))
    commit = os.environ["LYRAFLOCK_AI_BUILD_COMMIT"]
    if (not re.fullmatch("[0-9a-f]{40}", commit) or health.build_commit != commit[:12]
            or health.version != APPLICATION_VERSION):
        raise ValueError("standalone_build_mismatch")
    readiness = ReadinessData.model_validate_json(_probe(STORAGE_READINESS_PATH))
    required = {check.check_ref for check in readiness.checks if check.required}
    if (readiness.status is ReadinessStatus.NOT_READY
            or not {"storage", "accounts", "uploads", "ocr_records"} <= required):
        raise ValueError("standalone_storage_not_ready")


def main(argv: Sequence[str] | None = None) -> int:
    """默认启动工作台，health 仅检查已有服务。失败时不输出响应或私密文件内容。"""
    command = list(sys.argv[1:] if argv is None else argv)
    try:
        if not command:
            _serve()
        elif command == ["health"]:
            _health()
        else:
            return 2
    except Exception as error:
        write_failure_location_v1(error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
