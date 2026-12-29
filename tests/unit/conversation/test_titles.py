"""首问占位在截断边界保持有效短文本。"""

import pytest

from app.application.conversation.titles import first_question_title


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("", "新对话"),
        (" \n\t ", "新对话"),
        ("  首问\n  主题  ", "首问 主题"),
        ("普通模型路径 final commit 重试", "普通模型路径 final commit"),
        ("题" * 25, "题" * 20),
        ("😀" * 21, "😀" * 20),
    ],
)
def test_first_question_placeholder_is_stable_at_character_and_whitespace_boundaries(
    question: str,
    expected: str,
) -> None:
    """截断后不能遗留尾部空白或切开 Unicode 码点，且再次格式化保持不变。"""
    title = first_question_title(question)
    assert title == expected and len(title) <= 20
    assert first_question_title(title) == title
