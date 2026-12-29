"""核验共享游标上的证据组合分页，页边界不能改变完整清单顺序或遗漏材料组。"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from uuid import UUID

import pytest

from knowledge_base.adapters.postgres.build_finalization import _Snapshot


def _ref(value: int) -> str:
    """以固定 UUIDv7 构造跨页且可比较的测试引用。"""
    return f"01940000-0000-7000-8000-{value:012d}"


class _PagedCursor:
    """保留单个游标结果，按真实接口的两种游标产生每页最多 256 项。"""

    def __init__(self) -> None:
        self.rows = [
            {"evidence_unit_ref": _ref(1000 - number), "material_ref": _ref(10 + number // 300),
             "attempt_ref": _ref(2)}
            for number in range(513)
        ]
        self.calls: list[Sequence[object]] = []
        self.pending: list[tuple[str, str, Mapping[str, object]]] = []

    async def execute(self, query: str, params: Sequence[object] | None = None) -> None:
        assert "read_build_finalization_v1" in query and params is not None
        self.calls.append(params)
        _, _, kind, after, after_material = params
        grouped = kind == "coverage_evidence"

        def key(row: Mapping[str, object]) -> tuple[str, ...]:
            evidence, material = str(row["evidence_unit_ref"]), str(row["material_ref"])
            return (material, evidence) if grouped else (evidence,)

        last = None if after is None else ((str(after_material), str(after)) if grouped else (str(after),))
        rows = [row for row in sorted(self.rows, key=key) if last is None or key(row) > last][:256]
        self.pending = [("evidence_unit", str(row["evidence_unit_ref"]), row) for row in rows]

    async def fetchone(self) -> object:
        return self.pending.pop(0) if self.pending else None


def test_grouped_coverage_and_inventory_keep_independent_bounded_cursors() -> None:
    """两流交替跨三页，组合游标覆盖同材料跨页及下一材料 UUID 回退；查询数只随页数增长。"""
    cursor = _PagedCursor()
    snapshot = _Snapshot(cursor, _ref(1), _ref(2), {})

    async def consume() -> tuple[list[Mapping[str, object]], list[Mapping[str, object]]]:
        grouped, inventory = snapshot.coverage_evidence(), snapshot.evidence()
        first = await anext(grouped)
        ordered = [row async for row in inventory]
        coverage = [first, *[row async for row in grouped]]
        return coverage, ordered

    coverage, inventory = asyncio.run(consume())
    assert coverage == sorted(cursor.rows, key=lambda row: (str(row["material_ref"]), str(row["evidence_unit_ref"])))
    assert inventory == sorted(cursor.rows, key=lambda row: UUID(str(row["evidence_unit_ref"])).bytes)
    assert len(cursor.calls) == 6
    assert sum(call[2] == "coverage_evidence" for call in cursor.calls) == 3
    assert all(call[4] is None for call in cursor.calls if call[2] == "evidence")


@pytest.mark.parametrize("mutation", ["duplicate", "wrong_attempt"])
def test_grouped_page_rejects_corrupt_identity_or_order(mutation: str) -> None:
    """错误尝试或重复证据不得作为合格分页交付覆盖校验。"""
    cursor = _PagedCursor()
    if mutation == "duplicate":
        cursor.rows.append(dict(cursor.rows[0]))
    else:
        cursor.rows[0]["attempt_ref"] = _ref(3)
    snapshot = _Snapshot(cursor, _ref(1), _ref(2), {})

    async def consume() -> None:
        async for _ in snapshot.coverage_evidence():
            pass

    with pytest.raises(RuntimeError, match="build_finalization_page_"):
        asyncio.run(consume())
