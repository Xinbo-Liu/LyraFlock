"""从候选锁定文件加载分词器并返回可核对的令牌边界。"""

from __future__ import annotations

import importlib.metadata
import json
import os
import stat
from collections.abc import Sequence
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Final, Protocol, runtime_checkable

from agent_contracts.knowledge.primitives import require_scalar_unicode_v1
from host_filesystem.file_identity import (
    same_file_snapshot_v1,
)
from knowledge_base.adapters.embedding_profile import EmbeddingProfileV1
from knowledge_base.domain.foundation.content import (
    TokenizerEncodingV1,
    TokenizerIdentityV1,
    TokenizerModelFileV1,
    TokenizerRuntimeBindingV1,
    TokenizerTokenV1,
)

__all__ = [
    "LockedTokenizerIdentityError",
    "LockedTokenizerUnavailable",
    "LockedTokenizerV1",
]

_READ_CHUNK_BYTES: Final[int] = 65_536


class LockedTokenizerIdentityError(RuntimeError):
    """本机模型文件、运行库或编码结果不能证明与候选锁一致。"""


class LockedTokenizerUnavailable(LockedTokenizerIdentityError):
    """当前平台或镜像没有本地、安全加载锁定 tokenizer 的能力。"""


class _RuntimeEncoding(Protocol):
    """tokenizers Encoding 中本适配器实际使用的只读字段。"""

    @property
    def ids(self) -> Sequence[int]:
        """返回无特殊令牌的完整令牌 ID 序列。"""

        ...

    @property
    def offsets(self) -> Sequence[tuple[int, int]]:
        """返回每个令牌在原始 Python 字符串中的 scalar 半开范围。"""

        ...


class _RuntimeTokenizer(Protocol):
    """候选锁定的 tokenizers 本地 JSON 运行时所需的最小 API。"""

    @property
    def truncation(self) -> object | None:
        """返回当前截断配置；生产必须保持 ``None``。"""

        ...

    @property
    def padding(self) -> object | None:
        """返回当前填充配置；生产必须保持 ``None``。"""

        ...

    def no_truncation(self) -> None:
        """清除 tokenizer.json 中可能登记的截断状态。"""

        ...

    def no_padding(self) -> None:
        """清除 tokenizer.json 中可能登记的填充状态。"""

        ...

    def encode(self, sequence: str, *, add_special_tokens: bool) -> _RuntimeEncoding:
        """仅在进程内对调用方正文编码，不访问网络或模型服务。"""

        ...


class _RuntimeTokenizerFactory(Protocol):
    """tokenizers.Tokenizer 暴露的本地 JSON 构造入口。"""

    def from_str(self, value: str) -> _RuntimeTokenizer:
        """从已核对 JSON 文本创建运行时。"""

        ...


@runtime_checkable
class _TokenizersModule(Protocol):
    """动态导入模块中唯一允许读取的公开成员。"""

    Tokenizer: _RuntimeTokenizerFactory


