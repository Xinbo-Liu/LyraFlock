"""安全测试共用的合成 HTTP(S) URL 与假签名 JWT 样本。"""

from __future__ import annotations

import base64
import json


def synthetic_http_url(
    authority: str,
    path: str = "/",
    *,
    scheme: str = "http",
) -> str:
    """拼接测试用 HTTP(S) URL，保留传入的 authority 与 path。

    仅要求协议为 HTTP(S)、authority 非空，且 authority 与 path 不含空白；path 可以为空。
    本函数不解析地址或发起网络请求，调用方可传入合法地址或待验证的非法形态。
    """

    if scheme not in {"http", "https"}:
        raise ValueError("合成 URL 只允许 HTTP 或 HTTPS scheme")
    if not authority or any(character.isspace() for character in authority + path):
        raise ValueError("合成 URL authority 必须非空，authority 与 path 不得包含空白")
    return "".join((scheme, ":", "//", authority, path))


def synthetic_jwt() -> str:
    """生成带固定测试声明和假签名的 JWT 形态字符串。"""

    def encode(value: dict[str, str]) -> str:
        """把固定测试声明编码为不含填充符的 Base64URL JWT 段。"""

        serialized = json.dumps(value, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return base64.urlsafe_b64encode(serialized).decode("ascii").rstrip("=")

    header = encode({"alg": "HS256", "typ": "JWT"})
    payload = encode({"sub": "synthetic-test-subject"})
    signature = base64.urlsafe_b64encode(b"unit-test-signature").decode("ascii").rstrip("=")
    return ".".join((header, payload, signature))
