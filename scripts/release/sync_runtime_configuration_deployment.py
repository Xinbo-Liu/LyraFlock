"""从 Settings 生成标准库可读的部署默认值与现场配置披露投影。"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from typing import Literal, get_args, get_origin

from agent_contracts.deployment.configuration import (
    RUNTIME_CONFIGURATION_DEPLOYMENT_SCHEMA,
    parse_runtime_configuration_deployment,
)
from app.settings.config import (
    ConfigInputKind,
    Settings,
    config_environment_name,
    config_group,
    config_input_kind,
    config_is_local_path,
    runtime_deployment_environment_defaults,
)
from scripts.common.console import print_detail, print_fail, print_pass
from scripts.common.generated_documents import (
    RUNTIME_CONFIGURATION_DEPLOYMENT_PATH,
)
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.common.repository_outputs import (
    read_repository_text_file,
    write_repository_text_file,
)


def _deployment_export_field(field_name: str) -> dict[str, object]:
    """从字段语义和类型选择现场清单可解释的值形态，不读取配置值或凭据文件。"""
    annotation = Settings.model_fields[field_name].annotation
    input_kind = config_input_kind(field_name)
    local_path = config_is_local_path(field_name)
    field: dict[str, object] = {
        "field_name": field_name,
        "group": config_group(field_name).value,
        "input_kind": input_kind.value,
        "local_path": local_path,
        "value_kind": "omitted",
    }
    if input_kind is ConfigInputKind.SECRET_VALUE:
        return field
    if local_path:
        if annotation is str:
            field["value_kind"] = "path_reference"
    elif annotation is bool:
        field["value_kind"] = "boolean"
    elif annotation is int:
        field["value_kind"] = "integer"
    elif annotation is float:
        field["value_kind"] = "number"
    elif get_origin(annotation) is Literal:
        choices = get_args(annotation)
        if choices and all(type(value) in {str, int, bool} for value in choices):
            field["value_kind"] = "literal"
            field["allowed_values"] = list(choices)
    return field


def render_runtime_configuration_deployment() -> str:
    """生成部署默认值及只描述字段、不包含现场值的配置披露合同。

    返回:
        str: 以规范环境键索引的版本化 JSON；不透明文本和复合值只保留字段身份。
    """

    document = {
        "schema": RUNTIME_CONFIGURATION_DEPLOYMENT_SCHEMA,
        "operator_environment_defaults": dict(
            runtime_deployment_environment_defaults()
        ),
        "deployment_export_fields": {
            config_environment_name(field_name): _deployment_export_field(field_name)
            for field_name in Settings.model_fields
        },
    }
    parse_runtime_configuration_deployment(document)
    return (
        json.dumps(
            document,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        + "\n"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """写入或检查运行配置部署投影。

    参数:
        argv（Sequence[str] | None）表示可注入的命令行参数；为空时读取当前进程参数。

    返回:
        int: 写入成功或内容一致时返回 0，输入输出失败或发生漂移时返回 1。
    """

    parser = argparse.ArgumentParser(description="生成或检查部署配置默认值与现场清单字段投影")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    arguments = parser.parse_args(argv)
    rendered = render_runtime_configuration_deployment()
    try:
        if arguments.write:
            write_repository_text_file(
                REPOSITORY_ROOT,
                RUNTIME_CONFIGURATION_DEPLOYMENT_PATH,
                rendered,
            )
        else:
            current = read_repository_text_file(
                REPOSITORY_ROOT,
                RUNTIME_CONFIGURATION_DEPLOYMENT_PATH,
            )
    except (OSError, ValueError) as exc:
        print_fail("运行配置部署投影输入或输出")
        print_detail(str(exc))
        return 1
    if arguments.write:
        print_pass("运行配置部署投影已同步")
        return 0
    if current != rendered:
        print_fail("运行配置部署投影漂移")
        print_detail(RUNTIME_CONFIGURATION_DEPLOYMENT_PATH.as_posix())
        return 1
    print_pass("运行配置部署投影无漂移")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "RUNTIME_CONFIGURATION_DEPLOYMENT_SCHEMA",
    "render_runtime_configuration_deployment",
]
