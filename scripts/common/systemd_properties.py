"""读取宿主命令返回的具名属性，供安装、备份和维护入口共用。"""


def systemd_property_value(output: str, name: str) -> str | None:
    """仅接收一行指定属性。显式空值与宿主未返回属性分别表示。"""
    lines = output.splitlines()
    if len(lines) != 1:
        return None
    key, separator, value = lines[0].partition("=")
    return value if separator and key == name else None
