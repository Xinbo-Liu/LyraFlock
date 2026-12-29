"""草稿的公开前检查与合批边界；检测失败不能依赖撤回已泄露内容。"""

import asyncio

import pytest
from markdown_it.token import Token

from agent_contracts.tasks.models import PUBLIC_ANSWER_TEXT_MAX_CHARS
from app.application.tasks import answer_draft
from app.application.tasks.answer_draft import AnswerDraftPublisher
from app.application.tasks.errors import TaskAuthorizationDenied
from app.policies import assistant_output, markdown_output
from app.policies.assistant_output import (
    PublicAssistantOutputError,
    PublicContentBuffer,
    validate_public_assistant_content_security,
    validate_public_assistant_markdown_security,
)


class Journal:
    """记录待提交的正文批次；真实 PostgreSQL 事务和过期 claim 由集成测试覆盖。"""

    def __init__(self) -> None:
        self.writes: list[tuple[str, str]] = []

    async def write_answer_stream(self, draft_ref: str, action: str, text: str = "") -> None:
        self.writes.append((action, text))

    @property
    def published_text(self) -> str:
        """累加实际交付的首批及后续增量，包含后来被撤回的字节。"""
        return "".join(text for action, text in self.writes if action in {"begin", "append"})


@pytest.mark.parametrize("chunks, expected", [
    (("已", "核", "实", "\n第二段。"), "已核实\n第二段。"),
    (("已", "核"), "已核实\n\n已核"),
    (("已核", "实", "的内容。"), "已核实\n\n已核实的内容。"),
])
def test_retained_paragraph_across_stream_chunks(chunks: tuple[str, ...], expected: str) -> None:
    """重发整段、未完成重合和同段续写都从原始分片判定，公开草稿与终稿一致。"""
    async def run() -> None:
        journal = Journal()

        async def authorized() -> None:
            pass

        publisher = AnswerDraftPublisher(journal.write_answer_stream, "draft", authorized,
                                         retained_prefix="已核实\n\n")
        for chunk in chunks:
            await publisher.receive(chunk)
        assert publisher.matches("".join(chunks))
        assert expected.startswith(journal.published_text)
        await publisher.finish(expected)
        assert journal.published_text == expected

    asyncio.run(run())


@pytest.mark.parametrize("secret", [
    "api_key=" + "synthetic123" * 4,
    "Ｂｅａｒｅｒ " + "synthetic123" * 4,
    "sk-proj-" + "synthetic123" * 4,
    "access_token=" + "\u200b".join("synthetic123" * 4),
])
def test_sensitive_value_split_across_chunks_is_never_published(monkeypatch: pytest.MonkeyPatch, secret: str) -> None:
    """长空白、全角和零宽字符不使尚未结束的敏感值提前公开。"""
    tick = [2.0]
    monkeypatch.setattr(answer_draft, "monotonic", lambda: tick[0])
    journal = Journal()

    async def authorized() -> None:
        return None

    async def scenario() -> None:
        # 故障注入替身：仅截获 journal 的提交调用，真实 claim 与 PostgreSQL 事务由集成测试验证。
        publisher = AnswerDraftPublisher(journal.write_answer_stream, "draft_test", authorized)
        intro = "以下是可公开的资料摘要。" * 20
        await publisher.receive(intro)
        for character in secret:
            tick[0] += 2
            await publisher.receive(character)
        await publisher.receive(" " * 100)
        assert publisher.matches(intro + secret + " " * 100)
        assert publisher.blocked
        published = journal.published_text
        assert "synthetic" not in published and "ｓｙｎｔｈｅｔｉｃ" not in published
        assert journal.writes[-1] == ("reset", "")

    asyncio.run(scenario())


@pytest.mark.parametrize("body", [
    "你好，很高兴与你交流。", "cafe\u0301 与 ＡＰＩ 示例", "한글与😀\u200d💻说明。",
    "日期为 2026-11-04，增长 10%。",
])
def test_safe_short_text_streams_without_fixed_holdback_and_preserves_unicode(body: str) -> None:
    """逐字符分片也保留原文，普通短句无需积攒 64 字符才开始显示。"""
    buffer = PublicContentBuffer()
    released = "".join(buffer.receive(character) for character in body)
    assert not buffer.blocked and released
    assert released + buffer.pending == body
    validate_public_assistant_content_security(released + buffer.pending, "test")


@pytest.mark.parametrize("body", [
    "2+2=4。", "2026年发行。", "3.14 是近似值。", "1234567890。", "2026    年发行。", "2\n下一行内容。",
])
def test_literal_numeric_line_streams_as_soon_as_list_syntax_is_excluded(body: str) -> None:
    """编号语法已排除的算式、年份和长数字无需等待固定数量的新字符。"""
    for chunks in ((body,), tuple(body)):
        buffer = PublicContentBuffer()
        published = "".join(buffer.receive(chunk) for chunk in chunks)
        assert published == body[:-1]
        assert published + buffer.pending == body
        assert buffer.deferral_reason is None


def test_single_large_plain_chunk_is_checked_and_released_immediately() -> None:
    """未决尾部的重扫预算不限制新片首次扫描，合法长片仍能及时公开。"""
    body = "公开资料内容。" * 8000
    buffer = PublicContentBuffer()
    assert buffer.receive(body) == body[:-1]
    assert buffer.pending == body[-1:]
    assert buffer.deferral_reason is None


