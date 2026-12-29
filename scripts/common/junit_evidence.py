"""从稳定文件或字节快照解析被动 JUnit，并交付不可变 testcase 证据。

文件父链、链接、Windows 写入排他和读取期身份由 ``stable_file_input`` 统一拥有；本模块只拥有
JUnit XML 的封闭结构、资源预算、case identity 与唯一终态。已读取快照由调用方核验来源。
"""

from __future__ import annotations

import codecs
import xml.parsers.expat as expat
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Final, Literal

from scripts.common.stable_file_input import (
    StableFileInputError,
    StableFileReader,
    consume_stable_regular_file,
)

# 字节上限保护日志体积；case/元素/字段上限分别约束对象数、CPU 和单字段放大，不能互相替代。
_MAX_JUNIT_BYTES: Final[int] = 64 * 1024 * 1024
_XML_READ_CHUNK_BYTES: Final[int] = 64 * 1024
_MAX_JUNIT_CASES: Final[int] = 20_000
# pytest、Vitest 的合法 case 最深为 properties/property 五层，每个 case 预留十个元素。
_MAX_XML_ELEMENTS: Final[int] = _MAX_JUNIT_CASES * 10
_MAX_XML_DEPTH: Final[int] = 5
_MAX_IDENTITY_CHARACTERS: Final[int] = 4_096
_MAX_ATTRIBUTES_PER_ELEMENT: Final[int] = 32
_MAX_ATTRIBUTE_CHARACTERS: Final[int] = 64 * 1024

JUnitOutcome = Literal["passed", "skipped", "failure", "error"]

_TERMINAL_OUTCOME_BY_TAG: Final[dict[str, JUnitOutcome]] = {
    "error": "error",
    "failure": "failure",
    "skipped": "skipped",
}
_TEXT_ELEMENTS: Final[frozenset[str]] = frozenset(
    {"skipped", "failure", "error", "system-out", "system-err"}
)
_ALLOWED_CHILDREN: Final[dict[str, frozenset[str]]] = {
    "testsuites": frozenset({"testsuite"}),
    "testsuite": frozenset(
        {"properties", "testcase", "system-out", "system-err"}
    ),
    "properties": frozenset({"property"}),
    "property": frozenset(),
    "testcase": frozenset(
        {"properties", "skipped", "failure", "error", "system-out", "system-err"}
    ),
    "skipped": frozenset(),
    "failure": frozenset(),
    "error": frozenset(),
    "system-out": frozenset(),
    "system-err": frozenset(),
}


@dataclass(frozen=True, slots=True)
class JUnitCaseEvidence:
    """保存一条规范 testcase identity、唯一终态及可选被动耗时遥测。"""

    classname: str
    name: str
    outcome: JUnitOutcome
    duration_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class JUnitEvidenceSnapshot:
    """保存同一次稳定流式解析形成的文档顺序 testcase 闭包。"""

    cases: tuple[JUnitCaseEvidence, ...]

    @property
    def passed_count(self) -> int:
        """返回快照中没有失败、错误或跳过终态的 testcase 数量。

        返回:
            int: ``outcome`` 为 ``passed`` 的不可变 case 数量。
        """

        return sum(case.outcome == "passed" for case in self.cases)


