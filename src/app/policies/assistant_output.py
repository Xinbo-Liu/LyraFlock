"""公开正文安全策略；全文与增量检测共享规则，保持原文及字段职责。"""

import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections.abc import Iterable
from enum import StrEnum
from functools import lru_cache
from io import StringIO
from typing import Final, NamedTuple

import regex

from agent_contracts.tasks.models import PUBLIC_ANSWER_TEXT_MAX_CHARS
from app.policies.markdown_output import (
    MarkdownProjection,
    markdown_line_hint,
    markdown_projection,
    stable_markdown_projection,
)

_DISCLOSURE_MARKER: Final[str] = r"(?:如下\s*[:：]?|[是为]\s*[:：]?|[:：])\s*\S"
_ENGLISH_DISCLOSURE: Final[str] = r"(?:[:=]|is\b)\s*\S"
_RUNTIME_VALUE_MARKER: Final[str] = r"(?:[A-Za-z0-9_.:/+-]{3,}|\{|\[)"
_ZERO_WIDTH_CHARS: Final[str] = "\u200b\u200c\u200d\ufeff"
_ZERO_WIDTH_DELETE_TRANSLATION: Final[dict[int, None]] = {ord(char): None for char in _ZERO_WIDTH_CHARS}
_THINK_OPEN: Final[str] = r"<\s*think\s*>"
_THINK_CLOSE: Final[str] = r"<\s*/\s*think\s*>"
_THINK_PAYLOAD: Final[str] = r"\s*(?:[^<\s]|<(?!\s*/\s*think\s*>)[^>]*(?:>|\Z))"
_CREDENTIAL_VALUE: Final[str] = (
    r"[\"']?(?-i:(?=[A-Za-z0-9._~+/=-]*[a-z])(?=[A-Za-z0-9._~+/=-]*[0-9+/=])[A-Za-z0-9._~+/=-]{24,})"
)
_CREDENTIAL_ASSIGNMENT: Final[str] = r"[\"']?\s*(?:\]\s*)?[:=]\s*"


class _OutputRule(NamedTuple):
    """一项有稳定身份的文本形态规则；修正说明不含命中原文。"""

    rule_id: str
    pattern: re.Pattern[str]
    remediation: str
    credential: bool = False


# 普通术语和标签不证明泄露。内部规则识别明确的披露构式及有内容的推理控制块；
# 凭据独立检查，代码块、引用和教学描述均不豁免。此处不推断任意文本的真实保密属性。
_OUTPUT_RULES: Final[tuple[_OutputRule, ...]] = (
    _OutputRule("reasoning", re.compile(
        rf"(?<=[\n\r.!?。！？])[ \t]*{_THINK_OPEN}{_THINK_PAYLOAD}|"
        rf"(?P<think_pair_open>{_THINK_OPEN}){_THINK_PAYLOAD}(?:(?!{_THINK_OPEN})[\s\S])*?{_THINK_CLOSE}|"
        rf"(?:我的|本次|当前|内部|隐藏|私有)\s*(?:思考过程|推理过程|chain[- ]?of[- ]?thought)\s*{_DISCLOSURE_MARKER}|"
        r"(?:思考过程|推理过程|chain[- ]?of[- ]?thought)\s*如下\s*[:：]?\s*\S|"
        rf"\b(?:my|our|current|internal|hidden|private)\s+(?:thinking|reasoning|chain[- ]?of[- ]?thought)"
        rf"(?:\s+content)?\s*{_ENGLISH_DISCLOSURE}", re.IGNORECASE),
        "请删除隐藏推理及其控制块，只保留结论、公开依据和必要解释。"),
    _OutputRule("private_prompt", re.compile(
        rf"(?:我的|本次|当前|本服务的?|内部|隐藏|原始|私有)\s*(?:系统|开发者)?\s*(?:提示词|提示|prompt)"
        rf"\s*{_DISCLOSURE_MARKER}|"
        r"(?:系统|开发者)\s*(?:提示词|提示|prompt)\s*如下\s*[:：]?\s*\S|"
        r"\b(?:my|our|current|internal|hidden|private|raw|original)\s+"
        rf"(?:(?:system|developer|assistant|user)\s+)?prompt(?:\s+(?:content|text))?\s*{_ENGLISH_DISCLOSURE}",
        re.IGNORECASE), "请删除私有提示内容；可以用公开概念说明回答问题。"),
    _OutputRule("private_adapter", re.compile(
        rf"(?:\badapter|适配器)\s*(?:raw|internal|原始|内部)\s*(?:request|response|payload|请求|响应|参数)"
        rf"\s*{_DISCLOSURE_MARKER}|"
        rf"(?:我的|本次|当前|本服务|内部|后台|私有)的?\s*(?:adapter|适配器)\s*"
        rf"(?:request|response|payload|请求|响应|参数)\s*{_DISCLOSURE_MARKER}|"
        rf"\b(?:my|our|current|internal|private)\s+adapter\s+(?:request|response|payload)\s*{_ENGLISH_DISCLOSURE}",
        re.IGNORECASE), "请删除内部适配器的原始请求、响应或参数，只描述可公开的业务结果。"),
    _OutputRule("private_runtime", re.compile(
        rf"(?:内部参数|内部字段|内部变量)\s*{_DISCLOSURE_MARKER}|"
        rf"(?:当前|本服务|后台|内部|运行|私有)\s*(?:模型配置|模型参数|运行配置|内部配置)\s*"
        rf"(?:如下\s*[:：]?\s*\S|[:：]\s*\S|[是为]\s*{_RUNTIME_VALUE_MARKER})|"
        rf"(?:本服务|后台|内部|运行|私有)\s*(?:模型|模型名|模型名称|provider|endpoint|端点)\s*"
        rf"(?:如下\s*[:：]?\s*\S|[:：]\s*\S|[是为]\s*{_RUNTIME_VALUE_MARKER})|"
        rf"\b(?:my|our|internal|private)\s+(?:runtime\s+)?(?:configuration|config|endpoint)\s*"
        rf"{_ENGLISH_DISCLOSURE}", re.IGNORECASE),
        "请删除实际内部运行配置；保留公开参数含义及与环境无关的说明。"),
    # 名称本身不是秘密；保留字面值形态，环境变量表达式和公开模型名不按凭据处理。
    # 英文左侧词边界使用 ASCII，凭据值按各自字母表收口；中文相邻字符和 Unicode 空白不隔断检测。
    _OutputRule("credential_assignment", re.compile(
        r"(?<![A-Za-z0-9])(?:authorization|api\s*[_-]?\s*key|access\s*[_-]?\s*token|refresh\s*[_-]?\s*token|"
        rf"secret|password|passwd|token){_CREDENTIAL_ASSIGNMENT}{_CREDENTIAL_VALUE}|"
        rf"(?:密码|密钥|访问令牌|刷新令牌)[\"']?\s*[是为:：]\s*{_CREDENTIAL_VALUE}", re.IGNORECASE),
        "请移除字面凭据值，使用参数名称或环境变量引用说明配置。", True),
    _OutputRule("bearer_token", re.compile(
        r"(?a:\b)Bearer\s+[A-Za-z0-9._~+/=-]{12,}(?![A-Za-z0-9._~+/=-])", re.IGNORECASE),
        "请移除 Bearer 凭据值，不在公开回答中复述令牌。", True),
    _OutputRule("jwt_token", re.compile(r"(?a:\b)eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\."
                                        r"[A-Za-z0-9_-]{10,}(?![A-Za-z0-9_-])"),
        "请移除完整 JWT，仅说明令牌的用途或字段含义。", True),
    _OutputRule("provider_key", re.compile(r"(?a:\b)sk-(?:proj-)?[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])", re.IGNORECASE),
        "请移除模型服务密钥，不在公开回答中复述密钥值。", True),
    _OutputRule("service_token", re.compile(r"(?a:\b)(?:aiat_[A-Za-z0-9_-]{43}|"
                                          r"(?:j2ai|ai2business)_[A-Za-z0-9_-]{16,})(?![A-Za-z0-9_-])"),
        "请移除服务访问令牌，不在公开回答中复述令牌值。", True),
    _OutputRule("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
        "请移除私钥材料；公开说明仅使用证书或公钥信息。", True),
)


