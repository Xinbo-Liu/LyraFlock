"""离线根 CA、生产 CSR 签发和 标准 TLS 证书语义测试。"""

from __future__ import annotations

import argparse
import ipaddress
import os
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtensionOID, NameOID

from app.filesystem.atomic_publish import (
    AtomicFilePublishCollisionError,
    AtomicFilePublishError,
    publish_file_no_replace,
)
from scripts.operations.edge_security import pki as edge_pki
from scripts.operations.edge_security.pki import (
    _atomic_private_write,
    _load_certificate,
    _load_root_private_key,
    _parse_ipv4,
    _policy_signature_hash,
    _read_bounded,
    certificate_sha256,
    create_root_ca,
    main,
    read_passphrase,
    sign_server_csr,
    verify_server_certificate,
    verify_server_private_key,
)
from scripts.operations.edge_security.runtime import (
    EdgeSecurityError,
    load_edge_runtime_policy,
)

ROOT = Path(__file__).resolve().parents[3]
POLICY = load_edge_runtime_policy(ROOT / "deploy/runtime-policy.json").pki
NOW = datetime(2026, 7, 27, 0, 0, tzinfo=UTC)
SERVER_IP = ipaddress.IPv4Address("192.0.2.52")


def test_multi_san_signing_requires_exact_identity_set(
    tmp_path: Path, root_ca_files: tuple[Path, Path, Path, bytes], server_csr_material: tuple[bytes, bytes],
) -> None:
    """同根签发多 SAN，缺失或新增身份均拒绝，端口不进入证书身份。"""
    root_key, root_pem, _, passphrase = root_ca_files
    addresses = (SERVER_IP, ipaddress.IPv4Address("192.0.2.53"))
    server = sign_server_csr(POLICY, csr_path=_write_server_csr(tmp_path, server_csr_material),
        root_certificate_path=root_pem, root_private_key_path=root_key, passphrase=passphrase,
        server_ipv4=addresses, output_path=tmp_path / "multi.crt", now=NOW)
    root = _load_certificate(root_pem, label="root")
    verify_server_certificate(POLICY, root_certificate=root, server_certificate=server,
                              server_ipv4=tuple(reversed(addresses)), now=NOW)
    for identities in ((SERVER_IP,), (*addresses, ipaddress.IPv4Address("192.0.2.54"))):
        with pytest.raises(EdgeSecurityError):
            verify_server_certificate(POLICY, root_certificate=root, server_certificate=server,
                                      server_ipv4=identities, now=NOW)


def test_signature_hash_is_selected_from_policy() -> None:
    """受支持的签名哈希变更必须直接消费策略值，而不是继续使用固定 SHA-256。"""

    assert isinstance(
        _policy_signature_hash(replace(POLICY, signature_hash="sha384")),
        hashes.SHA384,
    )


def _create_root(tmp_path: Path) -> tuple[Path, Path, Path, bytes]:
    """创建测试独占的加密根私钥和双格式证书。

    参数:
        tmp_path（Path）表示 pytest 独占输出目录。

    返回:
        tuple[Path, Path, Path, bytes]: 私钥、PEM、DER 路径和口令。
    """

    passphrase = b"synthetic-test-passphrase-123456"
    key = tmp_path / "root.key.pem"
    pem = tmp_path / "root.crt.pem"
    der = tmp_path / "root.crt.der"
    create_root_ca(
        POLICY,
        passphrase=passphrase,
        private_key_path=key,
        certificate_pem_path=pem,
        certificate_der_path=der,
        now=NOW,
    )
    return key, pem, der, passphrase


@pytest.fixture(scope="module")
def root_ca_material(tmp_path_factory: pytest.TempPathFactory) -> tuple[bytes, bytes, bytes, bytes]:
    """本模块只生成一份供消费测试使用的真实根材料，仅共享不可变字节。

    发布故障、并发竞争与回滚测试仍直接调用 create_root_ca；共享准备的耗时归属于首次使用的 setup。
    目录不传给消费者，避免某例改写文件或链接后污染后续用例。
    """

    key, pem, der, passphrase = _create_root(tmp_path_factory.mktemp("root-ca-material"))
    return key.read_bytes(), pem.read_bytes(), der.read_bytes(), passphrase


@pytest.fixture(scope="module")
def reusable_root_private_key(
    root_ca_material: tuple[bytes, bytes, bytes, bytes],
) -> rsa.RSAPrivateKey:
    """复用已经由真实根生成路径产出的 RSA-4096 私钥，仅替代无关的重复素数搜索。"""

    key_bytes, _pem_bytes, _der_bytes, passphrase = root_ca_material
    key = serialization.load_pem_private_key(key_bytes, password=passphrase)
    assert isinstance(key, rsa.RSAPrivateKey)
    assert key.key_size == POLICY.root_rsa_bits
    return key