class _JUnitStreamState:
    """在 Expat 事件流上维护封闭层级、资源预算和当前 testcase 终态。"""

    def __init__(self) -> None:
        """初始化空的元素栈、identity 集与不可变 case 构建区。"""

        self._stack: list[str] = []
        self._root_seen = False
        self._element_count = 0
        self._identities: set[tuple[str, str]] = set()
        self._cases: list[JUnitCaseEvidence] = []
        self._active_case_identity: tuple[str, str] | None = None
        self._active_case_outcome: JUnitOutcome | None = None
        self._active_case_duration_seconds: float | None = None

    def start_element(self, name: str, attributes: dict[str, str]) -> None:
        """验证一个开始元素的 namespace、父子关系、字段预算与 case identity。

        参数:
            name（str）表示 Expat 交付的元素限定名；任何 namespace 展开都会被拒绝。
            attributes（dict[str, str]）表示该元素已解码的 XML 属性集合。

        异常:
            ValueError: 元素超预算、结构不闭合或 testcase identity 非规范时抛出。
        """

        _validate_unqualified_xml_name(name, label="元素")
        _validate_attributes(attributes)
        self._element_count += 1
        if self._element_count > _MAX_XML_ELEMENTS:
            raise ValueError("JUnit 证据 XML 元素数量超过预算")
        if len(self._stack) >= _MAX_XML_DEPTH:
            raise ValueError("JUnit 证据 XML 层级超过预算")

        if not self._stack:
            if self._root_seen or name not in {"testsuite", "testsuites"}:
                raise ValueError("JUnit 证据根元素非法")
            self._root_seen = True
        else:
            parent = self._stack[-1]
            if name not in _ALLOWED_CHILDREN[parent]:
                raise ValueError(f"JUnit 证据元素结构非法: {parent}/{name}")

        if name == "testcase":
            self._start_testcase(attributes)
        elif name in _TERMINAL_OUTCOME_BY_TAG:
            if self._active_case_identity is None:
                raise ValueError("JUnit 证据 testcase outcome 脱离 case")
            if self._active_case_outcome is not None:
                raise ValueError("JUnit 证据 testcase outcome 冲突")
            self._active_case_outcome = _TERMINAL_OUTCOME_BY_TAG[name]
        self._stack.append(name)

    def end_element(self, name: str) -> None:
        """闭合一个元素，并在 testcase 结束时固化唯一结果。

        参数:
            name（str）表示 Expat 交付的结束元素限定名。

        异常:
            ValueError: 事件栈不闭合或 testcase 缺少活动 identity 时抛出。
        """

        _validate_unqualified_xml_name(name, label="元素")
        if not self._stack or self._stack[-1] != name:
            raise ValueError("JUnit 证据 XML 元素栈不闭合")
        if name == "testcase":
            if self._active_case_identity is None:
                raise ValueError("JUnit 证据 testcase identity 状态缺失")
            classname, case_name = self._active_case_identity
            outcome = self._active_case_outcome or "passed"
            self._cases.append(
                JUnitCaseEvidence(
                    classname=classname,
                    name=case_name,
                    outcome=outcome,
                    duration_seconds=self._active_case_duration_seconds,
                )
            )
            self._active_case_identity = None
            self._active_case_outcome = None
            self._active_case_duration_seconds = None
        self._stack.pop()

    def character_data(self, data: str) -> None:
        """只允许终态诊断或 stdout/stderr 叶节点携带非空白文本。

        参数:
            data（str）表示 Expat 当前分段交付的已解码字符数据。

        异常:
            ValueError: 结构容器、property 或 testcase 直接携带业务文本时抛出。
        """

        if data.strip() and (not self._stack or self._stack[-1] not in _TEXT_ELEMENTS):
            raise ValueError("JUnit 证据 XML 文本结构非法")

    def snapshot(self) -> JUnitEvidenceSnapshot:
        """在完整 XML 文档结束后交付文档顺序的不可变 case 闭包。

        返回:
            JUnitEvidenceSnapshot: 当前稳定输入中全部 testcase 及其唯一终态。

        异常:
            ValueError: 文档没有根、元素栈未闭合或不含 testcase 时抛出。
        """

        if not self._root_seen or self._stack:
            raise ValueError("JUnit 证据 XML 文档未闭合")
        if not self._cases:
            raise ValueError("JUnit 证据没有 testcase")
        return JUnitEvidenceSnapshot(cases=tuple(self._cases))

    def _start_testcase(self, attributes: dict[str, str]) -> None:
        """验证并登记一个尚未出现终态的 testcase identity。

        参数:
            attributes（dict[str, str]）表示 testcase 的完整 XML 属性集合。

        异常:
            ValueError: case 数量、identity 字段或唯一性不满足证据政策时抛出。
        """

        if len(self._cases) >= _MAX_JUNIT_CASES:
            raise ValueError("JUnit 证据 testcase 数量超过预算")
        classname = _validated_identity_field(attributes.get("classname"), label="classname")
        name = _validated_identity_field(attributes.get("name"), label="name")
        identity = (classname, name)
        if identity in self._identities:
            raise ValueError("JUnit 证据 testcase identity 重复")
        self._identities.add(identity)
        self._active_case_identity = identity
        self._active_case_outcome = None
        self._active_case_duration_seconds = _optional_duration_seconds(attributes.get("time"))


