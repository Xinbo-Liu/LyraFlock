"""内容寻址存储和固定正文分段依赖的窄端口。"""

from __future__ import annotations

from contextlib import AbstractContextManager
from typing import Protocol

from knowledge_base.domain.foundation.content import (
    ContentAddressedObjectLocationV1,
    ProseSegmentRangeV1,
    TokenizerEncodingV1,
    TokenizerIdentityV1,
)
from knowledge_base.ports.imports import (
    ContentAddressedWriteResultV1,
    StableObjectReaderPort,
)

__all__ = [
    "CanonicalSafeBoundaryPolicyPort",
    "ContentAddressedPathPolicyPort",
    "ContentAddressedStorePort",
    "TokenizerPort",
]


class ContentAddressedPathPolicyPort(Protocol):
    """把已知摘要映射到空间专属 CAS 根内的冻结相对位置。"""

    @property
    def policy_id(self) -> str:
        """返回候选锁登记的路径策略身份。"""

        ...

    def resolve(
        self,
        *,
        digest: str,
        size_bytes: int,
    ) -> ContentAddressedObjectLocationV1:
        """返回不可逃逸的位置；策略未冻结时必须明确失败。

        参数:
            digest（str）表示调用方期望匹配的 SHA-256 内容摘要。
            size_bytes（int）表示经流式计数得到或调用方声明的内容字节数。

        返回:
            ContentAddressedObjectLocationV1: 返回位于空间专属 CAS 根内、由摘要与大小共同约束的位置。
        """

        ...


class ContentAddressedStorePort(Protocol):
    """把稳定来源流写成已同步并完整重新核对的不可变对象。"""

    def write(
        self,
        *,
        reader: StableObjectReaderPort,
        expected_digest: str,
        expected_size_bytes: int,
    ) -> ContentAddressedWriteResultV1:
        """存在同摘要对象时逐字节比较；否则禁止覆盖地原子发布。

        参数:
            reader（StableObjectReaderPort）表示保持稳定文件身份的有界只读流。
            expected_digest（str）表示 ``expected_digest`` 对应制品或记录的预期 SHA-256 摘要。
            expected_size_bytes（int）表示内容读取完成后必须精确匹配的字节总量。

        返回:
            ContentAddressedWriteResultV1: 返回正式对象的摘要、字节数与不可变位置证明。
        """

        ...

    def open(
        self,
        *,
        expected_digest: str,
        expected_size_bytes: int,
    ) -> AbstractContextManager[StableObjectReaderPort]:
        """只按摘要重新打开正式对象，供调用边界独立核对完整内容。

        参数:
            expected_digest（str）表示 ``expected_digest`` 对应制品或记录的预期 SHA-256 摘要。
            expected_size_bytes（int）表示内容读取完成后必须精确匹配的字节总量。

        返回:
            AbstractContextManager[StableObjectReaderPort]: 返回退出上下文即关闭、且可重新核验摘要与大小的读取器。
        """

        ...


class TokenizerPort(Protocol):
    """只暴露固定 tokenizer 身份和无截断、无特殊令牌的本地编码。"""

    @property
    def identity(self) -> TokenizerIdentityV1:
        """返回运行期实际加载的 tokenizer 文件身份。"""

        ...

    def count_tokens(self, text: str) -> int:
        """返回完整 UTF-8 正文的 token 数；不得截断或下载文件。

        参数:
            text（str）表示待规范化、分块或编码的正文字符串。

        返回:
            int: 返回正文按冻结 tokenizer 计算得到的 token 数量。
        """

        ...

    def encode(self, text: str) -> TokenizerEncodingV1:
        """返回令牌 ID 与原文 scalar offset，供调用方证明全篇区间边界。

        参数:
            text（str）表示待规范化、分块或编码的正文字符串。

        返回:
            TokenizerEncodingV1: 返回保持正文顺序的 token 编号序列。
        """

        ...


class CanonicalSafeBoundaryPolicyPort(Protocol):
    """按完整 token offset、384 目标、512 上限和 64 重叠确定安全边界。"""

    @property
    def policy_id(self) -> str:
        """返回实际实现的边界策略 ID。"""

        ...

    def plan_prose(
        self,
        *,
        text: str,
        tokenizer: TokenizerPort,
        target_tokens: int,
        maximum_tokens: int,
        overlap_tokens: int,
    ) -> tuple[ProseSegmentRangeV1, ...]:
        """按安全边界返回完整有序范围，不能把表格单元当作正文拆分。

        参数:
            text（str）表示待规范化、分块或编码的正文字符串。
            tokenizer（TokenizerPort）表示与冻结模型身份一致的 token 编码边界。
            target_tokens（int）表示固定分块希望达到且不得越界的 token 数。
            maximum_tokens（int）表示当前文本允许编码得到的最大 token 数。
            overlap_tokens（int）表示相邻正文分块需要保留且不得超过目标值的 token 重叠量。

        返回:
            tuple[ProseSegmentRangeV1, ...]: 返回满足 token 上限、重叠规则和稳定顺序的文本分块计划。
        """

        ...
