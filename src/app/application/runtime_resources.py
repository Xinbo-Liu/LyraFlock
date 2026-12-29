"""供 FastAPI lifespan 托管启动、关闭和后台维护的中立异步端口。

组合根登记后台维护器、模型、识别与基础设施连接池；应用用例不创建资源、读取配置或选择具体实现。
启动与关闭端口分离，普通连接池只需实现关闭。
"""

from typing import Protocol, runtime_checkable


@runtime_checkable
class AsyncClosePort(Protocol):
    """可由运行时 lifespan 幂等关闭的异步资源端口。

    职责:
        为连接池、后台维护器和外部客户端提供统一异步释放契约。

    边界:
        只描述生命周期，不读取配置、不创建资源，也不参与业务调用。

    实现约束:
        ``aclose`` 必须幂等且可重复调用，并在释放失败时向 lifespan 传播错误。生命周期 supervisor 可能在
        启动超时后先执行一次回滚关闭；若 ``astart`` 吞掉取消并在该关闭之后才创建句柄，supervisor 会在
        迟到启动真实结束后再次调用 ``aclose``。实现必须让后一次关闭能够释放这批迟到资源，不能用
        “曾关闭”布尔值直接跳过真实句柄检查。
    """

    async def aclose(self) -> None:
        """幂等关闭当前实际持有的连接池、文件句柄或后台协程，包括首次关闭后迟到创建的资源。"""


@runtime_checkable
class AsyncStartPort(Protocol):
    """必须在 HTTP 接收请求前完成启动检查的异步资源端口。

    实现约束:
        ``astart`` 必须可安全调用一次；启动失败应向 lifespan 传播，禁止在后台吞掉首轮维护或完整性错误后
        继续接收工作台请求。

    职责:
        在 HTTP 开放前执行完整性检查、首轮维护并启动有界后台任务。

    边界:
        只承担运行资源启动，不注册路由、不解析请求，也不改变业务配置。
    """

    async def astart(self) -> None:
        """完成首轮检查或维护，并在需要时启动有界后台任务。"""


@runtime_checkable
class AsyncLifecyclePort(AsyncStartPort, AsyncClosePort, Protocol):
    """同时具备异步启动和幂等关闭能力的运行资源端口。"""
