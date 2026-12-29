"""在一次性 backend 容器中验证叶证书有效期、私钥匹配和公共 IPv4 身份。"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from ipaddress import IPv4Address
from pathlib import Path
from typing import Final

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization

from agent_contracts.edge_public_identity import (
    EdgePublicIdentityContractError,
    normalize_public_ipv4s,
)
from agent_contracts.tls_material_status import TLS_MATERIAL_STATUS_SCHEMA

_MAX_MATERIAL_BYTES: Final[int] = 1024 * 1024


def _read_material(path: Path) -> bytes:
    """读取尺寸有界的容器内只读 TLS 材料。

    参数:
        path（Path）表示只读挂载到一次性容器的证书或私钥文件。

    返回:
        bytes: 非空且不超过材料上限的原始 PEM 字节。
    """

    payload = path.read_bytes()
    if not payload or len(payload) > _MAX_MATERIAL_BYTES:
        raise ValueError("TLS material size is invalid")
    return payload


def material_status(
    certificate_file: Path,
    private_key_file: Path,
    expected_ipv4s: tuple[str, ...],
) -> dict[str, object]:
    """验证叶证书有效期、密钥匹配和公共 IPv4 身份而不暴露材料。

    参数:
        certificate_file（Path）表示当前正式叶证书的容器内只读路径。
        private_key_file（Path）表示与叶证书配对的容器内只读私钥路径。
        expected_ipv4s（tuple[str, ...]）表示登记身份的完整集合，单身份也必须使用集合。

    返回:
        dict[str, object]: 仅含 Schema、生效、密钥、IP 身份匹配和剩余天数的脱敏文档。
    """

    certificate = x509.load_pem_x509_certificate(_read_material(certificate_file))
    private_key = serialization.load_pem_private_key(
        _read_material(private_key_file),
        password=None,
    )
    certificate_public = certificate.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    private_public = private_key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    now = datetime.now(UTC)
    effective = certificate.not_valid_before_utc <= now <= certificate.not_valid_after_utc
    remaining_seconds = (certificate.not_valid_after_utc - now).total_seconds()
    try:
        expected_addresses = normalize_public_ipv4s(expected_ipv4s)
    except EdgePublicIdentityContractError as exc:
        raise ValueError("TLS 公共身份不符合证书状态合同") from exc
    try:
        subject_alternative_names = certificate.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value
        identity_matches = (len(subject_alternative_names) == len(expected_addresses)
            and set(subject_alternative_names) == {x509.IPAddress(IPv4Address(item)) for item in expected_addresses})
    except x509.ExtensionNotFound:
        identity_matches = False
    return {
        "schema": TLS_MATERIAL_STATUS_SCHEMA,
        "effective": effective,
        "key_matches": certificate_public == private_public,
        "identity_matches": identity_matches,
        "days_remaining": max(0, int(remaining_seconds // 86400)),
    }


def build_parser() -> argparse.ArgumentParser:
    """构造只接受两个容器内材料路径和期望 IPv4 的参数解析器。

    返回:
        argparse.ArgumentParser: 要求叶证书和私钥文件的命令行解析器。
    """

    parser = argparse.ArgumentParser(description="验证 TLS 叶证书、私钥与公共 IPv4 身份")
    parser.add_argument("--certificate-file", type=Path, required=True)
    parser.add_argument("--private-key-file", type=Path, required=True)
    parser.add_argument("--expected-ipv4", action="append", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """输出规范脱敏 JSON；材料不可解析时返回稳定失败文档。

    参数:
        argv（Sequence[str] | None）表示调用方提供的参数序列；为空时读取进程参数。

    返回:
        int: 证书和私钥可验证时返回 0，材料读取或解析失败时返回 2。
    """

    args = build_parser().parse_args(argv)
    try:
        document = material_status(
            args.certificate_file,
            args.private_key_file,
            tuple(args.expected_ipv4),
        )
        exit_code = 0
    except (OSError, TypeError, UnsupportedAlgorithm, ValueError):
        document = {
            "schema": TLS_MATERIAL_STATUS_SCHEMA,
            "effective": False,
            "key_matches": False,
            "identity_matches": False,
            "days_remaining": 0,
        }
        exit_code = 2
    sys.stdout.write(
        json.dumps(
            document,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
