"""lyraflock 部署 CLI 的进程入口、执行上下文与结果输出。

机器调用输出 canonical JSON；``lyfk`` 通过 ``--operator`` 选择人工路由和展示。
参数与命令登记由 ``deploy.cli_commands`` 提供，事务调用由 ``deploy.cli_handlers`` 负责。
"""

from __future__ import annotations

import io
import os
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

# 直接调用时从所选发布加载控制器、应用和工作台，普通包导入沿用调用方环境。
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    _bootstrap_root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_bootstrap_root / "src"), str(_bootstrap_root)]

from agent_contracts.deployment.container import (  # noqa: E402
    OPERATOR_CONTRACT_PROBE_ARGUMENT,
    OPERATOR_CONTRACT_PROBE_OUTPUT,
    OPERATOR_ENTRY_ARGUMENT,
)
from agent_contracts.deployment.release import (  # noqa: E402
    DEPLOYMENT_QUERY_EXTERNAL_COMMAND_TIMEOUT_SECONDS,
    DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS,
)
from agent_contracts.observability.task_authorization import is_task_authorization_measurement_v1  # noqa: E402
from deploy import cli_commands, cli_handlers  # noqa: E402
from deploy.cli_contract import (  # noqa: E402
    CliDocumentResult,
    CliExecutionContext,
    CliPrivilege,
    CliStreamResult,
    CliTimeoutClass,
    DeploymentCommandSpec,
    validate_document_result,
    validate_stream_event,
    validate_stream_result,
)
from deploy.cli_presentation import (  # noqa: E402
    HumanInteractionError,
    TerminalInteraction,
    render_human_document,
    render_human_stream_event,
    require_command_presenters,
    terminal_capabilities,
    write_canonical_json,
    write_progress,
)
from deploy.control_plane.contracts import DIAGNOSTICS_SCHEMA, DeploymentControlError, Diagnostic  # noqa: E402
from scripts.common.repository_layout import REPOSITORY_ROOT  # noqa: E402


def _write_document_result(
    result: CliDocumentResult,
    *,
    spec: DeploymentCommandSpec,
    operator_mode: bool,
    stream: Any,
    command_name: str = "lyfk",
) -> int:
    """按命令输出合同校验最终文档，写入结果流并返回合同规定的退出码。

    人工摘要使用当前实例命令名；机器入口和显式结构化输出使用 canonical JSON。渲染或写入失败
    转为 ``_FinalResultEmissionError``；下游关闭时静音结果通道，保留已形成文档的退出码。
    """

    try:
        document = validate_document_result(result, spec.output)
        exit_code = spec.output.exit_code(document)
        human_output = operator_mode and not result.structured_stdout
        rendered = render_human_document(result, command_name=command_name) if human_output else ""
        try:
            if human_output:
                stream.write(rendered)
                stream.flush()
            else:
                write_canonical_json(document, stream=stream)
                stream.flush()
        except BrokenPipeError:
            _silence_broken_pipe(stream)
    except Exception as exc:
        raise _FinalResultEmissionError("最终结果无法安全输出") from exc
    return exit_code


