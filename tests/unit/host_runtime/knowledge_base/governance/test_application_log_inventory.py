"""验证运行中容器的完整日志清单；正文、重复键和截断不能被元数据投影掩盖。"""

import hashlib
import io
import json
import logging
import subprocess
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.observability.diagnostics import project_exception_metadata_v1
from agent_contracts.observability.retained_streams import MAX_LOG_RECORD_BYTES, measure_retained_streams
from agent_contracts.release_identity import APPLICATION_VERSION
from app.application.conversation.knowledge_log_inventory import (
    validate_application_retained_logs_v1,
    verify_application_external_log_observation_v1,
)
from app.observability.logger import JsonRedactingFormatter
from app.schemas.response import ErrorCode
from knowledge_base.adapters.governance.application_lifecycle import ApplicationContainerIdentityV1
from knowledge_base.adapters.governance.application_log_inventory import read_application_log_inventory_v1
from runtime_control.docker import DockerExecutorFailure, PosixBoundedDockerExecutorV1


def _line(*, context: dict[str, object] | None = None) -> str:
    """构造仅记录会话引用的工作台输入日志。"""
    return (
        json.dumps(
            {
                "timestamp": "2026-09-08T06:51:24.000000+00:00",
                "level": "info",
                "logger": "app.observability.diagnostic",
                "message": "诊断事件",
                "event_name": "conversation.input",
                "trace_id": "trc_fixture",
                "operation_id": "spn_fixture",
                "status": "started",
                "context": {"conversation_id": "conversation_fixture"}
                if context is None
                else context,
            },
            ensure_ascii=False,
        )
        + "\n"
    )


def test_complete_stdout_and_stderr_are_bound_without_tail_or_since() -> None:
    """真实 Docker 端口 argv 只按 full ID 读取全流，两个流均进入摘要且各自计行。"""
    calls: list[tuple[str, ...]] = []
    stdout = _line()
    stderr = (
        json.dumps(
            {
                "timestamp": "2026-09-08T06:51:24+00:00",
                "level": "info",
                "logger": "uvicorn.error",
                "message": "Started server process [7]",
            }
        )
        + "\n"
    )

    def run(arguments: Sequence[str], timeout_seconds: int, check: bool) -> subprocess.CompletedProcess[str]:
        """记录原完整日志命令，返回包含实际两个流的封闭 fixture。"""
        calls.append(tuple(arguments))
        return subprocess.CompletedProcess(arguments, 0, stdout, stderr)

    docker = PosixBoundedDockerExecutorV1(docker_binary=Path("/usr/bin/docker"), command_runner=run)
    container = ApplicationContainerIdentityV1(
        "backend", "a" * 64, "sha256:" + "b" * 64, "sha256:" + "c" * 64, "running", 7, "local"
    )
    destination = io.BytesIO()
    result, sizes = read_application_log_inventory_v1(container, docker=docker, destination=destination)
    assert destination.getvalue() == (stderr + stdout).encode()
    assert sizes == {"stdout": len(stdout.encode()), "stderr": len(stderr.encode())}
    assert len(calls) == 2 and calls[0] == calls[1]
    assert calls[0][:3] == (str(Path("/usr/bin/docker")), "logs", "--until") and calls[0][-1] == "a" * 64
    assert result.record_count == 2
    assert result.byte_count == len((stdout + stderr).encode("utf-8"))
    moved = validate_application_retained_logs_v1(service_code="backend", stdout=stdout + stderr, stderr="")
    assert moved.content_digest != result.content_digest
    with pytest.raises(ValueError, match="not_running"):
        read_application_log_inventory_v1(
            replace(container, status="exited", process_id=0), docker=docker, destination=destination
        )
    assert len(calls) == 2

    def rotated(arguments: Sequence[str], timeout_seconds: int, check: bool) -> subprocess.CompletedProcess[str]:
        calls.append(tuple(arguments))
        return subprocess.CompletedProcess(arguments, 0, stdout, stderr if len(calls) == 3 else "")

    docker = PosixBoundedDockerExecutorV1(docker_binary=Path("/usr/bin/docker"), command_runner=rotated)
    with pytest.raises(DockerExecutorFailure, match="container_log_snapshot_changed"):
        read_application_log_inventory_v1(container, docker=docker, destination=io.BytesIO())


