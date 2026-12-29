"""模型轮次端口。模型实现和应用组装依赖此合同，核心不依赖具体提供方。"""

from typing import Protocol

from agent_runtime.native_model import ModelRequest, ModelTurn


class ModelPort(Protocol):
    """一次真实原生调用返回完整轮次，工具派发继续由 runtime 负责。"""

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        """使用当前路由和调用预算执行一次，不自行重试或执行工具。"""

    def validate_request(self, request: ModelRequest) -> None:
        """只检查容量，不消耗调用额度。实测超限时可通过 ModelInputTooLarge 返回容量信息。"""
