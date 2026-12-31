"""逐轮保存用户原话与已核实的来源，不从自然语言生成检查项或工作流。"""

from dataclasses import dataclass, replace
from functools import cached_property

from pydantic import JsonValue

from agent_contracts.tasks.models import TaskAnswer, TaskDirectQuote
from app.application.answers.citations import contains_direct_quote
from app.application.answers.evidence import AnswerEvidence
from app.application.answers.quantity_units import display_units_from
from app.application.answers.settings import accepted_settings


@dataclass(frozen=True)
class AnswerReview:
    """一次核验只使用当前仍可见的观察和已授权原件。"""

    requirements: "AnswerPolicy"
    observed: AnswerEvidence
    unread_attachments: dict[str, str]

    @cached_property
    def previous_quotes(self) -> tuple[TaskDirectQuote, ...]:
        """已交付原句须仍可从当前范围的同一来源、版本和位置逐字读出。"""
        report = self.requirements.previous_report
        if not report or not report.direct_quotes:
            return ()
        previous = {source.citation_id: source for source in report.citations}
        quotes = []
        for quote in report.direct_quotes:
            if (old := previous.get(quote.citation_id)) is None:
                continue
            current = next((c for c in self.observed.citations.values()
                            if not c.requires_context and not c.interpretation and c.space_ref == old.space_ref
                            and c.citation_id not in self.observed.conflicts
                            and c.content_digest == old.content_digest and (c.sheet, c.row) == (old.sheet, old.row)
                            and c.source_ref == old.source_ref
                            and c.source_version_ref == old.source_version_ref and c.locator == old.locator
                            and contains_direct_quote(c.quote or "", quote.text)), None)
            if current is not None:
                quotes.append(replace(quote, citation_id=current.citation_id))
        return tuple(quotes)


@dataclass(frozen=True, slots=True)
class AnswerPolicy:
    """按原始消息与补答顺序保留明示的显示单位和同会话约定。"""

    statements: tuple[str, ...]
    display_units: dict[str, str]
    previous_report: TaskAnswer | None
    previous_inputs: tuple[str, ...] | None
    settings: tuple[tuple[str, str, str | None], ...] = ()

    @classmethod
    def from_statements(cls, statements: tuple[str, ...], *, history: JsonValue = None,
                        previous_report: TaskAnswer | None = None) -> "AnswerPolicy":
        """历史问题只作为可追溯的用户输入，先前的回答不提供新的事实凭据。"""
        previous_inputs = None
        if isinstance(history, list) and any(isinstance(m, dict) and m.get("role") == "assistant" and m.get("text")
                                              for m in history):
            previous_inputs = tuple(text for m in history if isinstance(m, dict) and m.get("role") == "user"
                                    and "agreement_sequence" not in m and isinstance(text := m.get("text"), str))
        settings = tuple(accepted_settings(statements, history))
        return cls(statements, display_units_from(settings), previous_report, previous_inputs, settings)

    def review(self, observed: AnswerEvidence, *, unread_attachments: dict[str, str] | None = None) -> AnswerReview:
        """同一轮的文稿、问题和最终消息共同核对同一份观察。"""
        return AnswerReview(self, observed, unread_attachments or {})