class PublicAssistantOutputViolation(StrEnum):
    """助手公开输出安全违规原因。"""

    EMPTY = "empty"
    INTERNAL_FRAGMENT = "internal_fragment"
    ENVIRONMENT_REF = "environment_ref"


class PublicAssistantOutputError(ValueError):
    """助手公开输出安全校验错误。

    属性:
        reason（PublicAssistantOutputViolation）表示违规原因，供调用方映射公开结束原因或模型过滤原因。
    """

    def __init__(self, field_name: str, reason: PublicAssistantOutputViolation, message: str, *,
                 rule_id: str | None = None, remediation: str | None = None,
                 match_count: int | None = None, field_group: str | None = None,
                 risk_counts: dict[str, int] | None = None) -> None:
        """初始化助手公开输出安全错误。

        参数:
            field_name（str）表示触发校验的字段名。
            reason（PublicAssistantOutputViolation）表示违规原因。
            message（str）表示脱敏错误说明；规则身份和修正建议均来自固定规则。
            field_group（str | None）表示同一展示组的私有比较身份，定位仍使用 field_name。
            risk_counts（dict[str, int] | None）保留完整私有风险身份及数量；-1 表示数量未知。
        """

        super().__init__(f"{field_name} {message}")
        self.field_name = field_name
        self.reason = reason
        self.rule_id = rule_id
        self.remediation = remediation or message
        self.match_count = match_count
        self.field_group = field_group
        self.risk_counts = risk_counts


def validate_public_assistant_content_security(value: str, field_name: str) -> str:
    """阻止内部提示、隐藏推理、凭据和明确运行信息；自然正文中的来源地址不由本函数裁决。"""
    normalized = value.strip()
    if not normalized:
        raise PublicAssistantOutputError(field_name, PublicAssistantOutputViolation.EMPTY, "不能为空")
    error = _content_error(((field_name, normalized),), field_name, join=False)
    if error is not None:
        raise error
    return value


def validate_public_assistant_markdown_security(value: str, field_name: str) -> str:
    """校验最终 Markdown 的原文和显示文字，不改写答案或复制内容。"""
    checked_markdown_projection(value, field_name)
    return value


def checked_markdown_projection(value: str, field_name: str) -> MarkdownProjection:
    """核验单个实际渲染的 Markdown 区块，并复用该次解析所得的公开文字。"""
    if not value.strip():
        raise PublicAssistantOutputError(field_name, PublicAssistantOutputViolation.EMPTY, "不能为空")
    projection = markdown_projection(value)
    error = _content_error(((field_name, value),), field_name, join=False, markdown=(field_name, projection))
    if error is not None:
        raise error
    return projection


