"""首次安装预检、站点证书和默认本机工作台。"""

from __future__ import annotations

import asyncio
import getpass
import ipaddress
import json
import os
import platform
import secrets
import shutil
import stat
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from agent_contracts.deployment.runtime_layout import OPERATION_LOCK_FILE_NAME, RUNTIME_LOCK_FILE_MODE
from agent_contracts.release_identity import APPLICATION_VERSION
from agent_contracts.runtime.credentials import SensitiveCredential
from app.infrastructure.storage.postgres_backup.archive import digest_file, open_regular_file
from scripts.operations.workbench.database import bootstrap
from scripts.operations.workbench.instance import PACKAGE, Instance, absolute, private_file
from scripts.operations.workbench.models import ChatService, save_model
from scripts.operations.workbench.services import start_database, start_web, stop


def verify_package() -> str:
    """验证解包后的完整清单，拒绝链接、旁加载模块及非管理员可替换文件。"""
    with open_regular_file(PACKAGE / "manifest.json") as stream:
        manifest = json.load(stream)
    if manifest["version"] != APPLICATION_VERSION:
        raise ValueError("工作台版本不一致")
    actual: dict[str, str] = {}
    for file in (PACKAGE, *PACKAGE.rglob("*")):
        info = file.lstat()
        if info.st_uid or info.st_mode & 0o022:
            raise ValueError("请将解包后的程序交由 root 持有，并去除组和其他用户的写权限")
        # systemd 只绑定包内路径。服务使用独立数字身份，不能以 root 的可读性代替服务权限。
        relative = file.relative_to(PACKAGE)
        runtime = not relative.parts or relative.parts[0] in {"entry.py", "python", "postgres", "scripts", "site"}
        if stat.S_ISDIR(info.st_mode):
            if runtime and not info.st_mode & stat.S_IXOTH:
                raise ValueError(f"服务身份无法进入安装目录 {relative}，请按手册核对目录权限")
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("安装包包含链接或特殊文件")
        if runtime and not info.st_mode & stat.S_IROTH:
            raise ValueError(f"服务身份无法读取安装文件 {relative}，请核对解包权限")
        if relative.parts[:2] in {("python", "bin"), ("postgres", "bin")} and not info.st_mode & stat.S_IXOTH:
            raise ValueError(f"服务身份无法执行安装文件 {relative}，请核对解包权限")
        if file != PACKAGE / "manifest.json":
            actual[relative.as_posix()] = digest_file(file)[0]
    if actual != manifest["files"]:
        raise ValueError("安装包不完整或存在额外文件，请核对发布摘要并重新解包")
    return str(manifest["commit"])


def require_single_tree(root: Path) -> None:
    """运行数据不能跨挂载点。也检查 st_dev 相同的 bind mount。"""
    absolute(root)
    prefix = str(root) + "/"
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        if line.split(" ")[4].startswith(prefix):
            raise ValueError("数据目录内存在其他挂载，拒绝跨越存储边界")


def preflight(root: Path) -> None:
    if sys.platform != "linux" or platform.machine() != "x86_64" or os.geteuid() != 0:
        raise ValueError("请在 Linux amd64 上使用 sudo 管理实例")
    for executable in ("/usr/bin/setpriv", "/usr/bin/systemd-run", "/usr/bin/systemctl"):
        if not os.access(executable, os.X_OK) or not Path("/run/systemd/system").exists():
            raise ValueError("需要 systemd 和 util-linux")
    require_single_tree(PACKAGE)
    require_single_tree(root)
    if root.is_relative_to(PACKAGE) or PACKAGE.is_relative_to(root):
        raise ValueError("程序目录和数据目录必须相互独立")
    if not root.parent.is_dir():
        raise ValueError("数据目录的上级目录必须已存在")
    for parent in (*root.parents, *PACKAGE.parents):
        metadata = parent.stat()
        if metadata.st_uid != 0 or metadata.st_mode & 0o022:
            raise ValueError("程序和数据应放在由 root 管理、普通用户不可写的父目录中")


