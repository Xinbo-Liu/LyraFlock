"""候选锁定 tokenizer 的本地文件、运行身份和 offset 适配测试。"""

from __future__ import annotations

import copy
import hashlib
import importlib.metadata
import json
import os
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

import pytest

# 故障注入替身：第三方 tokenizer 缺少存根，测试直接构造其真实运行时对象。
from tokenizers import Tokenizer, models, pre_tokenizers

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.adapters.query import locked_tokenizer as tokenizer_module
from knowledge_base.adapters.query.locked_tokenizer import (
    LockedTokenizerIdentityError,
    LockedTokenizerUnavailable,
    LockedTokenizerV1,
)
from knowledge_base.adapters.query.tokenizer_runtime_binding import tokenizer_binding_from_candidate_v1
from knowledge_base.application.build.evidence_segmentation import (
    CanonicalSafeBoundaryPolicyV1,
    FixedProseSegmentationV1,
)
from knowledge_base.domain.foundation.content import (
    TokenizerIdentityV1,
    TokenizerModelFileV1,
    TokenizerRuntimeBehaviorV1,
    TokenizerRuntimeBindingV1,
)
from tests.repository_test_support import REPOSITORY_ROOT

_FIXTURE_DIGEST = "sha256:" + "0" * 64
_FIXTURE_IDENTITY = TokenizerIdentityV1(
    component_id="fixture-tokenizer-1",
    repository="fixture/tokenizer",
    revision="a" * 40,
)


def _runtime_binding(
    identity: TokenizerIdentityV1,
    file_digests: Mapping[str, str] | None = None,
) -> TokenizerRuntimeBindingV1:
    selected = dict.fromkeys(
        ("tokenizer_model", "tokenizer_configuration", "vocabulary", "merge_ranks"),
        _FIXTURE_DIGEST,
    )
    if file_digests is not None:
        selected.update(file_digests)
    digests = {
        "tokenizer_model": ("tokenizer.json", selected["tokenizer_model"]),
        "tokenizer_configuration": ("tokenizer_config.json", selected["tokenizer_configuration"]),
        "vocabulary": ("vocab.json", selected["vocabulary"]),
        "merge_ranks": ("merges.txt", selected["merge_ranks"]),
    }
    return TokenizerRuntimeBindingV1(
        identity=identity,
        runtime_package="tokenizers",
        runtime_version="0.22.2",
        runtime_wheel_filename="tokenizers-0.22.2.whl",
        runtime_wheel_digest="sha256:" + "55" * 32,
        runtime_behavior=TokenizerRuntimeBehaviorV1(
            file_open_code=("single_stable_directory_fd_openat_O_NOFOLLOW_regular_single_link_exact_digest"),
            loading_code="verified_tokenizer_json_bytes_via_Tokenizer_from_str",
            offset_unit="python_unicode_scalar_index",
            add_special_tokens=False,
            truncation_or_padding_forbidden=True,
            runtime_download=False,
            remote_tokenizer_service_forbidden=True,
        ),
        container_root="/data/embedding-tokenizer",
        model_files=tuple(
            TokenizerModelFileV1(
                semantic_code=code,
                relative_path=path,
                file_id=f"fixture-{code}",
                content_digest=digest,
                maximum_bytes=64 * 1024 * 1024,
            )
            for code, (path, digest) in sorted(digests.items())
        ),
    )


_POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix",
    reason="模型文件核验需要 POSIX 目录描述符与 no-follow 打开语义",
)


class _FakeEncoding:
    """模拟 tokenizers Encoding 的最小只读结果。"""

    def __init__(self, *, ids: list[int], offsets: list[tuple[int, int]]) -> None:
        self.ids = ids
        self.offsets = offsets


class _FakeRuntime:
    """记录是否禁用特殊令牌、截断与填充的本地 tokenizer 替身。"""

    def __init__(self) -> None:
        self.truncation: object | None = {"max_length": 1}
        self.padding: object | None = {"length": 1}
        self.calls: list[tuple[str, bool]] = []

    def no_truncation(self) -> None:
        """模拟清除 tokenizer.json 的截断状态。"""

        self.truncation = None

    def no_padding(self) -> None:
        """模拟清除 tokenizer.json 的填充状态。"""

        self.padding = None

    def encode(self, sequence: str, *, add_special_tokens: bool) -> _FakeEncoding:
        """逐 scalar 返回令牌，便于核对非 ASCII offset 未按字节计算。"""

        self.calls.append((sequence, add_special_tokens))
        return _FakeEncoding(
            ids=[1000 + index for index in range(len(sequence))],
            offsets=[(index, index + 1) for index in range(len(sequence))],
        )


