"""解析锁文件和来源说明中无凭据的 HTTPS 地址。"""

import re
from urllib.parse import SplitResult, urlsplit


def parse_https_source(url: str) -> SplitResult | None:
    """校验主机、凭据、端口和未编码的空白或控制字符。查询串与片段由各类来源自行约束。"""
    if re.search(r"[\s\x00-\x1f\x7f-\x9f]", url):
        return None
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or not hostname or port == 0 or parts.username is not None:
        return None
    return parts
