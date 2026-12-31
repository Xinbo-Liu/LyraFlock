"""原生单机与容器单机共用的管理员口令输入和独立服务端证书。"""

from __future__ import annotations

import getpass
import ipaddress
import stat
import sys
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from scripts.operations.workbench.files import absolute, private_file


def hidden_input(prompt: str) -> str:
    """终端无法关闭回显时停止读取，防止凭据出现在屏幕或终端日志中。"""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except getpass.GetPassWarning:
            raise ValueError("当前终端无法隐藏输入，请换用支持隐藏输入的终端") from None


def read_password(path: Path | None) -> str:
    """口令来自交互终端或管理员提供的私有文件，不接受命令行明文。"""
    if path is None:
        if not sys.stdin.isatty():
            raise ValueError("请使用终端，或通过 --password-file 指定私密文件")
        value = hidden_input("首位管理员口令（15～256 字符） ")
        if value != hidden_input("再次输入口令 "):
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


def service_certificate(*, database: bool = False) -> tuple[bytes, bytes]:
    """为每个服务单独生成私钥和自签叶证书。数据库用 Compose 内的服务名校验。"""
    address = x509.DNSName("db") if database else x509.IPAddress(ipaddress.ip_address("127.0.0.1"))
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "db" if database else "LyraFlock local")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().serial_number(x509.random_serial_number()).issuer_name(name)
            .subject_name(name).public_key(key.public_key()).not_valid_before(now - timedelta(minutes=2))
            .not_valid_after(now + timedelta(days=365))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([address]),
                           critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(key, hashes.SHA256()))
    return (
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
        cert.public_bytes(serialization.Encoding.PEM),
    )


def install_site_certificate(path: Path, uid: int) -> None:
    """安装单机工作台私钥及叶证书，权限保持为独立运行身份私有。"""
    key, cert = service_certificate()
    private_file(path / "site.key", key, owner=uid)
    private_file(path / "site.crt", cert, owner=uid)
