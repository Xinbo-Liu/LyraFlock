"""真实 PG 测试的非空行断言，避免 Optional 被静态或运行时静默忽略。"""

from app.infrastructure.postgres import PostgresRow


def require_row(row: PostgresRow | None) -> PostgresRow:
    """调用方断言查询必须命中时返回原行，否则立即报告测试失败。"""
    assert row is not None, "测试期望存在的 PostgreSQL 行缺失"
    return row