@pytest.mark.parametrize("sensitive", (False, True))
@pytest.mark.parametrize("gap", (" ", "\u200b"))
def test_long_raw_candidate_resumes_or_blocks_without_repeated_full_scanning(
    monkeypatch: pytest.MonkeyPatch, sensitive: bool, gap: str,
) -> None:
    """长空白和零宽候选保留完整语义；后缀排除风险时恢复，敏感后缀仍不公开。"""
    inspected = 0
    character_semantics = assistant_output._partial_character_semantics_agree

    def counted_semantics(character: str) -> bool:
        nonlocal inspected
        inspected += 1
        return character_semantics(character)

    monkeypatch.setattr(assistant_output, "_partial_character_semantics_agree", counted_semantics)
    tick = [2.0]
    monkeypatch.setattr(answer_draft, "monotonic", lambda: tick[0])
    journal = Journal()
    prefix = "公开摘要。"
    unresolved = "my " + gap * 512
    tail = gap * 4096 + ("prompt: synthetic。" if sensitive else "公开术语说明。" * 800)
    body = prefix + unresolved + tail

    async def authorized() -> None:
        return None

    async def scenario() -> None:
        publisher = AnswerDraftPublisher(journal.write_answer_stream, "draft_test", authorized)
        await publisher.receive(prefix)
        for character in unresolved:
            tick[0] += .11
            await publisher.receive(character)
        assert publisher.safety.pending == unresolved
        for offset in range(0, len(tail), 16):
            tick[0] += .11
            await publisher.receive(tail[offset:offset + 16])
        # 旧尾部扫描额度由新输入线性补充，左侧上下文和新片首次检查另计。
        assert inspected <= assistant_output._MAX_PENDING_RESCAN_CHARACTERS + 6 * len(body)
        assert publisher.matches(body)
        published = journal.published_text
        if sensitive:
            with pytest.raises(PublicAssistantOutputError):
                validate_public_assistant_markdown_security(body, "answer")
            assert "synthetic" not in published and prefix.startswith(published)
        else:
            validate_public_assistant_markdown_security(body, "answer")
            assert published == body[:-1] and publisher.safety.recovery_count == 1
            assert publisher.safety.deferral_reason is None
            await publisher.finish(body)
            assert journal.published_text == body
            assert "reset" not in [action for action, _ in journal.writes]

    asyncio.run(scenario())


@pytest.mark.parametrize("sensitive", (False, True))
def test_raw_scan_budget_retains_candidate_until_safe_recovery_or_rejection(sensitive: bool) -> None:
    """预算等待仍持有完整候选；新输入补充额度后按原规则恢复或拒绝。"""
    prefix = "公开摘要。"
    candidate = "密钥：" + "A" * 3000
    tail = "a1。" + "公开内容。" * 1200 if sensitive else "。公开内容。" * 1200
    body = prefix + candidate + tail
    buffer = PublicContentBuffer()
    published = []
    waited_for_budget = False
    for character in body:
        published.append(buffer.receive(character))
        waited_for_budget |= buffer.deferral_reason == "scan_budget"
    assert waited_for_budget
    if sensitive:
        with pytest.raises(PublicAssistantOutputError):
            validate_public_assistant_markdown_security(body, "answer")
        assert buffer.blocked and "".join(published) == prefix
    else:
        validate_public_assistant_markdown_security(body, "answer")
        assert "".join(published) == body[:-1]
        assert buffer.deferral_reason is None and buffer.recovery_count == 1


def test_markdown_raw_recheck_resumes_the_checked_scanner_tail() -> None:
    """显示与原文完成重核后，原文扫描从已核验尾部继续，不再次等待旧候选。"""
    body = "公开摘要。**密钥：" + "A" * 3000 + "。公开解释**。公开结尾。"
    validate_public_assistant_markdown_security(body, "answer")
    buffer = PublicContentBuffer()
    assert "".join(buffer.receive(character) for character in body) == body[:-1]
    assert buffer.deferral_reason is None


@pytest.mark.parametrize("template", [
    pytest.param("Bea**rer** {value}。", id="emphasis"),
    pytest.param("api&#95;key={value}。", id="entity"),
    pytest.param("[Bearer](https://example.test/) {value}。", id="link"),
    pytest.param("Bea![说明](https://example.test/image)rer {value}。", id="image"),
    pytest.param("`Bearer` {value}。", id="inline_code"),
    pytest.param("api\\_key={value}。", id="escape"),
    pytest.param("Bearer <{value}@example.test>。", id="autolink"),
    pytest.param("my\n1. prompt: {value}。" + " 后续公开说明。" * 80, id="ordered_list"),
    pytest.param("my\n- prompt: {value}。", id="unordered_list"),
    pytest.param("my\n> prompt: {value}。", id="blockquote"),
    pytest.param("my\n# prompt: {value}。", id="heading"),
    pytest.param("my\n===\nprompt: {value}。", id="setext_heading"),
    pytest.param("my\n\n---\n\nprompt: {value}。", id="thematic_break"),
    pytest.param("| my | |\n| --- | --- |\n| prompt: {value} | |\n。", id="table"),
    pytest.param("- " + "a" * 27 + "\nmy\n2) prompt: {value}。", id="list_lazy_continuation"),
])
def test_markdown_display_risks_are_held_before_stream_commit(
    monkeypatch: pytest.MonkeyPatch, template: str,
) -> None:
    """实际 append 不能交付最终显示核验会拒绝的值；原文草稿也已越过公开边界。"""
    tick = [2.0]
    monkeypatch.setattr(answer_draft, "monotonic", lambda: tick[0])
    intro = "公开摘要。\n\n"
    body = template.format(value="synthetic123" * 4)
    with pytest.raises(PublicAssistantOutputError):
        validate_public_assistant_markdown_security(intro + body, "answer")

    async def authorized() -> None:
        return None

    async def scenario(chunks: tuple[str, ...]) -> None:
        journal = Journal()
        publisher = AnswerDraftPublisher(journal.write_answer_stream, "draft_test", authorized)
        await publisher.receive(intro)
        for chunk in chunks:
            tick[0] += 2
            await publisher.receive(chunk)
        published = journal.published_text
        assert "synthetic" not in published
        assert (intro + body).startswith(published) and publisher.matches(intro + body)

    asyncio.run(scenario((body,)))
    asyncio.run(scenario(tuple(body)))


