"""同一会话内用户明确约定的历史回读。消息原文及提交顺序是唯一的版本依据。"""

import re
import unicodedata
from dataclasses import dataclass
from hashlib import sha256

from app.application.answers.citations import identifier_tokens
from app.application.answers.instructions import user_instructions
from app.application.answers.settings import matches_setting, setting_key, setting_sequence
from app.application.conversation.contracts import AgreementSource, StoredMessage
from app.schemas.conversation import MessageFinishReason, MessageRole
from app.schemas.limits import USER_MESSAGE_TEXT_MAX_CHARS

AGREEMENT_INDEX_KIND = "user_agreement_index_v1"
INDEX_BATCH = 128
# 用于检索无字段键的候选原话，命中不证明用户已经设定或撤回了约定。
_DECLARATION = re.compile(
    r"记(?:住|下)|约定|约好|规定为|设(?:为|置为)|定为|采用|以.{1,45}为准|统一(?:用|按|为)|"
    r"更正|修正|改(?:为|成|用)|调整为|取代|作废|撤(?:销|回)|取消|不再(?:使用|采用|适用)|"
    r"\b(?:remember|use|set|correct|replace|revoke|withdraw|supersede)\b", re.I,
)
_QUESTION = re.compile(r"[?？]|(?:是什么|是多少|有哪些|是否|吗|么)[。！!\s]*$")
_WORDS = re.compile(r"(?P<cjk>[\u3400-\u9fff]+)|[^\W_\u3400-\u9fff]+")


def recall_terms(text: str) -> tuple[str, ...]:
    """提取中文双字和三字片段，以及可匹配的外文词和数字。"""
    terms: dict[str, None] = {}
    for match in _WORDS.finditer(unicodedata.normalize("NFKC", text).casefold()):
        word = match[0]
        if match["cjk"]:
            for i in range(len(word) - 1):
                for size in (2, 3):
                    if i + size <= len(word):
                        terms[word[i:i + size]] = None
        elif len(word) > 1:
            terms[word] = None
    return tuple(terms)


def term_prefixes(text: str, keys: set[str]) -> tuple[str, ...]:
    """普通词项均匀取样，显式字段键完整保留；索引只保存消息引用。"""
    terms = recall_terms(text)
    if len(terms) > 48:
        terms = tuple(terms[i * (len(terms) - 1) // 47] for i in range(48))
    return tuple("agreement.v1." + sha256(term.encode()).hexdigest() + "."
                 for term in (*terms, *sorted(keys)))


@dataclass(frozen=True, slots=True)
class AgreementCandidate:
    """只让可检索的陈述参与建索引和计分，交付仍回读原消息。"""

    text: str
    fields: set[str]


def agreement_candidate(message: StoredMessage) -> AgreementCandidate | None:
    """取同一组无引文、无问句的陈述和显式字段键。普通原话只供检索。"""
    text = message.content_text
    if (message.role is not MessageRole.USER or message.finish_reason is not MessageFinishReason.COMPLETED
            or message.display.attachments or message.reply_to_question or not text
            or len(text) > USER_MESSAGE_TEXT_MAX_CHARS):
        return None
    statements = [s for s in user_instructions(text, split_clauses=False, retain_question_prefix=True)
                  if not _QUESTION.search(s)]
    changed = {setting_key(scope, field) for scope, field, _ in setting_sequence(statements)}
    # 编号能定位原话，无需用户另写登记指令。没有字段键的候选不提供可直接沿用的字段值。
    if changed or any(_DECLARATION.search(re.split("[,，]", statement, maxsplit=1)[0])
                      or any(c.isalpha() for token in identifier_tokens(statement) for c in token)
                      for statement in statements):
        return AgreementCandidate("\n".join(statements), changed)
    return None


_VERSION_POINT = re.compile(r"最[初早]|起初|后来|(?:登记|设定|设置|变更|修改|调整)(?:之[初前后]|时|前|后)")


def version_fields(query: str, requested: set[str]) -> tuple[tuple[str, ...], ...]:
    """用原范围内实际登记过的字段解释时间修饰。含相同词首的其他字段不参加比较。"""
    if not (_VERSION_POINT.search(query) or re.search(r"新旧|历次|沿革|变更|变化|时间顺序", query)):
        return ()
    candidates = []
    for key in sorted(requested):
        scope, _, field = key.rpartition("/")
        boundaries = [match.start() for match in _VERSION_POINT.finditer(field) if match.start()]
        candidates.append((key, *(scope + "/" + field[:end] for end in reversed(boundaries))))
    return tuple(candidates)


def related_agreements(query: str, sources: list[tuple[AgreementSource, AgreementCandidate]],
                       requested: set[str], versions: tuple[tuple[str, ...], ...]) -> tuple[AgreementSource, ...]:
    """按相关度与提交顺序选取原话；询问沿革时单独保留所问字段的首末版本。"""
    initial: dict[str, AgreementSource] = {}
    if versions:
        registered = {key for _, candidate in sources for key in candidate.fields}
        matched = {next(key for key in group if key in registered)
                   for group in versions if registered.intersection(group)}
        requested = requested | matched
    else:
        matched = set()
    terms = set(recall_terms(query))
    scored = []
    latest: dict[str, AgreementSource] = {}
    for source, candidate in sources:
        if requested and candidate.fields:
            matching = {key for key in candidate.fields if matches_setting(key, requested, query)}
            if not matching:
                continue
            for key in matching:
                if key in matched and (key not in initial or source.sequence < initial[key].sequence):
                    initial[key] = source
                if key not in latest or latest[key].sequence < source.sequence:
                    latest[key] = source
        overlap = terms.intersection(recall_terms(candidate.text))
        score = sum(len(term) for term in overlap)
        if score >= 5 and any(len(term) >= 3 for term in overlap):
            scored.append((score, source.sequence, source))
    newest = sorted(scored, key=lambda item: item[1], reverse=True)[:3]
    strongest = sorted(scored, key=lambda item: (item[0], item[1]), reverse=True)[:3]
    selected = {source for _, _, source in newest + strongest}
    selected.update(latest.values(), initial.values())
    return tuple(sorted(selected, key=lambda source: source.sequence))
