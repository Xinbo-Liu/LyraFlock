"""按职责读取应用 PostgreSQL 的安装结构、版本及 DDL 指纹。"""

from agent_contracts.deployment.postgres_roles import (
    ApplicationDeploymentKind,
    ApplicationPostgresDomain,
    application_domains,
)
from app.infrastructure.postgres.migration import PostgresSchemaBundle


def application_schema_bundle(domain: ApplicationPostgresDomain) -> PostgresSchemaBundle:
    """读取指定域的结构声明，各域由正式运行包提供。"""
    match domain:
        case "app_ops":
            from app.infrastructure.postgres import schema as ops
            return PostgresSchemaBundle(domain, ops.OPS_SCHEMA_VERSION, ops.OPS_SCHEMA_FINGERPRINT, ops.OPS_DDL)
        case "app_core":
            from app.infrastructure import app_schema as core
            return PostgresSchemaBundle(domain, core.POSTGRES_SCHEMA_VERSION, core.POSTGRES_SCHEMA_FINGERPRINT,
                                        core.POSTGRES_DDL)
        case "wb_identity":
            from business_workbench import accounts
            return PostgresSchemaBundle(domain, accounts._ACCOUNT_STORAGE_VERSION, accounts.SCHEMA_FINGERPRINT,
                                        accounts.POSTGRES_DDL)
        case "wb_upload":
            from business_workbench import uploads
            return PostgresSchemaBundle(domain, uploads._STORAGE_VERSION, uploads.SCHEMA_FINGERPRINT,
                                        uploads.POSTGRES_DDL)
        case "wb_ocr":
            from business_workbench.ocr import schema as ocr
            return PostgresSchemaBundle(domain, ocr.STORAGE_VERSION, ocr.SCHEMA_FINGERPRINT, ocr.POSTGRES_DDL)
    raise ValueError("应用数据库职责域非法")


def application_schema_bundles(deployment_kind: ApplicationDeploymentKind) -> tuple[PostgresSchemaBundle, ...]:
    """按部署职责装配各域，先安装记录实例和域版本的 app_ops。"""
    domains = application_domains(deployment_kind)
    ordered = sorted(domains, key=lambda domain: domain != "app_ops")
    return tuple(application_schema_bundle(domain) for domain in ordered)
