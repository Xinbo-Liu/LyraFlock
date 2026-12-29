"""启动工作台 HTTP 服务，或读取并显示脱敏的运行配置。"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NotRequired, TextIO, TypedDict

from agent_contracts.observability.diagnostics import DIAGNOSTIC_REDACTED_TEXT
from app.settings.config import (
    ConfigInputKind,
    ConfigValueSource,
    Settings,
    config_input_kind,
    runtime_config_group_fields,
)
from app.settings.loader import load_runtime_settings_snapshot
from host_filesystem.path_safety import normalize_absolute_path

_APPLICATION_ROOT: Final[Path] = Path(__file__).resolve().parent


class ConfigDisplayEntry(TypedDict):
    """单个配置字段的展示值与来源。Secret 值使用统一占位符；仅 secret_file 来源附带已解析路径。"""

    source: str
    source_reference: NotRequired[str]
    value: object


type RuntimeConfigSummary = dict[str, dict[str, ConfigDisplayEntry]]


@dataclass(frozen=True)
class RuntimeConfig:
    """启动器交给配置展示和 Uvicorn 的不可变快照。

    settings、sources 和 source_references 来自同一次配置读取；引用只含路径，不含 Secret 正文。
    application_root 是显式冻结的绝对工作根，后续 factory 不再读取环境、Secret 或进程工作目录。
    """

    settings: Settings
    sources: Mapping[str, ConfigValueSource]
    application_root: Path
    source_references: Mapping[str, str]

    def __post_init__(self) -> None:
        """拒绝相对工作根，防止 factory 在稍后执行时重新依赖进程 CWD。"""

        object.__setattr__(
            self,
            "application_root",
            normalize_absolute_path(self.application_root, field_name="RuntimeConfig.application_root"),
        )


def load_runtime_config(
    env: Mapping[str, str] | None = None,
    *,
    application_root: Path | None = None,
) -> RuntimeConfig:
    """读取正式应用配置，包括部署时绑定的 Secret 文件引用。"""
    frozen_application_root = normalize_absolute_path(
        _APPLICATION_ROOT if application_root is None else application_root,
        field_name="application_root",
    )
    snapshot = load_runtime_settings_snapshot(env, application_root=frozen_application_root)
    return RuntimeConfig(
        settings=snapshot.settings,
        sources=snapshot.sources,
        application_root=frozen_application_root,
        source_references=snapshot.source_references,
    )


def describe_runtime_config(config: RuntimeConfig) -> RuntimeConfigSummary:
    """按字段元数据分组展示配置值与来源。

    Secret 值使用统一占位符；路径、URL、CIDR、引用和选项原样输出。Secret 文件来源另附已解析路径。
    展示前校验 Settings 的 Secret 字段与中央凭据规则一致，漂移时抛出 RuntimeError。
    """

    result: RuntimeConfigSummary = {}
    for group_name, field_names in runtime_config_group_fields().items():
        group: dict[str, ConfigDisplayEntry] = {}
        for field_name in field_names:
            if field_name not in config.sources:
                continue
            entry: ConfigDisplayEntry = {
                "source": config.sources[field_name],
                "value": _display_config_value(field_name, getattr(config.settings, field_name)),
            }
            source_reference = config.source_references.get(field_name)
            if source_reference is not None:
                entry["source_reference"] = source_reference
            group[field_name] = entry
        if group:
            result[group_name] = group
    return result




def _display_config_value(field_name: str, value: object) -> object:
    """按字段的 ConfigInputKind 隐藏 Secret，其他值原样返回；不根据字段名称猜测。"""

    if config_input_kind(field_name) is ConfigInputKind.SECRET_VALUE:
        return DIAGNOSTIC_REDACTED_TEXT
    return value


def build_parser() -> argparse.ArgumentParser:
    """声明配置展示选项。"""

    parser = argparse.ArgumentParser(description="启动通用智能体服务")
    parser.add_argument("--show-config", action="store_true", help="输出分组配置（仅隐藏 Secret），不启动服务")
    return parser


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    output: TextIO | None = None,
    error_output: TextIO | None = None,
) -> int:
    """启动唯一服务入口，或只显示经过脱敏的有效配置。"""
    stdout = sys.stdout if output is None else output
    stderr = sys.stderr if error_output is None else error_output
    args = build_parser().parse_args(argv)
    if args.show_config:
        try:
            config = load_runtime_config(env)
        except ValueError:
            print("[失败] 运行配置不完整或无效", file=stderr)
            return 2
        print(json.dumps(describe_runtime_config(config), ensure_ascii=False, indent=2, sort_keys=True), file=stdout)
        return 0
    from lyraflock_server.oci.web import main as serve

    return serve()


if __name__ == "__main__":
    raise SystemExit(main())
