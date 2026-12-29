"""沿原模型消息组合完整草稿及局部修订，增量发布逐批核权，未决尾部等待全文核验。"""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, read_json_object
from agent_contracts.tasks.models import PUBLIC_ANSWER_TEXT_MAX_CHARS
from agent_runtime.state import RuntimeJob
from app.application.tasks.answer_stream import AnswerStreamObservation
from app.observability.events import try_monotonic_start_ns
from app.policies.assistant_output import PublicContentBuffer


def prepared_answer_body(prefix: str, continuation: str) -> str:
    """续写若从头重新给出完整的已存段落，只采用新正文；部分重合仍逐字连接。"""
    block = prefix.rstrip("\r\n")
    if block and continuation.startswith(block) and (
        len(continuation) == len(block) or continuation[len(block)] in "\r\n"
    ):
        return continuation
    return prefix + continuation


@dataclass(frozen=True, slots=True)
class _RevisionOffer:
    draft_ref: str
    line: int | None
    editable: bool


@dataclass(frozen=True, slots=True)
class _LineEdit:
    line: int
    before: str | None
    after: str


def draft_revision_request(message: ModelMessage) -> _RevisionOffer | None:
    """读取紧邻生成的宿主纠错回执；局部修订失效后仅接收完整正文。"""
    if (message.role is MessageRole.TOOL and message.tool_ref == "answer_feedback"
            and message.content_text.startswith("{")):
        try:
            receipt = read_json_object(message.content_text)
        except (ValueError, RecursionError):
            return None
        ref, line = receipt.get("draft_ref"), receipt.get("replace_line")
        if receipt.get("status") == "rejected" and isinstance(ref, str):
            if receipt.get("document_revision") is True or (type(line) is int and line > 0):
                return _RevisionOffer(ref, line if type(line) is int and line > 0 else None, True)
            issues = receipt.get("issues")
            if (isinstance(issues, list) and len(issues) == 1 and isinstance(issues[0], dict)
                    and issues[0].get("code") == "document_revision_invalid"):
                return _RevisionOffer(ref, None, False)
    return None


def line_repair_request(job: RuntimeJob) -> tuple[str, str] | None:
    """首个可定位的改稿只需返回替换行。再次取材或重写仍沿用完整答复入口。"""
    offer = draft_revision_request(job.messages[-1])
    if offer is None or offer.line is None or any(draft_revision_request(m) is not None
            for m in job.messages[job.initial_message_count:-1]):
        return None
    body = draft_source_body(job, len(job.messages) - 3)
    lines = re.split(r"\r\n?|\n", body) if body is not None else []
    if offer.line > len(lines):
        return None
    schema = dumps_canonical_json({"type": "object", "properties": {
        "draft_ref": {"type": "string", "enum": [offer.draft_ref]}, "replacement": {"type": "string"}},
        "required": ["draft_ref", "replacement"], "additionalProperties": False})
    return schema, lines[offer.line - 1]