@pytest.mark.parametrize("mutate", ["body", "nested_message", "duplicate", "traceback", "partial", "plain"])
def test_unregistered_content_is_rejected_before_an_inventory_is_returned(mutate: str) -> None:
    """覆盖正文藏于 context、重复键、异常、未结束末行与自由输出六种实际残留。"""
    line = _line()
    if mutate in {"body", "nested_message"}:
        context: dict[str, object] = {"conversation_id": "conversation_fixture"}
        context["body" if mutate == "body" else "message"] = "private evidence text"
        line = _line(context=context)
    elif mutate == "duplicate":
        line = line.replace('"context":', '"context": {"body": "private evidence"}, "context":')
    elif mutate == "traceback":
        value = json.loads(line)
        value["exception"] = {"exception_type": "builtins.ValueError", "message": "private evidence", "traceback": ""}
        line = json.dumps(value) + "\n"
    elif mutate == "partial":
        line = line.rstrip("\n")
    else:
        line = "Traceback: private evidence text\n"
    with pytest.raises(ValueError):
        validate_application_retained_logs_v1(service_code="backend", stdout=line, stderr="")


def test_complete_stream_exceeds_four_mib_and_rejects_unregistered_last_record() -> None:
    """完整流可跨越 4 MiB，单条记录的上限包含换行，末行未登记时整份证据无效。"""
    line = _line()
    size = len(line.encode("utf-8"))
    # JSON 尾部空白也计入日志字节数与摘要。
    full_record = line[:-1] + " " * (MAX_LOG_RECORD_BYTES - size) + "\n"
    large = full_record + line
    expected = "sha256:" + hashlib.sha256(canonical_json_bytes_v1({"stderr": line, "stdout": large})).hexdigest()
    actual = validate_application_retained_logs_v1(service_code="backend", stdout=large, stderr=line)
    assert actual.content_digest == expected
    assert actual.record_count == 3 and actual.byte_count == MAX_LOG_RECORD_BYTES + 2 * size
    with pytest.raises(ValueError, match="application_log_record_incomplete_or_oversized"):
        validate_application_retained_logs_v1(service_code="backend", stdout=" " + full_record, stderr="")
    with pytest.raises(ValueError):
        validate_application_retained_logs_v1(service_code="backend", stdout=line + '{}\n', stderr="")
    raw = ('{"text":"汉字😀"}\r\n' + '\t\n').encode()
    assert measure_retained_streams(io.BytesIO(raw), len(raw), io.BytesIO(), 0).content_digest == (
        "sha256:" + hashlib.sha256(canonical_json_bytes_v1({"stderr": raw.decode(), "stdout": ""})).hexdigest()
    )


def test_actual_empty_log_is_observed_but_an_unknown_gateway_schema_is_not_inferred() -> None:
    """实际零字节是合法空清单；任何尚未登记 gateway 行都不能因 JSON 形状而通过。"""
    empty = validate_application_retained_logs_v1(service_code="gateway", stdout="", stderr="")
    assert empty.byte_count == empty.record_count == 0
    with pytest.raises(ValueError, match="gateway_log_schema_unregistered"):
        validate_application_retained_logs_v1(
            service_code="gateway",
            stdout=json.dumps({"level": "info", "ts": 1788850284.0, "msg": "unregistered gateway output"}) + "\n",
            stderr="",
        )


def test_single_gateway_site_emits_only_fixed_lifecycle_metadata() -> None:
    """核对工作台站点的 Caddy 启动日志，拒绝额外站点和日志正文。"""
    name = "srv0"
    base = {"level": "info", "ts": 1788850284.0}
    events = [
        {
            **base,
            "logger": "http.auto_https",
            "msg": "automatic HTTPS is completely disabled for server",
            "server_name": name,
        },
        {**base, "logger": "http.log", "msg": "server running", "name": name, "protocols": ["h1", "h2"]},
    ]
    for event in events:
        assert (
            validate_application_retained_logs_v1(
                service_code="gateway",
                stdout=json.dumps(event) + "\n",
                stderr="",
            ).record_count
            == 1
        )
        site_key = "server_name" if "server_name" in event else "name"
        for mutated in (
            {**event, site_key: "srv1"},
            {**event, site_key: "srv2"},
            {**event, "request": {"body": "private source text"}},
            {**event, "ts": 10**400},
        ):
            with pytest.raises(ValueError):
                validate_application_retained_logs_v1(
                    service_code="gateway",
                    stdout=json.dumps(mutated) + "\n",
                    stderr="",
                )