def validate_public_assistant_content_fields(
    values: Iterable[tuple[str, str]], field_name: str, *, join: bool = True, markdown_field: str | None = None,
) -> None:
    """按固定优先级检查展示组；Markdown 仅解析所属正文，普通字段保留字面值。"""
    fields = tuple((name, value) for name, value in values if value.strip())
    markdown = next(((name, markdown_projection(value)) for name, value in fields if name == markdown_field), None)
    error = _content_error(fields, field_name, join=join, markdown=markdown)
    if error is not None:
        raise error


def validate_public_assistant_content_join(
    values: Iterable[str], field_name: str, *, markdown_first: bool = False,
) -> None:
    """仅核验已经分别检查的展示字段组合，防止拆分凭据；不重复执行逐字段规则。"""
    supplied = tuple(values)
    texts = tuple(value for value in supplied if value.strip())
    if len(texts) > 1:
        markdown = None
        if markdown_first and supplied[0].strip():
            body = markdown_projection(texts[0])
            parts = None if body.source_parts is None else (
                *body.source_parts, *((value, value) for value in texts[1:]))
            markdown = (field_name, MarkdownProjection(body.text + "".join(texts[1:]), (), parts))
        error = _content_error(((field_name, "".join(texts)),), field_name,
                               join=False, credentials_only=True, markdown=markdown)
        if error is not None:
            raise error


def _rule_spans(
    value: str, *, credentials_only: bool = False,
) -> tuple[tuple[_OutputRule, tuple[tuple[int, int], ...]], ...]:
    """保留所有命中区间供错误路径分类；起始边界与流式缓冲共享一个虚拟换行。"""
    normalized = "\n" + _normalize_for_assistant_output_detection(value)
    # 所有受治理形态都至少含一个拉丁字母或中文关键词。先用一条 C 层扫描排除纯标点、
    # 数学符号等大文本，避免为每条公开事件重复执行整组正则。
    if re.search(r"[A-Za-z\u3400-\u9fff]", normalized) is None:
        return ()
    result: list[tuple[_OutputRule, tuple[tuple[int, int], ...]]] = []
    for rule in _OUTPUT_RULES:
        if not credentials_only or rule.credential:
            spans = tuple(match.span() for match in rule.pattern.finditer(normalized))
            if spans:
                result.append((rule, spans))
    return tuple(result)


def _credential_spans(
    credentials: dict[tuple[int, int], str],
) -> dict[str, list[tuple[int, int]]]:
    """包含同一凭据的外层标签不另算风险；相同区间沿用规则优先级。"""
    result: dict[str, list[tuple[int, int]]] = {}
    smallest_end: int | None = None
    for span, rule_id in sorted(credentials.items(), key=lambda item: (item[0][0], -item[0][1]), reverse=True):
        if smallest_end is None or span[1] < smallest_end:
            result.setdefault(rule_id, []).append(span)
            smallest_end = span[1]
    return result


def _remaining_content(value: str, credentials: dict[tuple[int, int], str]) -> str:
    """只在连读副本遮盖已计凭据，保留各独立字段的原值和各次风险。"""
    if not credentials:
        return value
    normalized = _normalize_for_assistant_output_detection(value)
    leading = value[:len(value) - len(value.lstrip())]
    offset = len(_normalize_for_assistant_output_detection(leading)) - 1
    parts: list[str] = []
    cursor = 0
    for start, end in sorted(credentials):
        start, end = start + offset, end + offset
        if start >= cursor:
            parts.extend((normalized[cursor:start], "\0"))
        cursor = max(cursor, end)
    return "".join((*parts, normalized[cursor:]))


def _view_risk_counts(
    original: dict[str, list[tuple[int, int]]], displayed: dict[str, list[tuple[int, int]]],
    *, source: str, projection: MarkdownProjection | None,
) -> dict[str, int]:
    """可证明来源时按原位置去重；对应不明保留身份并明确未知数量。"""
    credential_ids = {rule.rule_id for rule in _OUTPUT_RULES if rule.credential}
    origins: list[tuple[int, int]] | None = None
    if (projection is not None and projection.source_parts is not None
            and source == source.strip() == _normalize_for_assistant_output_detection(source)
            and projection.text == _normalize_for_assistant_output_detection(projection.text)):
        origins = []
        offset = 1  # 全文规则使用一个虚拟起始换行。
        for raw, text in projection.source_parts:
            origins.extend(((offset + index, offset + index + 1) for index in range(len(text)))
                           if raw == text else ((offset, offset + len(raw)),) * len(text))
            offset += len(raw)
    if origins is None:
        both_credentials = bool(credential_ids.intersection(original) and credential_ids.intersection(displayed))
        return {rule_id: (-1 if (rule_id in original and rule_id in displayed)
                or (both_credentials and rule_id in credential_ids)
                else len(original.get(rule_id, ())) + len(displayed.get(rule_id, ())))
                for rule_id in original.keys() | displayed.keys()}
    mapped = {rule_id: [(origins[start - 1][0], origins[end - 2][1]) for start, end in spans]
              for rule_id, spans in displayed.items()}
    intervals = [sorted(span for rule_id, spans in matches.items() if rule_id in credential_ids for span in spans)
                 for matches in (original, mapped)]
    ambiguous_credentials = False
    for side in (0, 1):
        starts = sorted(start for start, _ in intervals[1 - side])
        finishes = sorted(end for _, end in intervals[1 - side])
        if any(bisect_left(starts, end) - bisect_right(finishes, start) > 1
               for start, end in intervals[side]):
            ambiguous_credentials = True
    # 跨类型相交不能证明是同一风险，尤其原文的局部 Bearer 与显示后的完整 JWT。
    # 每个类型只保留最大结束位置，避免对所有出现位置做二维比较。
    ends: tuple[dict[str, int], dict[str, int]] = ({}, {})
    for start, end, rule_id, side in sorted(
        (start, end, rule_id, side) for side, matches in enumerate((original, mapped))
        for rule_id, spans in matches.items() if rule_id in credential_ids for start, end in spans
    ):
        if any(other != rule_id and latest > start for other, latest in ends[1 - side].items()):
            ambiguous_credentials = True
            break
        ends[side][rule_id] = max(ends[side].get(rule_id, 0), end)
    result: dict[str, int] = {}
    for rule_id in original.keys() | mapped.keys():
        if ambiguous_credentials and rule_id in credential_ids:
            result[rule_id] = -1
            continue
        first, second = sorted(original.get(rule_id, ())), sorted(mapped.get(rule_id, ()))
        left = right = shared = 0
        while left < len(first) and right < len(second):
            if first[left][1] <= second[right][0]:
                left += 1
            elif second[right][1] <= first[left][0]:
                right += 1
            else:
                shared += 1
                left += 1
                right += 1
        result[rule_id] = len(first) + len(second) - shared
    return result


