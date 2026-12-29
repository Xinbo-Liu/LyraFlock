"""验证仓库职责 provider 的唯一选择、机器登记和摘要安全边界。"""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from typing import Literal

import pytest

from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.docs.repository_responsibility_contract import RESPONSIBILITY_REGION_SPEC
from scripts.docs.repository_responsibility_sources import (
    OpaqueMachineAssetSpec,
    RepositoryResponsibilityProvider,
    ResponsibilitySourceError,
)


def _opaque_spec(
    path: str = "fixtures/cases.jsonl",
    *,
    payload_format: Literal["binary", "json", "jsonl"] | None = None,
    responsibility: str = "保存合成协议样本，供解析器回归测试逐行核对稳定结果。",
) -> OpaqueMachineAssetSpec:
    """构造指定格式与职责摘要的合成 exact 登记。"""

    resolved_payload_format: Literal["binary", "json", "jsonl"] = payload_format or (
        "jsonl" if path.endswith(".jsonl") else "json"
    )
    return OpaqueMachineAssetSpec(
        path=Path(path),
        payload_format=resolved_payload_format,
        responsibility=responsibility,
    )


def test_root_license_requires_mit_title_and_copyright() -> None:
    """仓库导航从实际授权文件识别 MIT，缺少必要声明时拒绝生成条目。"""
    provider = RepositoryResponsibilityProvider(())
    license_path = Path("LICENSE")
    content = (REPOSITORY_ROOT / license_path).read_bytes()
    assert provider.describe(license_path, content).provider == "license"
    for marker in (b"MIT License", b"Copyright (c)"):
        with pytest.raises(ResponsibilitySourceError):
            provider.describe(license_path, content.replace(marker, b"", 1))


def test_describe_reuses_text_responsibility_sources_and_strips_v2_region() -> None:
    """Python、Markdown 和职责头必须复用统一解析器，README 不得读取自己的生成投影。"""

    provider = RepositoryResponsibilityProvider(())
    assert (
        provider.describe(
            Path("src/app/service.py"),
            '"""装配应用服务并暴露受控运行入口。\n\n实现细节。"""\n'.encode(),
        ).provider
        == "python-docstring"
    )

    markdown = "\n".join(
        (
            "# 应用入口",
            "",
            RESPONSIBILITY_REGION_SPEC.begin_marker,
            RESPONSIBILITY_REGION_SPEC.body_signature,
            RESPONSIBILITY_REGION_SPEC.orphan_declarations[0],
            "> 派生目录内容不应成为职责真源。",
            RESPONSIBILITY_REGION_SPEC.end_marker,
            "",
            "说明如何装配和验证应用入口。",
            "",
        )
    )
    result = provider.describe(Path("src/app/README.md"), markdown.encode())
    assert result.provider == "markdown-prose"
    assert result.title == "应用入口"
    assert result.summary == "说明如何装配和验证应用入口。"

    header = provider.describe(
        Path("scripts/check.ps1"),
        "# 校验发布输入与派生输出保持一致。\nparam()\n".encode(),
    )
    assert header.provider == "source-header"
    assert header.summary == "校验发布输入与派生输出保持一致。"


