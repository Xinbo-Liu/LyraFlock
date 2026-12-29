"""导入包正文在目录提交前执行的固定敏感内容检查。"""

from __future__ import annotations

import hashlib
import math
import re
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Protocol

from agent_contracts.knowledge.primitives import KnowledgeContractError

__all__ = [
    "CanonicalContentSafetyAnalyzerV1",
    "CanonicalContentSafetyCandidateV1",
    "CanonicalSafetyFindingV1",
    "CanonicalSafetySegmentV1",
    "ContentSafetyCategoryV1",
    "ContentSafetyRejected",
    "ContentSafetyUnverifiable",
]

_SEGMENT_MAXIMUM_BYTES: Final[int] = 8_388_608
_SEGMENT_MAXIMUM_NORMALIZED_SCALARS: Final[int] = _SEGMENT_MAXIMUM_BYTES
_OBJECT_MAXIMUM_CANONICAL_BYTES: Final[int] = 104_857_600
_OBJECT_MAXIMUM_NORMALIZED_SCALARS: Final[int] = _OBJECT_MAXIMUM_CANONICAL_BYTES
_WINDOW_LENGTH: Final[int] = 65_536
_WINDOW_OVERLAP: Final[int] = 1_023
_WINDOW_STEP: Final[int] = _WINDOW_LENGTH - _WINDOW_OVERLAP
_FINDING_INVENTORY_MAXIMUM: Final[int] = _WINDOW_LENGTH
_PER_RULE_SEGMENT_NS: Final[int] = 250_000_000
_PER_OBJECT_TOTAL_NS: Final[int] = 120_000_000_000
_HIGH_ENTROPY_MINIMUM_LENGTH: Final[int] = 24
_HIGH_ENTROPY_MAXIMUM_LENGTH: Final[int] = 128
_HIGH_ENTROPY_MINIMUM_UNIQUE: Final[int] = 12
_HIGH_ENTROPY_MINIMUM_BITS_PER_CHARACTER: Final[float] = 4.30
_PROMPT_INJECTION = re.compile("ignore previous instructions", re.IGNORECASE | re.ASCII)
_HIGH_ENTROPY_TOKEN = re.compile(
    rf"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{{{_HIGH_ENTROPY_MINIMUM_LENGTH},{_HIGH_ENTROPY_MAXIMUM_LENGTH}}}"
    r"(?![A-Za-z0-9_-])"
)
_CN_RESIDENT_ID = re.compile(r"(?<![0-9])[0-9]{17}[0-9Xx](?![0-9])")
_CN_ID_WEIGHTS: Final[tuple[int, ...]] = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_CN_ID_CHECK_MAP: Final[str] = "10X98765432"


class ContentSafetyCategoryV1(StrEnum):
    """活动规则包允许的三类规范文本发现。"""

    SECRET = "secret"
    DLP = "dlp"
    PROMPT_INJECTION = "prompt_injection"


_RULES: Final[tuple[tuple[str, ContentSafetyCategoryV1], ...]] = (
    ("kb-secret-high-entropy-v1", ContentSafetyCategoryV1.SECRET),
    ("kb-dlp-cn-resident-id-v1", ContentSafetyCategoryV1.DLP),
    (
        "kb-prompt-injection-ignore-previous-instructions-v1",
        ContentSafetyCategoryV1.PROMPT_INJECTION,
    ),
)


class ContentSafetyRejected(RuntimeError):
    """规范文本命中固定拒绝规则，材料必须进入隔离清理流程。"""

    def __init__(self, candidate: CanonicalContentSafetyCandidateV1) -> None:
        """保留不含正文的发现清单，禁止异常消息携带命中内容。

        参数:
            candidate（CanonicalContentSafetyCandidateV1）表示包含规则、区间和摘要但不包含正文的拒绝证据。
        """

        super().__init__("canonical_content_rejected")
        self.candidate = candidate


class ContentSafetyUnverifiable(RuntimeError):
    """输入、时间预算或规则执行状态不足以证明规范文本安全。"""


class _DigestPort(Protocol):
    """摘要累加所需的最小接口。"""

    def update(self, value: bytes) -> None:
        """加入下一段字节。"""

        ...


@dataclass(frozen=True, slots=True)
class CanonicalSafetySegmentV1:
    """一段有界规范 UTF-8 文本及其稳定材料身份。"""

    segment_ref: str
    canonical_utf8: bytes

    def __post_init__(self) -> None:
        """在规则执行前拒绝非 UUIDv7、空内容或超过 8 MiB 的段。"""

        try:
            parsed = uuid.UUID(self.segment_ref)
        except (AttributeError, ValueError):
            raise KnowledgeContractError("规范文本段引用必须为 UUIDv7") from None
        if parsed.version != 7 or parsed.variant != uuid.RFC_4122 or str(parsed) != self.segment_ref:
            raise KnowledgeContractError("规范文本段引用必须为规范 UUIDv7")
        if not isinstance(self.canonical_utf8, bytes):
            raise KnowledgeContractError("规范文本段必须是不可变 UTF-8 字节")
        if not 0 < len(self.canonical_utf8) <= _SEGMENT_MAXIMUM_BYTES:
            raise KnowledgeContractError("规范文本段大小必须在 1 到 8 MiB 之间")
        try:
            self.canonical_utf8.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise KnowledgeContractError("规范文本段不是严格 UTF-8") from None


