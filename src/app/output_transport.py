"""将交付文件编码为带下载文件名和缓存策略的 HTTP 响应。"""

from urllib.parse import quote

from fastapi.responses import Response

from app.application.tasks.exports import OutputFile


def output_file_response(file: OutputFile) -> Response:
    return Response(file.content, media_type=file.media_type, headers={
        "Cache-Control": "no-store",
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(file.filename, safe=""),
    })
