"""把角色镜像的正式 ``python -m`` 命令约束到现有 runtime module 合同。"""

from __future__ import annotations

from pathlib import Path

from agent_contracts.deployment.container import deployment_image_specs_by_role
from agent_contracts.deployment.runtime_modules import (
    RuntimeModuleContract,
    parse_runtime_module_contract_json,
    require_runtime_module,
)
from scripts.common.repository_outputs import read_required_repository_text_file


def load_deployment_runtime_module_contract(
    release_root: Path,
    image_role: str,
) -> RuntimeModuleContract:
    """从与待执行镜像相同的冻结 release 读取其模块授权合同。

    参数:
        release_root（Path）表示镜像构建输入所属的受控 release 根或当前候选源码根。
        image_role（str）表示 ``DeploymentImageSpec`` 登记的镜像职责。

    返回:
        RuntimeModuleContract: 同时约束 staging 和正式执行入口的现有 JSON 合同。

    异常:
        ValueError: release 根不是绝对路径、角色未知、没有模块合同或合同内容非法时抛出。
        OSError: release 文件无法安全读取时原样传播。
    """

    spec = deployment_image_specs_by_role().get(image_role)
    if not release_root.is_absolute() or spec is None or spec.runtime_module_contract is None:
        raise ValueError("冻结 release 根或镜像职责没有 runtime module 入口合同")
    text = read_required_repository_text_file(
        release_root,
        Path(spec.runtime_module_contract),
    )
    return parse_runtime_module_contract_json(text)


def authorized_python_module_args(
    release_root: Path,
    image_role: str,
    requested_module: str,
) -> tuple[str, str]:
    """生成 Docker Python 入口参数，并在形成命令前验证角色授权。

    package 请求只会规范为合同中已经登记的精确 ``package.__main__``；未知或跨角色模块不会进入
    ``runner.run`` 副作用边界。

    参数:
        release_root（Path）表示待执行镜像构建输入所属的冻结 release 根。
        image_role（str）表示镜像目录登记的执行职责。
        requested_module（str）表示调用方请求执行的 canonical Python 模块。

    返回:
        tuple[str, str]: 已授权的 ``-m`` 参数和合同中的精确入口模块。

    异常:
        ValueError: release 根、角色、合同或模块授权不符合约束时抛出。
        OSError: 冻结合同无法安全读取时原样传播。
    """

    contracts = _load_validated_runtime_module_contracts(release_root)
    contract = contracts.get(image_role)
    if contract is None:
        raise ValueError("镜像职责没有 runtime module 执行合同")
    return "-m", require_runtime_module(contract, requested_module)


def validated_runtime_module_contract(
    release_root: Path,
    image_role: str,
) -> RuntimeModuleContract:
    """返回当前版本且入口具有唯一角色归属的合同。

    参数:
        release_root（Path）表示包含发布身份和全部角色模块合同的绝对冻结 release 根。
        image_role（str）表示需要取得 staging 闭包的已登记镜像职责。

    返回:
        RuntimeModuleContract: 与其他角色版本一致，且入口具有唯一归属的指定角色合同。

    异常:
        ValueError: release 根、角色、合同版本或跨角色入口所有权不符合约束时抛出。
        OSError: 模块合同无法安全读取时原样传播。
    """

    contract = _load_validated_runtime_module_contracts(release_root).get(image_role)
    if contract is None:
        raise ValueError("镜像职责没有 runtime module staging 合同")
    return contract


def _load_validated_runtime_module_contracts(
    release_root: Path,
) -> dict[str, RuntimeModuleContract]:
    """读取全部登记 Python 角色合同并验证入口的唯一归属。"""

    contracts = {
        role: load_deployment_runtime_module_contract(release_root, role)
        for role, spec in deployment_image_specs_by_role().items()
        if spec.runtime_module_contract is not None
    }
    if not contracts:
        raise ValueError("冻结 release 没有 runtime module 合同")
    owners: dict[str, str] = {}
    for role, contract in contracts.items():
        for entry in contract.entry_modules:
            authorization_keys = (entry, entry.removesuffix(".__main__")) if entry.endswith(".__main__") else (entry,)
            for key in authorization_keys:
                previous = owners.setdefault(key, role)
                if previous != role:
                    raise ValueError("runtime module 入口必须由唯一镜像角色授权")
    return contracts


__all__ = [
    "authorized_python_module_args",
    "load_deployment_runtime_module_contract",
    "validated_runtime_module_contract",
]