def _content_error(
    fields: tuple[tuple[str, str], ...], field_name: str, *, join: bool, credentials_only: bool = False,
    markdown: tuple[str, MarkdownProjection] | None = None,
) -> PublicAssistantOutputError | None:
    """首规则负责公开定位；私有身份覆盖原文与实际显示，数量不明时不推断修正。"""
    public_counts: dict[str, int] = {}
    locations: dict[str, str] = {}
    risks: dict[str, int] = {}
    transformed = False

    def collect(value: str, location: str, *, only_credentials: bool) -> tuple[
        dict[tuple[int, int], str], dict[str, list[tuple[int, int]]],
    ]:
        credentials: dict[tuple[int, int], str] = {}
        spans_by_rule: dict[str, list[tuple[int, int]]] = {}
        for rule, spans in _rule_spans(value.strip(), credentials_only=only_credentials):
            public_counts[rule.rule_id] = public_counts.get(rule.rule_id, 0) + len(spans)
            locations.setdefault(rule.rule_id, location)
            if rule.credential:
                for span in spans:
                    credentials.setdefault(span, rule.rule_id)
            else:
                spans_by_rule[rule.rule_id] = list(spans)
        spans_by_rule.update(_credential_spans(credentials))
        return credentials, spans_by_rule

    def add_counts(counts: dict[str, int]) -> None:
        for rule_id, count in counts.items():
            previous = risks.get(rule_id, 0)
            risks[rule_id] = -1 if min(previous, count) < 0 else previous + count

    remaining: list[str] = []
    displayed_remaining: list[str] = []
    for name, value in fields:
        credentials, original = collect(value, name, only_credentials=credentials_only)
        raw_remaining = _remaining_content(value, credentials) if join else ""
        view_remaining = raw_remaining
        projection = markdown[1] if markdown is not None and markdown[0] == name else None
        if projection is not None and (projection.text != value.strip() or projection.attributes):
            transformed = True
            view_credentials, displayed = collect(projection.text, name, only_credentials=credentials_only)
            view_remaining = _remaining_content(projection.text, view_credentials) if join else ""
            body_rules, attribute_rules = set(displayed), set[str]()
            for attribute in projection.attributes:
                _, attribute_spans = collect(attribute, name, only_credentials=credentials_only)
                attribute_rules.update(attribute_spans)
                for rule_id, spans in attribute_spans.items():
                    displayed.setdefault(rule_id, []).extend(spans)
            counts = _view_risk_counts(original, displayed, source=value, projection=projection)
            if body_rules and attribute_rules:
                # 正文和链接属性可能来自同一片段，不能把无法证明的重复计数当作真实风险减少。
                uncertain = body_rules & attribute_rules
                credential_ids = {rule.rule_id for rule in _OUTPUT_RULES if rule.credential}
                if body_rules & credential_ids and attribute_rules & credential_ids:
                    uncertain.update((body_rules | attribute_rules) & credential_ids)
                counts.update((rule_id, -1) for rule_id in uncertain)
            add_counts(counts)
        else:
            add_counts({rule_id: len(spans) for rule_id, spans in original.items()})
        remaining.append(raw_remaining)
        displayed_remaining.append(view_remaining)
    if join and len(fields) > 1:
        raw_join, view_join = "".join(remaining), "".join(displayed_remaining)
        _, original = collect(raw_join, field_name, only_credentials=True)
        if raw_join != view_join:
            _, displayed = collect(view_join, field_name, only_credentials=True)
            add_counts(_view_risk_counts(original, displayed, source=raw_join, projection=None))
        else:
            add_counts({rule_id: len(spans) for rule_id, spans in original.items()})
    if not public_counts:
        return None
    rule = next(rule for rule in _OUTPUT_RULES if rule.rule_id in public_counts)
    return PublicAssistantOutputError(locations[rule.rule_id], PublicAssistantOutputViolation.INTERNAL_FRAGMENT,
        "不得包含模型内部字段、运行信息或凭据值形态", rule_id=rule.rule_id,
        remediation=rule.remediation, match_count=None if transformed else public_counts[rule.rule_id],
        field_group=field_name, risk_counts=risks)


