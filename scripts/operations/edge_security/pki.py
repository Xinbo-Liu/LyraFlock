"""按边缘策略创建离线根 CA、签发服务器 CSR 并验证生产证书链。

根私钥只在调用方指定的离线目录生成并使用口令加密；服务器私钥必须在生产宿主生成。
签发只读取 CSR，``verify-server`` 还会读取服务器私钥，核对其与证书是否匹配。
外部调用 IPv4 先写入独立公共身份文档，签发和验证共同使用该文档；根私钥和口令不会进入 release、远端或命令输出。
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import secrets
import stat
import sys
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, ExtensionOID, NameOID, ObjectIdentifier

from agent_contracts.deployment.configuration import DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING
from agent_contracts.edge_public_identity import (
    EdgePublicIdentityContractError,
    EdgePublicIdentityDocument,
    normalize_public_ipv4s,
    parse_edge_public_identity_bytes,
    parse_public_ipv4,
    render_edge_public_identity,
)
from app.filesystem.atomic_publish import (
    AtomicFilePublishCollisionError,
    AtomicFilePublishError,
    publish_file_no_replace,
)
from scripts.common.cli_arguments import OperationsArgumentParser
from scripts.common.repository_layout import EDGE_RUNTIME_POLICY_PATH
from scripts.operations.edge_security.runtime import (
    EdgeSecurityError,
    PkiPolicy,
    load_edge_runtime_policy,
    read_stable_bounded_file,
)

_MAX_INPUT_BYTES: Final[int] = 64 * 1024
_MIN_PASSPHRASE_BYTES: Final[int] = 24
type _CertificateSignatureHash = hashes.SHA256 | hashes.SHA384 | hashes.SHA512

_SIGNATURE_HASH_FACTORIES: Final[dict[str, Callable[[], _CertificateSignatureHash]]] = {
    "sha256": hashes.SHA256,
    "sha384": hashes.SHA384,
    "sha512": hashes.SHA512,
}


def _policy_signature_hash(policy: PkiPolicy) -> _CertificateSignatureHash:
    """从集中 PKI 策略创建证书签名哈希实例。

    参数:
        policy（PkiPolicy）表示已经过边缘策略加载器校验的 PKI 配置。

    返回:
        _CertificateSignatureHash: 与 ``signature_hash`` 唯一对应的新哈希实例。

    异常:
        EdgeSecurityError: 调用方绕过完整策略加载并传入不受支持的算法名时抛出。
    """

    factory = _SIGNATURE_HASH_FACTORIES.get(policy.signature_hash)
    if factory is None:
        raise EdgeSecurityError("PKI 签名哈希不受支持")
    return factory()


def _read_bounded(path: Path, *, label: str) -> bytes:
    """稳定、有界地读取一个 PKI 输入文件。

    参数:
        path（Path）表示待读取文件。
        label（str）表示脱敏错误定位标签。

    返回:
        bytes: 不超过 64 KiB 的原始内容。

    异常:
        EdgeSecurityError: 文件不是单链接普通文件、读取期间身份变化、为空或超过上限时抛出。
    """

    return read_stable_bounded_file(
        path,
        maximum_bytes=_MAX_INPUT_BYTES,
        label=label,
        allow_empty=False,
    )


def read_passphrase(path: Path) -> bytes:
    """读取不含换行和首尾空白的 CA 私钥口令。

    参数:
        path（Path）表示只包含一行随机口令的受保护文件。

    返回:
        bytes: 长度至少 24 字节的原始 UTF-8 口令。

    异常:
        EdgeSecurityError: 文件、编码、长度、空白或控制字符不符合要求时抛出。
    """

    raw = _read_bounded(path, label="CA 口令文件")
    try:
        text = raw.decode("utf-8")
    except UnicodeError as exc:
        raise EdgeSecurityError("CA 口令文件必须使用 UTF-8") from exc
    if (
        len(raw) < _MIN_PASSPHRASE_BYTES
        or text != text.strip()
        or any(ord(character) < 33 or ord(character) == 127 for character in text)
    ):
        raise EdgeSecurityError("CA 口令必须是至少 24 字节的单行非空白文本")
    return raw


def _atomic_private_write(path: Path, content: bytes, *, mode: int) -> None:
    """以独占临时文件写入并通过共享原子原语发布一个新 PKI 文件。

    参数:
        path（Path）表示不得预先存在的目标文件。
        content（bytes）表示待写入的完整内容。
        mode（int）表示发布前设置的 POSIX 权限位。

    副作用:
        在目标父目录创建同文件系统临时文件，收紧权限并刷盘后交给文件系统公共原语提交；失败时清理
        调用方仍持有的临时文件。

    异常:
        EdgeSecurityError: 目标已存在、父目录不安全或写入失败时抛出。

    提交语义:
        不可覆盖、身份复核、临时名称移除、目录持久化和失败调和均由 ``publish_file_no_replace`` 唯一
        实现；本函数只保留 PKI 的权限与业务错误语义，不复制平台分支。
    """

    if path.exists() or path.is_symlink():
        raise EdgeSecurityError("PKI 输出目标已存在")
    parent = path.parent
    if not parent.is_dir() or parent.is_symlink():
        raise EdgeSecurityError("PKI 输出父目录必须是无链接真实目录")
    descriptor = -1
    temporary_path: Path | None = None
    try:
        temporary_path = parent / (f".{path.name}.{secrets.token_hex(16)}.tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        flags |= getattr(os, "O_BINARY", 0)
        descriptor = os.open(temporary_path, flags, mode)
        os.chmod(temporary_path, mode)
        with os.fdopen(descriptor, "wb", closefd=True) as stream:
            descriptor = -1
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            publish_file_no_replace(temporary_path, path)
        except AtomicFilePublishCollisionError as exc:
            raise EdgeSecurityError("PKI 输出目标已存在") from exc
        except AtomicFilePublishError as exc:
            raise EdgeSecurityError("PKI 输出无法原子发布") from exc
        temporary_path = None
    except EdgeSecurityError:
        raise
    except OSError as exc:
        raise EdgeSecurityError("PKI 输出无法原子发布") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary_path is not None:
            with suppress(OSError):
                temporary_path.unlink()


def _unlink_owned_file(path: Path, identity: os.stat_result) -> None:
    """在调用方仍持有独占 bundle 所有权时删除身份匹配的锁文件。

    参数:
        path（Path）表示可能仍存在的 bundle 锁文件路径。
        identity（os.stat_result）表示本轮创建时由文件描述符冻结的身份。

    前提:
        仅用于当前调用仍独占、其他受支持发布者不能替换的锁路径；发布材料本身禁止用该
        check-then-unlink 边界回滚。路径在释放前已漂移时保持现场。
    """

    try:
        current = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISREG(current.st_mode) and os.path.samestat(identity, current):
        path.unlink()


def _acquire_root_ca_bundle_lock(private_key_path: Path) -> tuple[int, Path, os.stat_result]:
    """为同一根私钥目标取得跨进程不可重入的 bundle 发布所有权。

    参数:
        private_key_path（Path）表示根 CA bundle 的私钥目标和锁命名真源。

    返回:
        tuple[int, Path, os.stat_result]: 保持打开的锁描述符、锁路径与稳定身份。

    异常:
        EdgeSecurityError: 父目录不安全、已有发布者或锁无法创建时抛出。
    """

    parent = private_key_path.parent
    if not parent.is_dir() or parent.is_symlink():
        raise EdgeSecurityError("PKI 输出父目录必须是无链接真实目录")
    lock_path = parent / f".{private_key_path.name}.root-ca-create.lock"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(lock_path, flags, 0o600)
    except FileExistsError as exc:
        raise EdgeSecurityError("根 CA bundle 已有创建者或遗留创建锁") from exc
    except OSError as exc:
        raise EdgeSecurityError("根 CA bundle 创建锁无法建立") from exc
    return descriptor, lock_path, os.fstat(descriptor)


def _signature_hash_algorithm(certificate: x509.Certificate) -> hashes.HashAlgorithm:
    """读取必须存在的 X.509 签名哈希算法。

    参数:
        certificate（x509.Certificate）表示 RSA 签名证书。

    返回:
        hashes.HashAlgorithm: 非空签名哈希算法。

    异常:
        EdgeSecurityError: 证书使用不带独立哈希的签名算法时抛出。
    """

    algorithm = certificate.signature_hash_algorithm
    if algorithm is None:
        raise EdgeSecurityError("证书签名算法缺少独立哈希")
    return algorithm


def _current_utc(now: datetime | None) -> datetime:
    """取得用于一次 PKI 操作的唯一 UTC 当前时间。

    参数:
        now（datetime | None）表示测试可注入的带时区时间；为空时读取当前 UTC 时间。

    返回:
        datetime: 规范化为 UTC 的带时区时间。

    异常:
        EdgeSecurityError: 注入时间没有时区时抛出。
    """

    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        raise EdgeSecurityError("PKI 当前时间必须包含时区")
    return current.astimezone(UTC)


def _verify_certificate_validity(
    certificate: x509.Certificate,
    *,
    current: datetime,
    label: str,
) -> None:
    """确认一个 X.509 证书在同一次 PKI 操作冻结的时刻有效。

    参数:
        certificate（x509.Certificate）表示待验证证书。
        current（datetime）表示由调用入口冻结并规范化的 UTC 当前时间。
        label（str）表示脱敏证书职责名称。

    异常:
        EdgeSecurityError: 当前时间早于 ``notBefore`` 或晚于 ``notAfter`` 时抛出。
    """

    if current < certificate.not_valid_before_utc or current > certificate.not_valid_after_utc:
        raise EdgeSecurityError(f"{label}不在当前有效期内")


def _verify_extension_contract(
    certificate: x509.Certificate,
    *,
    expected: dict[ObjectIdentifier, bool],
    label: str,
) -> None:
    """验证 X.509 扩展 OID 闭集及每项 critical 标志。

    参数:
        certificate（x509.Certificate）表示待验证证书。
        expected（dict[ObjectIdentifier, bool]）表示允许的唯一扩展及其 critical 值。
        label（str）表示脱敏证书职责名称。

    异常:
        EdgeSecurityError: 证书缺少、增加扩展或 critical 标志漂移时抛出。
    """

    actual = {extension.oid: extension.critical for extension in certificate.extensions}
    if actual != expected:
        raise EdgeSecurityError(f"{label}扩展集合或 critical 标志与策略不一致")


def create_root_ca(
    policy: PkiPolicy,
    *,
    passphrase: bytes,
    private_key_path: Path,
    certificate_pem_path: Path,
    certificate_der_path: Path,
    now: datetime | None = None,
) -> x509.Certificate:
    """创建加密 RSA 根私钥和自签名离线根 CA。

    参数:
        policy（PkiPolicy）表示根身份、RSA 位数、有效期和签名哈希真源。
        passphrase（bytes）表示加密私钥的非空随机口令。
        private_key_path（Path）表示新的 PKCS#8 PEM 私钥目标。
        certificate_pem_path（Path）表示新的 PEM 根证书目标。
        certificate_der_path（Path）表示供标准客户端导入的 DER 根证书目标。
        now（datetime | None）表示测试可注入的 UTC 当前时间。

    返回:
        x509.Certificate: 已写入两个公开格式的根 CA 证书。

    副作用:
        在私钥目标父目录取得独占 bundle 所有权，再依次不可覆盖发布 mode 0600 加密私钥、
        mode 0644 PEM 和 DER 证书。后续发布失败时保留已经完整发布的同代次前缀并拒绝后续自动
        创建，避免路径级回滚误删替换对象或让另一代材料补齐成混合 bundle。

    异常:
        EdgeSecurityError: 口令、算法策略或任一输出发布失败时抛出。
    """

    if len(passphrase) < _MIN_PASSPHRASE_BYTES:
        raise EdgeSecurityError("根 CA 私钥口令长度不足")
    if policy.root_rsa_bits < 4096 or policy.root_validity_days <= policy.server_validity_days:
        raise EdgeSecurityError("根 CA 策略不符合当前安全合同")
    lock_descriptor, lock_path, lock_identity = _acquire_root_ca_bundle_lock(private_key_path)
    try:
        targets = (private_key_path, certificate_pem_path, certificate_der_path)
        normalized_targets = {os.path.normcase(os.path.abspath(target)) for target in targets}
        if len(normalized_targets) != len(targets):
            raise EdgeSecurityError("根 CA 三个输出目标必须互不相同")
        if any(target.exists() or target.is_symlink() for target in targets):
            raise EdgeSecurityError("PKI 输出目标已存在")
        current = _current_utc(now)
        key = rsa.generate_private_key(public_exponent=65537, key_size=policy.root_rsa_bits)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, policy.root_common_name)])
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(current - timedelta(minutes=5))
            .not_valid_after(current + timedelta(days=policy.root_validity_days))
            .add_extension(
                x509.BasicConstraints(ca=True, path_length=0),
                critical=True,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=False,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                critical=False,
            )
        )
        certificate = builder.sign(
            private_key=key,
            algorithm=_policy_signature_hash(policy),
        )
        encrypted_key = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(passphrase),
        )
        _verify_root(policy, certificate, now=current)
        _atomic_private_write(private_key_path, encrypted_key, mode=0o600)
        _atomic_private_write(
            certificate_pem_path,
            certificate.public_bytes(serialization.Encoding.PEM),
            mode=0o644,
        )
        _atomic_private_write(
            certificate_der_path,
            certificate.public_bytes(serialization.Encoding.DER),
            mode=0o644,
        )
        return certificate
    finally:
        with suppress(OSError):
            os.close(lock_descriptor)
        with suppress(OSError):
            _unlink_owned_file(lock_path, lock_identity)


def _load_root_private_key(
    path: Path,
    *,
    passphrase: bytes,
    expected_bits: int,
) -> rsa.RSAPrivateKey:
    """读取并验证加密 RSA 根私钥。

    参数:
        path（Path）表示离线根私钥 PEM。
        passphrase（bytes）表示解密口令。
        expected_bits（int）表示策略声明的 RSA 位数。

    返回:
        rsa.RSAPrivateKey: 与策略位数一致的根私钥。

    异常:
        EdgeSecurityError: 文件、解密、类型或位数不合法时抛出。
    """

    try:
        key = serialization.load_pem_private_key(
            _read_bounded(path, label="根 CA 私钥"),
            password=passphrase,
        )
    except (TypeError, ValueError) as exc:
        raise EdgeSecurityError("根 CA 私钥无法使用提供的口令解密") from exc
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size != expected_bits:
        raise EdgeSecurityError("根 CA 私钥类型或位数与策略不一致")
    return key


def verify_server_private_key(
    policy: PkiPolicy,
    *,
    private_key_path: Path,
    server_certificate: x509.Certificate,
) -> None:
    """验证生产服务器私钥是未加密 PEM、位数合格且与叶证书公钥匹配。

    参数:
        policy（PkiPolicy）表示服务器 RSA 位数真源。
        private_key_path（Path）表示只留在生产宿主的服务器私钥。
        server_certificate（x509.Certificate）表示已经完成证书链验证的叶证书。

    异常:
        EdgeSecurityError: 私钥不可读取、被加密、格式或位数不符，证书不是 RSA，或公私钥不匹配时
        抛出。

    安全:
        私钥经共享稳定读取边界加载，只在内存比较公开参数；命令输出和异常均不回显路径或密钥内容。
    """

    try:
        private_key = serialization.load_pem_private_key(
            _read_bounded(private_key_path, label="服务器私钥"),
            password=None,
        )
    except (TypeError, ValueError) as exc:
        raise EdgeSecurityError("服务器私钥必须是未加密合法 PEM") from exc
    certificate_public_key = server_certificate.public_key()
    if not isinstance(private_key, rsa.RSAPrivateKey) or private_key.key_size != policy.server_rsa_bits:
        raise EdgeSecurityError("服务器私钥类型或位数与策略不一致")
    if not isinstance(certificate_public_key, rsa.RSAPublicKey):
        raise EdgeSecurityError("服务器证书公钥不是 RSA")
    if private_key.public_key().public_numbers() != certificate_public_key.public_numbers():
        raise EdgeSecurityError("服务器私钥与证书不匹配")


def _load_certificate(path: Path, *, label: str) -> x509.Certificate:
    """读取 PEM 或 DER X.509 证书。

    参数:
        path（Path）表示证书路径。
        label（str）表示脱敏错误定位标签。

    返回:
        x509.Certificate: 成功解析的证书对象。

    异常:
        EdgeSecurityError: 文件或证书编码不合法时抛出。
    """

    raw = _read_bounded(path, label=label)
    try:
        if raw.startswith(b"-----BEGIN CERTIFICATE-----"):
            return x509.load_pem_x509_certificate(raw)
        return x509.load_der_x509_certificate(raw)
    except ValueError as exc:
        raise EdgeSecurityError(f"{label}不是合法 X.509 证书") from exc


def _verify_root(
    policy: PkiPolicy,
    certificate: x509.Certificate,
    *,
    now: datetime | None = None,
) -> None:
    """验证根 CA 身份、算法、扩展和自签名。

    参数:
        policy（PkiPolicy）表示根证书期望身份和算法。
        certificate（x509.Certificate）表示待验证根证书。
        now（datetime | None）表示整条验证链共用的带时区当前时间。

    异常:
        EdgeSecurityError: 有效期、主体、签发者、RSA 位数、哈希、CA 扩展或自签名不合法时抛出。
    """

    current = _current_utc(now)
    _verify_certificate_validity(certificate, current=current, label="根 CA 证书")
    public_key = certificate.public_key()
    _verify_extension_contract(
        certificate,
        expected={
            ExtensionOID.BASIC_CONSTRAINTS: True,
            ExtensionOID.KEY_USAGE: True,
            ExtensionOID.SUBJECT_KEY_IDENTIFIER: False,
        },
        label="根 CA 证书",
    )
    try:
        basic = certificate.extensions.get_extension_for_class(x509.BasicConstraints).value
        usage = certificate.extensions.get_extension_for_class(x509.KeyUsage).value
        subject_key_identifier = certificate.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
    except x509.ExtensionNotFound as exc:
        raise EdgeSecurityError("根 CA 缺少关键扩展") from exc
    signature_hash = _signature_hash_algorithm(certificate)
    expected_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, policy.root_common_name)])
    if (
        certificate.subject != certificate.issuer
        or certificate.subject != expected_subject
        or not isinstance(public_key, rsa.RSAPublicKey)
        or public_key.key_size != policy.root_rsa_bits
        or signature_hash.name != policy.signature_hash
        or not basic.ca
        or basic.path_length != 0
        or usage.digital_signature
        or usage.content_commitment
        or usage.key_encipherment
        or usage.data_encipherment
        or usage.key_agreement
        or not usage.key_cert_sign
        or not usage.crl_sign
        or subject_key_identifier.digest != x509.SubjectKeyIdentifier.from_public_key(public_key).digest
    ):
        raise EdgeSecurityError("根 CA 身份、密钥、算法或扩展与策略不一致")
    try:
        public_key.verify(
            certificate.signature,
            certificate.tbs_certificate_bytes,
            padding.PKCS1v15(),
            signature_hash,
        )
    except InvalidSignature as exc:
        raise EdgeSecurityError("根 CA 自签名验证失败") from exc


def sign_server_csr(
    policy: PkiPolicy,
    *,
    csr_path: Path,
    root_certificate_path: Path,
    root_private_key_path: Path,
    passphrase: bytes,
    server_ipv4: tuple[ipaddress.IPv4Address, ...],
    output_path: Path,
    now: datetime | None = None,
) -> x509.Certificate:
    """使用离线根 CA 为生产宿主 CSR 签发仅含 IP SAN 的服务器证书。

    参数:
        policy（PkiPolicy）表示服务器身份、RSA 位数、有效期和签名哈希。
        csr_path（Path）表示生产宿主生成的 PKCS#10 PEM CSR。
        root_certificate_path（Path）表示离线根 CA PEM 或 DER 证书。
        root_private_key_path（Path）表示加密根私钥 PEM。
        passphrase（bytes）表示根私钥口令。
        server_ipv4（tuple[ipaddress.IPv4Address, ...]）表示证书全部 IP SAN 和外部调用方使用的公共身份。
        output_path（Path）表示新的 PEM 服务器证书目标。
        now（datetime | None）表示测试可注入的 UTC 当前时间。

    返回:
        x509.Certificate: 已签发并原子写入的服务器证书。

    副作用:
        只写出公开服务器证书；不会写出或传输根私钥、口令和服务器私钥。

    异常:
        EdgeSecurityError: CSR、根 CA、私钥、IP 或签发结果任一不符合策略时抛出。
    """

    addresses = _server_addresses(server_ipv4)
    try:
        csr = x509.load_pem_x509_csr(_read_bounded(csr_path, label="服务器 CSR"))
    except ValueError as exc:
        raise EdgeSecurityError("服务器 CSR 不是合法 PEM PKCS#10") from exc
    csr_public_key = csr.public_key()
    if (
        not csr.is_signature_valid
        or not isinstance(csr_public_key, rsa.RSAPublicKey)
        or csr_public_key.key_size != policy.server_rsa_bits
    ):
        raise EdgeSecurityError("服务器 CSR 签名、密钥类型或位数与策略不一致")
    current = _current_utc(now)
    root_certificate = _load_certificate(
        root_certificate_path,
        label="根 CA 证书",
    )
    _verify_root(policy, root_certificate, now=current)
    root_private_key = _load_root_private_key(
        root_private_key_path,
        passphrase=passphrase,
        expected_bits=policy.root_rsa_bits,
    )
    root_public_key = root_certificate.public_key()
    if not isinstance(root_public_key, rsa.RSAPublicKey):
        raise EdgeSecurityError("根 CA 公钥不是 RSA")
    if root_private_key.public_key().public_numbers() != root_public_key.public_numbers():
        raise EdgeSecurityError("根 CA 私钥与证书不匹配")
    server_not_valid_before = current - timedelta(minutes=5)
    server_not_valid_after = current + timedelta(days=policy.server_validity_days)
    if (
        server_not_valid_before < root_certificate.not_valid_before_utc
        or server_not_valid_after > root_certificate.not_valid_after_utc
    ):
        raise EdgeSecurityError("服务器证书有效期不得超出根 CA 有效期")
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, policy.server_common_name)])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(root_certificate.subject)
        .public_key(csr_public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(server_not_valid_before)
        .not_valid_after(server_not_valid_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(address) for address in addresses]),
            critical=False,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(csr_public_key),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(root_public_key),
            critical=False,
        )
        .sign(
            private_key=root_private_key,
            algorithm=_policy_signature_hash(policy),
        )
    )
    verify_server_certificate(
        policy,
        root_certificate=root_certificate,
        server_certificate=certificate,
        server_ipv4=server_ipv4,
        now=current,
    )
    _atomic_private_write(
        output_path,
        certificate.public_bytes(serialization.Encoding.PEM),
        mode=0o644,
    )
    return certificate


def verify_server_certificate(
    policy: PkiPolicy,
    *,
    root_certificate: x509.Certificate,
    server_certificate: x509.Certificate,
    server_ipv4: tuple[ipaddress.IPv4Address, ...],
    now: datetime | None = None,
) -> None:
    """验证服务器证书身份、完整 IP SAN 集合、用途、密钥和根签名。

    参数:
        policy（PkiPolicy）表示根与服务器身份、算法及密钥位数。
        root_certificate（x509.Certificate）表示信任锚。
        server_certificate（x509.Certificate）表示待验证叶证书。
        server_ipv4（tuple[ipaddress.IPv4Address, ...]）表示公共身份文档登记的全部外部调用 IPv4。
        now（datetime | None）表示整条验证链共用的带时区当前时间。

    异常:
        EdgeSecurityError: 任一有效期、身份、SAN、用途、密钥、签发者或签名条件不成立时抛出。
    """

    current = _current_utc(now)
    _verify_root(policy, root_certificate, now=current)
    _verify_certificate_validity(
        server_certificate,
        current=current,
        label="服务器证书",
    )
    if (
        server_certificate.not_valid_before_utc < root_certificate.not_valid_before_utc
        or server_certificate.not_valid_after_utc > root_certificate.not_valid_after_utc
    ):
        raise EdgeSecurityError("服务器证书有效期不得超出根 CA 有效期")
    public_key = server_certificate.public_key()
    _verify_extension_contract(
        server_certificate,
        expected={
            ExtensionOID.BASIC_CONSTRAINTS: True,
            ExtensionOID.KEY_USAGE: True,
            ExtensionOID.EXTENDED_KEY_USAGE: False,
            ExtensionOID.SUBJECT_ALTERNATIVE_NAME: False,
            ExtensionOID.SUBJECT_KEY_IDENTIFIER: False,
            ExtensionOID.AUTHORITY_KEY_IDENTIFIER: False,
        },
        label="服务器证书",
    )
    try:
        basic = server_certificate.extensions.get_extension_for_class(x509.BasicConstraints).value
        usage = server_certificate.extensions.get_extension_for_class(x509.KeyUsage).value
        extended = server_certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        san = server_certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        subject_key_identifier = server_certificate.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
        authority_key_identifier = server_certificate.extensions.get_extension_for_class(
            x509.AuthorityKeyIdentifier
        ).value
        root_subject_key_identifier = root_certificate.extensions.get_extension_for_class(
            x509.SubjectKeyIdentifier
        ).value
    except x509.ExtensionNotFound as exc:
        raise EdgeSecurityError("服务器证书缺少必需扩展") from exc
    signature_hash = _signature_hash_algorithm(server_certificate)
    expected_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, policy.server_common_name)])
    if (
        server_certificate.issuer != root_certificate.subject
        or server_certificate.subject != expected_subject
        or not isinstance(public_key, rsa.RSAPublicKey)
        or public_key.key_size != policy.server_rsa_bits
        or signature_hash.name != policy.signature_hash
        or basic.ca
        or basic.path_length is not None
        or not usage.digital_signature
        or usage.content_commitment
        or not usage.key_encipherment
        or usage.data_encipherment
        or usage.key_agreement
        or usage.key_cert_sign
        or usage.crl_sign
        or tuple(extended) != (ExtendedKeyUsageOID.SERVER_AUTH,)
        or len(san) != len(_server_addresses(server_ipv4))
        or set(san) != {x509.IPAddress(address) for address in _server_addresses(server_ipv4)}
        or subject_key_identifier.digest != x509.SubjectKeyIdentifier.from_public_key(public_key).digest
        or authority_key_identifier.key_identifier != root_subject_key_identifier.digest
        or authority_key_identifier.authority_cert_issuer is not None
        or authority_key_identifier.authority_cert_serial_number is not None
    ):
        raise EdgeSecurityError("服务器证书身份、SAN、用途、密钥或算法与策略不一致")
    root_public_key = root_certificate.public_key()
    if not isinstance(root_public_key, rsa.RSAPublicKey):
        raise EdgeSecurityError("根 CA 公钥不是 RSA")
    try:
        root_public_key.verify(
            server_certificate.signature,
            server_certificate.tbs_certificate_bytes,
            padding.PKCS1v15(),
            signature_hash,
        )
    except InvalidSignature as exc:
        raise EdgeSecurityError("服务器证书根签名验证失败") from exc


def certificate_sha256(certificate: x509.Certificate) -> str:
    """返回 X.509 证书 DER 的小写 SHA-256 指纹。

    参数:
        certificate（x509.Certificate）表示公开证书对象。

    返回:
        str: 64 个小写十六进制字符，不包含分隔符。
    """

    return certificate.fingerprint(hashes.SHA256()).hex()


def _parse_ipv4(value: str) -> ipaddress.IPv4Address:
    """解析规范单播 IPv4 CLI 参数。

    参数:
        value（str）表示命令行提供的服务器地址。

    返回:
        ipaddress.IPv4Address: 规范 IPv4 对象。

    异常:
        argparse.ArgumentTypeError: 文本不是规范 IPv4 时抛出。
    """

    try:
        return ipaddress.IPv4Address(parse_public_ipv4(value))
    except EdgePublicIdentityContractError as exc:
        raise argparse.ArgumentTypeError("必须提供规范单播 IPv4") from exc


def _server_addresses(
    value: tuple[ipaddress.IPv4Address, ...],
) -> tuple[ipaddress.IPv4Address, ...]:
    """验证并规范化 PKI 使用的完整公共身份集合。"""
    try:
        normalized = normalize_public_ipv4s(tuple(str(item) for item in value))
        return tuple(ipaddress.IPv4Address(item) for item in normalized)
    except EdgePublicIdentityContractError as exc:
        raise EdgeSecurityError("服务器证书 IP SAN 必须是非空、无重复的规范单播 IPv4 集合") from exc


def _read_server_identity(path: Path) -> tuple[ipaddress.IPv4Address, ...]:
    """读取 PKI 签发、验证与部署控制共用的版本化公共身份。

    参数:
        path（Path）表示受控传入的公共身份文档。

    返回:
        tuple[ipaddress.IPv4Address, ...]: 文档登记的完整规范外部调用 IPv4 集合。
    """

    try:
        raw = read_stable_bounded_file(
            path,
            maximum_bytes=DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING.max_bytes,
            label="TLS 公共身份文件",
            allow_empty=False,
        )
        document = parse_edge_public_identity_bytes(raw)
    except EdgePublicIdentityContractError as exc:
        raise EdgeSecurityError("TLS 公共身份文档不符合闭合合同") from exc
    return tuple(ipaddress.IPv4Address(item) for item in document.public_ipv4s)


def _write_server_identity(
    path: Path,
    public_ipv4: tuple[ipaddress.IPv4Address, ...],
) -> None:
    """按部署文件合同原子创建不包含监听地址或端口的公共身份文档。

    参数:
        path（Path）表示不得预先存在的身份文档目标。
        public_ipv4（tuple[ipaddress.IPv4Address, ...]）表示外部调用方实际使用的完整 IPv4 集合。
    """

    binding = DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING
    try:
        content = render_edge_public_identity(EdgePublicIdentityDocument(
            public_ipv4s=tuple(str(item) for item in _server_addresses(public_ipv4))))
    except EdgePublicIdentityContractError as exc:
        raise EdgeSecurityError("TLS 公共身份 IPv4 不符合部署合同") from exc
    _atomic_private_write(path, content, mode=binding.mode)


def main(argv: Sequence[str] | None = None) -> int:
    """执行公共身份写入、根 CA 创建、CSR 签发或证书链验证。

    参数:
        argv（Sequence[str] | None）表示测试可注入参数；为空时读取进程命令行。

    返回:
        int: 成功返回 ``0``；输入、密钥、证书或发布失败返回 ``2``。

    输出:
        证书动作输出公开 SHA-256 指纹，身份文档写入输出固定成功状态；
        不输出私钥、口令、CSR 正文或内部路径。
    """

    parser = OperationsArgumentParser(description="管理 lyraflock 离线私有 CA 与服务器证书")
    parser.add_argument(
        "--policy",
        type=Path,
        default=EDGE_RUNTIME_POLICY_PATH,
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    create = subparsers.add_parser("create-root")
    create.add_argument("--passphrase-file", type=Path, required=True)
    create.add_argument("--private-key", type=Path, required=True)
    create.add_argument("--certificate-pem", type=Path, required=True)
    create.add_argument("--certificate-der", type=Path, required=True)
    sign = subparsers.add_parser("sign-server-csr")
    sign.add_argument("--passphrase-file", type=Path, required=True)
    sign.add_argument("--root-private-key", type=Path, required=True)
    sign.add_argument("--root-certificate", type=Path, required=True)
    sign.add_argument("--csr", type=Path, required=True)
    sign.add_argument("--identity-file", type=Path, required=True)
    sign.add_argument("--output", type=Path, required=True)
    verify = subparsers.add_parser("verify-server")
    verify.add_argument("--root-certificate", type=Path, required=True)
    verify.add_argument("--server-certificate", type=Path, required=True)
    verify.add_argument("--server-private-key", type=Path, required=True)
    verify.add_argument("--identity-file", type=Path, required=True)
    identity = subparsers.add_parser("write-server-identity")
    identity.add_argument("--public-ipv4", type=_parse_ipv4, action="append", required=True)
    identity.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args(argv)
    try:
        policy = load_edge_runtime_policy(arguments.policy).pki
        if arguments.command == "create-root":
            certificate = create_root_ca(
                policy,
                passphrase=read_passphrase(arguments.passphrase_file),
                private_key_path=arguments.private_key,
                certificate_pem_path=arguments.certificate_pem,
                certificate_der_path=arguments.certificate_der,
            )
            label = "root"
        elif arguments.command == "sign-server-csr":
            server_ipv4 = _read_server_identity(arguments.identity_file)
            certificate = sign_server_csr(
                policy,
                csr_path=arguments.csr,
                root_certificate_path=arguments.root_certificate,
                root_private_key_path=arguments.root_private_key,
                passphrase=read_passphrase(arguments.passphrase_file),
                server_ipv4=server_ipv4,
                output_path=arguments.output,
            )
            label = "server"
        elif arguments.command == "verify-server":
            server_ipv4 = _read_server_identity(arguments.identity_file)
            root = _load_certificate(
                arguments.root_certificate,
                label="根 CA 证书",
            )
            certificate = _load_certificate(
                arguments.server_certificate,
                label="服务器证书",
            )
            verify_server_certificate(
                policy,
                root_certificate=root,
                server_certificate=certificate,
                server_ipv4=server_ipv4,
            )
            verify_server_private_key(
                policy,
                private_key_path=arguments.server_private_key,
                server_certificate=certificate,
            )
            label = "server"
        else:
            _write_server_identity(
                arguments.output,
                tuple(arguments.public_ipv4),
            )
            print("serverIdentity=created")
            return 0
    except (EdgeSecurityError, OSError, ValueError) as exc:
        if isinstance(exc, EdgeSecurityError):
            reason = str(exc)
        elif isinstance(exc, OSError):
            reason = "PKI 文件操作失败"
        else:
            reason = "PKI 输入校验失败"
        print(f"[失败] PKI 边界: {reason}", file=sys.stderr)
        return 2
    print(f"{label}CertificateSha256={certificate_sha256(certificate)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
