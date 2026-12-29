"""为会话和任务复核提供不携带身份细节的失败结果。"""

from app.application.error_registry import error_spec
from app.schemas.response import ErrorCode


class SessionAuthorizationError(RuntimeError):
    """表示请求身份认证或复核失败，包括认证依赖不可用。

    属性:
        code（ErrorCode）表示共享错误注册表中的身份认证错误码。
        status_code（int）表示对应 HTTP 状态。
        public_message（str）表示不包含会话密钥或绑定事实的安全摘要。
    """

    def __init__(self, code: ErrorCode) -> None:
        """初始化只含公开摘要的身份认证错误。

        参数:
            code（ErrorCode）表示规范错误码。
        """

        spec = error_spec(code)
        super().__init__(spec.public_message)
        self.code = code
        self.status_code = spec.http_status
        self.public_message = spec.public_message