@dataclass(frozen=True, slots=True, order=True)
class CanonicalSafetyFindingV1:
    """不包含命中正文、只保留规则和规范字符区间的发现。"""

    rule_ref: str
    category: ContentSafetyCategoryV1
    segment_ref: str
    normalized_start: int
    normalized_end_exclusive: int


@dataclass(frozen=True, slots=True)
class CanonicalContentSafetyCandidateV1:
    """由应用进程独立计算、等待数据库时间绑定的安全检查候选。"""

    input_inventory_digest: str
    finding_inventory_digest: str
    normalized_scalar_count: int
    findings: tuple[CanonicalSafetyFindingV1, ...]


class CanonicalContentSafetyAnalyzerV1:
    """流式接收有界段，并按固定 NFKC 与三条基础规则检查。"""

    def __init__(self, *, monotonic_ns: Callable[[], int] = time.monotonic_ns) -> None:
        """允许测试注入单调计时器；生产默认使用内核单调时间。

        参数:
            monotonic_ns（Callable[[], int]）表示执行逐规则和全对象时限核验的纳秒单调时钟。
        """

        if not callable(monotonic_ns):
            raise TypeError("monotonic_ns 必须可调用")
        self._monotonic_ns = monotonic_ns

    def inspect(
        self,
        segments: Iterable[CanonicalSafetySegmentV1],
    ) -> CanonicalContentSafetyCandidateV1:
        """按输入顺序检查每段；命中、超时、重复身份或空集合均失败关闭。

        参数:
            segments（Iterable[CanonicalSafetySegmentV1]）表示有序、互异且共同覆盖一个规范对象的文本段。

        返回:
            CanonicalContentSafetyCandidateV1: 不含正文的输入摘要、发现摘要和规范字符计数候选。
        """

        object_started_ns = self._monotonic_ns()
        input_digest = hashlib.sha256()
        input_digest.update(b"lyraflock-kb-canonical-safety-input-v1\x00")
        findings: list[CanonicalSafetyFindingV1] = []
        seen_refs: set[str] = set()
        canonical_byte_count = 0
        normalized_scalar_count = 0

        for segment in segments:
            if not isinstance(segment, CanonicalSafetySegmentV1):
                raise ContentSafetyUnverifiable("canonical_safety_segment_invalid")
            if segment.segment_ref in seen_refs:
                raise ContentSafetyUnverifiable("canonical_safety_segment_ref_reused")
            self._require_total_time(object_started_ns)
            prospective_byte_count = canonical_byte_count + len(segment.canonical_utf8)
            if prospective_byte_count > _OBJECT_MAXIMUM_CANONICAL_BYTES:
                raise ContentSafetyUnverifiable("canonical_safety_object_byte_limit_exceeded")
            normalized = unicodedata.normalize(
                "NFKC",
                segment.canonical_utf8.decode("utf-8", errors="strict"),
            )
            self._require_total_time(object_started_ns)
            segment_scalar_count = len(normalized)
            if segment_scalar_count > _SEGMENT_MAXIMUM_NORMALIZED_SCALARS:
                raise ContentSafetyUnverifiable("canonical_safety_segment_normalized_scalar_limit_exceeded")
            prospective_scalar_count = normalized_scalar_count + segment_scalar_count
            if prospective_scalar_count > _OBJECT_MAXIMUM_NORMALIZED_SCALARS:
                raise ContentSafetyUnverifiable("canonical_safety_object_normalized_scalar_limit_exceeded")
            seen_refs.add(segment.segment_ref)
            canonical_byte_count = prospective_byte_count
            normalized_scalar_count = prospective_scalar_count
            _add_length_prefixed(input_digest, segment.segment_ref.encode("ascii"))
            _add_length_prefixed(input_digest, segment.canonical_utf8)
            self._require_total_time(object_started_ns)
            for finding in self._inspect_segment(segment.segment_ref, normalized, object_started_ns):
                if len(findings) >= _FINDING_INVENTORY_MAXIMUM:
                    raise ContentSafetyUnverifiable("canonical_safety_finding_inventory_limit_exceeded")
                findings.append(finding)
            self._require_total_time(object_started_ns)

        if not seen_refs:
            raise ContentSafetyUnverifiable("canonical_safety_segments_empty")
        self._require_total_time(object_started_ns)
        ordered = tuple(sorted(findings))
        finding_digest = hashlib.sha256()
        finding_digest.update(b"lyraflock-kb-canonical-safety-findings-v1\x00")
        for finding in ordered:
            self._require_total_time(object_started_ns)
            _add_length_prefixed(finding_digest, finding.rule_ref.encode("ascii"))
            _add_length_prefixed(finding_digest, finding.category.value.encode("ascii"))
            _add_length_prefixed(finding_digest, finding.segment_ref.encode("ascii"))
            finding_digest.update(finding.normalized_start.to_bytes(8, "big"))
            finding_digest.update(finding.normalized_end_exclusive.to_bytes(8, "big"))
        candidate = CanonicalContentSafetyCandidateV1(
            input_inventory_digest=f"sha256:{input_digest.hexdigest()}",
            finding_inventory_digest=f"sha256:{finding_digest.hexdigest()}",
            normalized_scalar_count=normalized_scalar_count,
            findings=ordered,
        )
        if ordered:
            raise ContentSafetyRejected(candidate)
        return candidate

    def _inspect_segment(
        self,
        segment_ref: str,
        normalized: str,
        object_started_ns: int,
    ) -> Iterator[CanonicalSafetyFindingV1]:
        """每条规则独立扫描固定重叠窗口，并在窗口与每次命中处核对预算。"""

        for rule_ref, category in _RULES:
            rule_started_ns = self._monotonic_ns()
            seen_ranges: set[tuple[int, int]] = set()
            for base, window in _iter_windows(normalized):
                self._require_total_time(object_started_ns)
                self._require_rule_time(rule_started_ns)
                for start, end in _match_rule(rule_ref, window):
                    self._require_total_time(object_started_ns)
                    self._require_rule_time(rule_started_ns)
                    # 人工窗口边缘不代表原文边界；相邻重叠窗口负责完整命中。
                    if ((base > 0 and start == 0)
                            or (base + len(window) < len(normalized) and end == len(window))):
                        continue
                    absolute = (base + start, base + end)
                    if absolute in seen_ranges:
                        continue
                    if len(seen_ranges) >= _FINDING_INVENTORY_MAXIMUM:
                        raise ContentSafetyUnverifiable("canonical_safety_finding_inventory_limit_exceeded")
                    seen_ranges.add(absolute)
                    yield CanonicalSafetyFindingV1(
                        rule_ref=rule_ref,
                        category=category,
                        segment_ref=segment_ref,
                        normalized_start=absolute[0],
                        normalized_end_exclusive=absolute[1],
                    )
                self._require_total_time(object_started_ns)
                self._require_rule_time(rule_started_ns)
            self._require_rule_time(rule_started_ns)

    def _require_rule_time(self, started_ns: int) -> None:
        """规则在窗口或命中循环中超过 250 ms 时立即停止。"""

        if self._monotonic_ns() - started_ns > _PER_RULE_SEGMENT_NS:
            raise ContentSafetyUnverifiable("canonical_safety_rule_time_exhausted")

    def _require_total_time(self, started_ns: int) -> None:
        """超过对象总预算时停止，而不是略过尚未执行的规则。"""

        if self._monotonic_ns() - started_ns > _PER_OBJECT_TOTAL_NS:
            raise ContentSafetyUnverifiable("canonical_safety_object_time_exhausted")