def test_runtime_loader_uses_verified_json_bytes_and_disables_mutating_features(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """运行时只能从内存 JSON 构造，且返回前必须清除截断与填充。"""

    runtime = _FakeRuntime()
    observed: list[str] = []

    class _TokenizerType:
        @classmethod
        def from_str(cls, value: str) -> _FakeRuntime:
            observed.append(value)
            return runtime

    monkeypatch.setattr(tokenizer_module, "_installed_tokenizers_version_v1", lambda: "0.22.2")
    monkeypatch.setattr(
        tokenizer_module,
        "_import_tokenizers_module_v1",
        lambda: SimpleNamespace(Tokenizer=_TokenizerType),
    )

    loaded = tokenizer_module._load_tokenizer_runtime_v1(  # noqa: SLF001
        b'{"version":"1.0"}', runtime_version="0.22.2"
    )

    assert loaded is runtime
    assert observed == ['{"version":"1.0"}']
    assert runtime.truncation is None
    assert runtime.padding is None


def test_runtime_loader_rejects_missing_or_mismatched_tokenizers_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缺包和版本漂移都不能退化为字符计数或远端接口。"""

    def missing() -> str:
        raise importlib.metadata.PackageNotFoundError("tokenizers")

    monkeypatch.setattr(tokenizer_module, "_installed_tokenizers_version_v1", missing)
    with pytest.raises(LockedTokenizerUnavailable, match="locked_tokenizer_runtime_missing"):
        tokenizer_module._load_tokenizer_runtime_v1(  # noqa: SLF001
            b"{}", runtime_version="0.22.2"
        )

    monkeypatch.setattr(tokenizer_module, "_installed_tokenizers_version_v1", lambda: "0.22.1")
    with pytest.raises(
        LockedTokenizerIdentityError,
        match="locked_tokenizer_runtime_version_mismatch",
    ):
        tokenizer_module._load_tokenizer_runtime_v1(  # noqa: SLF001
            b"{}", runtime_version="0.22.2"
        )


def _fixture_model_files(root: Path) -> tuple[dict[str, bytes], TokenizerRuntimeBindingV1]:
    """创建四个非空模型文件及与夹具字节精确对应的身份。"""

    payloads = {
        "tokenizer.json": b'{"version":"1.0"}',
        "tokenizer_config.json": b"{}",
        "vocab.json": b'{"a":1}',
        "merges.txt": b"#version: 0.2\na b\n",
    }
    root.mkdir(mode=0o755)
    for filename, payload in payloads.items():
        target = root / filename
        target.write_bytes(payload)
        target.chmod(0o644)
    identity = TokenizerIdentityV1(
        component_id=_FIXTURE_IDENTITY.component_id,
        repository=_FIXTURE_IDENTITY.repository,
        revision=_FIXTURE_IDENTITY.revision,
    )
    return payloads, _runtime_binding(
        identity,
        {
            "tokenizer_model": "sha256:" + hashlib.sha256(payloads["tokenizer.json"]).hexdigest(),
            "tokenizer_configuration": ("sha256:" + hashlib.sha256(payloads["tokenizer_config.json"]).hexdigest()),
            "vocabulary": "sha256:" + hashlib.sha256(payloads["vocab.json"]).hexdigest(),
            "merge_ranks": "sha256:" + hashlib.sha256(payloads["merges.txt"]).hexdigest(),
        },
    )


@_POSIX_ONLY
def test_model_files_are_read_through_one_stable_directory_identity(tmp_path: Path) -> None:
    """四个固定名字逐字节通过时才形成可交给运行库的载荷。"""

    model_root = tmp_path / "model"
    payloads, binding = _fixture_model_files(model_root)

    result = tokenizer_module._read_verified_tokenizer_files_v1(  # noqa: SLF001
        model_root=model_root,
        binding=binding,
    )

    assert result == payloads["tokenizer.json"]


@pytest.mark.parametrize("replacement_kind", ["symlink", "hardlink"])
@_POSIX_ONLY
def test_model_file_loader_rejects_links(
    tmp_path: Path,
    replacement_kind: str,
) -> None:
    """摘要相同也不能用软链接或具有第二名字的文件冒充锁定制品。"""

    model_root = tmp_path / "model"
    _payloads, binding = _fixture_model_files(model_root)
    target = model_root / "merges.txt"
    external = tmp_path / "external.txt"
    external.write_bytes(target.read_bytes())
    external.chmod(0o644)
    target.unlink()
    if replacement_kind == "symlink":
        target.symlink_to(external)
    else:
        os.link(external, target)

    with pytest.raises(LockedTokenizerIdentityError):
        tokenizer_module._read_verified_tokenizer_files_v1(  # noqa: SLF001
            model_root=model_root,
            binding=binding,
        )


def test_adapter_returns_scalar_offsets_and_never_adds_special_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """中文和 emoji 的 offset 必须按 Python scalar，而不是 UTF-8 字节推算。"""

    runtime = _FakeRuntime()
    runtime.no_truncation()
    runtime.no_padding()
    monkeypatch.setattr(
        tokenizer_module,
        "_read_verified_tokenizer_files_v1",
        lambda **_kwargs: b'{"model":{"type":"BPE"}}',
    )
    monkeypatch.setattr(
        tokenizer_module,
        "_load_tokenizer_runtime_v1",
        lambda _payload, **_kwargs: runtime,
    )
    tokenizer = LockedTokenizerV1(
        model_root=Path("/data/embedding-tokenizer"),
        binding=_runtime_binding(_FIXTURE_IDENTITY),
    )

    text = "甲🙂B"
    result = tokenizer.encode(text)

    assert tokenizer.identity == _FIXTURE_IDENTITY
    assert result.input_scalar_count == 3
    assert result.token_ids == (1000, 1001, 1002)
    assert [(item.start_scalar, item.end_scalar) for item in result.tokens] == [
        (0, 1),
        (1, 2),
        (2, 3),
    ]
    assert [text[item.start_scalar : item.end_scalar] for item in result.tokens] == [
        "甲",
        "🙂",
        "B",
    ]
    assert runtime.calls == [("甲🙂B", False)]

    segment = FixedProseSegmentationV1(
        tokenizer=tokenizer,
        tokenizer_identity=_FIXTURE_IDENTITY,
        boundary_policy=CanonicalSafeBoundaryPolicyV1(),
    ).segment_prose(canonical_text=text)[0]
    assert text[segment.start_scalar : segment.end_scalar] == segment.text
    assert text.encode("utf-8")[segment.start_byte : segment.end_byte_exclusive] == segment.text.encode("utf-8")


def test_locked_tokenizers_unicode_offsets_round_trip_through_segmentation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """当前锁定 Python binding 的中文和 emoji offset 可直接切原字符串。"""

    assert importlib.metadata.version("tokenizers") == "0.23.3"
    runtime = Tokenizer(
        models.WordLevel(
            {"[UNK]": 0, "甲": 1, "🙂": 2, "B": 3},
            unk_token="[UNK]",
        )
    )
    runtime.pre_tokenizer = pre_tokenizers.Split(pattern="", behavior="isolated")
    monkeypatch.setattr(
        tokenizer_module,
        "_read_verified_tokenizer_files_v1",
        lambda **_kwargs: b'{"model":{"type":"BPE"}}',
    )
    monkeypatch.setattr(
        tokenizer_module,
        "_load_tokenizer_runtime_v1",
        lambda _payload, **_kwargs: runtime,
    )
    tokenizer = LockedTokenizerV1(
        model_root=Path("/data/embedding-tokenizer"),
        binding=_runtime_binding(_FIXTURE_IDENTITY),
    )
    text = "甲🙂B"

    encoded = tokenizer.encode(text)

    assert [(item.start_scalar, item.end_scalar) for item in encoded.tokens] == [
        (0, 1),
        (1, 2),
        (2, 3),
    ]
    assert [text[item.start_scalar : item.end_scalar] for item in encoded.tokens] == [
        "甲",
        "🙂",
        "B",
    ]
    segment = FixedProseSegmentationV1(
        tokenizer=tokenizer,
        tokenizer_identity=_FIXTURE_IDENTITY,
        boundary_policy=CanonicalSafeBoundaryPolicyV1(),
    ).segment_prose(canonical_text=text)[0]
    assert text[segment.start_scalar : segment.end_scalar] == text
    assert text.encode("utf-8")[segment.start_byte : segment.end_byte_exclusive] == text.encode("utf-8")


def test_adapter_rejects_offset_gaps_and_runtime_state_reenable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """offset 不能漏正文，编码期间重新启用截断也必须失败关闭。"""

    class _GapRuntime(_FakeRuntime):
        def encode(self, sequence: str, *, add_special_tokens: bool) -> _FakeEncoding:
            del sequence, add_special_tokens
            return _FakeEncoding(ids=[1, 2], offsets=[(0, 1), (2, 3)])

    gap_runtime = _GapRuntime()
    gap_runtime.no_truncation()
    gap_runtime.no_padding()
    with pytest.raises(LockedTokenizerIdentityError, match="locked_tokenizer_offsets_invalid"):
        tokenizer_module._encoding_from_runtime_v1(  # noqa: SLF001
            gap_runtime.encode("abc", add_special_tokens=False),
            text="abc", wordpiece=False,
        )

    runtime = _FakeRuntime()
    runtime.no_truncation()
    runtime.no_padding()

    def reenable(sequence: str, *, add_special_tokens: bool) -> _FakeEncoding:
        runtime.truncation = {"max_length": 1}
        return _FakeEncoding(ids=[1], offsets=[(0, len(sequence))])

    # 故障注入替身：临时替换实例方法以模拟运行时恢复。
    runtime.encode = reenable  # type: ignore[method-assign]
    monkeypatch.setattr(
        tokenizer_module,
        "_read_verified_tokenizer_files_v1",
        lambda **_kwargs: b'{"model":{"type":"BPE"}}',
    )
    monkeypatch.setattr(
        tokenizer_module,
        "_load_tokenizer_runtime_v1",
        lambda _payload, **_kwargs: runtime,
    )
    tokenizer = LockedTokenizerV1(
        model_root=Path("/data/embedding-tokenizer"),
        binding=_runtime_binding(_FIXTURE_IDENTITY),
    )

    with pytest.raises(
        LockedTokenizerIdentityError,
        match="locked_tokenizer_truncation_or_padding_enabled",
    ):
        tokenizer.encode("正文")


def test_tokenizer_candidate_rejects_cross_component_files_and_mount_disagreement() -> None:
    """模型文件换版或构建挂载可写时拒绝候选分词器绑定。"""
    candidate = json.loads((REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json").read_bytes())
    binding = tokenizer_binding_from_candidate_v1(candidate)
    assert len(binding.model_files) == 4 and binding.runtime_version == "0.23.3"
    changed = copy.deepcopy(candidate)
    file_id = binding.file_for("tokenizer_model").file_id
    changed["model_files"][file_id]["revision"] = "b" * 40
    with pytest.raises(KnowledgeContractError, match="file identity mismatch"):
        tokenizer_binding_from_candidate_v1(changed)
    changed = copy.deepcopy(candidate)
    mounts = changed["fixed_policies"]["deployment"]["services"]["kb-import-build-worker"]["mounts"]
    next(item for item in mounts if item["mount_code"] == "embedding_tokenizer_model")["read_only"] = False
    with pytest.raises(KnowledgeContractError, match="worker mount mismatch"):
        tokenizer_binding_from_candidate_v1(changed)


def test_wordpiece_preserves_visible_text_and_whitespace_offsets() -> None:
    """空白可在切片中归并，正文缺字、空范围和 BPE 的原生断档仍然报错。"""
    encoded = _FakeEncoding(ids=[7, 9], offsets=[(1, 2), (4, 5)])
    text = " 甲\t\n乙　"
    result = tokenizer_module._encoding_from_runtime_v1(encoded, text=text, wordpiece=True)
    assert result.token_ids == (7, 9)
    assert [text[t.start_scalar:t.end_scalar] for t in result.tokens] == [" 甲", "\t\n乙　"]
    for sample, wordpiece in ((" 甲漏 乙　", True), (" 甲\t\n乙漏", True), (text, False)):
        with pytest.raises(LockedTokenizerIdentityError, match="offsets_invalid"):
            tokenizer_module._encoding_from_runtime_v1(encoded, text=sample, wordpiece=wordpiece)
    with pytest.raises(LockedTokenizerIdentityError, match="offsets_invalid"):
        tokenizer_module._encoding_from_runtime_v1(
            _FakeEncoding(ids=[7], offsets=[(1, 1)]), text="  ", wordpiece=True,
        )