def _write_stream_result(
    result: CliStreamResult,
    *,
    spec: DeploymentCommandSpec,
    operator_mode: bool,
    stream: Any,
) -> int:
    """逐事件校验并输出，保留生产者异常与结果输出失败的区别。

    流身份、已取得事件的合同、渲染或写入失败转为 ``_FinalResultEmissionError``；生产者异常
    保留原身份交给控制面分类。自然结束或输出断管返回 0，操作者中断交给进程边界。
    退出时关闭已取得的事件迭代器；关闭失败不得覆盖正在传播的原始异常。
    """

    try:
        validate_stream_result(result, spec.output)
    except Exception as exc:
        raise _FinalResultEmissionError("最终事件流合同无法安全输出") from exc
    events = iter(result.events)
    routine: Counter[tuple[str, str]] = Counter()
    observed = 0
    failure: BaseException | None = None
    try:
        while True:
            try:
                event = next(events)
            except (StopIteration, DeploymentControlError) as end:
                ending: str | None = None
                if routine:
                    counts = "、".join(
                        f"{service}/{phase} {count} 条" for (service, phase), count in sorted(routine.items())
                    )
                    ending = (
                        f"成功核权 {routine.total()} / 已读取 {observed} 条（{counts}）。使用 --expand-success 展开。"
                    )
                elif operator_mode and not observed and isinstance(end, StopIteration):
                    ending = result.empty_message
                if ending:
                    try:
                        stream.write(ending + "\n")
                        stream.flush()
                    except BrokenPipeError:
                        _silence_broken_pipe(stream)
                    except Exception as output_error:
                        if isinstance(end, StopIteration):
                            raise _FinalResultEmissionError("最终汇总无法安全输出") from output_error
                if isinstance(end, DeploymentControlError):
                    raise
                return 0
            try:
                if operator_mode:
                    observed += 1
                    payload = event.get("event") if result.summarize_authorization else None
                    if (isinstance(payload, Mapping) and payload.get("level") == "info"
                            and payload.get("status") == "completed" and is_task_authorization_measurement_v1(payload)):
                        validate_stream_event(event, contract_id=result.event_contract_id)
                        context = payload["context"]
                        assert isinstance(context, Mapping)
                        routine[str(event["service"]), str(context["phase"])] += 1
                        continue
                    rendered = render_human_stream_event(result, event, stream=stream)
                else:
                    validate_stream_event(event, contract_id=result.event_contract_id)
                try:
                    if operator_mode:
                        stream.write(rendered + "\n")
                    else:
                        write_canonical_json(event, stream=stream)
                    stream.flush()
                except BrokenPipeError:
                    _silence_broken_pipe(stream)
                    return 0
            except Exception as exc:
                raise _FinalResultEmissionError("最终事件无法安全输出") from exc
    except BaseException as exc:
        failure = exc
        raise
    finally:
        try:
            close = getattr(events, "close", None)
            if callable(close):
                close()
        except Exception as cleanup_error:
            if failure is None or isinstance(failure, GeneratorExit):
                raise
            if isinstance(cleanup_error, DeploymentControlError):
                failure.__cause__ = cleanup_error


def _silence_broken_pipe(stream: Any) -> None:
    """关闭已断管通道的后续刷新路径，保留命令原有退出码。"""

    try:
        descriptor = stream.fileno()
    except (AttributeError, io.UnsupportedOperation):
        # 内存测试流没有操作系统句柄，也不会在进程退出时刷新真实管道。
        return
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), descriptor)


def _write_diagnostics(
    document: Mapping[str, object],
    *,
    operator_mode: bool,
    human_locations: Sequence[str] = (),
    command_name: str = "lyfk",
) -> None:
    """向 stderr 输出稳定诊断；诊断断管不改变失败退出码，真实定位位置仅供人工入口展示。"""

    human_context = {"locations": tuple(human_locations)} if human_locations else None
    result = CliDocumentResult(DIAGNOSTICS_SCHEMA, document, human_context)
    try:
        if operator_mode:
            sys.stderr.write(render_human_document(result, command_name=command_name))
        else:
            write_canonical_json(document, stream=sys.stderr)
        sys.stderr.flush()
    except BrokenPipeError:
        _silence_broken_pipe(sys.stderr)


def _unexpected_diagnostics(*, key: str, code: str = "UNEXPECTED_CONTROL_FAILURE") -> Mapping[str, object]:
    """构造不包含异常原文的稳定内部失败文档。"""

    return {
        "schema": DIAGNOSTICS_SCHEMA,
        "status": "failed",
        "issues": [
            {
                "code": code,
                "key": key,
                "reason": "部署控制面发生未归类失败",
                "remediation": "保留控制状态，修复未归类错误后从同一命令重试",
            }
        ],
    }


class _FinalResultEmissionError(RuntimeError):
    """标记 handler 已返回后发生的合同、展示或标准输出故障。"""


def _result_emission_diagnostics() -> Mapping[str, object]:
    """构造处理器返回后结果无法安全输出的稳定诊断。"""

    return {
        "schema": DIAGNOSTICS_SCHEMA,
        "status": "failed",
        "issues": [
            {
                "code": "RESULT_EMISSION_FAILED",
                "key": "output",
                "reason": "命令结果已形成，但最终结果无法安全输出",
                "remediation": "不要重复执行变更；修复结果输出后查询当前状态",
            }
        ],
    }


