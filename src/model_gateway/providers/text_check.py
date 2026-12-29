"""管理员显式触发的文本检查。与任务共用端点策略、凭据、流式解码和终态校验。"""

import asyncio
from uuid import uuid4

from agent_contracts.foundation.upstream import SafeUpstreamErrorReason
from agent_contracts.observability.diagnostics import UpstreamDiagnosticContext
from agent_contracts.runtime.model import ModelResponseIssue
from agent_contracts.runtime.model_configuration import TextCheckResult
from model_gateway.providers.contracts import CompiledModelProviderProfile
from model_gateway.providers.ollama import OllamaModelProviderProfile, ollama_upstream_policy
from model_gateway.providers.ollama_stream import OllamaTurnStream
from model_gateway.providers.ollama_tools import OllamaEmptyResponse, native_turn
from model_gateway.providers.vllm import VllmModelProviderProfile, tokenized_prompt, vllm_upstream_policy
from model_gateway.providers.vllm_stream import VllmStreamError, VllmTurnStream
from safe_upstream import (
    SafeUpstreamError,
    SafeUpstreamJsonClient,
    SensitiveRequestHeaders,
    UpstreamJsonLimits,
    UpstreamSseLimits,
)


def _failure(error: SafeUpstreamError) -> TextCheckResult:
    if error.http_status in (401, 403):
        return TextCheckResult.ACCESS
    if error.http_status == 429:
        return TextCheckResult.CAPACITY
    if error.reason == SafeUpstreamErrorReason.DEADLINE_EXCEEDED:
        return TextCheckResult.DEADLINE
    if error.reason in (SafeUpstreamErrorReason.DNS_RESOLUTION_FAILED, SafeUpstreamErrorReason.NETWORK_ERROR):
        return TextCheckResult.CONNECTION
    if error.http_status is not None and error.http_status >= 500:
        return TextCheckResult.INFERENCE
    return TextCheckResult.PROTOCOL


async def check_text(
    profile: CompiledModelProviderProfile, client: SafeUpstreamJsonClient, *, timeout: float,
) -> TextCheckResult:
    """只向当前登记的地址发送固定输入。单一截止覆盖分词和回复，禁止重发与工具执行。"""
    trace = str(uuid4())
    context = UpstreamDiagnosticContext(trace, trace)
    limits = UpstreamJsonLimits(total_deadline_seconds=timeout)
    prompt: list[dict[str, str]] = [{"role": "user", "content": "Reply only OK."}]
    try:
        async with asyncio.timeout(timeout):
            if isinstance(profile, OllamaModelProviderProfile):
                stream = OllamaTurnStream(profile.model_id)
                await client.post_ndjson_objects(
                    profile.endpoint_url, {"model": profile.model_id, "messages": prompt, "stream": True,
                                           "think": profile.task_thinking, "options": {"num_predict": 32}},
                    policy=ollama_upstream_policy(profile), limits=limits, diagnostic_context=context,
                    receive=stream.receive,
                )
                if stream.terminal is None:
                    return TextCheckResult.INCOMPLETE
                if native_turn(stream.response()).message.tool_calls:
                    return TextCheckResult.PROTOCOL
            elif isinstance(profile, VllmModelProviderProfile):
                headers = (
                    SensitiveRequestHeaders({"Authorization": "Bearer " + profile.credential.reveal()})
                    if profile.credential else None
                )
                policy = vllm_upstream_policy(profile)
                body: dict[str, object] = {
                    "model": profile.model_id, "messages": prompt, "add_generation_prompt": True,
                    "continue_final_message": False, "add_special_tokens": False,
                }
                if options := profile.template_profile.options(thinking=False):
                    body["chat_template_kwargs"] = options
                tokens = await client.post_json_object(
                    profile.tokenize_url, body, policy=policy, limits=limits, diagnostic_context=context,
                    sensitive_headers=headers,
                )
                count, window = tokenized_prompt(tokens.data)
                if window != profile.context_length:
                    return TextCheckResult.PROTOCOL
                if count + 32 > profile.context_length:
                    return TextCheckResult.CAPACITY
                events = VllmTurnStream(profile.model_id, expected_input_tokens=count, allowed_tools=frozenset())
                await client.post_sse_events(
                    profile.endpoint_url, {**body, "stream": True, "stream_options": {"include_usage": True},
                                           "max_tokens": 32},
                    policy=policy, limits=UpstreamSseLimits(total_deadline_seconds=timeout),
                    diagnostic_context=context, receive=events.receive, sensitive_headers=headers,
                )
                events.turn()
            else:
                return TextCheckResult.PROTOCOL
    except SafeUpstreamError as error:
        return _failure(error)
    except TimeoutError:
        return TextCheckResult.DEADLINE
    except VllmStreamError as error:
        if error.issue is ModelResponseIssue.INCOMPLETE:
            return TextCheckResult.INCOMPLETE
        return TextCheckResult.EMPTY if error.issue is ModelResponseIssue.EMPTY else TextCheckResult.PROTOCOL
    except OllamaEmptyResponse:
        return TextCheckResult.EMPTY
    except ValueError:
        return TextCheckResult.PROTOCOL
    return TextCheckResult.VERIFIED