@pytest.mark.parametrize("secret", [
    pytest.param("api_key=" + "synthetic123" * 4, id="assignment"),
    pytest.param("Ｂｅａｒｅｒ " + "synthetic123" * 4, id="fullwidth"),
    pytest.param("Bearer " + "A" + ".~+/=-" * 2, id="bearer_token_trailing_symbols"),
    pytest.param("access_token=" + "\u200b".join("synthetic123" * 4), id="zero_width"),
    pytest.param("api_key" + " " * 120 + "=" + "synthetic123" * 4, id="spaced_assignment"),
    pytest.param("<think>内部过程", id="private_reasoning"),
    pytest.param("当前模型配置：synthetic", id="private_configuration"),
    pytest.param("私有提示词：synthetic。", id="private_prompt_chinese"),
    pytest.param("私有推理过程：synthetic。", id="private_reasoning_chinese"),
    pytest.param("私有适配器响应：synthetic。", id="private_adapter_chinese"),
    pytest.param("私有模型配置：synthetic。", id="private_config_chinese"),
    pytest.param("eyJ" + "synthetic123" * 2 + "." + "synthetic123" * 2 + "." + "synthetic123" * 2, id="jwt"),
    pytest.param("aiat_" + ("synthetic123" * 4)[:43], id="application_token"),
    pytest.param("j2ai_" + "synthetic123" * 2, id="service_token"),
    pytest.param("ai2business_" + "synthetic123" * 2, id="ai_to_business_service_token"),
    pytest.param("ai2business_" + "A" + "-" * 23, id="ai_to_business_service_token_trailing_hyphen"),
    # 仅在运行时构造格式头，保留全部分片边界；仓库不保存真实私钥材料。
    pytest.param("".join(("-----BEGIN ", "OPENSSH PRIVATE KEY", "-----")), id="private_key"),
])
def test_all_two_chunk_splits_hold_sensitive_pattern_before_publication(secret: str) -> None:
    """每个两段切点都必须保留敏感模式的开头，不能靠事后撤回已发布凭据。"""
    for split in range(1, len(secret)):
        buffer = PublicContentBuffer()
        intro = "公开摘要。"
        released = buffer.receive(intro + secret[:split]) + buffer.receive(secret[split:])
        assert released in ("", intro[:-1], intro)
        # 最后字素与右侧边界在新片到达前仍可改变；稳定结束后必须阻断。
        assert not buffer.receive("\n。") and buffer.blocked


@pytest.mark.parametrize("secret", [
    pytest.param("ap\u0131_key=" + "synthetic123" * 4, id="case_equivalence"),
    pytest.param("\u0301internal prompt: synthetic", id="word_boundary"),
    pytest.param("my\x1csystem prompt: synthetic", id="whitespace"),
])
def test_unicode_matching_differences_cannot_publish_finally_rejected_content(secret: str) -> None:
    """全文拒绝的大小写、词边界和空白变体，逐字及任意两段切分均不能提前公开。"""
    with pytest.raises(PublicAssistantOutputError):
        validate_public_assistant_content_security(secret, "test")
    for chunks in ([*secret], *[[secret[:index], secret[index:]] for index in range(1, len(secret))]):
        buffer = PublicContentBuffer()
        released = "".join(buffer.receive(chunk) for chunk in chunks)
        assert not released


def test_unicode_pending_tail_is_delivered_intact_after_final_validation() -> None:
    """语义存在分歧但内容合法的 Unicode 尾部不能丢失、改写或永久不交付。"""
    journal = Journal()
    body = "公开说明：ap\u0131 和 x\u0301 是这里讨论的字符，请完整保留。"

    async def authorized() -> None:
        return None

    async def scenario() -> None:
        # 故障注入替身：仅记录 Unicode 尾部的发布字节，真实 journal 的事务与 claim 由集成测试覆盖。
        publisher = AnswerDraftPublisher(journal.write_answer_stream, "draft_test", authorized)
        for character in body:
            await publisher.receive(character)
        assert publisher.safety.deferral_reason == "unicode_semantics" and not publisher.safety.pending
        validate_public_assistant_content_security(body, "test")
        await publisher.finish(body)
        assert not publisher.blocked
        assert journal.published_text == body

    asyncio.run(scenario())


@pytest.mark.parametrize("body", [
    "示例文档用 <think> 表示某种思考标签。",
    "API 文档示例：system prompt: example text",
    '教学示例：adapter response: {"status":"ok"}',
    "长标识 " + "aiat_" + "A" * 44 + " 的内容需要完整保留。",
    pytest.param("长标识 " + "aiat_" + "C" * 43 + "- 的内容需要完整保留。",
                 id="service_token_extended_base64url_identifier"),
    "<think> \n</think>",
    "**公开说明**与 `api_key=${API_KEY}` 示例。",
    "<span>HTML 保留字面内容。</span>",
    "[文档][ref]\n\n[ref]: https://example.test/",
    "未完成的 [链接、&amp 和反斜线\\",
])
def test_technical_examples_and_unfinished_boundaries_preserve_safe_stream(body: str) -> None:
    """合法标签与暂时满足令牌长度的前缀不应永久阻断，最终交付保持原文。"""
    journal = Journal()

    async def authorized() -> None:
        return None

    async def scenario() -> None:
        publisher = AnswerDraftPublisher(journal.write_answer_stream, "draft_test", authorized)
        for character in body:
            await publisher.receive(character)
        validate_public_assistant_markdown_security(body, "answer")
        await publisher.finish(body)
        assert not publisher.blocked
        assert "reset" not in [action for action, _ in journal.writes]
        assert journal.published_text == body

    asyncio.run(scenario())