def _reuse_root_key_generation(
    monkeypatch: pytest.MonkeyPatch,
    key: rsa.RSAPrivateKey,
) -> None:
    """保留生成参数合同，但让非密钥生成职责测试复用已验证的真实测试密钥。"""

    def reuse(*, public_exponent: int, key_size: int) -> rsa.RSAPrivateKey:
        assert public_exponent == 65537
        assert key_size == POLICY.root_rsa_bits
        return key

    monkeypatch.setattr(rsa, "generate_private_key", reuse)


@pytest.fixture
def root_ca_files(
    tmp_path: Path, root_ca_material: tuple[bytes, bytes, bytes, bytes],
) -> tuple[Path, Path, Path, bytes]:
    """将共享根原件物化到本例独占文件，保留原写入权限和单链接身份。"""

    key, pem, der = tmp_path / "root.key.pem", tmp_path / "root.crt.pem", tmp_path / "root.crt.der"
    key_bytes, pem_bytes, der_bytes, passphrase = root_ca_material
    for path, content, mode in ((key, key_bytes, 0o600), (pem, pem_bytes, 0o644), (der, der_bytes, 0o644)):
        _atomic_private_write(path, content, mode=mode)
    return key, pem, der, passphrase


def _server_csr_material(bits: int) -> tuple[bytes, bytes]:
    """以指定强度真实生成测试私钥和已签名 CSR，不缓存负向输入或校验结果。"""

    key = rsa.generate_private_key(public_exponent=65537, key_size=bits)
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, POLICY.server_common_name)]))
        .sign(key, hashes.SHA256())
    )
    return (
        csr.public_bytes(serialization.Encoding.PEM),
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        ),
    )


@pytest.fixture(scope="module")
def server_csr_material() -> tuple[bytes, bytes]:
    """签发与验证用例共享同一原强度 CSR 字节，不共享输出路径或证书结果。"""

    return _server_csr_material(POLICY.server_rsa_bits)


def _write_server_csr(
    tmp_path: Path,
    material: tuple[bytes, bytes],
    *,
    private_key_path: Path | None = None,
) -> Path:
    """把真实 CSR 原件写到本例独占目录，按需写出对应私钥，不重做无关素数搜索。

    参数:
        tmp_path（Path）表示 pytest 独占输出目录。
        material（tuple[bytes, bytes]）表示同一密钥对应的已签名 CSR 和 PKCS8 原字节。
        private_key_path（Path | None）表示本例需要的私钥文件，其他用例不创建它。

    返回:
        Path: 本例独占的 PEM PKCS#10 CSR 路径。
    """

    csr_bytes, key_bytes = material
    if private_key_path is not None:
        _atomic_private_write(private_key_path, key_bytes, mode=0o600)
    path = tmp_path / "server.csr.pem"
    path.write_bytes(csr_bytes)
    return path


def test_root_ca_is_encrypted_self_signed_and_business_import_formats_match(
    root_ca_files: tuple[Path, Path, Path, bytes],
) -> None:
    """根私钥必须加密，PEM/DER 必须表示同一 RSA4096 SHA-256 CA。"""

    key_path, pem_path, der_path, passphrase = root_ca_files
    with pytest.raises((TypeError, ValueError)):
        serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    key = serialization.load_pem_private_key(
        key_path.read_bytes(),
        password=passphrase,
    )
    pem = x509.load_pem_x509_certificate(pem_path.read_bytes())
    der = x509.load_der_x509_certificate(der_path.read_bytes())

    assert isinstance(key, rsa.RSAPrivateKey)
    assert key.key_size == POLICY.root_rsa_bits
    assert pem == der
    assert pem.subject == pem.issuer
    assert len(certificate_sha256(pem)) == 64


def test_generated_certificates_are_verified_before_any_output_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    root_ca_files: tuple[Path, Path, Path, bytes],
    server_csr_material: tuple[bytes, bytes],
    reusable_root_private_key: rsa.RSAPrivateKey,
) -> None:
    """根或叶证书内存自检失败时不得留下看似可交付的输出文件。

    参数:
        tmp_path（Path）表示 pytest 独占 PKI 目录。
        monkeypatch（pytest.MonkeyPatch）表示在发布前注入验证失败。
    """

    failed_root_key = tmp_path / "failed-root.key.pem"
    failed_root_pem = tmp_path / "failed-root.crt.pem"
    failed_root_der = tmp_path / "failed-root.crt.der"
    _reuse_root_key_generation(monkeypatch, reusable_root_private_key)
    monkeypatch.setattr(
        edge_pki,
        "_verify_root",
        Mock(side_effect=EdgeSecurityError("synthetic root verification failure")),
    )
    with pytest.raises(EdgeSecurityError, match="synthetic root"):
        create_root_ca(
            POLICY,
            passphrase=b"synthetic-test-passphrase-123456",
            private_key_path=failed_root_key,
            certificate_pem_path=failed_root_pem,
            certificate_der_path=failed_root_der,
            now=NOW,
        )
    assert not any(path.exists() for path in (failed_root_key, failed_root_pem, failed_root_der))

    monkeypatch.undo()
    root_key, root_pem, _, passphrase = root_ca_files
    output = tmp_path / "failed-server.crt.pem"
    monkeypatch.setattr(
        edge_pki,
        "verify_server_certificate",
        Mock(side_effect=EdgeSecurityError("synthetic server verification failure")),
    )
    with pytest.raises(EdgeSecurityError, match="synthetic server"):
        sign_server_csr(
            POLICY,
            csr_path=_write_server_csr(tmp_path, server_csr_material),
            root_certificate_path=root_pem,
            root_private_key_path=root_key,
            passphrase=passphrase,
            server_ipv4=(SERVER_IP,),
            output_path=output,
            now=NOW,
        )
    assert not output.exists()


