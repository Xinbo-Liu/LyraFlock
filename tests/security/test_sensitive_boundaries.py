"""紧凑验证仓库凭据专扫的高置信边界。"""

from __future__ import annotations

import ast
import base64
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.governance import check_sensitive_content
from scripts.governance.check_sensitive_content import scan_repository, scan_text


def _text(*parts: str) -> str:
    """在运行时组装扫描样本，避免仓库自扫把测试夹具当作真实凭据。"""

    return "".join(parts)


_PRIVATE_KEY_BODY = "QUJD" * 16
_AUTHORIZATION_VALUE = "opaqueAuthValue_1234567890"
_AUTHORIZATION_TYPE = "KnowledgeReauthorizationResultV1"


_REAL_CREDENTIAL_CASES = (
    (
        "private_key",
        _text("-----BEGIN PRIVATE ", "KEY-----"),
    ),
    (
        "private_key",
        _text("-----BEGIN PGP PRIVATE ", "KEY BLOCK-----"),
    ),
    (
        "authorization_header",
        _text("Authorization: ", "Bearer liveToken_1234567890"),
    ),
    (
        "authorization_header",
        _text("proxy-authorization: ", "opaqueAuthValue_1234567890"),
    ),
    (
        "cookie_header",
        _text("Cookie: ", "session=liveCookie_1234567890"),
    ),
    (
        "credential_assignment",
        _text("pass", 'word = "', 'Tr0ub4dor&3"'),
    ),
    (
        "credential_assignment",
        _text("pass", 'word = b"', 'byteCredential_1234567890"'),
    ),
    (
        "credential_assignment",
        _text("pass", 'word = f"', 'formattedCredential_1234567890"'),
    ),
    (
        "credential_assignment",
        _text("pass", 'word: str = "', 'correcthorsebatterystaple"'),
    ),
    (
        "credential_assignment",
        _text("pass", 'word = """', "triplequotedcredential", '"""'),
    ),
    (
        "credential_assignment",
        _text(
            "access_",
            'token: "',
            'liveAccess_1234567890"',
        ),
    ),
    (
        "credential_assignment",
        _text("apikey=", "liveApiKey_1234567890"),
    ),
    (
        "credential_assignment",
        _text("private_key=", "livePrivateKey_1234567890"),
    ),
    (
        "credential_assignment",
        _text(
            "client",
            'Secret="',
            'correct horse battery staple"',
        ),
    ),
    (
        "credential_assignment",
        _text("myAccessToken=", "liveCamelAccess_1234567890"),
    ),
    (
        "credential_assignment",
        _text("secretKey=", "liveSigningKey_1234567890"),
    ),
    (
        "jwt",
        _text(
            "eyJhbGciOiJIUzI1NiJ9.",
            "eyJzdWIiOiJwcm9kdWN0aW9uIn0.",
            "abcdefghijklmnopqrstuvwxyz123456",
        ),
    ),
    (
        "provider_key",
        _text("sk-", "abcdefghijklmnopqrstuvwxyz123456"),
    ),
    (
        "provider_key",
        _text("AI", "za", "A" * 35),
    ),
    (
        "project_secret_assignment",
        _text(
            "LYRAFLOCK_AI_AI_TOKEN_HMAC_PEPPER=",
            "livePepper_1234567890",
        ),
    ),
    (
        "project_secret_assignment",
        _text(
            'LYRAFLOCK_AI_AI_TOKEN_CUSTODY_KEY=b"',
            'byteProjectSecret_1234567890"',
        ),
    ),
    (
        "project_secret_assignment",
        _text(
            "LYRAFLOCK_AI_BUSINESS_TO_AI_PRIVATE_SERVICE_BEARER=",
            "liveBearer_1234567890",
        ),
    ),
)


def test_sensitive_scanner_detects_all_registered_file_and_literal_classes() -> None:
    """合成样本覆盖扫描器登记的高置信凭据类别。"""

    categories = {
        finding.category
        for line_number, (_category, sample) in enumerate(_REAL_CREDENTIAL_CASES, start=1)
        for finding in scan_text(sample, path=f"synthetic-{line_number}.txt")
    }

    assert categories == {
        "private_key",
        "authorization_header",
        "cookie_header",
        "credential_assignment",
        "jwt",
        "provider_key",
        "project_secret_assignment",
    }


