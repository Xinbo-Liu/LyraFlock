"""记录工作台正文的内容身份、当前访问修订和有效期；内容摘要不能代替授权判断。"""

from datetime import datetime
from hashlib import sha256

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from app.schemas.common import StrictSchema
from business_workbench.http_types import ContentDigest


class ContentAccess(StrictSchema):
    """授权仅覆盖指定正文及当前期限；续查不携带正文，也不借用整个空间的修订作内容身份。"""

    content_binding_digest: ContentDigest
    access_revision: str
    checked_at: datetime
    expires_at: datetime


def content_binding_digest(*references: object) -> str:
    """调用方传入原对象、内容与必要评阅身份；不可变摘要不包含密码、Cookie 或正文。"""
    return "sha256:" + sha256(canonical_json_bytes_v1({"references": list(references)})).hexdigest()
