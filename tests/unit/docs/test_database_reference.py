"""核对知识库表定义摘录的语句边界，样本只写入测试临时目录。"""

from pathlib import Path

import pytest

from agent_contracts.deployment.storage.descriptions import DescriptionCatalog, ObjectDescription
from knowledge_base.adapters.postgres import baseline_resources
from scripts.docs.sync_database_descriptions import _table_definitions

_TABLE = "kb_catalog.canonical_document"
_CREATE = f"CREATE TABLE {_TABLE} (space_ref UUID);"
_ALTER = f"ALTER TABLE {_TABLE} ADD CONSTRAINT review_check CHECK (space_ref IS NOT NULL);"


def _extract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sql: str) -> list[str]:
    """用单表分片走生成器的实际归类入口。"""
    part = tmp_path / "sample.sql"
    part.write_text(f"{_CREATE}\n{sql}\n", encoding="utf-8")
    monkeypatch.setattr(baseline_resources, "postgres_baseline_resources_v1", lambda: (part,))
    table = ObjectDescription("table", _TABLE, "示例表", (part.name,))
    return _table_definitions(DescriptionCatalog("postgres", (table,), ""))[_TABLE]


@pytest.mark.parametrize("indent,tail", [("  ", ""), ("", "  -- comment"), ("  ", " -- comment")])
def test_indented_or_commented_alter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, indent: str, tail: str) -> None:
    """缩进与行尾说明不能隐藏约束，说明文字也不能进入摘录。"""
    assert _extract(tmp_path, monkeypatch, f"{indent}{_ALTER}{tail}") == [_CREATE, _ALTER]


def test_only_top_level_statements(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """函数体、注释与字符串内的分号不分割外层，相邻语句各自独立。"""
    index = f"CREATE INDEX example ON {_TABLE} (space_ref);"
    sql = f"""CREATE FUNCTION example() RETURNS void LANGUAGE plpgsql AS $body$
BEGIN
{_ALTER}
END;
$body$;
/*
{_ALTER}
*/
{_ALTER} -- trailing ; {_ALTER}
SELECT 'a;''b'; {index} {_ALTER}"""
    assert _extract(tmp_path, monkeypatch, sql) == [_CREATE, _ALTER, index, _ALTER]