class LockedTokenizerV1:
    """使用候选指定文件和精确本地运行库的无截断适配器。

    构造过程只从调用方给出的只读模型目录读取登记的各个文件，不调用 Hugging
    Face、嵌入服务、生成服务或其他网络接口。运行时从已经核对摘要的
    ``tokenizer.json`` 字节创建；其余文件参与完整制品身份核对。
    """

    def __init__(self, *, model_root: Path, binding: TokenizerRuntimeBindingV1,
                 embedding_profile: EmbeddingProfileV1 | None = None) -> None:
        """稳定读取清单内模型文件并在返回前完成运行库身份核对。

        参数:
            model_root（Path）表示仅含候选登记模型文件的稳定只读目录。
            binding（TokenizerRuntimeBindingV1）表示运行库版本及全部文件摘要的冻结绑定。
        """

        if not isinstance(binding, TokenizerRuntimeBindingV1):
            raise LockedTokenizerIdentityError("locked_tokenizer_binding_invalid")
        tokenizer_json = _read_verified_tokenizer_files_v1(
            model_root=model_root,
            binding=binding,
        )
        try:
            graph = json.loads(tokenizer_json)
            layout = graph["model"]["type"]
        except (ValueError, TypeError, KeyError, RecursionError) as error:
            raise LockedTokenizerIdentityError("locked_tokenizer_layout_invalid") from error
        if layout != binding.tokenizer_layout:
            raise LockedTokenizerIdentityError("locked_tokenizer_layout_mismatch")
        self._runtime = _load_tokenizer_runtime_v1(
            tokenizer_json,
            runtime_version=binding.runtime_version,
        )
        self._identity = binding.identity
        self._wordpiece = binding.tokenizer_layout == "WordPiece"
        self._prose_capacity = self._document_budget(embedding_profile)

    def _document_budget(self, selected: EmbeddingProfileV1 | None) -> int:
        """按照实例绑定的分词图为特殊符号和文档指令预留容量，避免服务端截断。"""
        from knowledge_base.adapters.embedding_instance import installed_embedding_profile_v1, pinned_instance_v1
        from knowledge_base.domain.foundation.content import (
            FIXED_PROSE_MAXIMUM_TOKENS_V1,
            FIXED_PROSE_TARGET_TOKENS_V1,
        )

        if selected is None and pinned_instance_v1() is None:
            return FIXED_PROSE_MAXIMUM_TOKENS_V1
        active = selected or installed_embedding_profile_v1()
        active.require_binding(self.identity)

        def extra(template: str, placeholder: str) -> int:
            """计入模板两侧及模型首尾标记，不改变原文的分词位置。"""
            parts = template.split(placeholder)
            reserved = len(self._runtime.encode("", add_special_tokens=True).ids)
            return reserved + sum(len(self._runtime.encode(p, add_special_tokens=False).ids) for p in parts if p)

        document = active.document_max_tokens - extra(active.document_instruction, "{document}")
        query = active.query_max_tokens + extra(active.query_instruction, "{query}")
        if document < FIXED_PROSE_TARGET_TOKENS_V1 or query > active.document_max_tokens:
            raise LockedTokenizerIdentityError("embedding_template_capacity_invalid")
        return min(FIXED_PROSE_MAXIMUM_TOKENS_V1, document)

    @property
    def prose_capacity(self) -> int:
        """返回分段正文实际可用的 token 数量。"""
        return self._prose_capacity

    @property
    def identity(self) -> TokenizerIdentityV1:
        """返回实际载入且已经逐文件求摘要的冻结制品身份。

        返回:
            TokenizerIdentityV1: 已同时通过运行库版本与模型文件摘要核对的身份。
        """

        return self._identity

    def count_tokens(self, text: str) -> int:
        """用同一无截断编码路径计数，禁止字符数估算或静默裁剪。

        参数:
            text（str）表示必须完整编码的非空 Unicode 标量文本。

        返回:
            int: 禁用特殊令牌、截断和填充后的真实令牌数量。
        """

        return len(self.encode(text).tokens)

    def encode(self, text: str) -> TokenizerEncodingV1:
        """返回完整令牌 ID 和原文 scalar offset，并重新核对禁用状态。

        参数:
            text（str）表示不得包含非法 Unicode 标量且不得为空的完整原文。

        返回:
            TokenizerEncodingV1: 与原文标量范围一一核对的不可变令牌及偏移序列。
        """

        if not isinstance(text, str) or not text:
            raise LockedTokenizerIdentityError("locked_tokenizer_input_empty_or_invalid")
        try:
            require_scalar_unicode_v1(text, field_name="locked tokenizer input")
            _require_runtime_untruncated_v1(self._runtime)
            encoded = self._runtime.encode(text, add_special_tokens=False)
            result = _encoding_from_runtime_v1(encoded, text=text, wordpiece=self._wordpiece)
            _require_runtime_untruncated_v1(self._runtime)
        except LockedTokenizerIdentityError:
            raise
        except Exception as error:
            raise LockedTokenizerIdentityError("locked_tokenizer_encode_failed") from error
        return result