def test_server_certificate_has_only_expected_ip_san_and_server_auth(
    tmp_path: Path,
    root_ca_files: tuple[Path, Path, Path, bytes],
    server_csr_material: tuple[bytes, bytes],
) -> None:
    """签发结果必须绑定唯一 IP SAN、RSA3072、serverAuth 和根签名。"""

    root_key, root_pem, _, passphrase = root_ca_files
    csr = _write_server_csr(tmp_path, server_csr_material)
    output = tmp_path / "server.crt.pem"
    server = sign_server_csr(
        POLICY,
        csr_path=csr,
        root_certificate_path=root_pem,
        root_private_key_path=root_key,
        passphrase=passphrase,
        server_ipv4=(SERVER_IP,),
        output_path=output,
        now=NOW,
    )
    root = x509.load_pem_x509_certificate(root_pem.read_bytes())

    verify_server_certificate(
        POLICY,
        root_certificate=root,
        server_certificate=server,
        server_ipv4=(SERVER_IP,),
        now=NOW,
    )
    san = server.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.IPAddress) == [SERVER_IP]
    assert san.get_values_for_type(x509.DNSName) == []
    assert output.read_bytes() == server.public_bytes(serialization.Encoding.PEM)


def test_server_private_key_must_match_certificate_and_policy(
    tmp_path: Path,
    root_ca_files: tuple[Path, Path, Path, bytes],
    server_csr_material: tuple[bytes, bytes],
) -> None:
    """正式验证必须同时证明生产私钥与服务器证书公钥和策略位数一致。

    参数:
        tmp_path（Path）表示 pytest 独占 PKI 目录。
    """

    root_key, root_pem, _, passphrase = root_ca_files
    server_key = tmp_path / "server.key.pem"
    server = sign_server_csr(
        POLICY,
        csr_path=_write_server_csr(tmp_path, server_csr_material, private_key_path=server_key),
        root_certificate_path=root_pem,
        root_private_key_path=root_key,
        passphrase=passphrase,
        server_ipv4=(SERVER_IP,),
        output_path=tmp_path / "server.crt.pem",
        now=NOW,
    )
    verify_server_private_key(
        POLICY,
        private_key_path=server_key,
        server_certificate=server,
    )

    wrong_key = tmp_path / "wrong.key.pem"
    wrong_key.write_bytes(
        rsa.generate_private_key(public_exponent=65537, key_size=POLICY.server_rsa_bits).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    with pytest.raises(EdgeSecurityError, match="不匹配"):
        verify_server_private_key(
            POLICY,
            private_key_path=wrong_key,
            server_certificate=server,
        )


def test_server_certificate_rejects_extra_san_and_extension_contract_drift(
    tmp_path: Path,
    root_ca_files: tuple[Path, Path, Path, bytes],
    server_csr_material: tuple[bytes, bytes],
) -> None:
    """可信根签名不能掩盖额外 DNS SAN 或未登记 X.509 扩展。

    参数:
        tmp_path（Path）表示 pytest 独占 PKI 目录。
    """

    root_key_path, root_pem, _, passphrase = root_ca_files
    conforming = sign_server_csr(
        POLICY,
        csr_path=_write_server_csr(tmp_path, server_csr_material),
        root_certificate_path=root_pem,
        root_private_key_path=root_key_path,
        passphrase=passphrase,
        server_ipv4=(SERVER_IP,),
        output_path=tmp_path / "server.crt.pem",
        now=NOW,
    )
    root = x509.load_pem_x509_certificate(root_pem.read_bytes())
    root_key = serialization.load_pem_private_key(
        root_key_path.read_bytes(),
        password=passphrase,
    )
    assert isinstance(root_key, rsa.RSAPrivateKey)

    for added_extension in (
        x509.SubjectAlternativeName(
            [
                x509.IPAddress(SERVER_IP),
                x509.DNSName("unexpected.invalid"),
            ]
        ),
        x509.UnrecognizedExtension(
            x509.ObjectIdentifier("1.3.6.1.4.1.55555.1"),
            b"unexpected",
        ),
    ):
        builder = (
            x509.CertificateBuilder()
            .subject_name(conforming.subject)
            .issuer_name(conforming.issuer)
            .public_key(conforming.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(conforming.not_valid_before_utc)
            .not_valid_after(conforming.not_valid_after_utc)
        )
        for extension in conforming.extensions:
            if (
                isinstance(added_extension, x509.SubjectAlternativeName)
                and extension.oid == ExtensionOID.SUBJECT_ALTERNATIVE_NAME
            ):
                builder = builder.add_extension(added_extension, critical=extension.critical)
            else:
                builder = builder.add_extension(extension.value, critical=extension.critical)
        if isinstance(added_extension, x509.UnrecognizedExtension):
            builder = builder.add_extension(added_extension, critical=False)
        drifted = builder.sign(root_key, hashes.SHA256())

        with pytest.raises(EdgeSecurityError, match="扩展集合|身份"):
            verify_server_certificate(
                POLICY,
                root_certificate=root,
                server_certificate=drifted,
                server_ipv4=(SERVER_IP,),
                now=NOW,
            )


def test_pki_verification_rejects_not_yet_valid_and_expired_chain_members(
    tmp_path: Path,
    root_ca_files: tuple[Path, Path, Path, bytes],
    server_csr_material: tuple[bytes, bytes],
) -> None:
    """根或叶证书不在当前有效期内时，正式验证入口必须按实际失效成员拒绝。

    参数:
        tmp_path（Path）表示 pytest 独占 PKI 目录。
    """

    root_key, root_pem, _, passphrase = root_ca_files
    server = sign_server_csr(
        POLICY,
        csr_path=_write_server_csr(tmp_path, server_csr_material),
        root_certificate_path=root_pem,
        root_private_key_path=root_key,
        passphrase=passphrase,
        server_ipv4=(SERVER_IP,),
        output_path=tmp_path / "server.crt.pem",
        now=NOW,
    )
    root = x509.load_pem_x509_certificate(root_pem.read_bytes())

    with pytest.raises(EdgeSecurityError, match="根 CA 证书不在当前有效期内"):
        verify_server_certificate(
            POLICY,
            root_certificate=root,
            server_certificate=server,
            server_ipv4=(SERVER_IP,),
            now=NOW - timedelta(minutes=6),
        )
    with pytest.raises(EdgeSecurityError, match="服务器证书不在当前有效期内"):
        verify_server_certificate(
            POLICY,
            root_certificate=root,
            server_certificate=server,
            server_ipv4=(SERVER_IP,),
            now=NOW + timedelta(days=POLICY.server_validity_days, seconds=1),
        )
    with pytest.raises(EdgeSecurityError, match="根 CA 证书不在当前有效期内"):
        verify_server_certificate(
            POLICY,
            root_certificate=root,
            server_certificate=server,
            server_ipv4=(SERVER_IP,),
            now=NOW + timedelta(days=POLICY.root_validity_days, seconds=1),
        )
    with pytest.raises(EdgeSecurityError, match="时区"):
        verify_server_certificate(
            POLICY,
            root_certificate=root,
            server_certificate=server,
            server_ipv4=(SERVER_IP,),
            now=NOW.replace(tzinfo=None),
        )


def test_server_signing_refuses_lifetime_beyond_remaining_root_validity(
    tmp_path: Path,
    root_ca_files: tuple[Path, Path, Path, bytes],
    server_csr_material: tuple[bytes, bytes],
) -> None:
    """根 CA 剩余寿命不足完整服务器证书周期时，不得签发链外有效期。

    参数:
        tmp_path（Path）表示 pytest 独占 PKI 目录。
    """

    root_key, root_pem, _, passphrase = root_ca_files
    signing_time = NOW + timedelta(days=POLICY.root_validity_days - POLICY.server_validity_days + 1)

    with pytest.raises(EdgeSecurityError, match="不得超出根 CA 有效期"):
        sign_server_csr(
            POLICY,
            csr_path=_write_server_csr(tmp_path, server_csr_material),
            root_certificate_path=root_pem,
            root_private_key_path=root_key,
            passphrase=passphrase,
            server_ipv4=(SERVER_IP,),
            output_path=tmp_path / "out-of-chain-window.crt.pem",
            now=signing_time,
        )
    assert not (tmp_path / "out-of-chain-window.crt.pem").exists()


def test_pki_rejects_wrong_csr_size_ip_and_passphrase(
    tmp_path: Path,
    root_ca_files: tuple[Path, Path, Path, bytes],
    server_csr_material: tuple[bytes, bytes],
) -> None:
    """错误服务器密钥位数、本机 IP 和短口令不得产生证书。"""

    root_key, root_pem, _, passphrase = root_ca_files
    weak_csr = _write_server_csr(tmp_path, _server_csr_material(2048))
    with pytest.raises(EdgeSecurityError, match="CSR"):
        sign_server_csr(
            POLICY,
            csr_path=weak_csr,
            root_certificate_path=root_pem,
            root_private_key_path=root_key,
            passphrase=passphrase,
            server_ipv4=(SERVER_IP,),
            output_path=tmp_path / "weak.crt",
            now=NOW,
        )
    with pytest.raises(EdgeSecurityError, match="单播"):
        sign_server_csr(
            POLICY,
            csr_path=_write_server_csr(tmp_path, server_csr_material),
            root_certificate_path=root_pem,
            root_private_key_path=root_key,
            passphrase=passphrase,
            server_ipv4=(ipaddress.IPv4Address("127.0.0.1"),),
            output_path=tmp_path / "loopback.crt",
            now=NOW,
        )
    with pytest.raises(EdgeSecurityError, match="口令长度"):
        create_root_ca(
            POLICY,
            passphrase=b"short",
            private_key_path=tmp_path / "new.key",
            certificate_pem_path=tmp_path / "new.pem",
            certificate_der_path=tmp_path / "new.der",
            now=NOW,
        )


@pytest.mark.parametrize(
    "content",
    (
        b"short",
        b" leading-and-long-enough-passphrase",
        b"long-enough-passphrase-with-newline\n",
        b"\xff" * 32,
    ),
)
def test_passphrase_file_requires_strong_single_line_utf8(
    tmp_path: Path,
    content: bytes,
) -> None:
    """CA 口令文件必须是至少 24 字节且无首尾空白的 UTF-8 单行文本。

    参数:
        tmp_path（Path）表示 pytest 独占口令文件目录。
        content（bytes）表示带单一缺陷的口令文件内容。
    """

    path = tmp_path / "passphrase"
    path.write_bytes(content)
    with pytest.raises(EdgeSecurityError):
        read_passphrase(path)


def test_pki_bounded_inputs_and_ipv4_parser_fail_closed(tmp_path: Path) -> None:
    """缺失、空、过大 PKI 输入和非规范 IPv4 都必须在解析边界拒绝。

    参数:
        tmp_path（Path）表示 pytest 独占输入目录。
    """

    with pytest.raises(EdgeSecurityError, match="不可读取"):
        _read_bounded(tmp_path / "missing", label="测试输入")
    empty = tmp_path / "empty"
    empty.write_bytes(b"")
    with pytest.raises(EdgeSecurityError, match="为空"):
        _read_bounded(empty, label="测试输入")
    oversized = tmp_path / "oversized"
    oversized.write_bytes(b"x" * (64 * 1024 + 1))
    with pytest.raises(EdgeSecurityError, match="大小"):
        _read_bounded(oversized, label="测试输入")
    with pytest.raises(argparse.ArgumentTypeError):
        _parse_ipv4("not-an-ip")
    assert _parse_ipv4(str(SERVER_IP)) == SERVER_IP


def test_pki_bounded_reader_rejects_symbolic_and_hard_links(tmp_path: Path) -> None:
    """PKI 口令、密钥、CSR 和证书的共享读取入口不得接受链接身份。

    参数:
        tmp_path（Path）表示 pytest 独占输入目录。
    """

    source = tmp_path / "source"
    source.write_bytes(b"bounded PKI input")
    symbolic = tmp_path / "symbolic"
    try:
        symbolic.symlink_to(source)
    except OSError:
        pass
    else:
        with pytest.raises(EdgeSecurityError, match="单链接普通文件"):
            _read_bounded(symbolic, label="测试输入")

    hardlink = tmp_path / "hardlink"
    try:
        hardlink.hardlink_to(source)
    except OSError:
        pass
    else:
        with pytest.raises(EdgeSecurityError, match="单链接普通文件"):
            _read_bounded(source, label="测试输入")
        with pytest.raises(EdgeSecurityError, match="单链接普通文件"):
            _read_bounded(hardlink, label="测试输入")


def test_pki_bounded_reader_detects_opened_descriptor_identity_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """命名路径快照与打开描述符身份不同时，共享读取入口必须失败关闭。

    参数:
        tmp_path（Path）表示 pytest 独占输入目录。
        monkeypatch（pytest.MonkeyPatch）表示把打开描述符元数据替换为另一普通文件身份。
    """

    source = tmp_path / "source"
    replacement = tmp_path / "replacement"
    source.write_bytes(b"original PKI input")
    replacement.write_bytes(b"replaced PKI input")
    original_fstat = os.fstat

    def mismatched_fstat(descriptor: int) -> os.stat_result:
        """为已打开描述符返回另一普通文件的元数据。

        参数:
            descriptor（int）表示 PKI 读取入口已经打开的文件描述符。

        返回:
            os.stat_result: 与命名路径不同的普通文件元数据。
        """

        original_fstat(descriptor)
        return replacement.stat(follow_symlinks=False)

    monkeypatch.setattr(os, "fstat", mismatched_fstat)
    with pytest.raises(EdgeSecurityError, match="读取期间发生变化"):
        _read_bounded(source, label="测试输入")


def test_pki_cli_creates_signs_and_verifies_complete_public_chain(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    server_csr_material: tuple[bytes, bytes],
    reusable_root_private_key: rsa.RSAPrivateKey,
) -> None:
    """PKI CLI 四个动作必须共享策略，公共身份只写入受控机器文档。

    参数:
        tmp_path（Path）表示 pytest 独占 PKI 目录。
        capsys（pytest.CaptureFixture[str]）表示捕获脱敏 CLI 输出。
    """

    _reuse_root_key_generation(monkeypatch, reusable_root_private_key)
    passphrase = tmp_path / "passphrase"
    passphrase.write_bytes(b"cli-test-passphrase-1234567890")
    root_key = tmp_path / "root.key.pem"
    root_pem = tmp_path / "root.crt.pem"
    root_der = tmp_path / "root.crt.der"
    assert (
        main(
            [
                "--policy",
                str(ROOT / "deploy/runtime-policy.json"),
                "create-root",
                "--passphrase-file",
                str(passphrase),
                "--private-key",
                str(root_key),
                "--certificate-pem",
                str(root_pem),
                "--certificate-der",
                str(root_der),
            ]
        )
        == 0
    )
    server_key = tmp_path / "server.key.pem"
    csr = _write_server_csr(tmp_path, server_csr_material, private_key_path=server_key)
    server = tmp_path / "server.crt.pem"
    identity = tmp_path / "server.identity.json"
    assert (
        main(
            [
                "--policy",
                str(ROOT / "deploy/runtime-policy.json"),
                "write-server-identity",
                "--public-ipv4",
                str(SERVER_IP),
                "--output",
                str(identity),
            ]
        )
        == 0
    )
    assert (
        main(
            [
                "--policy",
                str(ROOT / "deploy/runtime-policy.json"),
                "sign-server-csr",
                "--passphrase-file",
                str(passphrase),
                "--root-private-key",
                str(root_key),
                "--root-certificate",
                str(root_der),
                "--csr",
                str(csr),
                "--identity-file",
                str(identity),
                "--output",
                str(server),
            ]
        )
        == 0
    )
    assert (
        main(
            [
                "--policy",
                str(ROOT / "deploy/runtime-policy.json"),
                "verify-server",
                "--root-certificate",
                str(root_pem),
                "--server-certificate",
                str(server),
                "--server-private-key",
                str(server_key),
                "--identity-file",
                str(identity),
            ]
        )
        == 0
    )
    output = capsys.readouterr()
    assert output.err == ""
    assert output.out.count("CertificateSha256=") == 3
    assert output.out.count("serverIdentity=created") == 1
    assert "cli-test-passphrase" not in output.out


@pytest.mark.parametrize("arguments", (
    ("private-pki",),
    ("write-server-identity", "--public-ipv4", "10.20.0.10", "--output", "/private-pki/output",
     "--unknown", "private-pki"),
    ("write-server-identity", "--public-ipv", "10.20.0.10", "--output", "/private-pki/output"),
))
def test_pki_cli_rejects_private_arguments_before_loading_policy(
    arguments: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """根命令与子命令共享无回显拒绝，缩写不能进入策略读取或密钥操作。"""

    reader = Mock(side_effect=AssertionError("非法参数不得读取PKI策略"))
    monkeypatch.setattr(edge_pki, "load_edge_runtime_policy", reader)
    with pytest.raises(SystemExit) as rejected:
        main(arguments)
    assert rejected.value.code == 2
    reader.assert_not_called()
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err
    assert "private-pki" not in output.err


@pytest.mark.parametrize(("failure", "reason"), (
    (EdgeSecurityError("证书策略不匹配", diagnostic_paths=("/private-pki/path",)), "证书策略不匹配"),
    (OSError(13, "denied", "/private-pki/path"), "PKI 文件操作失败"),
    (ValueError("private-pki"), "PKI 输入校验失败"),
))
def test_pki_cli_reports_failures_without_private_values(
    failure: Exception,
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """执行失败返回2并保留安全领域原因，不回显文件异常、输入值或独立定位字段。"""

    monkeypatch.setattr(edge_pki, "load_edge_runtime_policy", Mock(side_effect=failure))
    assert main(["write-server-identity", "--public-ipv4", "10.20.0.10", "--output", "/private-pki/output"]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert reason in output.err
    assert "private-pki" not in output.err


def test_pki_file_policy_and_key_error_boundaries_are_explicit(
    tmp_path: Path,
    root_ca_files: tuple[Path, Path, Path, bytes],
) -> None:
    """既有目标、缺失父目录、坏证书、错口令和策略漂移均不得发布文件。

    参数:
        tmp_path（Path）表示 pytest 独占 PKI 目录。
    """

    existing = tmp_path / "existing"
    existing.write_bytes(b"original")
    with pytest.raises(EdgeSecurityError, match="已存在"):
        _atomic_private_write(existing, b"replacement", mode=0o600)
    assert existing.read_bytes() == b"original"
    with pytest.raises(EdgeSecurityError, match="父目录"):
        _atomic_private_write(
            tmp_path / "missing-parent/output",
            b"content",
            mode=0o600,
        )
    invalid_certificate = tmp_path / "invalid.crt"
    invalid_certificate.write_bytes(b"not-a-certificate")
    with pytest.raises(EdgeSecurityError, match="X.509"):
        _load_certificate(invalid_certificate, label="测试证书")

    root_key, _, _, passphrase = root_ca_files
    with pytest.raises(EdgeSecurityError, match="解密"):
        _load_root_private_key(
            root_key,
            passphrase=b"wrong-passphrase-value-123456",
            expected_bits=POLICY.root_rsa_bits,
        )
    with pytest.raises(EdgeSecurityError, match="安全合同"):
        create_root_ca(
            replace(POLICY, root_rsa_bits=3072),
            passphrase=passphrase,
            private_key_path=tmp_path / "weak.key",
            certificate_pem_path=tmp_path / "weak.pem",
            certificate_der_path=tmp_path / "weak.der",
            now=NOW,
        )
    with pytest.raises(EdgeSecurityError, match="时区"):
        create_root_ca(
            POLICY,
            passphrase=passphrase,
            private_key_path=tmp_path / "naive.key",
            certificate_pem_path=tmp_path / "naive.pem",
            certificate_der_path=tmp_path / "naive.der",
            now=NOW.replace(tzinfo=None),
        )


def test_atomic_private_write_allows_exactly_one_concurrent_publisher(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两个同时到达提交点的发布者必须恰有一个成功且绝不覆盖先到正文。"""

    target = tmp_path / "exclusive-private-material"
    barrier = threading.Barrier(2)
    original_publish = publish_file_no_replace
    successes: list[bytes] = []
    failures: list[EdgeSecurityError] = []

    def synchronized_publish(source: Path, destination: Path) -> None:
        """让两个临时文件在同一不可覆盖提交窗口竞争。"""

        barrier.wait(timeout=5)
        original_publish(source, destination)

    def publish(content: bytes) -> None:
        """记录单个并发发布者的脱敏成功或稳定失败。"""

        try:
            _atomic_private_write(target, content, mode=0o600)
        except EdgeSecurityError as error:
            failures.append(error)
        else:
            successes.append(content)

    monkeypatch.setattr(edge_pki, "publish_file_no_replace", synchronized_publish)
    threads = (
        threading.Thread(target=publish, args=(b"generation-a",)),
        threading.Thread(target=publish, args=(b"generation-b",)),
    )
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads)
    assert len(successes) == 1
    assert len(failures) == 1
    assert "已存在" in str(failures[0])
    assert target.read_bytes() == successes[0]
    assert not tuple(tmp_path.glob(".*.tmp"))


def test_atomic_private_write_delegates_publish_and_preserves_permission_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PKI 写入须把完整内容与权限收紧后的临时文件交给唯一公共发布原语。"""

    target = tmp_path / "delegated-private-material"
    content = b"complete-protected-content"
    original_chmod = os.chmod
    original_publish = publish_file_no_replace
    chmod_calls: list[tuple[Path, int]] = []
    publish_calls: list[tuple[Path, Path, bytes]] = []

    def record_chmod(path: Path, mode: int) -> None:
        """记录 PKI 明确请求的最终权限，并保留真实平台行为。"""

        chmod_calls.append((path, mode))
        original_chmod(path, mode)

    def record_publish(source: Path, destination: Path) -> None:
        """在共享提交前记录已刷盘正文，再调用真实公共原语。"""

        publish_calls.append((source, destination, source.read_bytes()))
        original_publish(source, destination)

    monkeypatch.setattr(os, "chmod", record_chmod)
    monkeypatch.setattr(edge_pki, "publish_file_no_replace", record_publish)
    _atomic_private_write(target, content, mode=0o600)

    assert len(chmod_calls) == 1
    assert chmod_calls[0][0].parent == tmp_path
    assert chmod_calls[0][1] == 0o600
    assert len(publish_calls) == 1
    assert publish_calls[0][0] == chmod_calls[0][0]
    assert publish_calls[0][1:] == (target, content)
    assert target.read_bytes() == content
    assert not tuple(tmp_path.glob(".*.tmp"))


@pytest.mark.parametrize(
    ("publish_error", "expected_message"),
    [
        (AtomicFilePublishCollisionError("synthetic collision"), "已存在"),
        (AtomicFilePublishError("synthetic publish failure"), "无法原子发布"),
    ],
)
def test_atomic_private_write_maps_shared_publish_errors_and_cleans_temporary(
    publish_error: AtomicFilePublishError,
    expected_message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """共享原语的碰撞和一般失败须保持 PKI 业务分类，并清理未消费的临时文件。"""

    target = tmp_path / "failed-private-material"

    def reject_publish(_source: Path, _destination: Path) -> None:
        """在公共发布边界注入指定的结构化失败。"""

        raise publish_error

    monkeypatch.setattr(edge_pki, "publish_file_no_replace", reject_publish)
    with pytest.raises(EdgeSecurityError, match=expected_message):
        _atomic_private_write(target, b"protected-content", mode=0o600)

    assert not target.exists()
    assert not tuple(tmp_path.glob(".*.tmp"))


def test_root_ca_bundle_lock_rejects_concurrent_creator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reusable_root_private_key: rsa.RSAPrivateKey,
) -> None:
    """首个根 CA 创建者持有 bundle 所有权时，第二个创建者必须在生成材料前失败。"""

    passphrase = b"synthetic-test-passphrase-123456"
    key = tmp_path / "concurrent-root.key.pem"
    pem = tmp_path / "concurrent-root.crt.pem"
    der = tmp_path / "concurrent-root.crt.der"
    entered_generation = threading.Event()
    release_generation = threading.Event()
    original_current_utc = edge_pki._current_utc
    failures: list[BaseException] = []

    def blocked_current_utc(value: datetime | None) -> datetime:
        """在 bundle 锁已取得、真正密钥生成前冻结首个创建者。"""

        entered_generation.set()
        if not release_generation.wait(timeout=5):
            raise AssertionError("根 CA 并发测试未释放首个创建者")
        return original_current_utc(value)

    def create_first() -> None:
        """在线程中持有 bundle 锁并记录非预期失败。"""

        try:
            create_root_ca(
                POLICY,
                passphrase=passphrase,
                private_key_path=key,
                certificate_pem_path=pem,
                certificate_der_path=der,
                now=NOW,
            )
        except BaseException as error:
            failures.append(error)

    monkeypatch.setattr(edge_pki, "_current_utc", blocked_current_utc)
    _reuse_root_key_generation(monkeypatch, reusable_root_private_key)
    first = threading.Thread(target=create_first)
    first.start()
    assert entered_generation.wait(timeout=5)
    try:
        with pytest.raises(EdgeSecurityError, match="bundle"):
            create_root_ca(
                POLICY,
                passphrase=passphrase,
                private_key_path=key,
                certificate_pem_path=pem,
                certificate_der_path=der,
                now=NOW,
            )
    finally:
        release_generation.set()
        first.join(timeout=20)

    assert not first.is_alive()
    assert failures == []
    assert key.is_file() and pem.is_file() and der.is_file()
    assert not tuple(tmp_path.glob("*.root-ca-create.lock"))


def test_root_ca_bundle_retains_owned_prefix_when_later_publish_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reusable_root_private_key: rsa.RSAPrivateKey,
) -> None:
    """后续发布失败时须保留同代次前缀并阻断自动补齐，不能形成混合 bundle。"""

    passphrase = b"synthetic-test-passphrase-123456"
    key = tmp_path / "rollback-root.key.pem"
    pem = tmp_path / "rollback-root.crt.pem"
    der = tmp_path / "rollback-root.crt.der"
    original_write = edge_pki._atomic_private_write

    def fail_pem_publish(path: Path, content: bytes, *, mode: int) -> None:
        """真实发布私钥后，在 PEM 证书提交前注入稳定失败。"""

        if path == pem:
            raise EdgeSecurityError("injected PEM publication failure")
        original_write(path, content, mode=mode)

    monkeypatch.setattr(edge_pki, "_atomic_private_write", fail_pem_publish)
    _reuse_root_key_generation(monkeypatch, reusable_root_private_key)
    with pytest.raises(EdgeSecurityError, match="injected"):
        create_root_ca(
            POLICY,
            passphrase=passphrase,
            private_key_path=key,
            certificate_pem_path=pem,
            certificate_der_path=der,
            now=NOW,
        )

    assert key.is_file()
    assert not pem.exists()
    assert not der.exists()
    assert not tuple(tmp_path.glob("*.root-ca-create.lock"))
    with pytest.raises(EdgeSecurityError, match="已存在"):
        create_root_ca(
            POLICY,
            passphrase=passphrase,
            private_key_path=key,
            certificate_pem_path=pem,
            certificate_der_path=der,
            now=NOW,
        )