@pytest.mark.parametrize(
    "event",
    (
        "model.gateway.phase",
        "model.provider.request",
        "model.provider.response",
        "upstream.http.request",
        "upstream.http.response",
    ),
)
def test_current_diagnostic_metadata_is_preserved_but_extra_body_still_refuses(event: str) -> None:
    """当前模型和网络诊断与同一元数据合同一致；不为日志清理另抄字段表。"""
    value = json.loads(_line())
    value["event_name"] = event
    value["context"] = (
        {
            "method": "POST",
            "host": "example.test",
            "dns_candidates": ["127.0.0.1"],
            "selected_ip": "127.0.0.1",
            "body_bytes": 42,
        }
        if event.startswith("upstream.")
        else {"phase": "admission_wait", "duration_ms": 42, "model_config_ref": "model_fixture"}
        if event == "model.gateway.phase"
        else {"adapter_ref": "fixture", "input_characters": 42}
    )
    value["exception"] = {
        "exception_type": "builtins.TimeoutError",
        "message": "exception_details_withheld",
        "traceback": json.dumps({"diagnostic": "runtime_failure_location", "causes": []}),
    }
    validate_application_retained_logs_v1(service_code="backend", stdout=json.dumps(value) + "\n", stderr="")
    value["context"]["body"] = "synthetic private evidence"
    with pytest.raises(ValueError):
        validate_application_retained_logs_v1(service_code="backend", stdout=json.dumps(value) + "\n", stderr="")


def test_current_model_and_token_diagnostics_reject_retired_prompt_fields() -> None:
    """当前模型诊断不再接收已退役提示身份字段，任意正文仍阻断清理。"""
    model = json.loads(_line())
    model.update(event_name="model.generation.completed", status="success")
    model["context"] = {
        "span_id": "spn_fixture",
        "operation_kind": "model.generation",
        "attempt_count": 1,
        "material_state": "not_requested",
        "knowledge_state": "selected",
        "model_action": "answer",
        "model_role": "conversation_chat",
        "outcome_reason": "completed",
    }
    assert (
        validate_application_retained_logs_v1(
            service_code="backend",
            stdout=json.dumps(model) + "\n",
            stderr="",
        ).record_count
        == 1
    )
    for name, value in (
        ("prompt_digest", "a" * 64),
        ("prompt_version", "retired_prompt_v1"),
        ("prompt_resource", "retired/resource.json"),
    ):
        model["context"][name] = value
        with pytest.raises(ValueError):
            validate_application_retained_logs_v1(
                service_code="backend",
                stdout=json.dumps(model) + "\n",
                stderr="",
            )
        del model["context"][name]

    rejected = json.loads(_line())
    rejected.update(event_name="message.execution.completed", status="rejected", level="warning")
    rejected["context"] = {
        "span_id": "spn_fixture",
        "operation_kind": "message.execution",
        "failure_stage": "authentication",
        "failure_reason": "token_unavailable",
        "error_code": "AUTH_SESSION_EXPIRED",
    }
    assert (
        validate_application_retained_logs_v1(
            service_code="backend",
            stdout=json.dumps(rejected) + "\n",
            stderr="",
        ).record_count
        == 1
    )
    rejected["context"]["failure_reason"] = "private source text"
    with pytest.raises(ValueError):
        validate_application_retained_logs_v1(service_code="backend", stdout=json.dumps(rejected) + "\n", stderr="")


def test_rejected_citation_http_log_uses_registered_public_error_code() -> None:
    """撤权后的 403 引用日志可核验；任意错误文案及额外正文仍拒绝。"""

    value = json.loads(_line())
    value.update(
        event_name="http.server.request.completed",
        operation_id="spn_fixture",
        status="rejected",
    )
    value["context"] = {
        "application_version": APPLICATION_VERSION,
        "direction": "server",
        "duration_ms": 1,
        "error_code": ErrorCode.PERMISSION_DENIED.value,
        "failure_stage": "application",
        "http_method": "GET",
        "http_status": 403,
        "surface_class": "workbench",
        "request_body_complete": True,
        "request_bytes": 0,
        "response_body_complete": True,
        "response_bytes": 128,
        "response_media": "json",
        "span_id": "spn_fixture",
    }
    assert (
        validate_application_retained_logs_v1(
            service_code="backend",
            stdout=json.dumps(value) + "\n",
            stderr="",
        ).record_count
        == 1
    )

    value["context"].update(http_status=404, error_code=ErrorCode.CONVERSATION_NOT_FOUND.value)
    assert (
        validate_application_retained_logs_v1(
            service_code="backend",
            stdout=json.dumps(value) + "\n",
            stderr="",
        ).record_count
        == 1
    )
    for context in (
        {**value["context"], "error_code": "private_source_text"},
        {**value["context"], "request_body": "private source text"},
    ):
        with pytest.raises(ValueError, match="context_unregistered"):
            validate_application_retained_logs_v1(
                service_code="backend",
                stdout=json.dumps({**value, "context": context}) + "\n",
                stderr="",
            )


