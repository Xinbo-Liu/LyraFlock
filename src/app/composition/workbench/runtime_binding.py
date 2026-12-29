"""工作台 Web 进程可见的实例身份、网络端点和运行角色凭据。"""

from pathlib import Path
from typing import Annotated, Protocol

from pydantic import AfterValidator, ConfigDict, Field

from app.schemas.common import StrictSchema
from app.schemas.workbench import OcrLimits
from host_filesystem.path_safety import normalize_absolute_path
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1


def _secret_path(value: Path) -> Path:
    """职责凭据必须使用规范绝对路径，打开文件时再核对身份、权限与内容。"""
    if value != normalize_absolute_path(value, field_name="workbench_postgres_secret") or value.anchor == "//":
        raise ValueError("workbench_postgres_secret_path_invalid")
    return value


PostgresSecretPath = Annotated[Path, AfterValidator(_secret_path)]


class RuntimePostgresSecrets(StrictSchema):
    """声明工作台的四个运行角色。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    database_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    app_core: PostgresSecretPath
    wb_identity: PostgresSecretPath
    wb_upload: PostgresSecretPath
    wb_ocr: PostgresSecretPath


class WorkbenchRuntimeBinding(Protocol):
    """装配 HTTP 与存储所需的只读视图，由部署入口完成校验。"""

    @property
    def data_root(self) -> Path: ...

    @property
    def backup_key_file(self) -> Path: ...

    @property
    def storage_instance_id(self) -> str: ...

    @property
    def storage_generation(self) -> str: ...

    @property
    def application_postgres_secrets(self) -> RuntimePostgresSecrets: ...

    @property
    def knowledge_service_endpoints(self) -> KnowledgeServiceEndpointsV1 | None: ...

    @property
    def static_root(self) -> Path: ...

    @property
    def public_origin(self) -> str: ...

    @property
    def ocr_limits(self) -> OcrLimits: ...
