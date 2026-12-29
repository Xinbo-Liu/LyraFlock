"""读取受管模型投影，生成、核对和撤销绑定配置摘要与目录内容的发布证明。"""

import hashlib
import re
import stat
from pathlib import Path

from agent_contracts.deployment.runtime_layout import MODEL_GENERATION_FILENAME
from host_filesystem.durability import fsync_directory
from host_filesystem.file_identity import read_exact_regular_file_v1


def model_projection_generation(catalog: bytes, configuration_digest: str) -> dict[str, str]:
    """将已选择的冻结配置摘要与目录原始字节绑定，不包含可编辑的模型或策略字段。"""
    if not isinstance(configuration_digest, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", configuration_digest) is None:
        raise ValueError("model_projection_configuration_digest_invalid")
    return {"configuration_digest": configuration_digest,
            "catalog_digest": "sha256:" + hashlib.sha256(catalog).hexdigest()}


def model_projection_matches(document: object, catalog: bytes, configuration_digest: str) -> bool:
    """区分损坏的发布证明和格式有效但属于另一目录或配置代的证明。"""
    expected = model_projection_generation(catalog, configuration_digest)
    if (not isinstance(document, dict) or set(document) != set(expected)
            or any(not isinstance(value, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None
                   for value in document.values())):
        raise ValueError("model_projection_generation_invalid")
    return document == expected


def withdraw_model_projection(plugin_file: Path) -> None:
    """撤销当前绑定目录的发布证明并同步目录；目录尚未创建时保持不变。"""
    marker = plugin_file.with_name(MODEL_GENERATION_FILENAME)
    try:
        marker.lstat()
    except FileNotFoundError:
        if not marker.parent.exists():
            return
    else:
        read_model_projection(marker, maximum=32768)
        marker.unlink()
    fsync_directory(marker.parent)


def read_model_projection(path: Path, *, maximum: int) -> bytes:
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError("model_projection_path_invalid")
    for parent in path.parents:
        metadata = parent.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_mode & 0o022:
            raise ValueError("model_projection_parent_invalid")
    return read_exact_regular_file_v1(path, owner_uid=0, owner_gid=0, mode=0o444, maximum_bytes=maximum)