def test_knowledge_failure_only_accepts_safe_exception_and_conversation_ref() -> None:
    """知识问答失败的异常只能携带固定隐去标记与位置，不能回显资料。"""
    value = json.loads(_line())
    value.update(
        event_name="internal.failure", operation_id="knowledge_message_execution", status="failed", level="error"
    )
    value["context"] = {"conversation_ref": "conv_" + "a" * 32}
    value["exception"] = {
        "exception_type": "builtins.TimeoutError",
        "message": "exception_details_withheld",
        "traceback": "",
    }
    assert (
        validate_application_retained_logs_v1(
            service_code="backend",
            stdout=json.dumps(value) + "\n",
            stderr="",
        ).record_count
        == 1
    )
    value["context"]["conversation_ref"] = "private_source_text"
    with pytest.raises(ValueError, match="context_unregistered"):
        validate_application_retained_logs_v1(service_code="backend", stdout=json.dumps(value) + "\n", stderr="")
    value["context"]["conversation_ref"] = "conv_" + "a" * 32
    value["exception"]["message"] = "private source text"
    with pytest.raises(ValueError, match="exception_content_present"):
        validate_application_retained_logs_v1(service_code="backend", stdout=json.dumps(value) + "\n", stderr="")




@pytest.mark.parametrize(("source", "operation_id", "context"), (
    pytest.param("diagnostic", "spn_fixture", {"failure_stage": "unhandled"}, id="diagnostic"),
    pytest.param("server", "", {}, id="server"),
    pytest.param("internal", "safe_upstream.client.close",
                 {"component": "safe_upstream", "failure_stage": "client_close"}, id="client_close"),
    pytest.param("internal", "aiBusinessReadIdentityContext",
                 {"component": "safe_upstream", "failure_stage": "request_release"}, id="request_release"),
    pytest.param("internal", "minv_" + "a" * 32,
                 {"component": "safe_upstream", "failure_stage": "response_close"}, id="response_close"),
    pytest.param("internal", "minv_" + "a" * 32,
                 {"component": "model.provider", "failure_stage": "isolated_call_terminal"},
                 id="isolated_call_terminal"),
    pytest.param("internal", "minv_" + "a" * 32,
                 {"component": "model.provider", "failure_stage": "response_contract"}, id="response_contract"),
    pytest.param("internal", "storage.readiness.capacity", {"failure_stage": "capacity_inspection"},
                 id="capacity_inspection"),
    pytest.param("internal", "spn_fixture", {"failure_stage": "durable_terminal_read_after_cancellation"},
                 id="durable_terminal_read_after_cancellation"),
    pytest.param("internal", "owner_fixture", {"failure_stage": "work_lease_release_setup"},
                 id="work_lease_release_setup"),
    pytest.param("internal", "owner_fixture", {"failure_stage": "work_lease_release"}, id="work_lease_release"),
))
def test_formatted_unhandled_failure_remains_valid_for_retained_log_inventory(
    source: str, operation_id: str, context: dict[str, str],
) -> None:
    """真实 formatter 的安全异常可核验，补入正文或改写来源仍失败。"""
    try:
        raise RuntimeError("synthetic private evidence")
    except RuntimeError as error:
        record = logging.LogRecord(
            "uvicorn.error" if source == "server" else "app.observability.diagnostic",
            logging.ERROR,
            __file__,
            1,
            "Exception in ASGI application" if source == "server" else "诊断事件",
            (),
            (type(error), error, error.__traceback__) if source == "server" else None,
        )
        if source in {"diagnostic", "internal"}:
            record.__dict__.update(
                event_name="internal.failure",
                trace_id="trc_fixture",
                operation_id=operation_id,
                status="failed",
                diagnostic_context=context,
                diagnostic_exception=project_exception_metadata_v1(error),
            )
        line = JsonRedactingFormatter().format(record) + "\n"
    assert "synthetic private evidence" not in line
    assert validate_application_retained_logs_v1(service_code="backend", stdout=line, stderr="").record_count == 1
    value = json.loads(line)
    if source == "internal":
        mutations: list[dict[str, object]] = [
            {"context": {**context, "failure_stage": "unknown_stage"}},
            {"context": {**context, "body": "synthetic private evidence"}},
            {"operation_id": "synthetic private evidence"},
        ]
        if "component" in context:
            mutations.append({"context": {**context, "component": (
                "model.provider" if context["component"] == "safe_upstream" else "safe_upstream"
            )}})
        else:
            mutations.append({"context": {**context, "conversation_id": "conv_" + "a" * 32}})
        if context["failure_stage"] in {
            "client_close", "capacity_inspection", "isolated_call_terminal", "response_contract",
        }:
            mutations.append({"operation_id": "spn_fixture"})
        if context["failure_stage"] == "client_close":
            mutations.extend((
                {"status": "success"}, {"level": "info"}, {"exception": None},
                {"context": {**context, "component": "unknown_component"}}, {"body": "synthetic private evidence"},
            ))
            without_exception = {key: item for key, item in value.items() if key != "exception"}
            with pytest.raises(ValueError):
                validate_application_retained_logs_v1(
                    service_code="backend", stdout=json.dumps(without_exception) + "\n", stderr="")
        for mutation in mutations:
            with pytest.raises(ValueError):
                validate_application_retained_logs_v1(
                    service_code="backend", stdout=json.dumps({**value, **mutation}) + "\n", stderr="")
    value["exception"]["traceback"] = "synthetic private evidence"
    with pytest.raises(ValueError, match="exception_content_present"):
        validate_application_retained_logs_v1(service_code="backend", stdout=json.dumps(value) + "\n", stderr="")