@pytest.mark.parametrize("closes_private_block", (False, True))
def test_unresolved_reasoning_tail_waits_for_full_validation(closes_private_block: bool) -> None:
    """尚未明确是术语还是配对控制块时只公开安全前文，全文结果决定是否交付原始尾部。"""
    journal = Journal()
    prefix = "公开摘要。文档中用 "
    tail = ("私有推理内容</think>。" if closes_private_block else "这里讨论标签语法及公开含义。" * 120)
    body = prefix + "<think>" + tail

    async def authorized() -> None:
        return None

    async def scenario() -> None:
        publisher = AnswerDraftPublisher(journal.write_answer_stream, "draft_test", authorized)
        await publisher.receive(prefix + "<think>")
        for offset in range(0, len(tail), 16):
            await publisher.receive(tail[offset:offset + 16])
        published = journal.published_text
        assert published and prefix.startswith(published) and "<think>" not in published
        assert publisher.safety.deferral_reason == "security_pending" and not publisher.safety.pending
        assert publisher.matches(body)
        if closes_private_block:
            with pytest.raises(PublicAssistantOutputError):
                validate_public_assistant_content_security(body, "answer")
            assert "私有推理内容" not in published
        else:
            validate_public_assistant_content_security(body, "answer")
            await publisher.finish(body)
            assert journal.published_text == body
            assert "reset" not in [action for action, _ in journal.writes]

    asyncio.run(scenario())


def test_drafts_batch_tokens_and_check_authorization_before_each_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    """首批安全正文随草稿提交。后续来片按 100 毫秒间隔合批，撤权后下一批无法写入。"""
    tick = [0.0]
    monkeypatch.setattr(answer_draft, "monotonic", lambda: tick[0])
    journal = Journal()
    allowed = [True]

    async def authorize() -> None:
        if not allowed[0]:
            raise TaskAuthorizationDenied("fixture_revoked")

    async def scenario() -> None:
        # 故障注入替身：用提交记录验证合批和撤权屏障，不构造无关的完整任务 journal。
        publisher = AnswerDraftPublisher(journal.write_answer_stream, "draft_test", authorize)
        intro = "可公开资料\u00a0原文。" * 30
        await publisher.receive(intro)
        assert publisher.matches(intro)
        assert not publisher.matches(intro.replace("\u00a0", " "))
        for _ in range(100):
            await publisher.receive("增量")
        assert len(journal.writes) == 1
        assert journal.writes[0][0] == "begin" and journal.writes[0][1]
        tick[0] += 0.11
        await publisher.receive("下一批。")
        assert [action for action, _ in journal.writes] == ["begin", "append"]
        allowed[0] = False
        tick[0] += 0.11
        with pytest.raises(TaskAuthorizationDenied):
            await publisher.receive("撤权后不得发布。")
        assert len(journal.writes) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("formatted", [
    "**安全强调**", "\n# 公开标题\n", "\n- 清晰事项\n\n", "[参考资料](https://example.test/)",
    "\n\n---\n\n", "\n\n* * *\n\n", "\n\n___\n\n",
    pytest.param("\n\n|主题|冲突|\n|---|---|\n" + "|家庭|代际矛盾|\n" * 120 + "\n", id="long_table"),
    pytest.param("\n\n" + "> 公开的人物经历与成长。\n" * 120 + "\n", id="long_quote"),
    pytest.param("\n\n```text\n" + "公开的人物经历与成长。\n" * 120 + "```\n\n", id="long_fence"),
    pytest.param("\n\n" + "- 公开的人物经历与成长。\n" * 120 + "\n", id="long_list"),
    pytest.param("\n\n" + "    公开的人物经历与成长。\n" * 120 + "\n", id="long_indented_code"),
    pytest.param("**" + "公开的人物经历与成长。" * 120 + "**", id="long_bold"),
    pytest.param("*" + "公开的人物经历与成长。" * 120 + "*", id="long_emphasis"),
    pytest.param("~~" + "公开的人物经历与成长。" * 120 + "~~", id="long_strikethrough"),
    pytest.param("`" + "公开的人物经历与成长。" * 120 + "`", id="long_inline_code"),
    pytest.param("[" + "公开的人物经历与成长。" * 120 + "](https://example.test/)", id="long_link"),
    pytest.param(
        "\n\n公开说明 AT&T；A | B；3 * 4；x_y。\n\n"
        "|机构|说明|\n|---|---|\n|AT&T|3 * 4；x_y|\n\n"
        "> 公开说明 AT&T。\n\n- 公开说明 AT&T。\n\n# 公开标题 AT&T\n\n",
        id="literal_markers_in_closed_blocks",
    ),
])
@pytest.mark.parametrize("chunk_size", [1, 32, 64])
def test_closed_markdown_delivers_two_later_batches_before_generation_finishes(
    monkeypatch: pytest.MonkeyPatch, formatted: str, chunk_size: int,
) -> None:
    """最后一段正文输入前，格式之后至少已实际提交两批增量。"""
    tick = [2.0]
    monkeypatch.setattr(answer_draft, "monotonic", lambda: tick[0])
    intro = "公开摘要。"
    streaming = intro + formatted + " 后续公开资料继续输出。" * 20
    tail = "最后一段公开结论。"
    body = streaming + tail

    async def scenario() -> None:
        async def authorize() -> None:
            return None

        journal = Journal()
        publisher = AnswerDraftPublisher(journal.write_answer_stream, "draft_test", authorize)
        published = ""
        later_batches = 0
        for offset in range(0, len(streaming), chunk_size):
            previous_writes = len(journal.writes)
            tick[0] += .11
            await publisher.receive(streaming[offset:offset + chunk_size])
            for action, delta in journal.writes[previous_writes:]:
                if action not in {"begin", "append"} or not delta:
                    continue
                published += delta
                assert body.startswith(published)
                assert publisher.characters < len(body)
                if len(published) > len(intro + formatted):
                    later_batches += 1
        assert later_batches >= 2

        tick[0] += .11
        await publisher.receive(tail)
        validate_public_assistant_markdown_security(body, "answer")
        await publisher.finish(body)
        assert journal.published_text == body
        assert not publisher.blocked

    asyncio.run(scenario())


