"""静态链接的准入规则；只检查目标字面量，永不访问目标。"""

from urllib.parse import unquote, urlsplit


def static_link_target_allowed_v1(value: str) -> bool:
    """HTTP、HTTPS 必须有主机，mailto 必须有收件地址；拒绝控制字符及文件路径。"""
    try:
        decoded = unquote(value, errors="strict")
        if (not value or value != value.strip() or "\\" in value
                or any(ord(char) < 32 or ord(char) == 127 for char in decoded)):
            return False
        parts = urlsplit(value)
        if parts.scheme.casefold() in {"http", "https"}:
            return bool(parts.hostname) and parts.port != 0
        return parts.scheme.casefold() == "mailto" and bool(parts.path) and not parts.netloc
    except ValueError:
        return False
