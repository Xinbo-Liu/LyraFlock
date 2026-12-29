"""宿主 Python 版本要求与隔离环境。

``release/current.json`` 是 Python 版本值的唯一真源；版本管理器文件、项目工具配置、容器镜像和
宿主控制面都只能投影或校验该值。本模块核验当前发布身份 Schema 与精确三段 Python 版本，
不解释其余发布字段，也不保存默认版本。
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json

RELEASE_IDENTITY_PATH: Final[Path] = Path("release/current.json")
RELEASE_IDENTITY_SCHEMA: Final[str] = "lyraFlockReleaseIdentity/v2"
_EXACT_VERSION_PATTERN: Final[re.Pattern[str]] = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")


class PythonRuntimeContractError(ValueError):
    """表示发布身份的版本化 Python 要求非法或当前解释器与其漂移。"""


@dataclass(frozen=True, slots=True)
class PythonRuntimeVersion:
    """保存规范三段 Python 版本及其派生投影。

    属性:
        value（str）表示发布身份声明的规范三段版本。
        major（int）表示主版本号。
        minor（int）表示次版本号。
        patch（int）表示补丁版本号。
    """

    value: str
    major: int
    minor: int
    patch: int

    def require_current(self) -> PythonRuntimeVersion:
        """核对当前解释器与已解析的发布版本，返回确认后的版本要求。"""
        actual = current_python_runtime_version()
        if actual != self:
            raise PythonRuntimeContractError(f"当前 Python {actual.value} 与发布要求 {self.value} 不一致")
        return self

    @property
    def major_minor(self) -> str:
        """生成只接受主次版本的工具所需投影。

        返回:
            str: ``<major>.<minor>`` 形式的版本。
        """

        return f"{self.major}.{self.minor}"

    @property
    def ruff_target(self) -> str:
        """生成 Ruff 支持的目标版本名称。

        返回:
            str: ``py<major><minor>`` 形式的目标。
        """

        return f"py{self.major}{self.minor}"


@dataclass(frozen=True, slots=True)
class PythonRuntimeRequirementDocument:
    """绑定当前发布身份 Schema 与其 Python 运行时要求。

    属性:
        schema（str）表示当前发布身份的 Schema。
        requirement（PythonRuntimeVersion）表示该 Schema 声明的精确版本。
    """

    schema: str
    requirement: PythonRuntimeVersion


def parse_python_runtime_version(value: object) -> PythonRuntimeVersion:
    """解析发布身份使用的精确 Python 版本。

    参数:
        value（object）表示尚未信任的 JSON 字段。

    返回:
        PythonRuntimeVersion: 已验证的规范三段版本。

    异常:
        PythonRuntimeContractError: 字段不是规范三段版本时抛出。
    """

    if not isinstance(value, str) or _EXACT_VERSION_PATTERN.fullmatch(value) is None:
        raise PythonRuntimeContractError("Python 运行时版本必须是规范三段版本")
    major, minor, patch = (int(part) for part in value.split("."))
    return PythonRuntimeVersion(value=value, major=major, minor=minor, patch=patch)


def parse_python_runtime_requirement_document(document: object) -> PythonRuntimeRequirementDocument:
    """从已读取的当前发布身份投影精确 Python 要求。

    参数:
        document（object）表示读取方已经完成自身 I/O 与 JSON 校验的发布身份。

    返回:
        PythonRuntimeRequirementDocument: 当前 Schema 及其精确 Python 版本。

    异常:
        PythonRuntimeContractError: 结构、Schema 或 Python 版本语义不合法时抛出。
    """

    if not isinstance(document, dict):
        raise PythonRuntimeContractError("发布身份根必须是 object")
    schema = document.get("schema")
    toolchains = document.get("toolchain_versions")
    if not isinstance(toolchains, dict):
        raise PythonRuntimeContractError("发布身份缺少工具链版本")
    value = toolchains.get("python")
    if schema != RELEASE_IDENTITY_SCHEMA:
        raise PythonRuntimeContractError("发布身份 Schema 与当前合同不一致")
    return PythonRuntimeRequirementDocument(
        schema=schema,
        requirement=parse_python_runtime_version(value),
    )


def load_python_runtime_requirement_document(
    release_root: Path,
) -> PythonRuntimeRequirementDocument:
    """读取当前发布身份的精确 Python 要求。

    参数:
        release_root（Path）表示包含 ``release/current.json`` 的发布根。

    返回:
        PythonRuntimeRequirementDocument: 当前 Schema 及其精确 Python 版本。

    异常:
        OSError: 发布身份不可读取时原样传播。
        PythonRuntimeContractError: JSON、Schema 或 Python 版本语义不合法时抛出。
    """

    path = release_root / RELEASE_IDENTITY_PATH
    try:
        document = loads_strict_json(path.read_text(encoding="utf-8"))
    except StrictJsonError as exc:
        raise PythonRuntimeContractError(f"发布身份不是合法 JSON: {exc}") from exc
    return parse_python_runtime_requirement_document(document)


def load_python_runtime_requirement(
    release_root: Path,
) -> PythonRuntimeVersion:
    """读取对应发布身份声明的精确 Python 运行时要求。

    参数:
        release_root（Path）表示包含 ``release/current.json`` 的发布根。

    返回:
        PythonRuntimeVersion: 对应发布身份的精确 Python 版本。

    异常:
        OSError: 发布身份不可读取时原样传播。
        PythonRuntimeContractError: JSON、Schema 或 Python 版本语义不合法时抛出。
    """

    return load_python_runtime_requirement_document(release_root).requirement


def current_python_runtime_version() -> PythonRuntimeVersion:
    """读取当前解释器的精确版本。

    返回:
        PythonRuntimeVersion: 当前进程的主、次、补丁版本。
    """

    value = ".".join(str(part) for part in sys.version_info[:3])
    return parse_python_runtime_version(value)


def require_current_python_runtime(release_root: Path) -> PythonRuntimeVersion:
    """要求当前解释器精确匹配 release 的 Python 真源。

    参数:
        release_root（Path）表示待执行 release 根。

    返回:
        PythonRuntimeVersion: 精确匹配时返回期望版本。

    异常:
        OSError: 发布身份不可读取时原样传播。
        PythonRuntimeContractError: 当前解释器与发布身份不一致时抛出。
    """

    return load_python_runtime_requirement(release_root).require_current()


def isolated_python_environment(
    *,
    import_root: Path | None = None,
    include_utf8_locale: bool = False,
) -> dict[str, str]:
    """生成宿主控制面 Python 子进程共享的完整隔离环境。

    参数:
        import_root（Path | None）表示唯一允许加入 ``PYTHONPATH`` 的已验证 release 根。
        include_utf8_locale（bool）表示稳定人工入口是否还需要固定 C.UTF-8 locale。

    返回:
        dict[str, str]: 禁止用户 site、隐式路径和字节码写入的环境；可选加入导入根与固定 locale。
    """

    environment = {
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONSAFEPATH": "1",
        "PYTHONUTF8": "1",
    }
    if import_root is not None:
        environment["PYTHONPATH"] = import_root.as_posix()
    if include_utf8_locale:
        environment.update({"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"})
    return environment


__all__ = [
    "PythonRuntimeContractError",
    "PythonRuntimeRequirementDocument",
    "PythonRuntimeVersion",
    "RELEASE_IDENTITY_PATH",
    "RELEASE_IDENTITY_SCHEMA",
    "current_python_runtime_version",
    "isolated_python_environment",
    "load_python_runtime_requirement",
    "load_python_runtime_requirement_document",
    "parse_python_runtime_requirement_document",
    "parse_python_runtime_version",
    "require_current_python_runtime",
]