@pytest.mark.parametrize(
    ("category", "line"),
    _REAL_CREDENTIAL_CASES,
    ids=(
        "private-key",
        "pgp-private-key",
        "auth-header",
        "proxy-auth-header",
        "cookie",
        "password",
        "byte-password",
        "f-password",
        "annotated-password",
        "triple-password",
        "access",
        "apikey",
        "private-key-assignment",
        "camel-client-secret",
        "prefixed-camel-token",
        "camel-secret-key",
        "jwt",
        "provider",
        "google-provider",
        "project-token",
        "project-byte-token",
        "project-bearer",
    ),
)
def test_real_credentials_are_reported_without_value(category: str, line: str) -> None:
    """真实凭据只产生类别、路径和行号，不回显内容。"""

    findings = scan_text(line, path="example.env")

    assert len(findings) == 1
    assert findings[0].category == category
    assert findings[0].path == "example.env"
    assert findings[0].line_number == 1
    assert line not in findings[0].render()


@pytest.mark.parametrize(
    "line",
    (
        "Authorization: Bearer <已脱敏>",
        "Authorization: Bearer <access_token>",
        "Authorization: Basic <access_token>",
        "password=${DATABASE_PASSWORD}",
        'password=b"<已脱敏>"',
        "access_token=$ACCESS_TOKEN",
        "api_key={{ provider_api_key }}",
        "secret_file=/run/secrets/provider_credential",
        "credential_file=/run/secrets/provider_credential",
        "token = candidate",
    ),
    ids=(
        "redacted",
        "angle-placeholder",
        "basic-placeholder",
        "env-braces",
        "byte-redacted",
        "env",
        "template",
        "secret-file",
        "credential-file",
        "variable",
    ),
)
def test_placeholders_and_references_are_allowed(line: str) -> None:
    """占位符、变量与文件引用不是凭据内容。"""

    assert scan_text(line, path="deploy/env.template") == ()


@pytest.mark.parametrize(
    ("source", "detected"),
    (
        ("'task.authorization': '任务读取与核权计量',", False),
        ('headers.Authorization = "Bearer {token}";', True),
        ('{{"Authorization": "Bearer {token}"}}', True),
    ),
)
def test_event_namespace_is_not_an_authorization_header(source: str, detected: bool) -> None:
    """点分事件名称不是认证头；真实属性赋值和完整头名仍须检出凭据。"""
    assert bool(scan_text(source.format(token=_AUTHORIZATION_VALUE), path="module.ts")) is detected


@pytest.mark.parametrize(
    ("source", "path", "detected"),
    (
        ("authorization: {type}\n", "module.py", False),
        ("class Result:\n    authorization: {type} | None\n", "module.py", False),
        ("def call(authorization: {type}):\n    pass\n", "module.py", False),
        ("说明 = None; authorization: {type}\n", "module.py", False),
        ("authorization: {type}\n", "runtime.env", True),
        ('authorization = "{token}"\n', "module.py", True),
        ('authorization: {type} = "{token}"\n', "module.py", True),
        ('def call(authorization: {type} = "{token}"):\n    pass\n', "module.py", True),
        ('note = "Authorization: Bearer {token}"\n', "module.py", True),
        ('headers = {{"Authorization": "Bearer {token}"}}\n', "module.py", True),
        ('authorization: "{token}"\n', "module.py", True),
        ('authorization: Annotated[{type}, "Authorization: Bearer {token}"]\n', "module.py", True),
        ('authorization: {type}; note = "Authorization: Bearer {token}"\n', "module.py", True),
        ("authorization: {type}\ninvalid syntax !", "module.py", True),
    ),
    ids=(
        "annotation", "class-union", "parameter", "unicode-column", "non-python", "assignment",
        "annotated-assignment", "parameter-default", "header-string", "mapping-header",
        "annotation-string", "metadata-string", "same-line-header", "invalid-python",
    ),
)
def test_authorization_annotation_excludes_only_python_identifiers(
    source: str, path: str, detected: bool,
) -> None:
    """只排除真实注解标识符；同形头、字符串、默认值和注解内字符串仍受扫描。"""

    content = source.format(type=_AUTHORIZATION_TYPE, token=_AUTHORIZATION_VALUE)
    findings = scan_text(content, path=path)

    assert bool(findings) is detected
    assert all(finding.category == "authorization_header" for finding in findings)


