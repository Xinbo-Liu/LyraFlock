"""仅为离线资产准备补齐锁定 HTTPS 文件；不提供运行时网络客户端。"""

from __future__ import annotations

import hashlib
import os
import re
import time
import urllib.error
import urllib.request
from http.client import HTTPException, HTTPMessage
from pathlib import Path
from typing import IO, Literal

from scripts.assets.locked_inputs import AssetPreparationError
from scripts.common.source_urls import parse_https_source

__all__ = ["AssetDownloadError", "download_locked_file"]


class AssetDownloadError(AssetPreparationError):
    """下载来源、大小、截止或内容身份不满足准备请求。"""


class _LockedSourceRedirect(urllib.request.HTTPRedirectHandler):
    """仅允许初始锁定来源及 GitHub/Hugging Face 固定资产 CDN 的 HTTPS 跳转。"""

    max_redirections = 5

    def __init__(self, source_host: str) -> None:
        """由初始锁定主机确定整条跳转链的精确来源，不接纳响应提供的新授权。"""
        cdn_hosts = {
            "github.com": {"release-assets.githubusercontent.com"},
            "huggingface.co": {
                # 官方下载入口可能转到分区 CDN；仍只接受明确主机和锁定内容摘要。
                # https://huggingface.co/docs/hub/models-downloading
                "us.aws.cdn.hf.co",
                "us.gcp.cdn.hf.co",
                "cdn-lfs.huggingface.co",
                "cdn-lfs.hf.co",
                "cdn-lfs-us-1.hf.co",
                "cdn-lfs-eu-1.hf.co",
                "cas-bridge.xethub.hf.co",
            },
        }
        self.allowed_hosts = {source_host, *cdn_hosts.get(source_host, set())}

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        """跳转始终使用 HTTPS/443、无凭据及初始来源的精确主机集合。"""
        target = parse_https_source(newurl)
        if target is None or target.hostname not in self.allowed_hosts or target.port not in (None, 443):
            fp.close()
            raise AssetDownloadError("download_redirect_rejected")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_locked_file(
    url: str,
    destination: Path,
    *,
    digest: str,
    maximum_bytes: int,
    hash_algorithm: Literal["sha256", "sha512"] = "sha256",
) -> None:
    """流式写入调用方独占临时文件，校验成功前不发布到资产目录。

    参数:
        url（str）表示来自既有锁的无凭据 HTTPS 地址。
        destination（Path）表示必须不存在的临时文件。
        digest（str）表示现有锁中对应算法的小写十六进制摘要。
        hash_algorithm（Literal["sha256", "sha512"]）分别支持制品锁及 npm SRI 的摘要算法。
        maximum_bytes（int）表示锁定长度或调用方确定的资产类别上限。
    """
    parsed = parse_https_source(url)
    if (
        parsed is None
        or not parsed.hostname
        or parsed.port not in (None, 443)
        or parsed.fragment
        or maximum_bytes <= 0
        or hash_algorithm not in {"sha256", "sha512"}
        or re.fullmatch(rf"[0-9a-f]{{{64 if hash_algorithm == 'sha256' else 128}}}", digest) is None
    ):
        raise AssetDownloadError("download_source_invalid")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _LockedSourceRedirect(parsed.hostname))
    # 明确标识离线资产客户端，避免来源拒绝 urllib 的默认标识；内容资格仍由原摘要决定。
    opener.addheaders = [("User-Agent", "lyraflock-assets/1")]
    deadline = time.monotonic() + 300
    created = False
    complete = False
    try:
        with opener.open(url, timeout=30) as response:
            if response.status != 200:
                raise AssetDownloadError("download_http_error")
            length = response.headers.get("Content-Length")
            if length is not None and (not length.isdecimal() or int(length) > maximum_bytes):
                raise AssetDownloadError("download_size_exceeded")
            with destination.open("xb") as output:
                created = True
                hasher, total = hashlib.new(hash_algorithm), 0
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise AssetDownloadError("download_timeout")
                    if response.fp is None:
                        break
                    # 固定 CPython HTTPResponse 的底层 TLS socket；每次实际读取不得越过剩余预算。
                    response.fp.raw._sock.settimeout(min(30, remaining))
                    block = response.read1(min(1024 * 1024, maximum_bytes - total + 1))
                    if not block:
                        break
                    total += len(block)
                    if total > maximum_bytes:
                        raise AssetDownloadError("download_size_exceeded")
                    hasher.update(block)
                    output.write(block)
                remaining_length = getattr(response, "length", None)
                if remaining_length is not None and remaining_length > 0:
                    raise AssetDownloadError("download_failed")
                output.flush()
                os.fsync(output.fileno())
            if hasher.hexdigest() != digest:
                raise AssetDownloadError("download_hash_mismatch")
        if time.monotonic() >= deadline:
            raise AssetDownloadError("download_timeout")
        complete = True
    except urllib.error.HTTPError as error:
        error.close()
        raise AssetDownloadError("download_http_error") from error
    except (OSError, HTTPException) as error:
        raise AssetDownloadError("download_failed") from error
    finally:
        # 失败文件只属于本次调用；成功文件由准备入口发布或回收。
        if created and not complete:
            destination.unlink(missing_ok=True)