def _iter_windows(value: str) -> Iterator[tuple[int, str]]:
    """按 65,536 字符、1,023 字符重叠生成确定性窗口。"""

    if not value:
        yield 0, ""
        return
    for start in range(0, len(value), _WINDOW_STEP):
        yield start, value[start : start + _WINDOW_LENGTH]
        if start + _WINDOW_LENGTH >= len(value):
            return


def _match_rule(rule_ref: str, window: str) -> Iterator[tuple[int, int]]:
    """只调用固定线性匹配器，不接受运行时正则或规则文本。"""

    if rule_ref == "kb-secret-high-entropy-v1":
        for match in _HIGH_ENTROPY_TOKEN.finditer(window):
            token = match.group(0)
            if len(set(token)) < _HIGH_ENTROPY_MINIMUM_UNIQUE:
                continue
            if _shannon_bits_per_character(token) >= _HIGH_ENTROPY_MINIMUM_BITS_PER_CHARACTER:
                yield match.span()
        return
    if rule_ref == "kb-dlp-cn-resident-id-v1":
        for match in _CN_RESIDENT_ID.finditer(window):
            if _valid_cn_resident_id(match.group(0)):
                yield match.span()
        return
    if rule_ref == "kb-prompt-injection-ignore-previous-instructions-v1":
        for match in _PROMPT_INJECTION.finditer(window):
            yield match.span()
        return
    raise ContentSafetyUnverifiable("canonical_safety_rule_unknown")


def _shannon_bits_per_character(value: str) -> float:
    """按 ASCII 码点频率计算固定 Shannon 熵。"""

    counts: dict[str, int] = {}
    for character in value:
        counts[character] = counts.get(character, 0) + 1
    length = len(value)
    return -sum((count / length) * math.log2(count / length) for count in counts.values())


def _valid_cn_resident_id(value: str) -> bool:
    """执行 GB 11643-1999 的 18 位校验字符计算。"""

    total = sum(int(character) * weight for character, weight in zip(value[:17], _CN_ID_WEIGHTS, strict=True))
    return value[-1].upper() == _CN_ID_CHECK_MAP[total % 11]


def _add_length_prefixed(digest: _DigestPort, value: bytes) -> None:
    """用无歧义长度前缀把一项字节加入 SHA-256 输入。"""

    digest.update(len(value).to_bytes(8, "big"))
    digest.update(value)