@pytest.mark.parametrize(
    ("newline", "display_separator"),
    (("\n", "\u2028"), ("\r\n", "\u0085"), ("\r", "\u2029")),
    ids=("lf-line-separator", "crlf-next-line", "cr-paragraph-separator"),
)
def test_python_syntax_spans_use_physical_lines_without_hiding_neighboring_credentials(
    newline: str, display_separator: str,
) -> None:
    """展示分隔符不改变 AST 行号；注解和格式比较之外的赋值、Header 与私钥仍命中原物理行。"""

    marker = _text("-----BEGIN OPENSSH PRIVATE ", "KEY-----")
    source = newline.join((
        f'note = "before{display_separator}after"',
        f"authorization: {_AUTHORIZATION_TYPE}",
        f'valid = raw == b"{marker}"',
        f'authorization: str = "Bearer {_AUTHORIZATION_VALUE}"',
        f'headers = {{"Authorization": "Bearer {_AUTHORIZATION_VALUE}"}}',
        f'key = b"{marker}"',
    ))

    assert [(finding.category, finding.line_number) for finding in scan_text(source, path="protocol.py")] == [
        ("authorization_header", 4), ("authorization_header", 5), ("private_key", 6),
    ]


@pytest.mark.parametrize("failure", (ValueError, RecursionError), ids=("invalid-value", "parser-limit"))
def test_python_parser_failure_does_not_grant_credential_exceptions(
    monkeypatch: pytest.MonkeyPatch, failure: type[Exception],
) -> None:
    """只模拟 AST 无法完成解析；原文本扫描仍拒绝类型形态候选和 BEGIN 标记。"""

    def reject(_source: str) -> None:
        """模拟解析器的既有拒绝出口，不替换原文本匹配或过滤规则。"""
        raise failure("synthetic parser rejection")

    monkeypatch.setattr(ast, "parse", reject)
    marker = _text("-----BEGIN OPENSSH PRIVATE ", "KEY-----")
    source = f'authorization: {_AUTHORIZATION_TYPE}\nvalid = raw == b"{marker}"'

    assert [(finding.category, finding.line_number) for finding in scan_text(source, path="protocol.py")] == [
        ("authorization_header", 1), ("private_key", 2),
    ]


@pytest.mark.parametrize("size", (12, 13, 14), ids=("no-padding", "double-padding", "single-padding"))
@pytest.mark.parametrize("python_string", (False, True), ids=("http-header", "python-header-string"))
def test_basic_scheme_keeps_complete_base64_value(size: int, python_string: bool) -> None:
    """Basic 上下文识别纯字母值，尾部 padding 不能被误当 Python 注解赋值。"""

    value = base64.b64encode(b"a" * size).decode("ascii")
    header = f"Authorization: Basic {value}"
    content = f"header = {header!r}" if python_string else header
    findings = scan_text(content, path="headers.py" if python_string else "request.http")

    assert [(finding.category, finding.line_number) for finding in findings] == [("authorization_header", 1)]
    assert value not in findings[0].render()


@pytest.mark.parametrize("value", ("_" + "a" * 16, "a" * 8 + "." + "b" * 8), ids=("underscore", "dot"))
def test_bearer_scheme_distinguishes_opaque_value_from_variable(value: str) -> None:
    """明确 Bearer scheme 保留 opaque token 字符；普通变量仍按原启发式排除。"""

    findings = scan_text(f"Authorization: Bearer {value}", path="request.http")

    assert [(finding.category, finding.line_number) for finding in findings] == [("authorization_header", 1)]
    assert scan_text(f"authorization = {value}", path="module.py") == ()


@pytest.mark.parametrize(
    ("kind", "separator", "headers", "ended"),
    (
        ("PRIVATE KEY", "\n", "", True),
        ("OPENSSH PRIVATE KEY", "\n", "", False),
        ("RSA PRIVATE KEY", "\n", "Proc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,00112233\n\n", True),
        ("PGP PRIVATE KEY BLOCK", "\n", "Version: GnuPG\nComment: prepared fixture\n\n", False),
        ("ENCRYPTED PRIVATE KEY", r"\n", "", True),
        ("EC PRIVATE KEY", r"\r\n", "", False),
    ),
    ids=("pem", "truncated-openssh", "traditional-pem", "pgp-headers", "escaped", "escaped-crlf-truncated"),
)
def test_private_key_detection_preserves_armor_and_escaped_forms(
    kind: str, separator: str, headers: str, ended: bool,
) -> None:
    """无效合成 Base64 证明正文识别；END、铠装头和转义换行不构成漏扫条件。"""

    begin = f"-----BEGIN {kind}-----"
    end = f"{separator}-----END {kind}-----" if ended else ""
    content = f'prefix\nkey = "{begin}{separator}{headers}{_PRIVATE_KEY_BODY}{end}"'
    findings = scan_text(content, path="private-material.txt")

    assert [(finding.category, finding.line_number) for finding in findings] == [("private_key", 2)]
    assert _PRIVATE_KEY_BODY not in findings[0].render()


