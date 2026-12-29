"""宿主只读工具查询：静态目录不依赖业务环境，实例检查交给选定软件的登记入口。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from agent_contracts.deployment.release import DEPLOYMENT_QUERY_EXTERNAL_COMMAND_TIMEOUT_SECONDS
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.runtime.tool_documents import diff_catalogs, read_catalog_document
from agent_contracts.runtime.tool_management import TOOL_DESCRIPTION_SCHEMA, TOOL_STATUS_SCHEMA, TOOL_VALIDATION_SCHEMA
from deploy.bounded_subprocess import BoundedProcessExecutable, run_bounded_process
from deploy.control_plane.contracts import DeploymentControlError, Diagnostic
from scripts.common.stable_file_input import StableFileReader, consume_stable_regular_file


def _invalid(reference: str, reason: str, remediation: str) -> DeploymentControlError:
    """公开固定诊断，不回显损坏文件内容或子进程输出。"""
    return DeploymentControlError(Diagnostic("TOOL_MANAGEMENT_INVALID", reference, reason, remediation))


def read_catalog(path: Path) -> dict[str, Any]:
    """从稳定的有界普通文件核对版本、定义及摘要，不执行文件中的代码。"""
    def consume(reader: StableFileReader) -> dict[str, Any]:
        """读至 EOF 后校验目录文档，稳定性由文件边界复核。"""
        content = reader.read_all()
        return read_catalog_document(content.decode("utf-8"))

    try:
        return consume_stable_regular_file(path, max_bytes=2 * 1024 * 1024, allow_empty=False, consumer=consume)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise _invalid("catalog", "工具目录文件无效或无法读取",
                       "核对工具目录导出文件；标准包材料不完整时重新取得完整包") from exc


def describe_catalog(catalog: dict[str, Any], tool_ref: str) -> dict[str, Any]:
    """一个工具的描述与结果 Schema 均从同一生成目录获取。"""
    for tool in catalog["tools"]:
        if tool["tool_ref"] == tool_ref:
            return {
                "schema": TOOL_DESCRIPTION_SCHEMA,
                "definition_hash": catalog["definition_hash"],
                "tool": tool,
                "result_schema": catalog["result_schemas"][tool["result_contract"]],
            }
    raise _invalid("tool_ref", "指定工具不在当前软件目录中",
                   "查看当前软件的工具列表，使用其中的完整工具引用")


def compare_catalog_files(before: Path, after: Path) -> dict[str, Any]:
    """先校验两份导出文件，再作规范语义比较。"""
    return diff_catalogs(read_catalog(before), read_catalog(after))


def runtime_document(text: str, operation: str, returncode: int) -> dict[str, Any]:
    """传输层只接受登记入口的有版本回执；完整类型由运行侧生产者保证。"""
    expected = TOOL_STATUS_SCHEMA if operation == "status" else TOOL_VALIDATION_SCHEMA
    try:
        if len(text.encode("utf-8")) > 2 * 1024 * 1024:
            raise ValueError("result_too_large")
        value = loads_strict_json(text)
        if (
            not isinstance(value, dict)
            or value.get("schema") != expected
            or type(value.get("exit_code")) is not int
            or value["exit_code"] != returncode
            or returncode not in {0, 1, 2}
        ):
            raise ValueError("invalid_runtime_result")
        return value
    except (ValueError, TypeError) as exc:
        raise _invalid("runtime", "工具管理入口未返回有效回执",
                       "核对所选实例的管理入口；本地源码查询使用项目运行环境") from exc


def query_local(
    source_root: Path, operation: str, runtime_root: Path | None,
) -> dict[str, Any]:
    """以当前项目解释器有界执行生产编译器，不读取部署策略、初始化应用或访问上游。"""
    from deploy.control_plane.local_io import isolated_host_python_environment

    arguments = ["-B", "-m", "scripts.operations.runtime.tool_management", operation]
    if runtime_root is not None:
        arguments.extend(("--runtime-root", str(runtime_root.resolve())))
    environment = isolated_host_python_environment(import_root=source_root)
    if "LYRAFLOCK_AI_BUILD_COMMIT" in os.environ:
        # 非秘密的软件身份须与同一源码实例一致，隔离子进程仍不继承业务凭据。
        environment["LYRAFLOCK_AI_BUILD_COMMIT"] = os.environ["LYRAFLOCK_AI_BUILD_COMMIT"]
    if os.name == "nt" and "SYSTEMROOT" in os.environ:
        # Windows asyncio 的 Winsock provider 初始化要求系统目录，不继承其他业务环境。
        environment["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    try:
        result = run_bounded_process(
            BoundedProcessExecutable.CURRENT_PYTHON,
            arguments,
            cwd=source_root,
            env=environment,
            timeout_seconds=DEPLOYMENT_QUERY_EXTERNAL_COMMAND_TIMEOUT_SECONDS,
            maximum_stdout_bytes=2 * 1024 * 1024,
            maximum_stderr_bytes=2 * 1024 * 1024,
        )
        if result.timed_out or not result.capture_complete or result.stdout_truncated or result.stderr_truncated:
            raise ValueError("tool_management_capture_incomplete")
        stdout = result.stdout.decode("utf-8")
        result.stderr.decode("utf-8")
    except (OSError, ValueError) as exc:
        raise _invalid("runtime", "工具管理入口未返回有效回执",
                       "核对所选实例的管理入口；本地源码查询使用项目运行环境") from exc
    return runtime_document(stdout, operation, result.returncode)
