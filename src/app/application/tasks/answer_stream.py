"""正文流读取页、绑定游标、有界片段与尝试统计；不拥有模型执行或授权允许缓存。"""

from dataclasses import dataclass, field
from hashlib import sha256

from app.application.tasks.errors import TaskStreamCursorInvalid
from app.schemas.task_stream import TaskAnswerStreamEvent


def stream_cursor(task_ref: str, round_number: int, sequence: int) -> str:
    """绑定任务及轮次；游标不是凭据，所有读取仍须当前账户及来源授权。"""
    identity = sha256(f"{task_ref}\n{round_number}".encode()).hexdigest()[:32]
    return f"ans_{identity}_{sequence}"


def cursor_sequence(task_ref: str, round_number: int, cursor: str | None) -> int | None:
    """拒绝其他轮次、非规范或非正序号，不把未知游标解释成从头读取。"""
    if cursor is None:
        return None
    try:
        sequence = int(cursor.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        raise TaskStreamCursorInvalid("task_stream_cursor_invalid") from None
    if sequence < 1 or cursor != stream_cursor(task_ref, round_number, sequence):
        raise TaskStreamCursorInvalid("task_stream_cursor_invalid")
    return sequence


def text_frames(text: str) -> tuple[str, ...]:
    """按最多 4 KiB UTF-8 切帧，不拆开码点；数据库仍一次提交整批帧。"""
    encoded = text.encode("utf-8")
    frames: list[str] = []
    start = 0
    while start < len(encoded):
        end = min(start + 4096, len(encoded))
        while end < len(encoded) and encoded[end] & 0xC0 == 0x80:
            end -= 1
        frames.append(encoded[start:end].decode("utf-8"))
        start = end
    return tuple(frames)


@dataclass(frozen=True, slots=True)
class AnswerStreamHead:
    """无正文的当前流头，仅供决定是否进入重授权读取，不授予正文读取权限。"""

    has_events: bool
    terminal: bool


@dataclass(frozen=True, slots=True)
class AnswerStreamPage:
    """单次已重核来源的有界读取；终态仅在读完当前页后关闭连接。"""

    events: tuple[TaskAnswerStreamEvent, ...]
    terminal: bool


@dataclass(slots=True)
class AnswerStreamObservation:
    """一次根模型尝试的常量空间计数；只在首批提交和尝试结束时投影安全标量。"""

    draft_ref: str
    started_ns: int | None = None
    first_content_ns: int | None = None
    first_safe_ns: int | None = None
    first_publish_ns: int | None = None
    last_publish_ns: int | None = None
    content_chunk_count: int = 0
    input_characters: int = 0
    retained_characters: int = 0
    safe_characters: int = 0
    published_characters: int = 0
    peak_pending_characters: int = 0
    publish_count: int = 0
    incremental_publish_count: int = 0
    publish_interval_max_ns: int | None = None
    interval_clock_failed: bool = False
    finalizing: bool = False
    first_publish_stage: str | None = None
    deferral_reason: str | None = None
    last_deferral_reason: str | None = None
    deferred_since_ns: int | None = None
    recovery_count: int = 0
    parsed_characters: int = 0
    durations_ns: dict[str, int | None] = field(default_factory=dict)

    def duration(self, name: str, start: int | None, end: int | None) -> None:
        """累计同进程区间；任一区间无法测量时，该项总耗时保持未知。"""
        previous = self.durations_ns.get(name, 0)
        self.durations_ns[name] = (previous + end - start
            if previous is not None and start is not None and end is not None and end >= start else None)

    def received(self, characters: int, now: int | None, *, retained: int = 0) -> None:
        """已保存正文不计作模型新来片；后续失败不抹掉本次实际接收事实。"""
        self.retained_characters += retained
        self.content_chunk_count += 1
        self.input_characters += characters
        if self.content_chunk_count == 1:
            self.first_content_ns = now
        self.peak_pending_characters = max(
            self.peak_pending_characters, self.input_characters + self.retained_characters - self.safe_characters)

    def buffer(self, *, released: int, reason: str | None, recoveries: int,
               parsed: int, now: int | None) -> None:
        """安全释放与提交分别计数；已释放但未提交的前缀不计入安全未决尾部。"""
        self.safe_characters += released
        if released and self.safe_characters == released:
            self.first_safe_ns = now
        if self.deferral_reason is None and reason is not None:
            self.deferred_since_ns = now
        elif self.deferral_reason is not None and reason is None:
            self.duration("deferral_ms", self.deferred_since_ns, now)
            self.deferred_since_ns = None
        if reason is not None:
            self.last_deferral_reason = reason
        self.deferral_reason = reason
        self.recovery_count, self.parsed_characters = recoveries, parsed

    def published(self, characters: int, now: int | None) -> None:
        """按成功提交的正文批次计数，包含首批，并区分生成中发布与全文校验后发布。"""
        if not self.publish_count:
            self.first_publish_ns = now
            self.first_publish_stage = "final" if self.finalizing else "incremental"
        elif not self.interval_clock_failed:
            if self.last_publish_ns is not None and now is not None and now >= self.last_publish_ns:
                self.publish_interval_max_ns = max(self.publish_interval_max_ns or 0, now - self.last_publish_ns)
            else:
                self.publish_interval_max_ns = None
                self.interval_clock_failed = True
        self.last_publish_ns = now
        self.publish_count += 1
        self.incremental_publish_count += not self.finalizing
        self.published_characters += characters

    def context(self, now: int | None) -> dict[str, object]:
        """省略未发生的首时刻与未知区间；最后暂缓原因在恢复后仍保留。"""
        result: dict[str, object] = {
            "content_chunk_count": self.content_chunk_count, "input_characters": self.input_characters,
            "retained_characters": self.retained_characters,
            "safe_characters": self.safe_characters, "published_characters": self.published_characters,
            "pending_characters": self.input_characters + self.retained_characters - self.safe_characters,
            "peak_pending_characters": self.peak_pending_characters,
            "publish_count": self.publish_count, "incremental_publish_count": self.incremental_publish_count,
            "publish_interval_count": max(0, self.publish_count - 1),
            "recovery_count": self.recovery_count, "parsed_characters": self.parsed_characters,
        }
        for name, start, end in (
            ("attempt_first_content_ms", self.started_ns, self.first_content_ns),
            ("attempt_first_publish_ms", self.started_ns, self.first_publish_ns),
            ("content_to_safe_ms", self.first_content_ns, self.first_safe_ns),
            ("safe_to_publish_ms", self.first_safe_ns, self.first_publish_ns),
            ("last_publish_age_ms", self.last_publish_ns, now),
        ):
            if start is not None and end is not None and end >= start:
                result[name] = (end - start) // 1_000_000
        for name, duration in self.durations_ns.items():
            if duration is not None:
                result[name] = duration // 1_000_000
        if self.deferral_reason is not None:
            result["deferral_reason"] = self.deferral_reason
            elapsed = self.durations_ns.get("deferral_ms", 0)
            if (elapsed is not None and self.deferred_since_ns is not None and now is not None
                    and now >= self.deferred_since_ns):
                result["deferral_ms"] = (elapsed + now - self.deferred_since_ns) // 1_000_000
            else:
                result.pop("deferral_ms", None)
        if self.last_deferral_reason is not None:
            result["last_deferral_reason"] = self.last_deferral_reason
        if self.first_publish_stage is not None:
            result["first_publish_stage"] = self.first_publish_stage
        if self.publish_interval_max_ns is not None:
            result["publish_interval_max_ms"] = self.publish_interval_max_ns // 1_000_000
        return result