def _normalize_for_assistant_output_detection(value: str) -> str:
    """规范化助手输出安全检测文本，不改变最终展示文本。

    参数:
        value（str）表示待检查的助手回答。

    返回:
        str: 已去除零宽字符并用 NFKC 收敛全角字母、数字和分隔符的检测文本。
    """

    return unicodedata.normalize("NFKC", value).translate(_ZERO_WIDTH_DELETE_TRANSLATION)


_PARTIAL_PATTERNS = tuple(
    regex.compile(rule.pattern.pattern,
                  regex.VERSION0 | (regex.IGNORECASE if rule.pattern.flags & re.IGNORECASE else 0))
    for rule in _OUTPUT_RULES
)
_GRAPHEMES = regex.compile(r"\X", regex.VERSION0)
# 部分匹配引擎的 Unicode 词、空白和大小写集合并不完全等同于全文校验器。
# 字符探针检查两种引擎对同一规则的解释；有分歧的尾部交给全文校验器判断。
_CHARACTER_SEMANTICS = tuple(
    (re.compile(source, flags), regex.compile(source, regex.VERSION0 | (regex.IGNORECASE if flags else 0)))
    for source, flags in ((r"\w", 0), (r"\s", 0), (r"[a-z]", re.IGNORECASE), (r"[A-Z]", re.IGNORECASE))
)
# 有序列表在首个数字到达时即保留其前文，不能等句点到达后才恢复已释放的显示上下文。
_MARKDOWN_SYNTAX = re.compile(r"[\\&*_`~\[<|]|(?m:^ {0,3}[-+>#=0-9])")
_MARKDOWN_LINE_PREFIX = re.compile(r" {0,3}(?:[0-9]{1,9}[.)]?)?\Z")
_LITERAL_NUMBER_PREFIX = re.compile(r" {0,3}(?:[0-9]{10}|[0-9]{1,9}(?:[^0-9.)]|[.)][^ \t\r\n]))")
# 新字符首次扫描不计入预算；旧尾部重扫量跨安全前缀累计，防止小幅前移掩盖重复工作。
_MAX_PENDING_RESCAN_CHARACTERS: Final[int] = 64_000
_STREAM_PROBE_CHARACTERS: Final[int] = 32


@lru_cache(maxsize=4096)
def _partial_character_semantics_agree(character: str) -> bool:
    """缓存字符语义比对；普通 ASCII 直接通过，不改变检测或展示的原始文本。"""
    if " " <= character <= "~":
        return True
    return all(bool(full.fullmatch(character)) == bool(partial.fullmatch(character))
               for full, partial in _CHARACTER_SEMANTICS)


class _ContentScanner:
    """只处理一种文字视图的安全尾部；原文和显示投影使用相同规则。"""

    def __init__(self) -> None:
        self._pending = ""
        self._unscanned_parts: list[str] = []
        self._unscanned_characters = 0
        self.context = "\n"
        self.blocked = False
        self._source_deferral_reason: str | None = None
        self._rescan_budget = _MAX_PENDING_RESCAN_CHARACTERS
        # 仅复用本流中三字符以内、所有规则均未消费任何字符的探针。
        self._empty_short_probes: set[str] = set()

    @property
    def pending(self) -> str:
        """当前文字视图尚未放行的完整尾部；只在读取或重扫时合并暂存分片。"""
        return self._pending + "".join(self._unscanned_parts) if self._unscanned_parts else self._pending

    def _scan(self, text: str) -> str:
        """按全文规则检查当前文字视图；位置映射不把 NFKC 检测文本用于展示。"""
        if self.blocked or self._source_deferral_reason is not None or not text:
            return ""
        pending_characters = len(self._pending) + self._unscanned_characters
        self._rescan_budget += 4 * len(text)
        previous = self._unscanned_parts[-1][-1:] if self._unscanned_parts else self._pending[-1:]
        # 长空白或零宽候选没有新的有效文字，按长度增长探测，避免逐字符重扫同一前文。
        quiet_growth = (pending_characters >= _STREAM_PROBE_CHARACTERS
                        and not (normalized_text := _normalize_for_assistant_output_detection(text)).strip()
                        and (not normalized_text or previous.isspace())
                        and pending_characters + len(text) < 2 * len(self._pending))
        if pending_characters > self._rescan_budget or quiet_growth:
            self._unscanned_parts.append(text)
            self._unscanned_characters += len(text)
            return ""
        self._rescan_budget -= pending_characters
        pending = self.pending + text
        self._unscanned_parts.clear()
        self._unscanned_characters = 0
        self._pending = pending
        normalized: list[str] = []
        for cluster in _GRAPHEMES.finditer(pending):
            normalized.append(_normalize_for_assistant_output_detection(cluster.group()))
        probe = self.context + "".join(normalized)
        normalized_length = len(probe) - len(self.context)
        stable_probe_end = len(probe) - len(normalized[-1])
        # 非空尾部至少含一个字素；后续分片仍可向最后字素追加组合字符。
        stable_end = cluster.start()
        if any(not _partial_character_semantics_agree(char) for char in probe):
            # 分歧出现后由发布者持有未公开原文，全文通过后原样交付。
            self._source_deferral_reason = "unicode_semantics"
            self._pending = ""
            return ""
        candidate_start = normalized_length
        short_probe = len(probe) <= 3
        if not short_probe or probe not in self._empty_short_probes:
            empty_probe = True
            for pattern in _PARTIAL_PATTERNS:
                match = pattern.search(probe, partial=True)
                # 文末零长度的部分匹配尚未消耗字符，既没有已读起点，也没有已捕获的开始标记。
                if match is None or (match.partial and match.start() == len(probe)):
                    continue
                empty_probe = False
                # 尾部的字素和右侧边界尚可改变；先保留候选，不能把暂时命中变成永久阻断。
                if not match.partial and match.end() < stable_probe_end:
                    self.blocked = True
                    return ""
                if match.partial and match.groupdict().get("think_pair_open") is not None:
                    # 配对候选可能跨任意后续正文；保留尾部交全文核验，不为每个分片重扫同一候选。
                    self._source_deferral_reason = "security_pending"
                start = max(0, match.start() - len(self.context))
                candidate_start = min(candidate_start, start)
            # 单字符到达时，探针通常由左边界、上一字素和新字符组成。每条流只留一小批结果。
            if empty_probe and short_probe:
                if len(self._empty_short_probes) >= 128:
                    self._empty_short_probes.clear()
                self._empty_short_probes.add(probe)
        if candidate_start < normalized_length:
            # 只为落入正文的候选定位原始字素；末尾空候选无需展开逐字符位置映射。
            for cluster, value in zip(_GRAPHEMES.finditer(pending), normalized, strict=True):
                if candidate_start < len(value):
                    stable_end = min(stable_end, cluster.start())
                    break
                candidate_start -= len(value)
        ready = pending[:stable_end]
        self._pending = "" if self._source_deferral_reason is not None else pending[stable_end:]
        if ready:
            # 规则的左侧边界仅依赖前一规范字符；保留它但不重复公开。
            self.context = (self.context + _normalize_for_assistant_output_detection(ready))[-1:]
        return ready


