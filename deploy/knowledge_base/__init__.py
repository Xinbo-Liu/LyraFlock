"""知识库宿主部署材料及安装路径校验。"""

from pathlib import Path


class KnowledgeInstallationError(RuntimeError):
    """向操作者报告固定安装原因，原始命令输出保留在实例本机日志。"""


def installation_path(value: object) -> Path:
    """读取安装记录中的绝对实路径，拒绝控制字符、上级点段和符号链接重定向。"""
    if not isinstance(value, str) or any(ord(char) < 32 for char in value):
        raise KnowledgeInstallationError("installation_path_invalid")
    path = Path(value)
    if not path.is_absolute() or path.resolve() != path or ".." in path.parts:
        raise KnowledgeInstallationError("installation_path_invalid")
    return path