def _read_verified_tokenizer_files_v1(
    *,
    model_root: Path,
    binding: TokenizerRuntimeBindingV1,
) -> bytes:
    """在一个稳定目录句柄下流式核对候选登记的四个文件。"""

    if os.name != "posix" or not all(
        hasattr(os, name) for name in ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC", "O_NONBLOCK")
    ):
        raise LockedTokenizerUnavailable("locked_tokenizer_posix_required")
    if (
        not isinstance(model_root, Path)
        or not PurePosixPath(model_root.as_posix()).is_absolute()
        or model_root.as_posix() != PurePosixPath(model_root.as_posix()).as_posix()
        or Path(os.path.realpath(model_root)) != model_root
    ):
        raise LockedTokenizerUnavailable("locked_tokenizer_model_root_invalid")

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        root_descriptor = os.open(model_root, flags)
    except OSError as error:
        raise LockedTokenizerUnavailable("locked_tokenizer_model_root_unavailable") from error
    try:
        root_before = os.fstat(root_descriptor)
        _require_model_directory_v1(root_before)
        tokenizer_json: bytes | None = None
        for model_file in binding.model_files:
            payload = _read_stable_model_file_v1(
                root_descriptor,
                model_file,
                retain_payload=model_file.semantic_code == "tokenizer_model",
            )
            if payload is not None:
                tokenizer_json = payload
        root_after = os.fstat(root_descriptor)
        _require_model_directory_v1(root_after)
        if not same_file_snapshot_v1(root_before, root_after):
            raise LockedTokenizerIdentityError("locked_tokenizer_model_root_changed")
        if tokenizer_json is None:
            raise LockedTokenizerIdentityError("locked_tokenizer_model_payload_missing")
        return tokenizer_json
    except LockedTokenizerIdentityError:
        raise
    except OSError as error:
        raise LockedTokenizerUnavailable("locked_tokenizer_model_files_unavailable") from error
    finally:
        os.close(root_descriptor)


def _read_stable_model_file_v1(
    root_descriptor: int,
    model_file: TokenizerModelFileV1,
    *,
    retain_payload: bool,
) -> bytes | None:
    """以非阻塞 openat/O_NOFOLLOW 打开，再核验并读取单链接、非组或全局可写的普通文件。"""

    filename = model_file.relative_path
    try:
        named_before = os.stat(filename, dir_fd=root_descriptor, follow_symlinks=False)
        # 名字快照不保证打开时仍是普通文件；先避免 FIFO 等待写端，再按真实句柄拒绝非法类型。
        descriptor = os.open(
            filename,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
            dir_fd=root_descriptor,
        )
    except OSError as error:
        raise LockedTokenizerUnavailable(f"locked_tokenizer_file_unavailable:{filename}") from error
    try:
        opened_before = os.fstat(descriptor)
        _require_model_file_v1(opened_before, maximum_bytes=model_file.maximum_bytes)
        if not os.path.samestat(named_before, opened_before):
            raise LockedTokenizerIdentityError(f"locked_tokenizer_file_binding_changed:{filename}")
        digest_hex, payload = _hash_exact_v1(
            descriptor,
            opened_before.st_size,
            retain_payload=retain_payload,
        )
        if "sha256:" + digest_hex != model_file.content_digest:
            raise LockedTokenizerIdentityError(f"locked_tokenizer_file_digest_mismatch:{model_file.semantic_code}")
        opened_after = os.fstat(descriptor)
        named_after = os.stat(filename, dir_fd=root_descriptor, follow_symlinks=False)
        _require_model_file_v1(opened_after, maximum_bytes=model_file.maximum_bytes)
        if (
            not same_file_snapshot_v1(opened_before, opened_after)
            or not same_file_snapshot_v1(opened_after, named_after)
            or not os.path.samestat(opened_after, named_after)
        ):
            raise LockedTokenizerIdentityError(f"locked_tokenizer_file_changed:{filename}")
        return payload
    finally:
        os.close(descriptor)


def _require_model_directory_v1(value: os.stat_result) -> None:
    """要求模型根是真实目录且非组或全局可写。"""

    if not stat.S_ISDIR(value.st_mode) or stat.S_IMODE(value.st_mode) & 0o022:
        raise LockedTokenizerIdentityError("locked_tokenizer_model_root_identity_invalid")


def _require_model_file_v1(value: os.stat_result, *, maximum_bytes: int) -> None:
    """要求模型文件单链接、非空有界且非组或全局可写。"""

    if (
        not stat.S_ISREG(value.st_mode)
        or value.st_nlink != 1
        or not 0 < value.st_size <= maximum_bytes
        or stat.S_IMODE(value.st_mode) & 0o022
    ):
        raise LockedTokenizerIdentityError("locked_tokenizer_file_identity_invalid")


def _hash_exact_v1(
    descriptor: int,
    expected_size: int,
    *,
    retain_payload: bool,
) -> tuple[str, bytes | None]:
    """分块求摘要；仅 tokenizer 模型 JSON 保留单份载荷。"""

    digest = sha256()
    payload = bytearray() if retain_payload else None
    remaining = expected_size
    while remaining:
        chunk = os.read(descriptor, min(_READ_CHUNK_BYTES, remaining))
        if not chunk:
            raise LockedTokenizerIdentityError("locked_tokenizer_file_short_read")
        digest.update(chunk)
        if payload is not None:
            payload.extend(chunk)
        remaining -= len(chunk)
    if os.read(descriptor, 1):
        raise LockedTokenizerIdentityError("locked_tokenizer_file_grew_during_read")
    return digest.hexdigest(), bytes(payload) if payload is not None else None


