"""读取工作台安装配置，将网络入口、独立数据根和运行依赖分别校验。"""

from ipaddress import ip_address
from pathlib import Path
from typing import Annotated, TypedDict

from pydantic import Field, field_validator, model_validator

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_INBOX_ROOT_PATH,
    WORKBENCH_PYTHON_ENVIRONMENT_ROOT_PATH,
    workbench_frontend_artifact_path_v1,
)
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from app.composition.workbench.application_resources import WorkbenchInstanceResources, WorkbenchPostgresSecrets
from app.infrastructure.json_files import load_strict_json_file
from app.schemas.common import StrictSchema, validate_safe_reference_text
from app.schemas.workbench import OcrLimits, require_https_origin
from host_filesystem.path_safety import has_redirect_path_component, normalize_absolute_path
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointsV1,
)

WORKBENCH_INSTALLATION_MAX_BYTES = 32 * 1024


class WorkbenchInstallation(StrictSchema):
    """保存环境特定值；账户与会话身份不由这些网络地址派生。"""

    repository_root: Path
    data_root: Path
    formal_environment_file: Path
    protected_instances_file: Path
    protected_instances_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    public_origin: str
    organization_context_ref: str
    listen_host: str = "127.0.0.1"
    listen_port: int = Field(default=8090, ge=1024, le=65535)
    evaluation_required: bool = False
    # 新实例明确写入 null 或完整资源，缺失的登记不能被解释为主动关闭。
    knowledge_instance_resources: dict[str, object] | None
    knowledge_root: Path | None = None
    knowledge_run_ref: str | None = None
    # 暂停后只保存原绑定的摘要。不能把现有对话和引用指向另一份资料。
    suspended_knowledge_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    application_instance_resources: WorkbenchInstanceResources
    application_postgres_secrets: WorkbenchPostgresSecrets
    storage_instance_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    storage_generation: str
    tls_certificate: Path | None = None
    tls_private_key: Path | None = None
    caddy_executable: Path | None = None
    https_listen_host: str | None = None
    https_listen_port: int | None = Field(default=None, ge=1024, le=65535)
    frontend_source_commit: str | None = None
    frontend_artifact_digest: str | None = None
    certificate_log_digests: tuple[Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")], ...] = ()
    ocr_limits: OcrLimits = Field(default_factory=OcrLimits)

    @field_validator("knowledge_instance_resources")
    @classmethod
    def instance_resources(cls, value: dict[str, object] | None) -> dict[str, object] | None:
        """知识实例资源必须完整提供；工作台候选不能隐式使用活动知识资源。"""
        return None if value is None else KnowledgeInstanceResourcesV1.from_object(value).to_json_object()

    @field_validator("tls_certificate", "tls_private_key", "caddy_executable", "knowledge_root")
    @classmethod
    def optional_absolute_path(cls, value: Path | None) -> Path | None:
        """可选证书、私钥和 Caddy 可执行文件只接受规范绝对路径。"""
        return None if value is None else cls.absolute_path(value)

    @field_validator("listen_host", "https_listen_host")
    @classmethod
    def listen_address(cls, value: str | None) -> str | None:
        """监听地址使用实际 IP，不把未经验证的文本插入服务配置。"""
        if value is not None:
            ip_address(value)
        return value

    @field_validator("repository_root", "data_root", "formal_environment_file",
                     "protected_instances_file")
    @classmethod
    def absolute_path(cls, value: Path) -> Path:
        """只接受一种绝对路径表示，不依赖解析进程对其他权限域的访问能力。"""
        canonical = normalize_absolute_path(value, field_name="installation_path")
        if value != canonical or value.anchor == "//":
            raise ValueError("安装路径必须为规范绝对路径")
        return value

    @field_validator("public_origin")
    @classmethod
    def https_origin(cls, value: str) -> str:
        """仅接受精确 HTTPS 来源。"""
        require_https_origin(value)
        return value

    @field_validator("organization_context_ref")
    @classmethod
    def organization_ref(cls, value: str) -> str:
        """显式选择内部知识空间使用的组织引用。"""
        return validate_safe_reference_text(value, "organization_context_ref")

    @model_validator(mode="after")
    def isolated_data(self) -> "WorkbenchInstallation":
        """源码、账户数据与知识数据具有不同写权限，三者不得相等或互相包含。"""
        if (self.data_root.is_relative_to(self.repository_root)
                or self.repository_root.is_relative_to(self.data_root)):
            raise ValueError("工作台数据根必须位于仓库外，且不得包含仓库")
        if self.knowledge_instance_resources is None:
            if self.knowledge_root is not None or self.knowledge_run_ref is not None or self.evaluation_required:
                raise ValueError("workbench_knowledge_binding_incomplete")
            return self
        if (self.knowledge_root is None or self.knowledge_run_ref is None
                or self.suspended_knowledge_digest is not None):
            raise ValueError("workbench_knowledge_binding_incomplete")
        require_uuidv7_v1(self.knowledge_run_ref, field_name="knowledge_run_ref")
        if (self.knowledge_root.is_relative_to(self.repository_root)
                or self.repository_root.is_relative_to(self.knowledge_root)
                or self.knowledge_root.is_relative_to(self.data_root)
                or self.data_root.is_relative_to(self.knowledge_root)):
            raise ValueError("知识服务目录必须与源码及工作台账户数据分别管理")
        return self

    @model_validator(mode="after")
    def frontend_artifact_identity(self) -> "WorkbenchInstallation":
        """候选安装输入可尚未绑定页面；运行记录的两项制品身份必须成对出现。"""
        if (self.frontend_source_commit is None) != (self.frontend_artifact_digest is None):
            raise ValueError("工作台前端提交和闭包摘要必须同时记录")
        if self.frontend_source_commit is not None:
            try:
                workbench_frontend_artifact_path_v1(
                    self.frontend_source_commit, self.frontend_artifact_digest or "",
                )
            except ValueError:
                raise ValueError("工作台前端制品身份无效") from None
        return self

    @model_validator(mode="after")
    def application_binding(self) -> "WorkbenchInstallation":
        """运行网络、文件根与所有Secret必须属于同一完整应用实例声明。"""
        import re
        resources = self.application_instance_resources
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", self.storage_generation) is None:
            raise ValueError("workbench_storage_generation_invalid")
        if self.data_root != resources.data_root or (
            self.listen_port, self.https_listen_port
        ) != (resources.listen_port, resources.https_listen_port):
            raise ValueError("workbench_application_resource_binding_mismatch")
        secrets = self.application_postgres_secrets.paths()
        if len(set(secrets)) != len(secrets) or any(not path.is_relative_to(resources.config_root) for path in secrets):
            raise ValueError("workbench_postgres_secret_scope_mismatch")
        if not self.formal_environment_file.is_relative_to(resources.config_root):
            raise ValueError("workbench_environment_scope_mismatch")
        if (self.knowledge_instance_resources is not None
                and self.knowledge_resources.network_plan.postgres_admin_port != resources.database_admin_port):
            raise ValueError("workbench_knowledge_admin_port_binding_mismatch")
        return self

    @property
    def installation_path(self) -> Path:
        """已核定实例的配置路径，不从全局工作台路径回退。"""
        return self.application_instance_resources.installation_path

    @property
    def knowledge_run_root(self) -> Path:
        """知识宿主目录只从一对安装值派生，不接受请求中的路径。"""
        if self.knowledge_root is None or self.knowledge_run_ref is None:
            raise ValueError("knowledge_not_configured")
        return self.knowledge_root / "runs" / self.knowledge_run_ref

    @property
    def knowledge_resources(self) -> KnowledgeInstanceResourcesV1:
        """读取安装器登记的实例副本；运行路径不从旧目录推断资源。"""
        if self.knowledge_instance_resources is None:
            raise ValueError("knowledge_not_configured")
        return KnowledgeInstanceResourcesV1.from_object(self.knowledge_instance_resources)

    @property
    def knowledge_candidate_path(self) -> Path:
        """准备、预览和安装共用当前代次的候选声明，不从共享目录读取旧规则。"""
        return Path(self.knowledge_resources.isolated_host_path(KNOWLEDGE_CANDIDATE_LOCK_PATH, self.knowledge_run_root))

    @property
    def python_environment_root(self) -> Path:
        """工作台依赖环境归属本次实例制品，候选准备不会覆盖正在使用的全局环境。"""
        return self.application_instance_resources.host_path(WORKBENCH_PYTHON_ENVIRONMENT_ROOT_PATH)

    @property
    def service_executables(self) -> dict[str, Path]:
        """返回安装声明中两个原生服务的执行路径。"""
        paths = {"backend": self.python_environment_root / "bin/python"}
        if self.caddy_executable is not None:
            paths["gateway"] = self.caddy_executable
        return paths

    @property
    def backup_key_file(self) -> Path:
        from agent_contracts.deployment.application_data import ApplicationDataLayout

        return ApplicationDataLayout.from_root(self.data_root).backup_key_file

    @property
    def knowledge_service_endpoints(self) -> KnowledgeServiceEndpointsV1 | None:
        """使用与知识安装核对后的资源声明连接所属实例。"""
        if self.knowledge_instance_resources is None:
            return None
        return KnowledgeServiceEndpointsV1.from_instance(self.knowledge_resources)

    @property
    def knowledge_inbox_root(self) -> Path:
        """导入交接使用既有知识实例的唯一 inbox。"""
        return Path(self.knowledge_resources.isolated_host_path(KNOWLEDGE_INBOX_ROOT_PATH, self.knowledge_run_root))

    @property
    def static_root(self) -> Path:
        """运行页面只读取受管安装记录绑定的不可变静态制品。"""
        if self.frontend_source_commit is None or self.frontend_artifact_digest is None:
            raise ValueError("workbench_frontend_installation_identity_required")
        return self.application_instance_resources.host_path(workbench_frontend_artifact_path_v1(
            self.frontend_source_commit, self.frontend_artifact_digest,
        )) / "site"


class _KnowledgeHost(TypedDict):
    approved_test_root: Path
    run_ref: str
    instance_resources: KnowledgeInstanceResourcesV1


def knowledge_host(installation: WorkbenchInstallation) -> _KnowledgeHost:
    """只向已启用知识库的宿主操作交付完整的路径绑定。"""
    if installation.knowledge_root is None or installation.knowledge_run_ref is None:
        raise ValueError("knowledge_not_configured")
    return {
        "approved_test_root": installation.knowledge_root,
        "run_ref": installation.knowledge_run_ref,
        "instance_resources": installation.knowledge_resources,
    }


def require_installation_paths_without_redirects(installation: WorkbenchInstallation) -> None:
    """安装预检逐项核对声明路径的现有组件；实际读写仍须核对各资源的可信身份。"""
    models = (installation, installation.application_instance_resources, installation.application_postgres_secrets)
    if any(
        isinstance(value := getattr(model, name), Path) and has_redirect_path_component(value)
        for model in models
        for name in type(model).model_fields
    ):
        raise ValueError("workbench_installation_path_redirected_or_unreadable")


def load_installation(path: Path, *, require_frontend_identity: bool = True) -> WorkbenchInstallation:
    """有界读取安装配置，运行时不扫描仓库或重建页面。"""
    installation = WorkbenchInstallation.model_validate(
        load_strict_json_file(path, max_bytes=WORKBENCH_INSTALLATION_MAX_BYTES),
    )
    if require_frontend_identity and (
        installation.frontend_source_commit is None or installation.frontend_artifact_digest is None
    ):
        raise ValueError("workbench_frontend_installation_identity_required")
    return installation


def installation_json(installation: WorkbenchInstallation) -> str:
    """写入内容须满足普通安装读取上限；保留历史不能被截断。"""
    content = installation.model_dump_json(indent=2) + "\n"
    if len(content.encode("utf-8")) > WORKBENCH_INSTALLATION_MAX_BYTES:
        raise ValueError("workbench_installation_exceeds_limit")
    return content


def load_bound_installation(path: Path, *, require_frontend_identity: bool = True) -> WorkbenchInstallation:
    """helper wrapper注入唯一root持有路径，内容中的实例路径必须与实际读取文件相同。"""
    from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
    installation = WorkbenchInstallation.model_validate_json(
        read_trusted_root_regular_v1(path, mode=0o644, maximum_bytes=65536)
    )
    if path != installation.installation_path:
        raise ValueError("workbench_installation_path_binding_mismatch")
    if require_frontend_identity:
        _ = installation.static_root
    return installation
