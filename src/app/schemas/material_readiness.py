"""定义启动期冻结的真实集成材料准入与阻断原因，校验已登记材料域唯一。"""

from pydantic import ConfigDict, Field, field_validator, model_validator

from agent_contracts.runtime.materials import MaterialDomain as MaterialDomain
from app.schemas.common import StrictSchema, validate_safe_reference_text


class MaterialReadinessItem(StrictSchema):
    """一个当前真实集成域的最小运行准入项。

    字段:
        domain（MaterialDomain）表示材料所属领域。
        real_integration_allowed（bool）表示是否允许该领域的真实外部集成。
        block_reason_code（str | None）表示阻断状态的稳定内部原因码；放行状态必须为空。

    安全不变量:
        本对象记录操作员的显式准入决策，不证明外部服务可用；配置校验、资源启动与 readiness 探测分别
        证明当前部署能否实际调用。放行状态不能声明阻断原因，阻断状态必须声明原因。
    """

    model_config = ConfigDict(frozen=True)

    domain: MaterialDomain = Field(description="材料领域")
    real_integration_allowed: bool = Field(strict=True, description="操作员是否显式准入真实集成")
    block_reason_code: str | None = Field(default=None, max_length=256, description="阻断原因码")

    @field_validator("block_reason_code")
    @classmethod
    def _validate_block_reason_code(cls, value: str | None) -> str | None:
        """校验可选阻断原因码。

        参数:
            value（str | None）表示阻断状态使用的稳定内部原因码；放行状态传入 ``None``。

        返回:
            str | None: 通过安全引用校验的原因码，或保持 ``None``。
        """

        if value is None:
            return None
        return validate_safe_reference_text(value, "block_reason_code")

    @model_validator(mode="after")
    def _validate_gate_consistency(self) -> "MaterialReadinessItem":
        """校验显式准入与阻断原因一致。

        返回:
            MaterialReadinessItem: 通过材料准入一致性校验的清单项。

        异常:
            ValueError: 放行仍声明阻断原因或阻断缺少原因时抛出。
        """

        if self.real_integration_allowed:
            if self.block_reason_code is not None:
                raise ValueError("真实集成放行不得同时声明阻断原因")
        elif self.block_reason_code is None:
            raise ValueError("真实集成阻断必须声明原因码")
        return self


class MaterialReadinessRegistry(StrictSchema):
    """已登记真实集成域的不可变材料准入快照。

    字段:
        items（tuple[MaterialReadinessItem, ...]）表示各域唯一的准入项；实际集成要求的域未登记时由门禁阻断。
    """

    model_config = ConfigDict(frozen=True)

    items: tuple[MaterialReadinessItem, ...] = Field(description="已登记真实集成域准入项")

    @model_validator(mode="after")
    def _validate_unique_domains(self) -> "MaterialReadinessRegistry":
        """校验已登记材料域没有重复。

        返回:
            MaterialReadinessRegistry: 已登记域唯一的准入快照。

        异常:
            ValueError: 任一材料域重复登记时抛出。
        """

        domains = [item.domain for item in self.items]
        if len(domains) != len(set(domains)):
            raise ValueError("材料域不得重复登记")
        return self