def _load_tokenizer_runtime_v1(
    tokenizer_json: bytes,
    *,
    runtime_version: str,
) -> _RuntimeTokenizer:
    """从已核对内存字节创建精确版本运行时，不调用 from_pretrained。"""

    try:
        installed_version = _installed_tokenizers_version_v1()
    except importlib.metadata.PackageNotFoundError as error:
        raise LockedTokenizerUnavailable("locked_tokenizer_runtime_missing") from error
    if installed_version != runtime_version:
        raise LockedTokenizerIdentityError("locked_tokenizer_runtime_version_mismatch")
    try:
        module = _import_tokenizers_module_v1()
        tokenizer_type = module.Tokenizer
        runtime = tokenizer_type.from_str(tokenizer_json.decode("utf-8"))
        runtime.no_truncation()
        runtime.no_padding()
        _require_runtime_untruncated_v1(runtime)
        return runtime
    except LockedTokenizerIdentityError:
        raise
    except Exception as error:
        raise LockedTokenizerUnavailable("locked_tokenizer_runtime_load_failed") from error


def _installed_tokenizers_version_v1() -> str:
    """只读取本地发行包元数据，不触发安装或网络解析。"""

    return importlib.metadata.version("tokenizers")


def _import_tokenizers_module_v1() -> _TokenizersModule:
    """导入已经完成版本核对的本地 tokenizers 包。"""

    import tokenizers

    if not isinstance(tokenizers, _TokenizersModule):
        raise LockedTokenizerUnavailable("locked_tokenizer_runtime_load_failed")
    return tokenizers


def _require_runtime_untruncated_v1(runtime: _RuntimeTokenizer) -> None:
    """拒绝任何运行期重新启用的截断或填充配置。"""

    try:
        truncation = runtime.truncation
        padding = runtime.padding
    except Exception as error:
        raise LockedTokenizerIdentityError("locked_tokenizer_runtime_state_unavailable") from error
    if truncation is not None or padding is not None:
        raise LockedTokenizerIdentityError("locked_tokenizer_truncation_or_padding_enabled")


def _encoding_from_runtime_v1(
    value: _RuntimeEncoding,
    *,
    text: str,
    wordpiece: bool,
) -> TokenizerEncodingV1:
    """将 WordPiece 忽略的空白归入相邻原文切片，保持令牌 ID 和原文字节不变。

    段首和段中空白跟随右侧令牌，末尾空白归入最后一个令牌。其他缺口一律拒绝。
    """

    try:
        ids = tuple(value.ids)
        offsets = tuple(value.offsets)
    except Exception as error:
        raise LockedTokenizerIdentityError("locked_tokenizer_encoding_fields_unavailable") from error
    if len(ids) != len(offsets) or not ids:
        raise LockedTokenizerIdentityError("locked_tokenizer_encoding_length_invalid")
    tokens: list[TokenizerTokenV1] = []
    for index, (token_id, offset) in enumerate(zip(ids, offsets, strict=True)):
        if (
            type(token_id) is not int
            or type(offset) is not tuple
            or len(offset) != 2
            or type(offset[0]) is not int
            or type(offset[1]) is not int
        ):
            raise LockedTokenizerIdentityError("locked_tokenizer_encoding_item_invalid")
        start, end = offset
        if start < 0 or end <= start or end > len(text):
            raise LockedTokenizerIdentityError("locked_tokenizer_offsets_invalid")
        if wordpiece:
            boundary = tokens[-1].end_scalar if tokens else 0
            if start > boundary and text[boundary:start].isspace():
                start = boundary
            if index == len(ids) - 1 and end < len(text) and text[end:].isspace():
                end = len(text)
        tokens.append(TokenizerTokenV1(token_id=token_id, start_scalar=start, end_scalar=end))
    try:
        return TokenizerEncodingV1(
            input_scalar_count=len(text),
            tokens=tuple(tokens),
        )
    except ValueError as error:
        raise LockedTokenizerIdentityError("locked_tokenizer_offsets_invalid") from error
