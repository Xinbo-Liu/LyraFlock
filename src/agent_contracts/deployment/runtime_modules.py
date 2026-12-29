"""定义角色镜像静态闭包与正式 ``python -m`` 入口的版本化合同。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, TypeGuard

from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json

RUNTIME_MODULE_CONTRACT_VERSION: Final[int] = 2
RUNTIME_SCRIPTS_DIRECTORY_MODE: Final[int] = 0o755
RUNTIME_SCRIPTS_FILE_MODE: Final[int] = 0o644
_MODULE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"scripts(?:\.[a-z_][a-z0-9_]*)+"
)


def is_canonical_runtime_module_name(value: object) -> TypeGuard[str]:
    """判断值是否为 runtime module 合同允许的规范 ``scripts.*`` 名称。

    参数:
        value（object）表示从运行模块合同或执行请求中取得的未信任模块引用。

    返回:
        TypeGuard[str]: 值为 ``scripts`` 下至少一层、且每层均为小写 snake_case 标识符时收窄为
            字符串并返回真。
    """

    return isinstance(value, str) and _MODULE_PATTERN.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class RuntimeModuleContract:
    """保存一个角色镜像的可执行入口，兼作静态源码闭包根。"""

    version: int
    entry_modules: tuple[str, ...]


def parse_runtime_module_contract_json(text: str) -> RuntimeModuleContract:
    """严格解析角色模块合同 JSON，不接受非标准常量或额外字段。

    参数:
        text（str）表示完整 UTF-8 解码后的 JSON 文本。

    返回:
        RuntimeModuleContract: 字段、版本和入口闭集均已验证的不可变合同。

    异常:
        ValueError: JSON、字段、版本或模块引用不符合闭合合同时抛出。
    """

    try:
        payload = loads_strict_json(text)
    except StrictJsonError as exc:
        raise ValueError(f"runtime module 合同不是合法 JSON: {exc}") from exc
    return parse_runtime_module_contract_document(payload)


def parse_runtime_module_contract_document(payload: object) -> RuntimeModuleContract:
    """从已解码对象严格构造角色模块合同。

    参数:
        payload（object）表示 JSON 解码产生的未信任对象。

    返回:
        RuntimeModuleContract: 字段、版本与入口均已闭合的不可变合同。

    异常:
        ValueError: 对象类型、字段闭集、版本或入口引用非法时抛出。
    """

    if not isinstance(payload, Mapping) or set(payload) != {"version", "entry_modules"}:
        raise ValueError("runtime module 合同字段闭集非法")
    version = payload["version"]
    if type(version) is not int or version != RUNTIME_MODULE_CONTRACT_VERSION:
        raise ValueError("runtime module 合同版本非法")
    entries = _parse_entry_modules(payload["entry_modules"])
    return RuntimeModuleContract(version=version, entry_modules=entries)


def _parse_entry_modules(value: object) -> tuple[str, ...]:
    """解析非空且无重复的规范入口模块数组。"""

    if not isinstance(value, list) or not value:
        raise ValueError("runtime module 入口必须是非空数组")
    modules: list[str] = []
    for raw_module in value:
        if not is_canonical_runtime_module_name(raw_module):
            raise ValueError("runtime module 入口引用非法")
        modules.append(raw_module)
    if len(modules) != len(set(modules)):
        raise ValueError("runtime module 入口不得重复")
    return tuple(modules)


def require_runtime_module(
    contract: RuntimeModuleContract,
    requested_module: str,
) -> str:
    """返回合同授权的精确模块入口，唯一允许 package 映射到其 ``.__main__``。

    参数:
        contract（RuntimeModuleContract）表示当前镜像可执行入口闭集。
        requested_module（str）表示正式控制面希望执行的 canonical 模块名。

    返回:
        str: 合同中的精确入口；package 请求会返回对应 ``.__main__`` 项。

    异常:
        ValueError: 合同版本非法、请求不是规范模块名或不属于入口闭集时抛出。
    """

    if contract.version != RUNTIME_MODULE_CONTRACT_VERSION:
        raise ValueError("runtime module 合同版本非法")
    if not is_canonical_runtime_module_name(requested_module):
        raise ValueError("runtime module 执行请求非法")
    if requested_module in contract.entry_modules:
        return requested_module
    package_entry = f"{requested_module}.__main__"
    if package_entry in contract.entry_modules:
        return package_entry
    raise ValueError("runtime module 未获角色入口合同授权")


__all__ = [
    "RUNTIME_MODULE_CONTRACT_VERSION",
    "RUNTIME_SCRIPTS_DIRECTORY_MODE",
    "RUNTIME_SCRIPTS_FILE_MODE",
    "RuntimeModuleContract",
    "is_canonical_runtime_module_name",
    "parse_runtime_module_contract_document",
    "parse_runtime_module_contract_json",
    "require_runtime_module",
]
