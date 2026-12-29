"""验证稠密向量领域合同对有限数算术溢出的拒绝与合法值原样保留。"""

from __future__ import annotations

import math

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.domain.build.vector_build import DenseVectorV1


@pytest.mark.parametrize(
    "values",
    (
        pytest.param((1e154, 1e154) + (0.0,) * 1022, id="finite-square-sum-overflow"),
        pytest.param((-1e154, 1e154) + (0.0,) * 1022, id="opposite-sign-square-sum-overflow"),
        pytest.param((1e153,) * 1024, id="many-finite-squares-overflow"),
        pytest.param((1e308,) + (0.0,) * 1023, id="individual-square-infinite"),
        pytest.param((0.0,) * 1024, id="zero-norm"),
        pytest.param((2.0,) + (0.0,) * 1023, id="ordinary-unnormalized"),
    ),
)
def test_dense_vector_arithmetic_failures_are_contract_rejections(values: tuple[float, ...]) -> None:
    """有限维度值的范数计算溢出也必须属于领域拒绝，不能绕过上层完整性错误映射。"""

    assert all(math.isfinite(value) for value in values)
    with pytest.raises(KnowledgeContractError, match="不是 L2 归一化结果"):
        DenseVectorV1(values=values, dimension=1024)


@pytest.mark.parametrize(
    "values",
    (
        pytest.param((1.0,) + (0.0,) * 1023, id="axis-unit"),
        pytest.param((-1.0,) + (0.0,) * 1023, id="negative-axis-unit"),
        pytest.param((1.0 / 32,) * 1024, id="uniform-unit"),
        pytest.param((0.5,) * 4 + (0.0,) * 1020, id="four-dimensions-unit"),
    ),
)
def test_dense_vector_valid_values_are_never_repaired_or_renormalized(values: tuple[float, ...]) -> None:
    """合法归一化向量保留输入元组，不截断、替换或重新归一化。"""

    vector = DenseVectorV1(values=values, dimension=1024)
    assert vector.values is values
    assert math.fsum(value * value for value in vector.values) == 1.0