@pytest.mark.parametrize("kind", ("PRIVATE KEY", "OPENSSH PRIVATE KEY", "PGP PRIVATE KEY BLOCK"))
def test_private_key_format_sentinel_is_limited_to_python_comparisons(kind: str) -> None:
    """只排除完整格式比较常量，赋值和非 Python 仍保持原 BEGIN 检测。"""

    marker = f"-----BEGIN {kind}-----"
    assert scan_text(f'if raw == b"{marker}":\n    reject()\n', path="validator.py") == ()
    assert scan_text(marker, path="format.txt")[0].category == "private_key"
    assert scan_text(f'header = b"{marker}"', path="material.py")[0].category == "private_key"


@pytest.mark.parametrize("adjacent", (False, True), ids=("short-lines", "adjacent-literals"))
def test_private_key_body_cannot_be_disguised_as_format_comparison(adjacent: bool) -> None:
    """比较常量一旦包含短行或相邻字符串正文，就不能取得格式哨兵例外。"""

    marker = _text("-----BEGIN OPENSSH PRIVATE ", "KEY-----")
    value = f'b"{marker}\\n" b"QUJD\\nQUJD"' if adjacent else f'b"""{marker}\nQUJD\nQUJD"""'
    content = f"if raw == {value}:\n    reject()\n"

    assert [(finding.category, finding.line_number) for finding in scan_text(content, path="material.py")] == [
        ("private_key", 1),
    ]


def test_placeholder_does_not_hide_later_real_credential_on_same_line() -> None:
    """同类首个占位符通过后，扫描必须继续检查同行后续真实凭据。"""

    findings = scan_text(
        _text(
            "Authorization: Bearer <access_token>; Authorization: ",
            "Bearer liveToken_1234567890",
        ),
        path="runtime.log",
    )

    assert len(findings) == 1
    assert findings[0].category == "authorization_header"


@pytest.mark.parametrize(
    "line",
    (
        _text("业务请求使用 `Author", "ization: Bearer <access_token>` 调用业务路径。"),
        _text("Coo", "kie 模式使用 `Coo", "kie: <session_cookie>` 调用业务路径。"),
        _text("请求同时使用 `X-CSRF-To", "ken: <csrf_token>` 完成来源校验。"),
        _text("凭据文件只保存 token，不得包含 `Author", "ization:` 前缀。"),
        _text("| 调用方向 | 请求头示例 `Author", "ization: Bearer <service_token>` |"),
    ),
    ids=(
        "authorization-code-span",
        "cookie-code-span",
        "credential-assignment-code-span",
        "empty-header-code-span",
        "authorization-table-cell",
    ),
)
def test_markdown_header_examples_respect_code_span_and_table_boundaries(line: str) -> None:
    """Markdown 闭合符后的中文正文或表格列不能被并入凭据候选。"""

    assert scan_text(line, path="docs/example.md") == ()


def test_markdown_compact_table_cells_do_not_absorb_neighboring_columns() -> None:
    """无空格表格仍按经表头与分隔行证明的单元格切分。"""

    content = _text(
        "|header|next|\n|---|---|\n|Author",
        "ization: Bearer <service_token>|next|\n|Coo",
        "kie: <session_cookie>|next|",
    )

    assert scan_text(content, path="docs/example.md") == ()


def test_markdown_single_column_table_respects_outer_pipe_boundaries() -> None:
    """单列表格的外侧管道符仍是单元格边界，不能被并入占位符。"""

    content = _text("|header|\n|---|\n|Coo", "kie: <session_cookie>|")

    assert scan_text(content, path="docs/example.md") == ()


def test_markdown_prose_pipe_remains_part_of_credential_value() -> None:
    """非表格段落中的管道符不是语法边界，不得弱化凭据扫描。"""

    findings = scan_text(
        _text("Author", "ization: Bearer live", "|token_1234567890"),
        path="docs/example.md",
    )

    assert len(findings) == 1
    assert findings[0].category == "authorization_header"


@pytest.mark.parametrize(
    "content",
    (
        _text(
            "```text\nkey|value\n---|---\nAuthor",
            "ization: Bearer live",
            "|token_1234567890\n```",
        ),
        _text(
            "    key|value\n    ---|---\n    Author",
            "ization: Bearer live",
            "|token_1234567890",
        ),
    ),
    ids=("fenced-code-block", "indented-code-block"),
)
def test_markdown_code_blocks_keep_pipe_bearing_credentials_intact(content: str) -> None:
    """代码块内的表格外形不具备 Markdown 表格语义，其凭据值必须保持整行扫描。"""

    findings = scan_text(content, path="docs/example.md")

    assert len(findings) == 1
    assert findings[0].category == "authorization_header"