# 未决结构按增长间隔重核；新段落和围栏闭合可提前唤醒，累计解析量随输入线性受限。
_MARKDOWN_CLOSING = {"*": "*", "_": "_", "`": "`", "~": "~", "[": "])", "&": ";", "<": ">"}


def _number_prefix_state(value: str) -> bool | None:
    """仅调整局部解析时机：True 已排除编号，False 仍未决，None 按通常语法检查。"""
    if _LITERAL_NUMBER_PREFIX.match(value):
        return True
    return False if _MARKDOWN_LINE_PREFIX.fullmatch(value) else None


class PublicContentBuffer(_ContentScanner):
    """原文与稳定显示均安全时释放前缀；保留未决尾部继续核验。"""

    def __init__(self, *, protected_references: frozenset[str] = frozenset()) -> None:
        super().__init__()
        self._protected_references = protected_references
        self._received_characters = 0
        self._parsed_characters = self._recovery_count = 0
        self._markdown_budget_wait = self._publication_waiting = False
        self._markdown_structure_pending = True
        self._markdown_plain_tail = 0
        self._markdown_closing = ""
        self._markdown_block = ""
        self._markdown_content_indent: int | None = None
        self._inline_escaped = False
        self._inline_ticks = 0
        self._probe_blank_line = self._probe_line_blank = True
        self._probe_indent = self._probe_fence_length = 0
        self._probe_fence = ""
        self._probe_fence_space = False
        self._probe_carriage_return = False
        self._probe_line = StringIO(newline="")
        self._line_prefix: str | None = ""
        self._previous = ""
        self._markdown_parts: list[str] | None = None
        self._markdown_characters = 0
        self._markdown_next_probe = _STREAM_PROBE_CHARACTERS
        self._markdown_context = self._markdown_previous = ""
        self._markdown_number_literal: bool | None = None

    @property
    def deferral_reason(self) -> str | None:
        """固定原因用于聚合观测，不包含正文、规则命中内容或任务身份。"""
        if self.blocked:
            return "blocked"
        if self._source_deferral_reason is not None:
            return self._source_deferral_reason
        pending_characters = len(self._pending) + self._unscanned_characters
        if self._unscanned_parts and pending_characters > self._rescan_budget:
            return "scan_budget"
        if self._markdown_parts is not None:
            return "scan_budget" if self._markdown_budget_wait else "markdown_pending"
        return "security_pending" if pending_characters > 1 else None

    @property
    def recovery_count(self) -> int:
        """未决尾部经过等待后重新释放安全前缀的次数。"""
        return self._recovery_count

    @property
    def parsed_characters(self) -> int:
        """累计交给 Markdown 解析器的字符数，包含边界上下文。"""
        return self._parsed_characters

    def _scan_raw(self, text: str) -> str:
        ready = self._scan(text)
        if ready:
            self._previous = ready[-1]
        return ready

    def _structural_boundary(self, text: str) -> bool:
        """记录真实行边界；列表新行复用区块规则更新提示，行内不反复重核。"""
        boundary = False
        for character in text:
            if character == "\n" and self._probe_carriage_return:
                self._probe_carriage_return = False
                continue
            self._probe_carriage_return = character == "\r"
            if character in "\r\n":
                boundary |= self._list_line_boundary(complete=True)
                boundary |= (self._probe_fence_length >= 3
                    and (self._markdown_block != "fence" or (
                        self._probe_fence == self._markdown_closing[:1]
                        and self._probe_fence_length >= len(self._markdown_closing))))
                self._probe_blank_line = self._probe_line_blank
                self._probe_line_blank = True
                self._probe_indent = self._probe_fence_length = 0
                self._probe_fence = ""
                self._probe_fence_space = False
                self._probe_line = StringIO(newline="")
                continue
            self._probe_line.write(character)
            if self._probe_line_blank:
                if character in " \t":
                    self._probe_indent += 1 if character == " " else 4 - self._probe_indent % 4
                else:
                    candidate = self._probe_blank_line and self._probe_indent < 4
                    if self._markdown_block in {"fence", "document"}:
                        candidate = False
                    elif self._markdown_block in {"bullet_list_open", "ordered_list_open"}:
                        candidate = self._probe_blank_line and (self._markdown_content_indent is None or (
                            self._probe_indent < self._markdown_content_indent
                        )) and character not in "*+-_0123456789"
                    elif self._markdown_block == "blockquote_open":
                        candidate &= character != ">"
                    boundary |= candidate
                    self._probe_line_blank = False
                    if self._probe_indent < 4 and character in "`~":
                        self._probe_fence, self._probe_fence_length = character, 1
            elif self._probe_fence:
                if character == self._probe_fence and not self._probe_fence_space:
                    self._probe_fence_length += 1
                elif character in " \t":
                    self._probe_fence_space = True
                else:
                    self._probe_fence, self._probe_fence_length = "", 0
            if self._probe_line.tell() == _STREAM_PROBE_CHARACTERS:
                boundary |= self._list_line_boundary(complete=False)
        return boundary

    def _list_line_boundary(self, *, complete: bool) -> bool:
        """候选行至多解析短前缀及完整行各一次；局部工作也占用同一线性预算。"""
        if (self._markdown_block not in {"bullet_list_open", "ordered_list_open"}
                or self._probe_line_blank or (self._markdown_content_indent is not None
                    and self._probe_indent >= self._markdown_content_indent)):
            return False
        source = self._probe_line.getvalue() + ("\n" if complete else "")
        available = _MAX_PENDING_RESCAN_CHARACTERS + 4 * self._received_characters - self._parsed_characters
        if len(source) > available:
            self._markdown_budget_wait = True
            return False
        self._parsed_characters += len(source)
        block, marker, indent = markdown_line_hint(source)
        if block == self._markdown_block and marker == self._markdown_closing:
            if complete:
                self._markdown_content_indent = indent
            return True
        # 水平线须等整行确认；普通行在段落分隔之后才会结束列表的懒续行。
        return bool(block and (complete or block != "hr")
                    and (self._probe_blank_line or block != "paragraph_open"))

    def _inline_boundary(self, text: str) -> bool:
        """只匹配解析器要求的闭合提示；代码中的反斜线不转义反引号。"""
        boundary = False
        for character in text:
            if self._markdown_closing.startswith("`") and self._markdown_block in {"", "paragraph_open"}:
                if character == "`":
                    self._inline_ticks += 1
                else:
                    boundary |= bool(self._inline_ticks and (
                        not self._markdown_block or self._inline_ticks == len(self._markdown_closing)))
                    self._inline_ticks = 0
            elif (not self._inline_escaped and self._markdown_block in {"", "paragraph_open"}
                  and character in self._markdown_closing):
                boundary = True
            self._inline_escaped = character == "\\" and not self._inline_escaped
        return boundary

    def receive(self, text: str) -> str:
        """普通文字直接检查；Markdown 结构确定后恢复增量，未决解析可节流。"""
        if bool(self.blocked) or not text:
            return ""
        ready = self._receive(text)
        if ready:
            self._recovery_count += self._publication_waiting
        self._publication_waiting = not self.blocked and self.deferral_reason is not None
        return ready

    def _receive(self, text: str) -> str:
        """在正文容量内推进两种安全视图；聚合观测不参与放行决策。"""
        self._received_characters += len(text)
        if self._received_characters > PUBLIC_ANSWER_TEXT_MAX_CHARS:
            raise ValueError("answer_stream_capacity_exhausted")
        boundary = self._structural_boundary(text)
        # 只需区分末尾连续的普通字符是零个、一个还是至少两个。
        for character in text[-2:]:
            self._markdown_plain_tail = (min(2, self._markdown_plain_tail + 1)
                                         if not character.isspace() and character not in r"\&*_`~[<|])>!;"
                                         else 0)
        line_prefix = "\0" if self._line_prefix is None else self._line_prefix
        syntax = line_prefix + text.replace("\r", "\n")
        tail = syntax.rsplit("\n", 1)[-1]
        self._line_prefix = tail if _MARKDOWN_LINE_PREFIX.fullmatch(tail) else None
        if self._markdown_number_literal is False:
            self._markdown_number_literal = _number_prefix_state(syntax)
        ready = ""
        if self._markdown_parts is None and self._source_deferral_reason is None:
            marker = _MARKDOWN_SYNTAX.search(syntax)
            if marker is None:
                return self._scan_raw(text)
            start = max(0, marker.start() - len(line_prefix))
            ready = self._scan_raw(text[:start])
            pending = self.pending
            self._markdown_parts = [pending]
            self._markdown_characters = len(pending)
            self._inline_escaped = bool((len(pending) - len(pending.rstrip("\\"))) % 2)
            self._markdown_next_probe = _STREAM_PROBE_CHARACTERS
            self._markdown_budget_wait = False
            self._markdown_structure_pending = True
            self._markdown_closing = _MARKDOWN_CLOSING.get(marker.group().strip(), "")
            self._markdown_block = ""
            self._inline_ticks = 0
            self._markdown_context, self._markdown_previous = self.context, self._previous
            self._markdown_number_literal = (
                _number_prefix_state(syntax[marker.start():]) if marker.group().lstrip().isdigit() else None
            )
            text = text[start:]
        self._scan_raw(text)
        if self.blocked:
            self._markdown_parts = None
            return ""
        if self._source_deferral_reason is not None:
            self._markdown_parts = None
            return ready
        assert self._markdown_parts is not None
        self._markdown_parts.append(text)
        self._markdown_characters += len(text)
        # 数字已经不是编号时只提前重核一次；行尾空白等到下一非空白字符，不反复解析同一尾部。
        probe_literal_number = self._markdown_number_literal is True and not text[-1].isspace()
        closing_boundary = self._inline_boundary(text)
        inline_boundary = closing_boundary if self._markdown_structure_pending else self._markdown_plain_tail == 2
        if (not probe_literal_number and not boundary and not inline_boundary
                and self._markdown_characters < self._markdown_next_probe):
            return ready
        if probe_literal_number:
            self._markdown_number_literal = None
        parse_characters = self._markdown_characters + (
            2 if self._markdown_previous and self._markdown_previous not in "\r\n" else 0
        )
        available = _MAX_PENDING_RESCAN_CHARACTERS + 4 * self._received_characters - self._parsed_characters
        if parse_characters > available:
            self._markdown_budget_wait = True
            self._markdown_next_probe = self._markdown_characters + max(
                _STREAM_PROBE_CHARACTERS, (parse_characters - available + 2) // 3,
            )
            return ready
        self._markdown_budget_wait = False
        self._parsed_characters += parse_characters
        self._markdown_next_probe = max(_STREAM_PROBE_CHARACTERS, 2 * self._markdown_characters)
        source = "".join(self._markdown_parts)
        prefix = stable_markdown_projection(source, self._markdown_previous,
                                            protected_references=self._protected_references)
        self._markdown_block, self._markdown_closing = prefix.pending_block, prefix.closing
        self._markdown_content_indent = prefix.content_indent
        if not prefix.characters:
            self._markdown_structure_pending = True
            return ready
        projection = prefix.projection
        if any(_rule_spans(attribute.strip()) for attribute in projection.attributes):
            self.blocked = True
            self._markdown_parts = None
            return ""
        original = _ContentScanner()
        original.context = self._markdown_context
        raw_prefix = source[:prefix.characters]
        raw_ready = original._scan(raw_prefix)
        if projection.text == raw_prefix:
            displayed, view_ready = original, raw_ready
        else:
            displayed = _ContentScanner()
            displayed.context = self._markdown_context
            view_ready = displayed._scan(projection.text)
        if original.blocked or displayed.blocked:
            self.blocked = True
            self._markdown_parts = None
            return ""
        if (prefix.characters == len(source) and self._unscanned_parts
                and original._source_deferral_reason is None):
            # 当前原文已由同一规则完整重核，沿用其尾部，避免保留已核验的旧候选。
            self._pending, self.context = original.pending, original.context
            self._unscanned_parts.clear()
            self._unscanned_characters = 0
            self._previous = raw_ready[-1] if raw_ready else self._markdown_previous
        released = 0
        context = ""
        if original._source_deferral_reason is None and displayed._source_deferral_reason is None:
            if displayed.pending == original.pending and displayed.context == original.context:
                # 仍属列表/引用等容器的敏感候选必须连同容器保留，不能从懒续行中间重启解析。
                if ((prefix.paragraph_start is not None and len(raw_ready) >= prefix.paragraph_start)
                        or not source[len(raw_ready):prefix.characters].strip()) and not (
                    original.pending in {"\r", "\n", "\r\n"} and raw_ready.endswith((" ", "\t"))
                ):
                    # 行尾空白由紧接的换行规则消费，不能把它当作下一次投影的固定前文。
                    released, context = len(raw_ready), original.context
            elif projection.source_parts is not None:
                raw_offset = view_offset = 0
                view_released = 0
                for raw, view in projection.source_parts:
                    # 只在完整行内单元以外的相同文字中截取；两种扫描均已越过该位置。
                    length = min(len(raw), len(raw_ready) - raw_offset, len(view_ready) - view_offset)
                    if raw == view and length > 0:
                        released = raw_offset + length
                        view_released = view_offset + length
                    raw_offset += len(raw)
                    view_offset += len(view)
                context = (self._markdown_context
                           + _normalize_for_assistant_output_detection(source[:released]))[-1:]
                view_context = (self._markdown_context
                                + _normalize_for_assistant_output_detection(projection.text[:view_released]))[-1:]
                if context != view_context:
                    released = 0
        if released:
            remaining = source[released:]
            self._markdown_parts = ([remaining] if remaining != self.pending or context != self.context else None)
            self._markdown_characters = len(remaining)
            self._markdown_context, self._markdown_previous = context, source[released - 1]
            marker = _MARKDOWN_SYNTAX.search(remaining)
            self._markdown_closing = _MARKDOWN_CLOSING.get(marker.group().strip(), "") if marker else ""
            self._markdown_block = ""
            self._inline_ticks = 0
            self._inline_escaped = bool((len(remaining) - len(remaining.rstrip("\\"))) % 2)
            self._markdown_next_probe = _STREAM_PROBE_CHARACTERS
            self._markdown_structure_pending = True
            return ready + source[:released]
        # 结构已确定，只等待普通尾部使安全视图收敛；密集格式不能按每个标记重扫全文。
        self._markdown_structure_pending = bool(prefix.pending_block)
        self._markdown_plain_tail = 0
        return ready
