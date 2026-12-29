"""声明业务审计和受管制品的固定保留策略。"""

from __future__ import annotations

from agent_contracts.observability.audit import AUDIT_RETENTION_SECONDS
from app.settings.field_metadata import (
    RuntimeConfigGroup,
    config_field,
)
from app.settings.sections.model import ModelSettingsSection


class AuditSettingsSection(ModelSettingsSection):
    """向 Settings 追加无文件副作用的基础默认值及统一七天保留边界。"""

    audit_retention_seconds: int = config_field(
        RuntimeConfigGroup.AUDIT,
        default=AUDIT_RETENTION_SECONDS,
        ge=AUDIT_RETENTION_SECONDS,
        le=AUDIT_RETENTION_SECONDS,
        value_unit="秒",
        description="业务写操作脱敏审计固定保留 7 天",
    )

    managed_artifact_retention_days: int = config_field(
        RuntimeConfigGroup.AUDIT,
        default=7,
        ge=1,
        le=7,
        value_unit="天",
        description="运行时临时制品与 Recognition 自动验证报告的统一保留上限天数",
    )
