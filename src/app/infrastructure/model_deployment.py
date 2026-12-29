"""冻结模型的提供方设置与凭据文件路径，供部署登记和运行计划共用。"""

import posixpath
from dataclasses import dataclass, field
from pathlib import Path

from agent_contracts.runtime.credentials import UPSTREAM_CREDENTIAL_MAX_BYTES, SensitiveCredential
from app.filesystem.private_files import read_private_text
from host_filesystem.path_safety import normalize_absolute_path
from model_gateway.settings import ModelProviderRuntimeSettings


@dataclass(frozen=True, slots=True)
class ModelDeploymentBinding:
    """登记模型的提供方设置及凭据路径。按宿主或目标容器的路径语义规范文本，读取发生在运行时。"""

    settings: ModelProviderRuntimeSettings
    credential_file: str = ""
    container_path: bool = field(default=False, kw_only=True, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.settings, ModelProviderRuntimeSettings):
            raise TypeError("登记模型须为有效的提供方设置")
        if not self.credential_file:
            return
        if self.container_path:
            if not posixpath.isabs(self.credential_file) or any(c in self.credential_file for c in "\x00\r\n"):
                raise ValueError("模型凭据必须使用有效的容器绝对路径")
            path = posixpath.normpath(self.credential_file)
        else:
            path = str(normalize_absolute_path(self.credential_file, field_name="model_gateway_credential_file"))
        object.__setattr__(self, "credential_file", path)


def read_upstream_credential(
    credential_file: str,
    *,
    field_name: str,
) -> SensitiveCredential | None:
    """从运行计划授权的单个本地文件读取中立上游凭证。

    参数:
        credential_file（str）表示已冻结的可选绝对文件路径；空值表示该上游不用凭证。
        field_name（str）表示稳定配置字段名，只用于安全错误定位。

    返回:
        SensitiveCredential | None: 空路径或空私密文件返回 ``None``，否则返回不暴露内容的凭证对象。

    异常:
        ValueError: 路径、文件权限、owner/ACL、大小或凭证文本不符合私密文件合同时抛出。
    """

    if not isinstance(credential_file, str):
        raise ValueError(f"{field_name} 凭证文件路径类型非法")
    if not credential_file:
        return None
    try:
        raw_value = read_private_text(
            Path(credential_file),
            purpose=f"{field_name} 私密文件",
            allow_empty=True,
            max_bytes=UPSTREAM_CREDENTIAL_MAX_BYTES,
        )
        return SensitiveCredential(raw_value) if raw_value else None
    except ValueError as exc:
        raise ValueError(f"{field_name} 未通过私密文件校验") from exc