def load_junit_evidence(report_path: Path | bytes) -> JUnitEvidenceSnapshot:
    """从稳定文件或有界字节快照解析 JUnit，并返回不可变 testcase 快照。

    参数:
        report_path（Path | bytes）表示 UTF-8 JUnit XML 普通文件或调用方已核验来源的字节快照。

    返回:
        JUnitEvidenceSnapshot: 按 XML 文档顺序保存的 testcase identity/outcome 闭包。

    异常:
        ValueError: 文件不稳定、资源超限、XML 主动或结构/identity/终态非法时抛出。
    """

    if isinstance(report_path, bytes):
        if not report_path or len(report_path) > _MAX_JUNIT_BYTES:
            raise ValueError("JUnit 证据必须是有界非空输入")
        with BytesIO(report_path) as reader:
            return _parse_junit_stream(reader)
    try:
        return consume_stable_regular_file(
            report_path,
            max_bytes=_MAX_JUNIT_BYTES,
            allow_empty=False,
            consumer=_parse_junit_stream,
        )
    except StableFileInputError as exc:
        raise ValueError(f"JUnit 证据文件不安全：{exc}") from exc


def _parse_junit_stream(reader: StableFileReader | BytesIO) -> JUnitEvidenceSnapshot:
    """消费有界字节流，用 Expat 事件回调解析封闭 JUnit 语义。

    参数:
        reader（StableFileReader | BytesIO）表示稳定文件或字节快照的有界顺序读取器。

    返回:
        JUnitEvidenceSnapshot: 流结束且 XML 完整时形成的不可变 case 快照。

    异常:
        ValueError: 编码、主动 XML、结构、预算或 testcase 语义非法时抛出。
    """

    state = _JUnitStreamState()
    utf8_validator = codecs.getincrementaldecoder("utf-8-sig")("strict")
    parser = expat.ParserCreate(encoding="UTF-8", namespace_separator="}")
    parser.StartElementHandler = state.start_element
    parser.EndElementHandler = state.end_element
    parser.CharacterDataHandler = state.character_data
    parser.StartNamespaceDeclHandler = _reject_namespace
    parser.StartDoctypeDeclHandler = _reject_doctype
    parser.ProcessingInstructionHandler = _reject_processing_instruction
    try:
        while chunk := reader.read(_XML_READ_CHUNK_BYTES):
            utf8_validator.decode(chunk, final=False)
            parser.Parse(chunk, False)
        utf8_validator.decode(b"", final=True)
        parser.Parse(b"", True)
    except UnicodeDecodeError as exc:
        raise ValueError("JUnit 证据必须使用 UTF-8 编码") from exc
    except expat.ExpatError as exc:
        raise ValueError("JUnit 证据不是合法 UTF-8 XML") from exc
    return state.snapshot()


def _validated_identity_field(value: str | None, *, label: str) -> str:
    """验证 testcase identity 字段非空、无边界空白、可打印且长度受限。

    参数:
        value（str | None）表示 XML 属性中可能缺失的原始 identity 字段。
        label（str）表示失败诊断中的 ``classname`` 或 ``name`` 字段名。

    返回:
        str: 未经静默归一化且满足证据身份政策的字段原值。

    异常:
        ValueError: 字段缺失、空白、含不可打印字符或超过长度预算时抛出。
    """

    if value is None or not value or value != value.strip():
        raise ValueError(f"JUnit 证据 testcase {label} 缺失或含边界空白")
    if not value.isprintable():
        raise ValueError(f"JUnit 证据 testcase {label} 含不可打印字符")
    if len(value) > _MAX_IDENTITY_CHARACTERS:
        raise ValueError(f"JUnit 证据 testcase {label} 超过字段预算")
    return value