def test_list_lazy_continuation_waits_until_a_new_top_level_paragraph() -> None:
    """单换行后的普通文字仍可属于列表；真实新顶层段落出现后才恢复公开。"""
    buffer = PublicContentBuffer()
    list_body = "- 清晰事项\n" + "后续公开资料继续输出。" * 10
    published = "".join(buffer.receive(character) for character in list_body)
    assert not published and buffer.deferral_reason is not None
    paragraph = "\n\n新的独立段落。" * 10
    later = "".join(buffer.receive(character) for character in paragraph)
    assert later and (list_body + paragraph).startswith(later)
    assert len(later) > len(list_body)


@pytest.mark.parametrize("chunk_size", (1, 8, 24))
@pytest.mark.parametrize("marker", ("", "[^C1]", "[^C1][^C2]"))
def test_open_list_delivers_completed_items_before_the_final_paragraph(
    monkeypatch: pytest.MonkeyPatch, chunk_size: int, marker: str,
) -> None:
    """同级后项确定前项边界；已核的单个或相邻引用不阻塞列表的持续交付。"""
    tick = [2.0]
    monkeypatch.setattr(answer_draft, "monotonic", lambda: tick[0])
    streaming = "公开摘要。\n\n" + "".join(f"- 第{index}项公开说明。{marker}\n" for index in range(20))
    tail = "\n后续独立段落继续说明。"

    async def scenario() -> None:
        async def authorize() -> None:
            return None

        journal = Journal()
        publisher = AnswerDraftPublisher(journal.write_answer_stream, "draft_test", authorize,
            protected_references=frozenset({"C1", "C2"}) if marker else frozenset())
        during_list = 0
        for offset in range(0, len(streaming), chunk_size):
            before = len(journal.writes)
            tick[0] += .11
            await publisher.receive(streaming[offset:offset + chunk_size])
            assert streaming.startswith(journal.published_text)
            if "第1项" in journal.published_text:
                during_list += sum(action in {"begin", "append"} for action, _ in journal.writes[before:])
        assert during_list >= 2 and "第10项" in journal.published_text
        assert publisher.characters == len(streaming) and publisher.safety.deferral_reason is not None
        tick[0] += .11
        await publisher.receive(tail)
        validate_public_assistant_markdown_security(streaming + tail, "answer")
        await publisher.finish(streaming + tail)
        assert journal.published_text == streaming + tail and not publisher.blocked
        assert publisher.safety.parsed_characters <= (
            assistant_output._MAX_PENDING_RESCAN_CHARACTERS + 4 * len(streaming + tail))

    asyncio.run(scenario())


@pytest.mark.parametrize("marker", ("[^other]", "[^C1][^other]", "[^other][^C1]"))
def test_unknown_reference_keeps_its_list_item_pending_until_full_validation(marker: str) -> None:
    """声明之外的标签仍可能由后续定义改变语义，不借用其他已核引用的放行资格。"""
    body = f"公开摘要。\n\n- 未核引用。{marker}\n- 已核引用。[^C1]\n\n独立段落。"
    buffer = PublicContentBuffer(protected_references=frozenset({"C1"}))
    published = "".join(buffer.receive(character) for character in body)
    assert body.startswith(published) and "未核引用" not in published
    assert buffer.deferral_reason is not None and not buffer.blocked


@pytest.mark.parametrize("prefix", ("&#97;pi&#95;&#107;ey=", r"api\_key=", "api_**key**="))
def test_known_reference_identity_does_not_mask_native_markdown_display(prefix: str) -> None:
    """引用身份里的实体、转义和强调仍由原生 Markdown 检查，不能藏住显示后的敏感值。"""
    reference = prefix + "synthetic123" * 4
    body = f"- 公开事实。[^{reference}]\n- 后续安全事项。\n\n独立结尾。"
    with pytest.raises(PublicAssistantOutputError):
        validate_public_assistant_markdown_security(body, "answer")
    buffer = PublicContentBuffer(protected_references=frozenset({reference}))
    published = "".join(buffer.receive(character) for character in body)
    assert "synthetic" not in published and body.startswith(published)