@pytest.mark.parametrize("defect", ("none", "host_claims_validated", "truncated", "moved_stream", "unknown_service"))
def test_worker_revalidates_raw_log_streams_before_accepting_host_metadata(defect: str) -> None:
    """宿主摘要仍须与两个完整原流一致；宿主自称已验证、删行或调流均不能取得证明。"""
    digest = "sha256:" + "a" * 64
    ref = "0199abcd-0000-7000-8000-000000000001"
    observation: dict[str, object] = {
        "outbox_ref": ref,
        "obligation_ref": ref,
        "task_input_digest": digest,
        "installation_digest": digest,
        "host_boot_id": "aaaaaaaa-0000-4000-8000-000000000001",
        "storage_generation": "generation-test",
        "storage_instance": "instance-test",
        "volume_device": "1",
        "volume_inode": "2",
        "observed_at": "2026-09-08T06:51:24.000000Z",
    }
    streams = {"backend": {"stdout": _line(), "stderr": ""}, "gateway": {"stdout": "", "stderr": ""}}
    for service, letter in (("backend", "a"), ("gateway", "b")):
        counts = validate_application_retained_logs_v1(service_code=service, **streams[service])
        observation[service] = {
            "service_code": service,
            "container_id": letter * 64,
            "image_id": digest,
            "configuration_digest": digest,
            "log_content_digest": counts.content_digest,
            "log_byte_count": counts.byte_count,
            "log_record_count": counts.record_count,
            "state": "running",
            "process_id": 7 if service == "backend" else 8,
            "log_validation": "complete_registered_metadata_only"
            if defect == "host_claims_validated"
            else "complete_raw_logs_only",
        }
    if defect == "truncated":
        streams["backend"]["stdout"] = ""
    elif defect == "moved_stream":
        streams["backend"] = {"stdout": "", "stderr": _line()}
    elif defect == "unknown_service":
        streams["unregistered"] = {"stdout": "", "stderr": ""}
    lengths = {service: {name: len(text.encode()) for name, text in pair.items()} for service, pair in streams.items()}
    framed = {"observation": observation, "retained_lengths": lengths}
    body = b"".join(
        streams[service][name].encode() for service in ("backend", "gateway") for name in ("stderr", "stdout")
    )
    if defect == "none":
        legacy = verify_application_external_log_observation_v1({"observation": observation, "retained_logs": streams})
        checked = verify_application_external_log_observation_v1(framed, io.BytesIO(body))
        with pytest.raises(ValueError, match="trailing_bytes"):
            verify_application_external_log_observation_v1(framed, io.BytesIO(body + b"x"))
        assert checked == legacy and checked.backend.log_validation == "complete_registered_metadata_only"
    else:
        with pytest.raises(ValueError):
            verify_application_external_log_observation_v1(framed, io.BytesIO(body))