def _optional_duration_seconds(value: str | None) -> float | None:
    """解析 runner 提供的非负十进制 testcase 秒数；非法遥测不影响执行证据。

    参数:
        value（str | None）表示 JUnit testcase 可选的 time 属性。

    返回:
        float | None: 32 字符内、非负且有限的普通十进制秒数；缺失或非法时为空。
    """

    if value is None or len(value) > 32:
        return None
    whole, dot, fraction = value.partition(".")
    if (
        not whole
        or not whole.isascii()
        or not whole.isdecimal()
        or (dot and (not fraction or not fraction.isascii() or not fraction.isdecimal()))
    ):
        return None
    duration = float(value)
    return duration if duration >= 0.0 and duration != float("inf") else None


def _validate_attributes(attributes: dict[str, str]) -> None:
    """限制单元素属性数量及单字段字符数，并拒绝属性 namespace。

    参数:
        attributes（dict[str, str]）表示 Expat 为一个开始元素交付的属性集合。

    异常:
        ValueError: 属性数量、字段大小或限定名超过被动 XML 预算时抛出。
    """

    if len(attributes) > _MAX_ATTRIBUTES_PER_ELEMENT:
        raise ValueError("JUnit 证据 XML 单元素属性数量超过预算")
    for name, value in attributes.items():
        _validate_unqualified_xml_name(name, label="属性")
        if len(name) > _MAX_IDENTITY_CHARACTERS or len(value) > _MAX_ATTRIBUTE_CHARACTERS:
            raise ValueError("JUnit 证据 XML 属性字段超过预算")


def _validate_unqualified_xml_name(name: str, *, label: str) -> None:
    """拒绝任何带 namespace 展开或前缀的 XML 名称。

    参数:
        name（str）表示 Expat 交付的元素或属性限定名。
        label（str）表示失败诊断中的名称类别。

    异常:
        ValueError: 名称含 namespace separator 或 QName 前缀时抛出。
    """

    if "}" in name or ":" in name:
        raise ValueError(f"JUnit 证据禁止 XML namespace {label}")


def _reject_namespace(prefix: str | None, uri: str | None) -> None:
    """拒绝默认或带前缀 namespace 声明。

    参数:
        prefix（str | None）表示 namespace 前缀；默认 namespace 时为空。
        uri（str | None）表示 namespace URI；解除绑定时可能为空。

    异常:
        ValueError: 任意 namespace 声明都会抛出。
    """

    del prefix, uri
    raise ValueError("JUnit 证据禁止 XML namespace")


def _reject_doctype(
    name: str,
    system_id: str | None,
    public_id: str | None,
    has_internal_subset: int,
) -> None:
    """拒绝 DTD 以及其内部、外部实体声明入口。

    参数:
        name（str）表示 doctype 根名称。
        system_id（str | None）表示可选外部 system identifier。
        public_id（str | None）表示可选外部 public identifier。
        has_internal_subset（int）表示是否声明内部子集。

    异常:
        ValueError: 任意 doctype 声明都会抛出。
    """

    del name, system_id, public_id, has_internal_subset
    raise ValueError("JUnit 证据禁止 DTD 或实体")


def _reject_processing_instruction(target: str, data: str) -> None:
    """拒绝不属于被动 JUnit 数据模型的 XML processing instruction。

    参数:
        target（str）表示 processing instruction 目标名称。
        data（str）表示 processing instruction 携带的原始数据。

    异常:
        ValueError: XML 声明之外的任意 processing instruction 都会抛出。
    """

    del target, data
    raise ValueError("JUnit 证据禁止 XML processing instruction")
