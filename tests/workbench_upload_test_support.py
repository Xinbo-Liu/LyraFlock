"""上传与维护共同使用的合成文件流和上传请求，不读取真实业务文件。"""
from collections.abc import AsyncIterator

from business_workbench.upload_contracts import UploadRequest, new_reference

_CONTENT = b"%PDF-1.7\nintake test payload\n"


def _request() -> UploadRequest:
    """完整声明上传请求；测试不把该小载荷冒充解析通过的真实 PDF。"""
    return UploadRequest(operation_ref=new_reference(), expected_access_revision="1",
                         filename="source.pdf", size_bytes=len(_CONTENT))


async def _body(content: bytes = _CONTENT) -> AsyncIterator[bytes]:
    """以多段字节模拟 HTTP 流，摘要必须覆盖整个文件。"""
    for offset in range(0, len(content), 7):
        yield content[offset : offset + 7]
