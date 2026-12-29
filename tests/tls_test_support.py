"""测试专用自签根 CA 材料构造器。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from functools import lru_cache

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


@lru_cache(maxsize=1)
def build_test_root_ca_pem() -> bytes:
    """返回当前测试进程共享、只含公开证书的有效 PEM 根 CA。

    返回:
        bytes: 使用临时 RSA 私钥自签、具备关键 CA/KeyUsage 扩展且有效 30 天的 PEM 证书。

    安全:
        临时私钥只存在于函数局部内存，不缓存、不返回也不写入文件。
    """

    return build_test_self_signed_certificate_pem()


@lru_cache(maxsize=4)
def build_test_self_signed_certificate_pem(
    *,
    ca: bool = True,
    expired: bool = False,
) -> bytes:
    """按指定 CA 与有效期语义返回测试专用自签 PEM 证书。

    参数:
        ca（bool）表示是否声明 ``BasicConstraints.ca`` 与 ``keyCertSign``。
        expired（bool）表示证书是否应在当前时间之前结束有效期。

    返回:
        bytes: 只用于正负向信任锚校验的自签 PEM 证书。

    安全:
        临时私钥只存在于函数局部内存，不缓存、不返回也不写入文件。
    """

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "LyraFlock Safe Upstream Test Root CA")]
    )
    now = datetime.now(UTC)
    not_valid_before = now - timedelta(days=3) if expired else now - timedelta(minutes=1)
    not_valid_after = now - timedelta(days=2) if expired else now + timedelta(days=30)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_valid_before)
        .not_valid_after(not_valid_after)
        .add_extension(
            x509.BasicConstraints(ca=ca, path_length=0 if ca else None),
            critical=True,
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=ca,
                crl_sign=ca,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(private_key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM)