def require_empty(root: Path) -> None:
    if root.exists() and (not root.is_dir() or root.stat().st_uid != 0 or root.stat().st_mode & 0o077
                          or any(root.iterdir())):
        raise ValueError("仅能初始化新的私有空目录，不会覆盖已有数据")
    if shutil.disk_usage(root.parent).free < 2 * 1024**3:
        raise ValueError("可用磁盘空间低于默认存储预警线 2 GiB")


def read_password(path: Path | None) -> str:
    """口令来自交互终端或管理员提供的私有文件，不接受命令行明文。"""
    if path is None:
        if not sys.stdin.isatty():
            raise ValueError("请使用终端，或通过 --password-file 指定私密文件")
        value = getpass.getpass("首位管理员口令（15～256 字符） ")
        if value != getpass.getpass("再次输入口令 "):
            raise ValueError("两次口令不一致")
    else:
        from_stat = absolute(path).lstat()
        if (not stat.S_ISREG(from_stat.st_mode) or from_stat.st_nlink != 1 or from_stat.st_uid
                or from_stat.st_mode & 0o077 or from_stat.st_size > 1025):
            raise ValueError("口令文件必须由 root 持有，且仅限属主读取")
        value = path.read_text().removesuffix("\n")
    if not 15 <= len(value) <= 256 or any(c in value for c in "\n\r\x00"):
        raise ValueError("请使用 15～256 个字符的单行口令")
    return value


def _certificate(path: Path, uid: int) -> None:
    """每个本机站点使用独立的叶证书，不安装系统级信任锚。"""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "LyraFlock local")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().serial_number(x509.random_serial_number()).issuer_name(name)
            .subject_name(name).public_key(key.public_key()).not_valid_before(now - timedelta(minutes=2))
            .not_valid_after(now + timedelta(days=365))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                           critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(key, hashes.SHA256()))
    private_file(path / "site.key", key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                      serialization.NoEncryption()), owner=uid)
    private_file(path / "site.crt", cert.public_bytes(serialization.Encoding.PEM), owner=uid)


def fingerprint(root: Path) -> str:
    cert = x509.load_pem_x509_certificate((root / "access/site.crt").read_bytes())
    return cert.fingerprint(hashes.SHA256()).hex()


def initialize(root: Path, instance: Instance, username: str, password: str,
               model: ChatService | None, credential: SensitiveCredential | None) -> None:
    """在加锁空目录中安装。未成功就绪时停止服务，既有数据一律不动。"""
    require_empty(root)
    owner = secrets.token_urlsafe(48).encode() + b"\n"
    for name, uid in (("postgres", instance.pg_uid), ("access", instance.web_uid), ("admin", 0), ("web", 0)):
        directory = root / name
        directory.mkdir(mode=0o700)
        os.chown(directory, uid, uid)
    (root / "postgres/volume").mkdir(mode=0o755)
    os.chmod(root / "postgres/volume", 0o755)
    private_file(root / "owner", owner)
    private_file(root / "postgres/init", owner, owner=instance.pg_uid)
    lock = root / OPERATION_LOCK_FILE_NAME
    private_file(lock, b"", mode=RUNTIME_LOCK_FILE_MODE)
    os.chown(lock, 0, instance.web_uid)
    save_model(root, instance, model, credential)
    users = (("lyraflock_db", instance.pg_uid), ("lyraflock_web", instance.web_uid))
    private_file(root / "passwd", ("root:x:0:0::/root:/usr/sbin/nologin\n" + "".join(
        f"{name}:x:{uid}:{uid}::/nonexistent:/usr/sbin/nologin\n" for name, uid in users
    )).encode(), mode=0o644)
    private_file(root / "group", ("root:x:0:\n" + "".join(f"{name}:x:{uid}:\n" for name, uid in users)
                                  ).encode(), mode=0o644)
    _certificate(root / "access", instance.web_uid)
    try:
        start_database(root, instance, initialize=True)
        asyncio.run(bootstrap(root, instance, username, password))
        instance.record(root)
        start_web(root, instance)
    except BaseException:
        stop(instance)
        raise