def _line_edits(text: str, offer: _RevisionOffer) -> tuple[_LineEdit, ...] | None:
    candidate = text.strip()
    if candidate.startswith("```") and (fence := re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*)\r?\n```", candidate, re.S)):
        candidate = fence[1].strip()
    if not candidate.startswith("{"):
        return None
    try:
        edit = read_json_object(candidate)
    except ValueError:
        if re.match(r'\{\s*"(?:draft_ref|replacement|edits)"\s*:', candidate):
            raise
        return None
    if "draft_ref" not in edit and "replacement" not in edit and "edits" not in edit:
        return None
    if not offer.editable or edit.get("draft_ref") != offer.draft_ref:
        raise ValueError("document_revision_base_invalid")
    value = edit.get("replacement")
    if (edit.keys() == {"draft_ref", "replacement"} and offer.line is not None
            and isinstance(value, str) and "\n" not in value and "\r" not in value):
        return (_LineEdit(offer.line, None, value),)
    rows = edit.get("edits")
    if edit.keys() != {"draft_ref", "edits"} or not isinstance(rows, list) or not 1 <= len(rows) <= 32:
        raise ValueError("document_line_replacement_invalid")
    changes = []
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"line", "before", "after"}:
            raise ValueError("document_line_replacement_invalid")
        line, before, after = row["line"], row["before"], row["after"]
        if type(line) is not int or line < 1 or not isinstance(before, str) or not isinstance(after, str):
            raise ValueError("document_line_replacement_invalid")
        changes.append(_LineEdit(line, before, after))
    if len({change.line for change in changes}) != len(changes):
        raise ValueError("document_revision_line_duplicate")
    return tuple(changes)


def superseded_drafts(job: RuntimeJob, *, renewed_at: int = 0) -> frozenset[int]:
    """新全文经核验后取代以前的失败稿。最新全文及其后续局部补丁始终留在工作上下文。"""
    attempts: list[int] = []
    replaced_layout: set[int] = set()
    keep_from = 0
    for index in range(job.initial_message_count, len(job.messages) - 2):
        model, host, feedback = job.messages[index:index + 3]
        if (model.role is not MessageRole.ASSISTANT or model.tool_calls or len(host.tool_calls) != 1
                or host.tool_calls[0].tool_ref != "answer_feedback" or feedback.role is not MessageRole.TOOL
                or feedback.tool_ref != "answer_feedback" or feedback.tool_call_ref != host.tool_calls[0].call_ref
                or not feedback.content_text.startswith("{")):
            continue
        receipt = read_json_object(feedback.content_text)
        if receipt.get("status") != "rejected":
            continue
        if index < renewed_at:
            issues = receipt.get("issues")
            if isinstance(issues, list) and issues and all(isinstance(issue, dict)
                    and issue.get("code") == "document_headings_missing" for issue in issues):
                replaced_layout.update((index, index + 1))
        offer = draft_revision_request(job.messages[index - 1])
        try:
            if offer is None or _line_edits(model.content_text, offer) is None:
                keep_from = len(attempts)
        except (ValueError, RecursionError):
            pass  # 无法应用的补丁没有取代原稿。
        attempts.extend((index, index + 1))
    return frozenset(attempts[:keep_from]).union(replaced_layout)


def _preparation_at(job: RuntimeJob, index: int) -> ModelMessage | None:
    """以原生回执的调用身份定位带正文的答复声明。"""
    if index <= job.initial_message_count:
        return None
    model, receipt = job.messages[index - 1:index + 1]
    if (receipt.role is MessageRole.TOOL and receipt.tool_ref in {"task.prepare_answer", "task.prepare_document"}
            and len(model.tool_calls) == 1 and model.tool_calls[0].tool_ref == receipt.tool_ref
            and model.tool_calls[0].call_ref == receipt.tool_call_ref):
        return model
    return None


def draft_source_body(job: RuntimeJob, index: int) -> str | None:
    """还原该位置的答复原稿。声明同轮正文或紧随已存开头的续写均按原消息边界取值。"""
    if prepared := _preparation_at(job, index):
        return prepared.content_text
    model = job.messages[index]
    if model.role is not MessageRole.ASSISTANT or model.tool_calls:
        return None
    if (index - job.initial_message_count >= 4 and job.messages[index - 1].role is MessageRole.TOOL
            and job.messages[index - 1].tool_ref == "answer_feedback"
            and (prepared := _preparation_at(job, index - 3))
            and not read_json_object(prepared.tool_calls[0].arguments_json).get("body_complete")):
        return prepared_answer_body(prepared.content_text, model.content_text)
    return model.content_text


def _apply_edits(body: str, edits: tuple[_LineEdit, ...]) -> str:
    """在同一版原文上检查全部行，保留未触及的字符和换行，失败时整组作废。"""
    parts = re.split(r"(\r\n|\r|\n)", body)
    for change in edits:
        index = 2 * (change.line - 1)
        if index >= len(parts) or (change.before is not None and change.before != parts[index]):
            raise ValueError("document_revision_line_invalid")
        parts[index] = change.after
    result = "".join(parts)
    if not result.strip() or len(result) > PUBLIC_ANSWER_TEXT_MAX_CHARS:
        raise ValueError("document_revision_size_invalid")
    return result


def corrected_draft(job: RuntimeJob, *, render: Callable[[str, str], str] | None = None) -> str | None:
    """从当前成员的完整草稿及随后的局部回复重建候选。每次恢复均从原稿应用一次。"""
    messages = job.messages
    index = len(messages) - 1
    if index - job.initial_message_count < 3 or not (offer := draft_revision_request(messages[index - 1])):
        return None
    current = messages[index].content_text
    changes = _line_edits(current, offer)
    if changes is None:
        return None
    # 每份可修订稿后紧跟宿主生成的调用和回执。
    history = [changes]
    base_ref = offer.draft_ref
    index -= 3
    while index - job.initial_message_count >= 3:
        previous = draft_revision_request(messages[index - 1])
        if previous is None or not previous.editable:
            break
        edits = _line_edits(messages[index].content_text, previous)
        if edits is None:
            break
        history.append(edits)
        base_ref = previous.draft_ref
        index -= 3
    base = draft_source_body(job, index)
    if base is None:
        raise ValueError("document_revision_base_invalid")
    if render is not None:
        base = render(base_ref, base)
    for edits in reversed(history):
        base = _apply_edits(base, edits)
    return base


class AnswerDraftPublisher:
    """首批安全正文就绪即发布，后续来片合批，全文通过后交付尾部。"""

    def __init__(self, write: Callable[[str, str, str], Awaitable[None]], draft_ref: str,
                 authorize: Callable[[], Awaitable[None]], *,
                 retained_prefix: str = "",
                 observation: AnswerStreamObservation | None = None,
                 protected_references: frozenset[str] = frozenset()) -> None:
        self.write, self.draft_ref, self.authorize = write, draft_ref, authorize
        self.parts: list[str] = []
        self.prefix = retained_prefix
        self._pending_prefix_length = len(retained_prefix.rstrip("\r\n")) if retained_prefix else None
        self._retained = 0
        self.ready: list[str] = []
        self.characters = self.released = 0
        self.last_flush = 0.0
        self.started = False
        self.safety = PublicContentBuffer(protected_references=protected_references)
        self.observation = observation
        self._ready_since_ns: int | None = None

    @property
    def blocked(self) -> bool:
        """公开检测状态供本次尝试判断；不改变最终全文校验的职责。"""
        return self.safety.blocked

    async def receive(self, text: str) -> None:
        """原正文与新分片共用安全及发布边界，计量区分已保存文字和模型新来片。"""
        if not text:
            return
        arrived = try_monotonic_start_ns() if self.observation is not None else None
        offset = self.characters
        self.parts.append(text)
        self.characters += len(text)
        retained = 0
        if self._pending_prefix_length is not None:
            if self.characters <= self._pending_prefix_length and self.prefix.startswith(text, offset):
                # 新片段仍可能是模型重发的开头。在边界确定前保留原始分片。
                text = ""
            else:
                text = prepared_answer_body(self.prefix, "".join(self.parts))
                retained = self._retained = len(text) - self.characters
                self._pending_prefix_length = None
        if self.observation is not None:
            self.observation.received(self.characters - offset, arrived, retained=retained)
        if self.characters + self._retained > PUBLIC_ANSWER_TEXT_MAX_CHARS:
            raise ValueError("answer_stream_capacity_exhausted")
        if not text:
            return
        safe = self.safety.receive(text)
        checked = try_monotonic_start_ns() if self.observation is not None else None
        if self.observation is not None:
            self.observation.duration("buffer_check_ms", arrived, checked)
            self.observation.buffer(released=len(safe),
                reason=self.safety.deferral_reason, recoveries=self.safety.recovery_count,
                parsed=self.safety.parsed_characters, now=checked)
        if self.blocked:
            self.ready.clear()
            if self.started:
                await self.write(self.draft_ref, "reset", "")
                self.started = False
            return
        if safe:
            if not self.ready:
                self._ready_since_ns = checked
            self.ready.append(safe)
        if not self.started:
            if safe and not safe.isspace():
                await self._publish()
        elif self.ready and monotonic() - self.last_flush >= 0.1:
            await self._publish()

    async def _publish(self) -> None:
        """核权后提交待发布正文，首批含非空白内容时在同一事务建立草稿。"""
        body = "".join(self.ready)
        if not body or (not self.started and not body.strip()):
            return
        started = try_monotonic_start_ns() if self.observation is not None else None
        if self.observation is not None:
            self.observation.duration("ready_wait_ms", self._ready_since_ns, started)
        try:
            await self.authorize()
        finally:
            if self.observation is not None:
                self.observation.duration("authorization_ms", started, try_monotonic_start_ns())
        await self.write(self.draft_ref, "append" if self.started else "begin", body)
        self.started = True
        self.ready.clear()
        self._ready_since_ns = None
        self.released += len(body)
        self.last_flush = monotonic()

    async def finish(self, text: str) -> None:
        """全文通过后重新核对授权，再发布尚未交付的尾部。"""
        if prepared_answer_body(self.prefix, "".join(self.parts)) != text:
            raise ValueError("answer_stream_final_content_mismatch")
        if len(text) > PUBLIC_ANSWER_TEXT_MAX_CHARS:
            raise ValueError("answer_stream_capacity_exhausted")
        if self.observation is not None:
            now = try_monotonic_start_ns()
            if self._pending_prefix_length is not None:
                self.observation.retained_characters += len(text) - self.characters
            self.observation.finalizing = True
            if not self.observation.safe_characters:
                self.observation.first_safe_ns = now
            self.observation.safe_characters = len(text)
            if self.observation.deferral_reason is not None:
                self.observation.duration("deferral_ms", self.observation.deferred_since_ns, now)
                self.observation.deferral_reason = None
                self.observation.deferred_since_ns = None
            if not self.ready:
                self._ready_since_ns = now
        self.ready = [text[self.released:] if self.started else text]
        await self._publish()

    def matches(self, text: str) -> bool:
        """完整原文逐字核对，不允许用规范化或其他尝试的正文替换分片。"""
        return text == "".join(self.parts)