def test_non_readme_markdown_does_not_enter_partial_readme_region_parser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """部分生成区只属于 README；普通 Markdown 不应承担无关的全篇身份扫描。"""

    def unexpected_region_parse(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("非 README Markdown 不得进入职责导航生成区解析器")

    monkeypatch.setattr(
        "scripts.docs.repository_responsibility_sources.strip_markdown_generated_region",
        unexpected_region_parse,
    )
    result = RepositoryResponsibilityProvider(()).describe(
        Path("docs/guide.md"),
        "# 指南\n\n说明如何按问题定位当前架构与验证入口。\n".encode(),
    )

    assert result.provider == "markdown-prose"


def test_describe_generated_artifact_does_not_decode_payload() -> None:
    """完整生成物依赖登记身份给出职责，不把其字节误当 UTF-8 手写正文。"""

    result = RepositoryResponsibilityProvider(()).describe(
        Path("src/agent_contracts/release_identity.py"),
        b"\xff\x00",
    )

    assert result.provider == "generated-artifact"
    assert "Python 常量" in result.summary
    assert "发布身份" in result.summary


def test_broad_contract_directory_cannot_authorize_unknown_generated_json() -> None:
    """contracts 目录规则不构成职责 provider；未知 JSON 仍必须失败关闭。"""

    with pytest.raises(ResponsibilitySourceError, match="派生 JSON 不属于"):
        RepositoryResponsibilityProvider(()).describe(Path("contracts/evil.json"), b"{}")


@pytest.mark.parametrize(
    "unsafe_path",
    (
        "evil\nfake.py",
        "evil\u200bfake.py",
        "evil\u2028fake.py",
        "evil\u2029fake.py",
        "evil\u202efake.py",
    ),
)
def test_provider_diagnostic_escapes_control_and_format_characters(unsafe_path: str) -> None:
    """绕过候选入口直接调用 provider 时，错误路径也不得形成换行、零宽或双向日志注入。"""

    with pytest.raises(ResponsibilitySourceError) as error:
        RepositoryResponsibilityProvider(()).describe(Path(unsafe_path), b"")

    diagnostic = str(error.value)
    assert unsafe_path not in diagnostic
    assert "\\u" in diagnostic


@pytest.mark.parametrize(
    ("path", "payload", "expected_provider", "summary_fragment"),
    (
        (
            "contracts/schemas/example.schema.json",
            {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "title": "生成组件载荷",
                "type": "object",
            },
            "json-schema-title",
            "生成组件载荷",
        ),
        (
            "contracts/schemas/pydantic-output.schema.json",
            {
                "title": "无显式 draft 的生成载荷",
                "type": "object",
                "properties": {"value": {"type": "string"}},
            },
            "json-schema-title",
            "无显式 draft 的生成载荷",
        ),
        (
            "contracts/openapi/openapi.json",
            {"openapi": "3.1.0", "info": {"title": "生成接口合同", "version": "test"}, "paths": {}},
            "openapi-title",
            "生成接口合同",
        ),
    ),
)
def test_generated_named_json_contract_prefers_intrinsic_title(
    path: str,
    payload: dict[str, object],
    expected_provider: str,
    summary_fragment: str,
) -> None:
    """完整生成的 OpenAPI 和 JSON Schema 仍应优先展示机器合同自身标题。"""

    result = RepositoryResponsibilityProvider(()).describe(
        Path(path),
        json.dumps(payload, ensure_ascii=False).encode(),
    )

    assert result.provider == expected_provider
    assert summary_fragment in result.summary


@pytest.mark.parametrize(
    ("path", "payload", "expected_provider", "summary_fragment"),
    (
        (
            "fixtures/widget.schema.json",
            {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "title": "组件载荷",
                "type": "object",
            },
            "json-schema-title",
            "组件载荷",
        ),
        (
            "fixtures/demo.openapi.json",
            {"openapi": "3.1.0", "info": {"title": "演示接口", "version": "1"}, "paths": {}},
            "openapi-title",
            "演示接口",
        ),
        (
            "fixtures/package.json",
            {"name": "example-ui", "scripts": {"build": "vite build"}},
            "package-manifest",
            "example-ui",
        ),
        (
            "fixtures/tsconfig.node.json",
            {"compilerOptions": {"strict": True}, "include": ["vite.config.ts"]},
            "typescript-config",
            "TypeScript",
        ),
    ),
)
def test_describe_structured_machine_formats(
    path: str,
    payload: dict[str, object],
    expected_provider: str,
    summary_fragment: str,
) -> None:
    """具名 Schema、OpenAPI 和标准清单应从自身格式身份产生职责。"""

    result = RepositoryResponsibilityProvider(()).describe(
        Path(path),
        json.dumps(payload, ensure_ascii=False).encode(),
    )

    assert result.provider == expected_provider
    assert summary_fragment in result.summary


@pytest.mark.parametrize(
    ("path", "summary_fragment"),
    (
        ("deploy/runtime-policy.json", "边缘入口"),
        ("release/current.json", "当前发布版本"),
        ("src/agent_contracts/runtime_topology.json", "正式服务角色"),
        ("release/supply-chain.lock.json", "供应链"),
        (
            "src/knowledge_base/adapters/postgres/baseline/manifest.json",
            "PostgreSQL 建库分片顺序",
        ),
    ),
)
def test_project_machine_formats_describe_schema_identity(
    path: str,
    summary_fragment: str,
) -> None:
    """项目机器合同按 schema 身份展示所属职责。"""

    result = RepositoryResponsibilityProvider(()).describe(
        Path(path),
        (REPOSITORY_ROOT / path).read_bytes(),
    )

    assert result.provider == "structured-format"
    assert summary_fragment in result.summary


@pytest.mark.parametrize(
    ("path", "payload", "failure"),
    (
        (
            "fixtures/release.json",
            {"schema": "lyraflockReleaseIdentity/v8"},
            "未知机器资产没有类型化职责 provider",
        ),
        (
            "release/current.json",
            {"schema": "lyraflockReleaseIdentity/v8"},
            "未知机器资产没有类型化职责 provider",
        ),
        (
            "fixtures/demo.openapi.json",
            {"openapi": "garbage", "info": {"title": "并非 API"}},
            "版本不受支持",
        ),
        (
            "fixtures/malformed.openapi.json",
            {
                "openapi": "3.1.0",
                "info": {"title": "残缺接口", "version": "1"},
            },
            "缺少 info 或 paths",
        ),
        (
            "fixtures/workbench-policy.json",
            {"schema": "lyraflockWorkbenchFrontendPhysicalPolicy/v1", "digest": "0" * 64, "body": {}},
            "未知机器资产",
        ),
    ),
)
def test_structured_discriminators_cannot_bypass_format_contract(
    path: str,
    payload: dict[str, object],
    failure: str,
) -> None:
    """导航拒绝不受支持的合同类别及残缺元信息，不代替接口和载荷的完整校验。"""

    with pytest.raises(ResponsibilitySourceError, match=failure):
        RepositoryResponsibilityProvider(()).describe(
            Path(path),
            json.dumps(payload, ensure_ascii=False).encode(),
        )


def _openapi_with_reference(reference: str) -> dict[str, object]:
    """构造含单个组件引用的最小合法 OpenAPI 3.1 文档。"""

    return {
        "openapi": "3.1.0",
        "info": {"title": "引用安全合同", "version": "1"},
        "paths": {},
        "components": {"schemas": {"Widget": {"$ref": reference}}},
    }


@pytest.mark.parametrize(
    "reference",
    (
        "https://example.invalid/schema.json#/Widget",
        "file:///private/schema.json#/Widget",
        "../schemas/common.json#/components/schemas/Widget",
    ),
)
def test_openapi_navigation_does_not_validate_or_resolve_body(
    reference: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """导航只消费元信息；既不解析引用，也不因正文合同错误阻断标题提取。"""

    def unexpected_urlopen(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("职责 provider 不得解析或读取 OpenAPI 外部引用")

    monkeypatch.setattr(urllib.request, "urlopen", unexpected_urlopen)
    payload = _openapi_with_reference(reference)
    payload["paths"] = {"/x": 123}
    result = RepositoryResponsibilityProvider(()).describe(
        Path("contracts/openapi/openapi.json"),
        json.dumps(payload, ensure_ascii=False).encode(),
    )

    assert result.provider == "openapi-title"
    assert "引用安全合同" in result.summary


def test_describe_dependency_locks_and_checksum_manifest() -> None:
    """Python、npm 锁和 SHA256 清单使用各自格式 provider，而不是 exact 路径说明。"""

    provider = RepositoryResponsibilityProvider(())
    uv_result = provider.describe(
        Path("uv.lock"),
        b'version = 1\nrevision = 3\n[[package]]\nname = "demo"\nversion = "1.0.0"\n',
    )
    npm_result = provider.describe(
        Path("web/package-lock.json"),
        json.dumps({"name": "demo", "lockfileVersion": 3, "packages": {}}).encode(),
    )
    checksum_result = provider.describe(
        Path("docs/archive/SHA256SUMS.txt"),
        ("a" * 64 + "  README.md\n").encode(),
    )

    assert uv_result.provider == "dependency-lock"
    assert npm_result.provider == "dependency-lock"
    assert checksum_result.provider == "checksum-manifest"


def test_exact_registry_requires_unique_active_match_and_valid_machine_payload() -> None:
    """生产 exact 登记必须匹配活动候选，且不能借登记放行非法机器正文。"""

    spec = _opaque_spec()
    provider = RepositoryResponsibilityProvider((spec,))
    provider.validate_registry((spec.path, Path("README.md")))
    result = provider.describe(spec.path, b'{"case": "one"}\n')

    assert result.provider == "opaque-machine-registry"
    assert result.summary == spec.responsibility

    with pytest.raises(ResponsibilitySourceError, match="生产登记没有活动候选匹配"):
        provider.validate_registry((Path("README.md"),))
    with pytest.raises(ResponsibilitySourceError, match="JSONL 机器资产含非法"):
        provider.describe(spec.path, b"not-json\n")


def test_registry_rejects_duplicates_standard_manifests_and_self_described_payloads() -> None:
    """exact registry 不能形成重复路径、覆盖标准清单或遮蔽文件自身的格式合同。"""

    spec = _opaque_spec()
    with pytest.raises(ResponsibilitySourceError, match="exact 登记路径重复"):
        RepositoryResponsibilityProvider((spec, spec))

    with pytest.raises(ResponsibilitySourceError, match="标准结构化清单"):
        RepositoryResponsibilityProvider((_opaque_spec("frontend/package.json"),))

    with pytest.raises(ResponsibilitySourceError, match="binary 登记只能覆盖"):
        RepositoryResponsibilityProvider((_opaque_spec("fixtures/blob.json", payload_format="binary"),))
    with pytest.raises(ResponsibilitySourceError, match="jsonl 登记不是匹配后缀"):
        RepositoryResponsibilityProvider((_opaque_spec("fixtures/blob.json", payload_format="jsonl"),))

    schema_spec = _opaque_spec("fixtures/schema.json")
    provider = RepositoryResponsibilityProvider((schema_spec,))
    payload = json.dumps(
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": "自描述合同",
        },
        ensure_ascii=False,
    ).encode()
    with pytest.raises(ResponsibilitySourceError, match="已有自描述 provider"):
        provider.describe(schema_spec.path, payload)


@pytest.mark.parametrize(
    "responsibility",
    (
        "配置文件",
        "fixtures/cases.jsonl",
        "保存样本 </details> 并结束树。",
        "保存样本 <!-- hidden --> 供测试。",
        "保存 [样本](https://invalid.example) 供测试。",
        "[sample]: https://invalid.example",
        "保存样本\u0007供测试使用。",
        "保存样本\u2028伪造下一行。",
        "保存样本\u2029伪造下一段。",
    ),
)
def test_registry_rejects_vague_path_only_or_injectable_summaries(responsibility: str) -> None:
    """登记摘要不能空泛、复述路径或注入 Markdown、HTML 与控制字符。"""

    with pytest.raises(ResponsibilitySourceError):
        RepositoryResponsibilityProvider((_opaque_spec(responsibility=responsibility),))


def test_unknown_or_binary_machine_fails_without_echoing_payload() -> None:
    """未知资产和非法 UTF-8 机器文件必须失败，诊断不得泄露候选正文。"""

    provider = RepositoryResponsibilityProvider(())
    sentinel = "PRIVATE_VALUE_SHOULD_NOT_APPEAR"
    with pytest.raises(ResponsibilitySourceError) as unknown_error:
        provider.describe(Path("assets/payload.bin"), sentinel.encode())
    with pytest.raises(ResponsibilitySourceError) as binary_error:
        provider.describe(Path("assets/payload.json"), b"\xff" + sentinel.encode())

    assert sentinel not in str(unknown_error.value)
    assert sentinel not in str(binary_error.value)
    assert unknown_error.value.__cause__ is None
    assert binary_error.value.__cause__ is None
    assert "未知机器或二进制资产" in str(unknown_error.value)
    assert "不是合法 UTF-8" in str(binary_error.value)


def test_registered_binary_asset_is_described_without_utf8_decoding() -> None:
    """不可自描述二进制只有经显式 binary 登记后才可生成职责，正文不得被文本解码。"""

    spec = _opaque_spec("fixtures/blob.bin", payload_format="binary")
    result = RepositoryResponsibilityProvider((spec,)).describe(spec.path, b"\xff\x00\x80")

    assert result.provider == "opaque-machine-registry"
    assert result.summary == spec.responsibility


@pytest.mark.parametrize(
    ("payload_format", "diagnostic"),
    (
        ("json", "无重复键的合法 JSON"),
        ("jsonl", "JSONL 机器资产含非法或重复键记录"),
    ),
)
@pytest.mark.parametrize(
    "value",
    (
        pytest.param('"one","value":"two"', id="duplicate-key"),
        pytest.param("1e999", id="positive-overflow"),
        pytest.param("-1e999", id="negative-overflow"),
        pytest.param("[" * 10_000 + "0" + "]" * 10_000, id="excessive-nesting"),
    ),
)
def test_machine_json_rejects_invalid_values_without_echoing_payload(
    payload_format: Literal["json", "jsonl"], diagnostic: str, value: str,
) -> None:
    """机器 JSON 与 JSONL 统一拒绝重复键、非有限数及超深嵌套，诊断不携带正文。"""

    sentinel = "PRIVATE_DUPLICATE_VALUE"
    payload = ('{"private":"' + sentinel + '","value":' + value + '}').encode()
    spec = _opaque_spec(f"fixtures/cases.{payload_format}", payload_format=payload_format)
    with pytest.raises(ResponsibilitySourceError) as error:
        RepositoryResponsibilityProvider((spec,)).describe(spec.path, payload)

    assert diagnostic in str(error.value)
    assert sentinel not in str(error.value)
    assert error.value.__cause__ is None