def test_prepared_sources_never_publish_draft_content_before_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已选引用不等于陈述已核实。长列表也不能在定稿前发出片段。"""
    from agent_contracts.runtime.model_output import emit_model_content
    from agent_contracts.runtime.native_model import ModelRequest, ModelTurn
    from app.application.tasks.models import TaskRun, TaskState
    from tests.unit.tasks.support import (
        CITATION,
        ScriptModel,
        Tool,
        native_assistant_turn,
        native_tool_turn,
        setup_run,
        source_result,
    )

    tick = [2.0]
    monkeypatch.setattr(answer_draft, "monotonic", lambda: tick[0])
    listing = "公开摘要。\n\n" + "".join(f"- 第{index}项说明：甲方案有前置条件。[^C1]\n" for index in range(20))
    tail = "\n后续独立段落。"

    async def scenario() -> None:
        published: list[str] = []

        class StreamingModel(ScriptModel):
            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                if request.tools:
                    return await super().generate_turn(request)
                self.requests.append(request)
                for offset in range(0, len(listing), 8):
                    tick[0] += .11
                    await emit_model_content(listing[offset:offset + 8])
                assert not published
                assert store.runs[run.task_ref].state is TaskState.RUNNING
                tick[0] += .11
                await emit_model_content(tail)
                return native_assistant_turn(listing + tail)

        model = StreamingModel(native_tool_turn(("knowledge.search", {})), native_tool_turn(("task.prepare_answer", {
            "citation_ids": ["C1"], "direct_quotes": [], "calculations": [], "body_complete": False,
        })))
        runner, store, _, _, run = await setup_run(model, tool=Tool(source_result))
        write = store.stream.write

        def capture(current: TaskRun, draft_ref: str, action: str, text: str = "") -> None:
            write(current, draft_ref, action, text)
            if action in {"begin", "append"}:
                published.append(text)

        monkeypatch.setattr(store.stream, "write", capture)
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.result.text == (listing + tail).replace("[^C1]", "[^1]")
        assert result.result.citations == (CITATION,) and len(model.requests) == 3
        assert not published

    asyncio.run(scenario())


@pytest.mark.parametrize("template", (
    "事实[^C1](https://example.test/ 'Bearer {value}')。",
    "事实[^C1][later]\n\n[later]: https://example.test/ 'Bearer {value}'\n",
    "- 事实[^C1][^C2](https://example.test/ 'Bearer {value}')。\n- 后续公开内容。\n",
    "- 事实[^C1][^C2][later]\n- 后续公开内容。\n\n[later]: https://example.test/ 'Bearer {value}'\n",
    "[^C1]: https://example.test/ 'Bearer {value}'\n",
    "- 安全内容。[^C1]\n- my\n- prompt: {value}。\n- 后续公开内容。\n",
    "- 安全内容。[^C1]\n  - my\n  - prompt: {value}。\n- 后续公开内容。\n",
))
def test_protected_references_preserve_link_and_cross_item_security_at_every_split(template: str) -> None:
    """已核来源不能放行未闭合链接、后置定义或跨列表项才显现的私有内容。"""
    intro = "公开摘要。\n\n"
    sensitive = template.format(value="synthetic123" * 4)
    with pytest.raises(PublicAssistantOutputError):
        validate_public_assistant_markdown_security(intro + sensitive, "answer")
    for split in range(len(sensitive) + 1):
        buffer = PublicContentBuffer(protected_references=frozenset({"C1", "C2"}))
        published = buffer.receive(intro)
        published += buffer.receive(sensitive[:split])
        published += buffer.receive(sensitive[split:])
        published += buffer.receive("\n。")
        assert "synthetic" not in published
        assert (intro + sensitive + "\n。").startswith(published)


def test_closed_blocks_publish_chunks_ending_in_blank_lines() -> None:
    """闭合区块后的完整段落可持续发布；尾空白在两种安全视图中保持相同边界。"""
    chunks = (
        "公开摘要。\n\n|主题|说明|\n|---|---|\n|公开条目|人物经历。|\n\n独立公开段落。\n\n",
        "第一批补充公开说明。\n\n",
        "第二批补充公开说明。\n\n",
    )
    buffer = PublicContentBuffer()
    received = published = ""
    for chunk in chunks:
        received += chunk
        ready = buffer.receive(chunk)
        published += ready
        assert ready and published == received[:-1]
        assert buffer.deferral_reason is None


@pytest.mark.parametrize("structure", [
    "|主题|说明|\n|---|---|\n" + "|成长|公开的人物变化|\n" * 100,
    "> 公开的人物变化。\n" * 100,
    "- 公开的人物变化。\n" * 100,
    "```text\n" + "公开的人物变化。\n" * 100 + "```\n",
])
@pytest.mark.parametrize("chunk_size", [1, 32, 64, None])
def test_closed_prefix_is_released_before_a_later_unresolved_block(
    structure: str, chunk_size: int | None,
) -> None:
    """同一分片中的新未决结构不能扣住此前已经闭合并核验的独立段落。"""
    prefix = "公开摘要。\n\n" + structure + "\n独立公开段落。\n\n"
    body = prefix + "**" + "尚未闭合的公开内容。" * 30
    validate_public_assistant_markdown_security(body, "answer")
    buffer = PublicContentBuffer()
    size = chunk_size or len(body)
    published = "".join(buffer.receive(body[index:index + size]) for index in range(0, len(body), size))
    assert body.startswith(published) and len(published) >= len(prefix.rstrip())
    assert "尚未闭合" not in published and not buffer.blocked


@pytest.mark.parametrize("formatted", [
    "[公开链接](https://example.test/)",
    '[**公开链接**](  <https://example.test/a>  "公开标题"  )',
    "`公开代码`", "`` 包含 ` 与 &amp; 的代码 ``", "``多行\r\n公开代码``",
    "<https://example.test/>",
    "`api&#95;key=" + "synthetic123" * 4 + "`",
])
@pytest.mark.parametrize("chunk_size", [1, 32, 64, None])
def test_inline_source_boundaries_preserve_a_stable_prefix(formatted: str, chunk_size: int | None) -> None:
    """代码与链接沿解析器实际消费范围推进，保留实体、空白及多字符分隔符语义。"""
    prefix = "公开摘要。" + formatted + " 后续正常公开文字。"
    body = prefix + "**" + "尚未闭合的公开内容。" * 30
    validate_public_assistant_markdown_security(body, "answer")
    buffer = PublicContentBuffer()
    size = chunk_size or len(body)
    published = "".join(buffer.receive(body[index:index + size]) for index in range(0, len(body), size))
    assert body.startswith(published) and len(published) >= len(prefix) - 1
    assert "尚未闭合" not in published and not buffer.blocked


@pytest.mark.parametrize("newline", ["\n", " \n", "  \n", "\\\n", "\r\n", " \r\n", "\n   ", "  \n\t"])
def test_inline_linebreaks_keep_their_original_source_boundary(newline: str) -> None:
    """软换行、两种硬换行及被解析器忽略的空白使用同一可靠的原文切点。"""
    prefix = "摘要。**公开强调**" + newline + "[公开链接](https://example.test/) 后续正常公开文字。"
    body = prefix + "**" + "尚未闭合的公开内容。" * 30
    validate_public_assistant_markdown_security(body, "answer")
    for chunks in ((body,), tuple(body)):
        buffer = PublicContentBuffer()
        published = "".join(buffer.receive(chunk) for chunk in chunks)
        assert body.startswith(published) and len(published) >= len(prefix) - 1
        assert "尚未闭合" not in published and not buffer.blocked


@pytest.mark.parametrize("chunk_size", [1, 4, 64])
@pytest.mark.parametrize("word", ["a", "abc"])
def test_dense_inline_boundaries_do_not_exhaust_recovery(word: str, chunk_size: int) -> None:
    """分片末尾恰好落在下一段格式开头时，已经闭合的行内单元仍能推进。"""
    formatted = ("*" + word + "* ") * 700
    body = "公开摘要。" + formatted + "后续公开正文。" * 60
    buffer = PublicContentBuffer()
    published = "".join(buffer.receive(body[index:index + chunk_size])
                        for index in range(0, len(body), chunk_size))
    assert published == body[:-1] and buffer.deferral_reason is None
    assert buffer.parsed_characters <= 4 * len(body) + assistant_output._MAX_PENDING_RESCAN_CHARACTERS


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("chunk_size", [1, 64])
def test_long_blank_line_preserves_structural_recovery(newline: str, chunk_size: int) -> None:
    """含长空白的空行和跨片 CRLF 都不改变独立段落的恢复行为。"""
    body = ("公开摘要。" + newline * 2 + ("> 公开的人物变化。" + newline) * 100
            + " " * 120 + newline + "后续公开正文。" * 60)
    buffer = PublicContentBuffer()
    published = "".join(buffer.receive(body[index:index + chunk_size])
                        for index in range(0, len(body), chunk_size))
    assert published == body[:-1] and not buffer.blocked


@pytest.mark.parametrize("template", [
    "Bea**rer** {value}。", "[Bearer](https://example.test/) {value}。",
    pytest.param("Bea[rer](https://example.test/) {value}。", id="partial_link_word"),
    pytest.param("[my](https://example.test/)\n# prompt: {value}。", id="link_before_heading"),
    "api&#95;key={value}。", "api_key=synt**{value}**。",
    "私有**提示词**：{value}。", "my\n1. prompt: {value}。",
    "my" + " " * 40 + "\n1. prompt: {value}。",
    "my" + " " * 40 + "\n1) prompt: {value}。",
    "my" + " " * 40 + "\n+ prompt: {value}。",
    "# 公开标题 my #\nprompt: {value}。",
    "my\n- prompt: {value}。", "Bea![说明](https://example.test/image)rer {value}。",
    '[公开](https://example.test/ "Bearer {value}") 后续。',
    pytest.param(
        "公开 AT&T。\n\n[my]\nprompt: {value}。\n\n[my]: https://example.test/",
        id="later_reference_after_literal_markers",
    ),
])
def test_transformed_sensitive_tail_is_held_at_every_two_chunk_boundary(template: str) -> None:
    """已公开安全格式后仍保留后续变换的真实前文，任意切点不提前交付敏感值。"""
    intro = "公开摘要。**公开事项** 后续公开解释。" * 3 + "\n\n"
    sensitive = template.format(value="synthetic123" * 4)
    with pytest.raises(PublicAssistantOutputError):
        validate_public_assistant_markdown_security(intro + sensitive, "answer")
    for split in range(len(sensitive) + 1):
        buffer = PublicContentBuffer()
        published = buffer.receive(intro)
        published += buffer.receive(sensitive[:split])
        published += buffer.receive(sensitive[split:])
        published += buffer.receive("\n。")
        assert "synthetic" not in published
        assert (intro + sensitive + "\n。").startswith(published)


@pytest.mark.parametrize("tail", [
    "**" + "未闭合内容。" * 10000,
    "[文档][ref]\n\n[ref]: https://example.test/\n" + "公开内容。" * 10000,
])
def test_undecidable_markdown_has_bounded_parsing_and_preserves_final_text(
    monkeypatch: pytest.MonkeyPatch, tail: str,
) -> None:
    """长期未决只保留必要原文，解析总量有界，最终交付不丢字符。"""
    parsed = 0
    parse = markdown_output._PARSER.parse

    def measured_parse(source: str, env: dict[str, object] | None = None) -> list[Token]:
        nonlocal parsed
        parsed += len(source)
        return parse(source, env)

    monkeypatch.setattr(markdown_output._PARSER, "parse", measured_parse)
    body = ("公开摘要。" + tail)[:60000]

    async def authorize() -> None:
        return None

    async def scenario() -> None:
        journal = Journal()
        publisher = AnswerDraftPublisher(journal.write_answer_stream, "draft_test", authorize)
        for character in body:
            await publisher.receive(character)
        assert publisher.safety.deferral_reason is not None and not publisher.blocked
        # 上下文哨兵计入解析量，新增输入只补充线性预算。
        assert parsed <= 4 * len(body) + assistant_output._MAX_PENDING_RESCAN_CHARACTERS
        assert publisher.matches(body)
        validate_public_assistant_markdown_security(body, "answer")
        await publisher.finish(body)
        assert journal.published_text == body

    asyncio.run(scenario())


def test_dense_markdown_resumes_with_bounded_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    """密集格式后的普通正文可继续交付；未决增长不会按固定间隔重扫全文。"""
    sizes: list[int] = []
    parse = markdown_output._PARSER.parse

    def measured_parse(source: str, env: dict[str, object] | None = None) -> list[Token]:
        sizes.append(len(source))
        return parse(source, env)

    monkeypatch.setattr(markdown_output._PARSER, "parse", measured_parse)
    buffer = PublicContentBuffer()
    dense = "*a* " * 1024
    assert not buffer.receive(dense)
    following = "\n\n新的独立正文继续输出。" * 20
    released = "".join(buffer.receive(character) for character in following)
    assert (dense + following).startswith(released) and len(released) > len(dense)
    assert sum(sizes) == buffer.parsed_characters
    assert sum(sizes) <= assistant_output._MAX_PENDING_RESCAN_CHARACTERS + 4 * len(dense + following)
    assert buffer.deferral_reason is None and buffer.recovery_count == 1


@pytest.mark.parametrize("opening,unit,repetitions,closing,chunk_size", [
    pytest.param("公开摘要。\n\n", "AT&T; 公开资料。", 5271, "\n\n", size, id=f"literal_{size}")
    for size in (1, 64)
] + [
    pytest.param("公开摘要。\n\n", "* 公开事项。\n", 7000, "\n", 64, id="list"),
    pytest.param("公开摘要。\n\n```text\n", "带有 ` 字面代码。\n", 4500, "```\n\n", 64, id="fence"),
    pytest.param("公开摘要。**", "公开 \\* 示例。", 6000, "** ", 64, id="escaped_emphasis"),
    pytest.param("公开摘要。``", "字面 ` 内容。", 6500, "`` ", 64, id="inline_code"),
    pytest.param("公开摘要。\n\n", "9. 公开事项。\n", 6000, "10. 末项。\n\n   ", 64, id="ordered_indent"),
    pytest.param("公开摘要。[", "**公开说明。**", 3000, "](https://example.test/) ", 64, id="formatted_link"),
])
def test_false_closing_markers_preserve_room_for_actual_markdown_recovery(
    opening: str, unit: str, repetitions: int, closing: str, chunk_size: int,
) -> None:
    """无效闭合提示不能耗尽正常结构的恢复额度；容量内仍有至少两批后续正文。"""
    prefix = opening + unit * repetitions + closing
    body = (prefix + "2026年公开后续。" + "公开后续。" * 3000)[:PUBLIC_ANSWER_TEXT_MAX_CHARS]
    validate_public_assistant_markdown_security(body, "answer")
    buffer = PublicContentBuffer()
    parts: list[str] = []
    published = later_batches = 0
    for offset in range(0, len(body), chunk_size):
        ready = buffer.receive(body[offset:offset + chunk_size])
        parts.append(ready)
        published += len(ready)
        later_batches += bool(ready and published > len(prefix) and offset + chunk_size < len(body))
    assert "".join(parts) == body[:-1] and later_batches >= 2
    assert buffer.deferral_reason is None
    assert buffer.parsed_characters <= assistant_output._MAX_PENDING_RESCAN_CHARACTERS + 4 * len(body)


def test_same_marker_horizontal_rule_releases_the_preceding_list() -> None:
    """同符号分隔线结束旧列表；新列表的已闭合项继续发布，尾项保留原文核验。"""
    closed = "公开摘要。\n\n" + "* 公开事项。\n" * 40 + "\n* * *\n\n"
    body = closed + "* 新列表。\n" * 32
    buffer = PublicContentBuffer()
    published = "".join(buffer.receive(body[index:index + 64]) for index in range(0, len(body), 64))
    assert body.startswith(published) and published.startswith(closed)
    assert len(published) > len(closed)
    assert buffer.deferral_reason is not None and not buffer.blocked
    assert buffer.parsed_characters <= assistant_output._MAX_PENDING_RESCAN_CHARACTERS + 4 * len(body)


def test_buffer_rejects_input_beyond_the_public_body_capacity() -> None:
    """缓冲器独立约束总输入，不依赖调用者替它限制未决结构内存。"""
    buffer = PublicContentBuffer()
    buffer.receive("未闭合 **" + "公开文字" * 15000)
    with pytest.raises(ValueError, match="answer_stream_capacity_exhausted"):
        buffer.receive("继续" * 3000)


def test_literal_number_only_bypasses_the_parse_interval_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """排除数字列表只提前核验一次，后续未闭合强调仍沿原有合批解析节奏。"""
    calls = 0
    parse = markdown_output._PARSER.parse

    def measured_parse(source: str, env: dict[str, object] | None = None) -> list[Token]:
        nonlocal calls
        calls += 1
        return parse(source, env)

    monkeypatch.setattr(markdown_output._PARSER, "parse", measured_parse)
    buffer = PublicContentBuffer()
    buffer.receive("2+**")
    for _ in range(200):
        assert not buffer.receive("x")
    assert calls <= 1 + 200 // assistant_output._STREAM_PROBE_CHARACTERS
    assert buffer.deferral_reason is not None and not buffer.blocked
