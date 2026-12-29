"""内容寻址位置与固定分段使用的基础值对象。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final

from knowledge_base.domain.foundation.canonical import is_sha256_v1

__all__ = [
    "CANONICAL_SAFE_BOUNDARY_POLICY_ID_V1",
    "FIXED_PROSE_MAXIMUM_TOKENS_V1",
    "NonRetrievableStructureSegmentV1",
    "TableFragmentSegmentV1",
    "FIXED_PROSE_OVERLAP_TOKENS_V1",
    "FIXED_PROSE_TARGET_TOKENS_V1",
    "ContentAddressedObjectLocationV1",
    "ContentContractError",
    "FixedProseSegmentV1",
    "ProseSegmentRangeV1",
    "TokenizerEncodingV1",
    "TokenizerIdentityV1",
    "TokenizerModelFileV1",
    "TokenizerRuntimeBehaviorV1",
    "TokenizerRuntimeBindingV1",
    "TokenizerTokenV1",
]


class ContentContractError(ValueError):
    """内容存储或固定分段值无法证明符合候选锁时抛出。"""


def _require_safe_posix_name(value: object, *, field_name: str) -> str:
    """拒绝能逃离单层 POSIX 目录或产生歧义的名字。"""

    if (
        not isinstance(value, str)
        or not value
        or value in {".", ".."}
        or "/" in value
        or "\\" in value
        or "\x00" in value
        or any(ord(character) < 32 or 127 <= ord(character) <= 159 for character in value)
    ):
        raise ContentContractError(f"{field_name} 必须为单层安全 POSIX 名字")
    try:
        encoded = value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise ContentContractError(f"{field_name} 必须为有效 UTF-8 名字") from None
    if len(encoded) > 255:
        raise ContentContractError(f"{field_name} 超过 POSIX 单层名字上限")
    return value


@dataclass(frozen=True, slots=True)
class ContentAddressedObjectLocationV1:
    """路径策略为一个摘要返回的引用和逐层相对位置。

    此值对象只证明位置不能逃离已打开的空间专属 CAS 根。摘要到目录层级的具体
    映射必须由候选锁登记的策略生成，不能由文件适配器自行猜测。
    """

    content_ref: str
    directory_names: tuple[str, ...]
    object_name: str

    def __post_init__(self) -> None:
        """拒绝非摘要引用、可逃逸路径片段和非规范容器。"""

        if not is_sha256_v1(self.content_ref):
            raise ContentContractError("content_ref 必须为带算法前缀的小写 SHA-256")
        if type(self.directory_names) is not tuple:
            raise ContentContractError("directory_names 必须为不可变 tuple")
        for index, name in enumerate(self.directory_names):
            _require_safe_posix_name(name, field_name=f"directory_names[{index}]")
        _require_safe_posix_name(self.object_name, field_name="object_name")


@dataclass(frozen=True, slots=True)
class TokenizerIdentityV1:
    """由候选配置注入的分词器组件、仓库和不可变修订身份。"""

    component_id: str
    repository: str
    revision: str

    def __post_init__(self) -> None:
        """拒绝空组件字段、非提交修订和非 SHA-256 文件摘要。"""

        if not self.component_id or not self.repository:
            raise ContentContractError("tokenizer 组件和仓库身份不得为空")
        if len(self.revision) != 40 or any(character not in "0123456789abcdef" for character in self.revision):
            raise ContentContractError("tokenizer revision 必须为小写 40 位提交摘要")


TOKENIZER_FILE_HARD_MAXIMUM_BYTES_V1: Final[int] = 64 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class TokenizerModelFileV1:
    """候选登记的一个分词器文件、相对路径、摘要和读取上限。"""

    semantic_code: str
    relative_path: str
    file_id: str
    content_digest: str
    maximum_bytes: int

    def __post_init__(self) -> None:
        """拒绝路径逃逸、未知用途、非摘要及超过领域安全上限的文件。"""

        if self.semantic_code not in {
            "merge_ranks",
            "tokenizer_configuration",
            "tokenizer_model",
            "vocabulary",
        }:
            raise ContentContractError("tokenizer 文件用途不在固定四项集合内")
        path = PurePosixPath(self.relative_path)
        if (
            path.is_absolute()
            or path.as_posix() != self.relative_path
            or len(path.parts) != 1
            or any(part in {"", ".", ".."} for part in path.parts)
        ):
            raise ContentContractError("tokenizer 文件必须是模型根内的单层相对路径")
        if not is_sha256_v1(self.content_digest):
            raise ContentContractError("tokenizer 文件摘要必须为带算法前缀的小写 SHA-256")
        if not self.file_id:
            raise ContentContractError("tokenizer 文件登记标识不得为空")
        if type(self.maximum_bytes) is not int or not 0 < self.maximum_bytes <= TOKENIZER_FILE_HARD_MAXIMUM_BYTES_V1:
            raise ContentContractError("tokenizer 文件读取上限超过领域安全上限")


@dataclass(frozen=True, slots=True)
class TokenizerRuntimeBehaviorV1:
    """候选登记且本地适配器能够逐项执行的分词行为。"""

    file_open_code: str
    loading_code: str
    offset_unit: str
    add_special_tokens: bool
    truncation_or_padding_forbidden: bool
    runtime_download: bool
    remote_tokenizer_service_forbidden: bool

    def __post_init__(self) -> None:
        """拒绝当前本地适配器不能证明的读取、加载或网络行为。"""

        if (
            self.file_open_code != "single_stable_directory_fd_openat_O_NOFOLLOW_regular_single_link_exact_digest"
            or self.loading_code != "verified_tokenizer_json_bytes_via_Tokenizer_from_str"
            or self.offset_unit != "python_unicode_scalar_index"
            or self.add_special_tokens is not False
            or self.truncation_or_padding_forbidden is not True
            or self.runtime_download is not False
            or self.remote_tokenizer_service_forbidden is not True
        ):
            raise ContentContractError("tokenizer 运行行为与本地适配器能力不一致")


@dataclass(frozen=True, slots=True)
class TokenizerRuntimeBindingV1:
    """由候选生成的本地分词运行库、模型文件和只读挂载完整绑定。"""

    identity: TokenizerIdentityV1
    runtime_package: str
    runtime_version: str
    runtime_wheel_filename: str
    runtime_wheel_digest: str
    runtime_behavior: TokenizerRuntimeBehaviorV1
    container_root: str
    model_files: tuple[TokenizerModelFileV1, ...]
    tokenizer_layout: str = "BPE"

    def __post_init__(self) -> None:
        """要求当前分词类型的文件用途各出现一次，且文件摘要与组件身份逐项一致。"""

        if not isinstance(self.identity, TokenizerIdentityV1):
            raise ContentContractError("tokenizer 组件身份无效")
        if (
            self.runtime_package != "tokenizers"
            or not self.runtime_version
            or not self.runtime_wheel_filename.endswith(".whl")
            or not is_sha256_v1(self.runtime_wheel_digest)
            or not isinstance(self.runtime_behavior, TokenizerRuntimeBehaviorV1)
        ):
            raise ContentContractError("tokenizer 本地运行库身份无效")
        root = PurePosixPath(self.container_root)
        if (
            not root.is_absolute()
            or root.as_posix() != self.container_root
            or self.container_root in {"/", "/data"}
            or not self.container_root.startswith("/data/")
        ):
            raise ContentContractError("tokenizer 容器挂载根必须是 /data 下的精确子目录")
        if self.tokenizer_layout not in ("BPE", "WordPiece"):
            raise ContentContractError("tokenizer 不支持当前文件布局")
        required = {"tokenizer_model", "tokenizer_configuration", "vocabulary"}
        if self.tokenizer_layout == "BPE":
            required.add("merge_ranks")
        if type(self.model_files) is not tuple or len(self.model_files) != len(required):
            raise ContentContractError("tokenizer 运行绑定文件数量不正确")
        by_code: dict[str, TokenizerModelFileV1] = {}
        for item in self.model_files:
            if not isinstance(item, TokenizerModelFileV1) or item.semantic_code in by_code:
                raise ContentContractError("tokenizer 文件用途重复或无效")
            by_code[item.semantic_code] = item
        if (set(by_code) != required or len({item.relative_path for item in self.model_files}) != len(required)
                or len({item.file_id for item in self.model_files}) != len(required)):
            raise ContentContractError("tokenizer 运行绑定缺少固定用途文件")

    def file_for(self, semantic_code: str) -> TokenizerModelFileV1:
        """返回一个已验证用途的文件绑定。

        参数:
            semantic_code（str）表示 tokenizer 冻结文件用途之一。

        返回:
            TokenizerModelFileV1: 返回与指定用途精确对应的模型文件身份绑定。
        """

        for item in self.model_files:
            if item.semantic_code == semantic_code:
                return item
        raise ContentContractError("tokenizer 文件用途不存在")


CANONICAL_SAFE_BOUNDARY_POLICY_ID_V1: Final[str] = "canonical_safe_boundaries_v1"
FIXED_PROSE_TARGET_TOKENS_V1: Final[int] = 384
FIXED_PROSE_MAXIMUM_TOKENS_V1: Final[int] = 512
FIXED_PROSE_OVERLAP_TOKENS_V1: Final[int] = 64
@dataclass(frozen=True, slots=True)
class ProseSegmentRangeV1:
    """边界策略返回的一段 Python Unicode scalar 半开区间。"""

    start_scalar: int
    end_scalar: int

    def __post_init__(self) -> None:
        """拒绝布尔伪整数、负起点和空区间。"""

        if (
            type(self.start_scalar) is not int
            or type(self.end_scalar) is not int
            or self.start_scalar < 0
            or self.end_scalar <= self.start_scalar
        ):
            raise ContentContractError("固定分段范围必须为非空 Unicode scalar 半开区间")


@dataclass(frozen=True, slots=True)
class TokenizerTokenV1:
    """冻结 tokenizer 返回的一个令牌及其原始正文 Unicode scalar 范围。"""

    token_id: int
    start_scalar: int
    end_scalar: int

    def __post_init__(self) -> None:
        """拒绝布尔伪整数、负令牌以及空或倒置的原文范围。"""

        if type(self.token_id) is not int or self.token_id < 0:
            raise ContentContractError("tokenizer token_id 必须为非负整数")
        if (
            type(self.start_scalar) is not int
            or type(self.end_scalar) is not int
            or self.start_scalar < 0
            or self.end_scalar <= self.start_scalar
        ):
            raise ContentContractError("tokenizer offset 必须为非空 Unicode scalar 半开区间")


@dataclass(frozen=True, slots=True)
class TokenizerEncodingV1:
    """无特殊令牌、无填充且无截断的完整正文分词结果。"""

    input_scalar_count: int
    tokens: tuple[TokenizerTokenV1, ...]

    def __post_init__(self) -> None:
        """要求令牌范围有序、覆盖完整非空正文且不越过原文末尾。"""

        if type(self.input_scalar_count) is not int or self.input_scalar_count < 1:
            raise ContentContractError("tokenizer 输入必须包含至少一个 Unicode scalar")
        if type(self.tokens) is not tuple or not self.tokens:
            raise ContentContractError("tokenizer 不得把非空正文编码为空令牌序列")
        previous_start = -1
        previous_end = -1
        furthest_end = 0
        for token in self.tokens:
            if not isinstance(token, TokenizerTokenV1):
                raise ContentContractError("tokenizer 编码包含非法令牌")
            if token.end_scalar > self.input_scalar_count:
                raise ContentContractError("tokenizer offset 超出原始正文")
            if token.start_scalar < previous_start or token.end_scalar < previous_end:
                raise ContentContractError("tokenizer offset 顺序倒退")
            if token.start_scalar > furthest_end:
                raise ContentContractError("tokenizer offset 未覆盖完整原始正文")
            previous_start = token.start_scalar
            previous_end = token.end_scalar
            furthest_end = max(furthest_end, token.end_scalar)
        if self.tokens[0].start_scalar != 0 or furthest_end != self.input_scalar_count:
            raise ContentContractError("tokenizer offset 未覆盖完整原始正文")

    @property
    def token_ids(self) -> tuple[int, ...]:
        """返回可用于证明分段是整篇分词连续子序列的令牌 ID。

        返回:
            tuple[int, ...]: 返回与冻结 tokenizer 一致的不可变 token 编号序列。
        """

        return tuple(token.token_id for token in self.tokens)


@dataclass(frozen=True, slots=True)
class FixedProseSegmentV1:
    """经固定 tokenizer 证明为整篇连续子序列的单段正文。"""

    ordinal: int
    start_scalar: int
    end_scalar: int
    start_token: int
    end_token_exclusive: int
    start_byte: int
    end_byte_exclusive: int
    text: str
    token_count: int

    def __post_init__(self) -> None:
        """拒绝非零基序号、空正文以及不自洽的字符、令牌和字节范围。"""

        if type(self.ordinal) is not int or self.ordinal < 0:
            raise ContentContractError("固定分段序号必须为从 0 开始的非负整数")
        if (
            type(self.start_scalar) is not int
            or type(self.end_scalar) is not int
            or self.start_scalar < 0
            or self.end_scalar <= self.start_scalar
        ):
            raise ContentContractError("固定分段范围无效")
        if not isinstance(self.text, str) or not self.text:
            raise ContentContractError("固定分段正文不得为空")
        if self.end_scalar - self.start_scalar != len(self.text):
            raise ContentContractError("固定分段 Unicode scalar 范围与正文不一致")
        if (
            type(self.start_token) is not int
            or type(self.end_token_exclusive) is not int
            or self.start_token < 0
            or self.end_token_exclusive <= self.start_token
        ):
            raise ContentContractError("固定分段令牌范围无效")
        encoded_size = len(self.text.encode("utf-8", errors="strict"))
        if (
            type(self.start_byte) is not int
            or type(self.end_byte_exclusive) is not int
            or self.start_byte < 0
            or self.end_byte_exclusive <= self.start_byte
            or self.end_byte_exclusive - self.start_byte != encoded_size
        ):
            raise ContentContractError("固定分段 UTF-8 字节范围与正文不一致")
        if type(self.token_count) is not int or not 1 <= self.token_count <= FIXED_PROSE_MAXIMUM_TOKENS_V1:
            raise ContentContractError("固定分段 token 数必须位于 1..512")
        if self.end_token_exclusive - self.start_token != self.token_count:
            raise ContentContractError("固定分段 token 数与半开范围不一致")


@dataclass(frozen=True, slots=True)
class TableFragmentSegmentV1(FixedProseSegmentV1):
    """超长表格的检索定位片段；原字节保持连续，回答所需完整结构仍由父材料提供。"""

    retrieval_text: str

    def __post_init__(self) -> None:
        """核对片段边界和非空检索投影；是否补齐原表上下文由读取与采用环节校验。"""
        FixedProseSegmentV1.__post_init__(self)
        if not isinstance(self.retrieval_text, str) or not self.retrieval_text.strip():
            raise ContentContractError("table_fragment_retrieval_text_invalid")


@dataclass(frozen=True, slots=True)
class NonRetrievableStructureSegmentV1:
    """没有可索引主格文字的超长行组记录；保留完整原字节，不能作为检索证据使用。"""

    ordinal: int
    start_scalar: int
    end_scalar: int
    start_token: int
    end_token_exclusive: int
    start_byte: int
    end_byte_exclusive: int
    text: str
    token_count: int
    reason_code: str = "complete_structure_exceeds_512_tokens"

    def __post_init__(self) -> None:
        """只登记可重算边界的完整超长结构，未知错误不得转为降级。"""
        if (
            type(self.ordinal) is not int or self.ordinal < 0
            or type(self.token_count) is not int or not 512 < self.token_count < 1 << 63
            or self.reason_code != "complete_structure_exceeds_512_tokens"
            or not isinstance(self.text, str) or not self.text
        ):
            raise ContentContractError("non_retrievable_structure_invalid")
        for start, end in ((self.start_scalar, self.end_scalar), (self.start_token, self.end_token_exclusive),
                           (self.start_byte, self.end_byte_exclusive)):
            if type(start) is not int or type(end) is not int or not 0 <= start < end < 1 << 63:
                raise ContentContractError("non_retrievable_structure_range_invalid")
        if (
            self.end_scalar - self.start_scalar != len(self.text)
            or self.end_token_exclusive - self.start_token != self.token_count
            or self.end_byte_exclusive - self.start_byte != len(self.text.encode("utf-8", errors="strict"))
        ):
            raise ContentContractError("non_retrievable_structure_range_mismatch")
