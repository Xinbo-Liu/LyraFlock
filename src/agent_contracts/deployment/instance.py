"""由规范部署根派生稳定实例身份；名称、业务配置和 release 不参与身份计算。"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Final

DEPLOYMENT_INSTANCE_LABEL: Final[str] = "lyraflock.deployment.instance_id"
DEPLOYMENT_INSTANCE_BINDING_SCHEMA: Final[str] = "lyraflockDeploymentInstanceBinding/v1"


@dataclass(frozen=True)
class DeploymentInstanceIdentity:
    """一个部署根对应的稳定宿主资源身份；移动根目录不属于升级操作。"""

    root: Path

    def __post_init__(self) -> None:
        """规范绝对根并拒绝依赖当前工作目录的隐式目标。"""

        if not self.root.is_absolute():
            raise ValueError("部署根必须是显式绝对路径")
        object.__setattr__(self, "root", self.root.resolve())

    @property
    def instance_id(self) -> str:
        """返回绑定规范路径、与 release 无关的固定实例引用。"""

        return hashlib.sha256(os.path.normcase(str(self.root)).encode("utf-8")).hexdigest()[:16]

    @property
    def acl_chain(self) -> str:
        """返回满足 iptables 名称长度约束的实例独占链。"""

        return f"LYRAFLOCK_I_{self.instance_id.upper()}"

    @property
    def acl_unit(self) -> str:
        """返回实例独占 ACL unit 名称。"""

        return f"lyraflock-{self.instance_id}-edge-acl.service"

    @property
    def gateway_unit(self) -> str:
        """返回实例独占网关 unit 名称。"""

        return f"lyraflock-{self.instance_id}-edge-gateway.service"
