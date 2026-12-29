"""共享实际通道特征构造器；期望阈值与标签由各测试独立声明。"""

from decimal import Decimal
from fractions import Fraction

from knowledge_base.domain.query.observation import QuerySufficiencyObservationV1


def _observed() -> QuerySufficiencyObservationV1:
    """合成实际通道观察；名次不代替已授权证据的语义相关性。"""
    return QuerySufficiencyObservationV1(3, 2, Fraction(1, 61), Decimal("0.61"), 3, 2, True, True, True, True)