def _interaction_diagnostics() -> Mapping[str, object]:
    """构造最终结果形成前交互或展示失败的稳定诊断。"""

    return {
        "schema": DIAGNOSTICS_SCHEMA,
        "status": "failed",
        "issues": [
            {
                "code": "HUMAN_INTERACTION_FAILED",
                "key": "interaction",
                "reason": "命令无法按登记交互合同继续",
                "remediation": "命令未继续进入后续确认或变更步骤；先查询当前状态，修复交互或展示问题后重试同一命令",
            }
        ],
    }


def _require_interaction_capabilities(
    spec: DeploymentCommandSpec,
    interaction: TerminalInteraction,
) -> None:
    """在加载运行策略或调用 handler 前执行登记的终端能力要求。"""

    if interaction.operator_mode:
        require_command_presenters(spec)
    if spec.interaction.tty_required and not (interaction.stdin_tty and interaction.stderr_tty):
        raise DeploymentControlError(
            Diagnostic(
                "INTERACTIVE_TERMINAL_REQUIRED",
                "interaction",
                "该命令要求 stdin 与 stderr 同时连接交互终端",
                "在可见交互终端运行；自动化使用同职责的非交互 machine 流程",
            )
        )


def _execute_main(argv: Sequence[str] | None = None) -> int:
    """解析参数并执行登记处理器；未传参数时读取当前进程命令行。

    完整查询返回 0，证据部分可用返回 1，稳定控制错误返回 2，未归类内部错误返回 3。
    事件流中断返回 130，下游关闭日志流返回 0；文档与诊断断管保留原有退出码。
    """

    raw_arguments = tuple(sys.argv[1:] if argv is None else argv)
    requested_operator_mode = raw_arguments[:1] == (OPERATOR_ENTRY_ARGUMENT,)
    try:
        if raw_arguments == (
            OPERATOR_ENTRY_ARGUMENT,
            OPERATOR_CONTRACT_PROBE_ARGUMENT,
        ):
            cli_commands.build_operator_parser()
            sys.stdout.write(OPERATOR_CONTRACT_PROBE_OUTPUT + "\n")
            sys.stdout.flush()
            return 0
        args = cli_commands.parse_cli_arguments(raw_arguments)
    except DeploymentControlError as exc:
        from deploy.control_plane.diagnostics import diagnostics_document

        _write_diagnostics(diagnostics_document(exc), operator_mode=requested_operator_mode)
        return 2
    except RuntimeError:
        _write_diagnostics(
            _unexpected_diagnostics(key="command", code="COMMAND_REGISTRY_INVALID"),
            operator_mode=requested_operator_mode,
        )
        return 3
    spec = getattr(args, "command_spec", None)
    operator_mode = bool(getattr(args, "operator_mode", False))
    command_name = getattr(args, "operator_command_name", "lyfk")
    if not isinstance(spec, DeploymentCommandSpec):
        _write_diagnostics(
            _unexpected_diagnostics(key="command", code="COMMAND_REGISTRY_INVALID"),
            operator_mode=operator_mode,
            command_name=command_name,
        )
        return 2
    from deploy.control_plane.diagnostics import (
        diagnostics_document,
    )
    from deploy.control_plane.local_io import (
        SubprocessCommandRunner,
        require_linux_root_host,
        validate_control_python_runtime,
    )
    from deploy.control_plane.planning import deployment_host_control_environment, load_release_runtime_policy

    bound_root = getattr(args, "bound_deployment_root", None)
    if isinstance(bound_root, Path):
        from deploy.control_plane.instance import load_release_instance_binding
        from deploy.operator_control import require_bound_instance_target

        try:
            if spec.handler is not cli_handlers._handle_deployment_export:
                load_release_instance_binding(REPOSITORY_ROOT)
            require_bound_instance_target(args, bound_root=bound_root)
        except DeploymentControlError as exc:
            _write_diagnostics(diagnostics_document(exc), operator_mode=operator_mode, command_name=command_name)
            return 2
    capabilities = terminal_capabilities()
    interaction = TerminalInteraction(
        operator_mode=operator_mode,
        capabilities=capabilities,
        stdin=sys.stdin,
        stderr=sys.stderr,
        preview_contract_ids=spec.interaction.preview_contract_ids,
        may_prompt=spec.interaction.may_prompt,
        confirmation_prefix=spec.confirmation_prefix,
        command_name=command_name,
    )
    try:
        _require_interaction_capabilities(spec, interaction)
        validate_control_python_runtime(REPOSITORY_ROOT)
        if spec.execution.privilege is CliPrivilege.LINUX_ROOT or (
            spec.execution.privilege is CliPrivilege.DEPLOYED_LINUX_ROOT
            and (
                getattr(args, "runtime_root", None) is None
                or getattr(args, "profile", None) is not None
                or getattr(args, "deployment_root", None) is not None
                or bound_root is not None
            )
        ):
            require_linux_root_host()
        def command_runner() -> SubprocessCommandRunner:
            """按需核验宿主策略，纯文件查询不承担外部命令的环境前提。"""

            return SubprocessCommandRunner(
                control_environment=deployment_host_control_environment(load_release_runtime_policy(REPOSITORY_ROOT)),
                command_timeout_seconds=(
                    DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS
                    if spec.execution.timeout_class is CliTimeoutClass.EXTENDED
                    else DEPLOYMENT_QUERY_EXTERNAL_COMMAND_TIMEOUT_SECONDS
                ),
                progress_reporter=(write_progress if capabilities.stderr_tty else None),
            )

        result = spec.handler(
            args,
            CliExecutionContext(
                runner_factory=command_runner,
                interaction=interaction,
            ),
        )
        if isinstance(result, CliStreamResult):
            return _write_stream_result(
                result,
                spec=spec,
                operator_mode=operator_mode,
                stream=sys.stdout,
            )
        if not isinstance(result, CliDocumentResult):
            raise _FinalResultEmissionError("handler 未返回登记结果类型")
        return _write_document_result(
            result,
            spec=spec,
            operator_mode=operator_mode,
            stream=sys.stdout,
            command_name=command_name,
        )
    except DeploymentControlError as exc:
        diagnostics = exc
        if isinstance(exc.__cause__, DeploymentControlError) and all(
            item.code == "DOCKER_LOGS_CLEANUP_FAILED" for item in exc.__cause__.diagnostics
        ):
            diagnostics = DeploymentControlError(*exc.diagnostics, *exc.__cause__.diagnostics)
        _write_diagnostics(
            diagnostics_document(diagnostics),
            operator_mode=operator_mode,
            human_locations=exc.human_locations,
            command_name=command_name,
        )
        return 2
    except (KeyboardInterrupt, SystemExit) as exc:
        if isinstance(exc.__cause__, DeploymentControlError) and all(
            item.code == "DOCKER_LOGS_CLEANUP_FAILED" for item in exc.__cause__.diagnostics
        ):
            with suppress(Exception):
                _write_diagnostics(
                    diagnostics_document(exc.__cause__),
                    operator_mode=operator_mode,
                    command_name=command_name,
                )
        raise
    except HumanInteractionError:
        _write_diagnostics(
            _interaction_diagnostics(),
            operator_mode=operator_mode,
            command_name=command_name,
        )
        return 3
    except _FinalResultEmissionError:
        _write_diagnostics(
            _result_emission_diagnostics(),
            operator_mode=operator_mode,
            command_name=command_name,
        )
        return 3
    except Exception:
        _write_diagnostics(
            _unexpected_diagnostics(key=spec.name),
            operator_mode=operator_mode,
            command_name=command_name,
        )
        return 3


def main(argv: Sequence[str] | None = None) -> int:
    """在进程边界处理标准输出断管与操作者中断。"""

    try:
        try:
            return _execute_main(argv)
        except SystemExit:
            for stream in (sys.stdout, sys.stderr):
                try:
                    stream.flush()
                except BrokenPipeError:
                    _silence_broken_pipe(stream)
                except (OSError, ValueError):
                    pass
            raise
    except BrokenPipeError:
        _silence_broken_pipe(sys.stdout)
        return 0
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