@pytest.mark.parametrize(
    ("category", "line"),
    (
        (
            "authorization_header",
            _text("| request | `Author", "ization: Bearer ", "liveToken_1234567890", "` |"),
        ),
        (
            "cookie_header",
            _text("Cookie mode uses `Coo", "kie: session=", "liveCookie_1234567890", "` | next"),
        ),
        (
            "authorization_header",
            _text("| request | `Author", "ization: Bearer live", "|token_1234567890", "` |"),
        ),
    ),
    ids=("authorization", "cookie", "pipe-bearing-code-span"),
)
def test_markdown_boundaries_do_not_hide_real_credentials(category: str, line: str) -> None:
    """语法边界内仍呈可用形态的值必须继续报告。"""

    findings = scan_text(line, path="docs/example.md")

    assert len(findings) == 1
    assert findings[0].category == category


def test_non_markdown_backticks_remain_part_of_credential_values() -> None:
    """Markdown 分片不得改变环境文件等原始格式的凭据值语义。"""

    findings = scan_text(
        _text("Author", "ization: Bearer live", "`token_1234567890"),
        path="runtime.env",
    )

    assert len(findings) == 1
    assert findings[0].category == "authorization_header"


@pytest.mark.parametrize(
    ("category", "line"),
    (
        (
            "authorization_header",
            _text("Author", "ization: Bearer live", "|token_1234567890"),
        ),
        (
            "cookie_header",
            _text("Coo", "kie: session=live", "|cookie_1234567890"),
        ),
        (
            "credential_assignment",
            _text("pass", "word=live", "|password_1234567890"),
        ),
    ),
    ids=("authorization", "cookie", "assignment"),
)
def test_markdown_table_boundary_does_not_weaken_pipe_bearing_credentials(
    category: str,
    line: str,
) -> None:
    """只有 Markdown 列分隔结构结束候选，普通值内竖线仍属于凭据。"""

    findings = scan_text(line, path="runtime.env")

    assert len(findings) == 1
    assert findings[0].category == category


def test_repository_scan_includes_scanner_source_and_frozen_documents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """源码自身与冻结归档都属于同一 Git 文本候选闭集，不能整文件豁免。"""

    scanner_path = Path("scripts/governance/check_sensitive_content.py")
    frozen_path = Path("docs/knowledge_base/contract/README.md")
    payloads = {
        scanner_path: _text("Author", "ization: Bearer ", "scannerToken_1234567890").encode(),
        frozen_path: _text("Coo", "kie: session=", "archiveCookie_1234567890").encode(),
    }
    candidates = SimpleNamespace(paths=tuple(payloads), read_bytes=payloads.__getitem__)
    monkeypatch.setattr(check_sensitive_content, "git_candidate_batch", lambda _root: candidates)
    monkeypatch.setattr(
        check_sensitive_content,
        "classify_governed_text_file",
        lambda _path: SimpleNamespace(category="frozen_archive"),
    )

    findings = scan_repository(tmp_path)

    assert [(finding.category, finding.path) for finding in findings] == [
        ("authorization_header", scanner_path.as_posix()),
        ("cookie_header", frozen_path.as_posix()),
    ]


@pytest.mark.parametrize(
    "line",
    (
        "url=https://10.20.30.40:8443/v1/models",
        "cidr=10.0.0.0/8",
        "path=C:/runtime/data/conversation.db",
        "model_name=qwen3:32b",
        "provider_ref=model_provider_v1",
        "adapter_ref=sample_tool_v1",
        "object_id=507f1f77bcf86cd799439011",
        "token_count=16384",
        "用户原文：请分析 203.0.113.10 上的业务材料",
        "Authorization header is required by the protocol",
        "rsa.RSAPrivateKey: 与策略位数一致的根私钥。",
    ),
    ids=(
        "url",
        "cidr",
        "path",
        "model",
        "provider",
        "adapter",
        "object",
        "count",
        "business",
        "protocol",
        "qualified-type",
    ),
)
def test_non_credential_operational_context_is_allowed(line: str) -> None:
    """位置、模型、业务内容与凭据相关事实不触发扫描。"""

    assert scan_text(line, path="docs/example.md") == ()
