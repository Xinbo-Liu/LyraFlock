"""任务答案与补答问题的公开文本边界；执行采纳和当前、历史读取共用。"""

from collections.abc import Iterable, Sequence
from dataclasses import asdict

from agent_contracts.tasks.models import TaskAnswer, TaskCalculation, TaskDirectQuote, TaskQuestionOption
from agent_contracts.tasks.outputs import DocumentOutput, DocumentReference, MessageOutput, TaskOutput
from app.policies.assistant_output import (
    PublicAssistantOutputError,
    PublicAssistantOutputViolation,
    checked_markdown_projection,
    validate_public_assistant_content_fields,
    validate_public_assistant_content_join,
)
from app.policies.markdown_output import markdown_literal, markdown_paragraph_texts


def stage_report_text(report: TaskAnswer, question: str, options: Sequence[TaskQuestionOption]) -> str:
    """展示等待补件轮已核验的正文及披露，保留问题与报告之间的公开边界。"""
    validate_task_question_content(question=question, options=options, report_body=report.text,
                                   limitations=report.limitations)
    paragraphs = markdown_paragraph_texts(report.text) if report.limitations else set()
    limits = (text for item in report.limitations if (text := markdown_literal(item)) not in paragraphs)
    return "\n\n".join((report.text, *limits))


def validate_task_question_content(*, question: str | None, options: Sequence[TaskQuestionOption],
                                   report_body: str | None = None, limitations: Iterable[str] = ()) -> None:
    """核验问题及选项；同轮有已核报告时一并检查公开字段之间的文字边界。"""
    if question is None:
        if options:
            raise ValueError("没有补答问题时不得保留选项正文")
        return
    if not question.strip():
        raise PublicAssistantOutputError("question", PublicAssistantOutputViolation.EMPTY, "不能为空")
    fields = (
        ("question", question),
        *((f"question_options.{index}.{name}", text) for index, option in enumerate(options)
          for name, text in (("label", option.label), ("description", option.description)) if text is not None),
    )
    validate_public_assistant_content_fields(fields, "question_content")
    if report_body is not None:
        validate_public_assistant_content_join(
            (report_body, *limitations, *(value for _, value in fields)), "question_content", markdown_first=True)


def validate_published_content(
    outputs: tuple[TaskOutput, ...], *, limitations: Sequence[str], direct_quotes: Sequence[TaskDirectQuote],
    calculations: Sequence[TaskCalculation],
) -> None:
    """每项正文单独渲染，标题、会话说明、正文和披露按实际显示边界核验。"""
    if len(outputs) == 1 and isinstance(outputs[0], MessageOutput):
        validate_task_answer_content(answer=outputs[0].markdown, limitations=limitations,
                                     direct_quotes=direct_quotes, calculations=calculations)
        return
    visible: list[str] = []
    for index, item in enumerate(outputs):
        if isinstance(item, (DocumentOutput, DocumentReference)):
            name = f"outputs.{index}.title"
            validate_public_assistant_content_fields(((name, item.title),), name)
            visible.append(item.title)
        if isinstance(item, (DocumentOutput, MessageOutput)):
            visible.append(checked_markdown_projection(item.markdown, f"outputs.{index}.markdown").text)
    validate_task_answer_content(answer="", limitations=limitations, direct_quotes=direct_quotes,
                                 calculations=calculations)
    validate_public_assistant_content_join((*visible, *limitations), "answer_content")


def validate_task_answer_content(
    *, answer: str, limitations: Iterable[str], direct_quotes: Iterable[TaskDirectQuote],
    calculations: Iterable[TaskCalculation],
) -> None:
    """声明、完成和公开读取共用实际文本边界；独立引文及计算字段不连读。"""
    limitation_fields: dict[str, str] = {}
    for index, value in enumerate(limitations):
        limitation_fields.setdefault(value, f"limitations.{index}")
    validate_public_assistant_content_fields((
        ("answer", answer),
        *((name, value) for value, name in limitation_fields.items()),
    ), "answer_content", markdown_field="answer")
    validate_public_assistant_content_fields(
        ((f"direct_quotes.{index}.{name}", value) for index, quote in enumerate(direct_quotes)
         for name, value in asdict(quote).items() if isinstance(value, str)),
        "direct_quotes", join=False)
    validate_public_assistant_content_fields(
        ((f"calculations.{index}.{name}", value) for index, calculation in enumerate(calculations)
         for name, value in asdict(calculation).items() if isinstance(value, str)),
        "calculations", join=False)
