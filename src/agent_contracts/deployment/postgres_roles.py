"""应用 PostgreSQL 部署类型与职责闭集；规划、安装和绑定读取共用同一领域身份。"""

from typing import Literal

type ApplicationDeploymentKind = Literal["production", "workbench"]
type ApplicationPostgresDomain = Literal["app_ops", "app_core", "wb_identity", "wb_upload", "wb_ocr"]
type ApplicationPostgresPurpose = Literal["runtime", "read_only", "migration", "maintenance", "backup"]


def application_role_contracts(
    deployment_kind: ApplicationDeploymentKind,
) -> dict[str, tuple[ApplicationPostgresDomain, ApplicationPostgresPurpose]]:
    """按显式部署类型返回独立角色定义；未知类型不能回落到正式应用。"""
    if deployment_kind not in {"production", "workbench"}:
        raise ValueError("postgres_application_deployment_kind_invalid")
    contracts: dict[str, tuple[ApplicationPostgresDomain, ApplicationPostgresPurpose]] = {
        "app_core": ("app_core", "runtime"),
        "migration": ("app_ops", "migration"), "backup": ("app_ops", "backup"),
        "core_maintenance": ("app_core", "maintenance"), "core_reader": ("app_core", "read_only"),
    }
    contracts.update({"wb_identity": ("wb_identity", "runtime"), "wb_upload": ("wb_upload", "runtime"),
        "identity_reader": ("wb_identity", "read_only"), "upload_reader": ("wb_upload", "read_only"),
        "upload_maintenance": ("wb_upload", "maintenance"), "wb_ocr": ("wb_ocr", "runtime"),
        "ocr_reader": ("wb_ocr", "read_only"), "ocr_maintenance": ("wb_ocr", "maintenance")})
    return contracts


def application_runtime_domains(deployment_kind: ApplicationDeploymentKind) -> tuple[ApplicationPostgresDomain, ...]:
    """从同一角色声明取得运行业务域；全部安装域由 application_domains 提供。"""
    return tuple(domain for domain, purpose in application_role_contracts(deployment_kind).values()
                 if purpose == "runtime")


def application_domains(deployment_kind: ApplicationDeploymentKind) -> tuple[ApplicationPostgresDomain, ...]:
    """从各用途角色取得本类安装的全部域，同一域的多个角色只计一次。"""
    return tuple(dict.fromkeys(domain for domain, _ in application_role_contracts(deployment_kind).values()))
