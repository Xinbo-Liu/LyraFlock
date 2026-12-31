"""用 systemd 的进程组、私有挂载和低权限身份管理单机实例。"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Literal

from agent_contracts.deployment.runtime_layout import OPERATION_LOCK_FILE_NAME
from agent_contracts.runtime.readiness import PROCESS_HEALTH_PATH, STORAGE_READINESS_PATH
from lyraflock_server.standalone_model import ChatService
from safe_upstream.loopback_probe import read_workbench_probe
from scripts.operations.edge_security.local_bind import loopback_port
from scripts.operations.workbench.database import wait_database
from scripts.operations.workbench.files import PACKAGE
from scripts.operations.workbench.instance import Instance, require_free_uid

type Role = Literal["postgres", "web", "initdb"]
SYSTEMCTL = "/usr/bin/systemctl"


def _control(*args: str, timeout: int = 45) -> str:
    result = subprocess.run(
        [SYSTEMCTL, *args], capture_output=True, text=True, timeout=timeout,
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"},
    )
    if result.returncode:
        raise RuntimeError("无法核实 systemd 单元状态")
    return result.stdout.strip()


def running(instance: Instance, role: Role) -> bool:
    """先验证单元是从本实例启动的，防止误停重名服务。"""
    unit = instance.unit(role) + ".service"
    values = dict(line.split("=", 1) for line in _control(
        "show", "--property=LoadState,ActiveState,Description", unit,
    ).splitlines())
    if values["LoadState"] == "not-found":
        return False
    if values.get("Description") != f"LyraFlock {instance.storage_generation} {instance.binding} {role}":
        raise RuntimeError("服务名称与现有单元冲突")
    return values["ActiveState"] not in ("inactive", "failed")


def _launch(instance: Instance, root: Path, role: Role) -> None:
    """挂载之前核对根、设备和职责。不同角色没有对方凭据，服务看不到 GPU 设备。"""
    unit = instance.unit(role)
    runtime = instance.runtime(role)
    web = role == "web"
    uid = instance.web_uid if web else instance.pg_uid
    require_free_uid(uid)
    volume = root / ("web" if web else "postgres")
    if volume.resolve() != volume or volume.stat().st_uid != uid or volume.stat().st_mode & 0o077:
        raise PermissionError("数据卷归属或权限不正确")
    mounts = {root / "passwd": "/etc/passwd", root / "group": "/etc/group"}
    props = [
        f"RuntimeDirectory={unit}", "RuntimeDirectoryMode=0755", "UMask=0077", "TasksMax=512",
        "NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes", "PrivateDevices=yes",
        "PrivateTmp=yes", "ProtectControlGroups=yes", "ProtectKernelModules=yes", "ProtectKernelTunables=yes",
        "RestrictSUIDSGID=yes", "RestrictNamespaces=yes", "LockPersonality=yes", "LimitCORE=0",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK", "TimeoutStopSec=90",
        "IPAddressDeny=any", "IPAddressAllow=localhost",
        f"BindPaths={volume}:{runtime}/store",
    ]
    extra: list[str] = []
    if web:
        access = root / "access"
        model = ChatService.read(access)
        if model is not None:
            props.append(f"IPAddressAllow={model.network}")
        marker = root / "postgres/volume"
        if (marker.stat().st_dev != (root / "postgres/data").stat().st_dev or access.stat().st_uid != uid
                or access.stat().st_mode & 0o077):
            raise PermissionError("数据卷或访问配置不属于当前实例")
        mounts.update({
            PACKAGE: str(runtime / "package"), root / "instance.json": str(runtime / "instance.json"),
            access: str(runtime / "access"), marker: str(runtime / "volume"),
            root / OPERATION_LOCK_FILE_NAME: str(runtime / OPERATION_LOCK_FILE_NAME),
        })
        command = [f"{runtime}/package/python/bin/python3.12", "-IBS", f"{runtime}/package/entry.py", "--serve"]
        props.extend([f"BindsTo={instance.unit('postgres')}.service", f"After={instance.unit('postgres')}.service"])
    else:
        mounts[PACKAGE / "postgres"] = str(runtime / "postgres")
        bindir = runtime / "postgres/bin"
        if role == "initdb":
            props.append("PrivateNetwork=yes")
            command = [str(bindir / "initdb"), "-D", f"{runtime}/store/data", "--locale=C.UTF-8", "-E", "UTF8",
                       "-U", "lyraflock_owner", "--auth=scram-sha-256", "--pwfile=" + str(runtime / "store/init")]
            extra = ["--wait", "--pipe"]
        else:
            props.append("KillSignal=SIGINT")
            command = [str(bindir / "postgres"), "-D", f"{runtime}/store/data", "-k", f"{runtime}/store",
                       "-h", "127.0.0.1", "-p", str(instance.db_port), "-c", "jit=off",
                       "-c", "wal_recycle=off", "-c", "wal_init_zero=on", "-c", "log_statement=none",
                       "-c", "log_min_error_statement=panic", "-c", "log_min_messages=warning"]
        command.insert(0, f"LD_LIBRARY_PATH={runtime}/postgres/lib")
    for source, target in mounts.items():
        if not source.exists() or source.resolve() != source or source.stat().st_mode & 0o022:
            raise ValueError("拒绝挂载不受保护的文件或目录")
        props.append(f"BindReadOnlyPaths={source}:{target}")
    if running(instance, role) or runtime.exists():
        raise RuntimeError("对应单元或运行目录已存在")
    process = subprocess.run([
        "/usr/bin/systemd-run", "--quiet", "--collect", "--service-type=exec", *extra,
        "--unit=" + unit, f"--description=LyraFlock {instance.storage_generation} {instance.binding} {role}",
        *("--property=" + prop for prop in props),
        "/usr/bin/setpriv", f"--reuid={uid}", f"--regid={uid}", "--clear-groups", "--bounding-set=-all",
        "--no-new-privs", "/usr/bin/env", "-i", "PATH=/usr/bin:/bin", "LANG=C.UTF-8", "TMPDIR=/tmp", *command,
    ], capture_output=True, timeout=300, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})
    if process.returncode:
        raise RuntimeError(f"启动 {unit} 失败，请核对 systemd 及实例目录")


def probe(root: Path, instance: Instance, path: str) -> dict[str, object]:
    """校验证书和真实探针，不跟随重定向，不执行模型请求。"""
    code, body = read_workbench_probe(path, port=instance.port, certificate=root / "access/site.crt")
    value = json.loads(body)
    if not isinstance(value, dict):
        raise ValueError("工作台健康探针无效")
    return {**value, "http": code}


def status(root: Path, instance: Instance, *, diagnose: bool = False) -> dict[str, object]:
    """存活与存储就绪由两个探针给出。可选服务只读本地声明，不代替模型推理验证。"""
    model = ChatService.read(root / "access")
    result: dict[str, object] = {
        "version": instance.version, "commit": instance.commit, "site": instance.public_origin,
        "postgres": running(instance, "postgres"), "web": running(instance, "web"),
        "model_configured": model is not None,
        "knowledge_configured": instance.knowledge_service_endpoints is not None,
    }
    if result["web"]:
        try:
            health = probe(root, instance, PROCESS_HEALTH_PATH)
            result["health"] = health
            readiness = probe(root, instance, STORAGE_READINESS_PATH)
            result["readiness"] = readiness
            if readiness["http"] != 200:
                result["probe_error"] = "storage_not_ready"
            if health["http"] != 200:
                result["probe_error"] = "process_unhealthy"
        except (ValueError, OSError):
            result["probe_error"] = "probe_unavailable"
    if diagnose:
        actions = []
        if not result["web"]:
            actions.append("使用 instance start 启动工作台。")
        elif not result["postgres"] or result.get("probe_error") == "storage_not_ready":
            actions.append("检查数据库单元、卷挂载和可用空间。请勿重新初始化。")
        elif result.get("probe_error"):
            actions.append("核对工作台进程、回环端口和站点证书。")
        if model is None:
            actions.append("未接入对话模型。停止实例后用 instance model 登记首个服务。")
        else:
            result["chat"] = {"provider": model.provider, "declared_tools": model.tools,
                              "declared_structured_output": model.structured_output}
            actions.append("在管理页的模型目录执行文本检查，核对服务响应。该操作会发出一次推理请求。")
        result["units"] = [instance.unit(role) for role in ("web", "postgres")]
        result["free_bytes"] = shutil.disk_usage(root).free
        result["actions"] = actions
    return result


def stop_unit(instance: Instance, role: Role) -> None:
    if running(instance, role):
        _control("stop", instance.unit(role) + ".service", timeout=110)
    if running(instance, role):
        raise RuntimeError("服务停止未完成，保留实例数据")


def stop(instance: Instance) -> None:
    """先让 HTTP 与任务执行器释放写入，再要求 PostgreSQL 检查点退出。"""
    stop_unit(instance, "web")
    stop_unit(instance, "postgres")


def start_database(root: Path, instance: Instance, *, initialize: bool = False) -> None:
    if running(instance, "postgres") or running(instance, "web"):
        raise ValueError("服务已启动，请先核对状态")
    loopback_port(instance.db_port)
    if initialize:
        _launch(instance, root, "initdb")
        (root / "postgres/init").unlink()
    elif not (root / "system-id").is_file():
        raise ValueError("实例缺少数据库系统标识")
    try:
        _launch(instance, root, "postgres")
        wait_database(instance, root)
    except BaseException:
        stop_unit(instance, "postgres")
        raise


def start_web(root: Path, instance: Instance) -> None:
    loopback_port(instance.port)
    _launch(instance, root, "web")
    start = time.monotonic()
    while time.monotonic() - start < 180:
        if not running(instance, "web"):
            raise RuntimeError("工作台启动失败，请检查独立服务日志")
        try:
            if probe(root, instance, STORAGE_READINESS_PATH)["http"] == 200:
                return
        except (ConnectionError, TimeoutError):
            pass
        time.sleep(0.5)
    raise RuntimeError("工作台未在启动期限内就绪")


def start(root: Path, instance: Instance) -> None:
    start_database(root, instance)
    try:
        start_web(root, instance)
    except BaseException:
        stop(instance)
        raise
