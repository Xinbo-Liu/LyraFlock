"""负向边界测试共用的动态调用适配器。"""

from __future__ import annotations

from collections.abc import Callable


def construct_untrusted(
    constructor: Callable[..., object],
    /,
    *args: object,
    **kwargs: object,
) -> object:
    """把故意不满足静态类型的参数原样提交给真实运行时边界。

    参数:
        constructor（Callable[..., object]）表示负向测试要验证的真实构造器或调用入口。
        args（object）表示保留非法形态的位置参数。
        kwargs（object）表示保留非法形态的关键字参数。

    返回:
        object: 真实边界返回的对象；边界拒绝输入时异常原样传播。
    """

    return constructor(*args, **kwargs)
