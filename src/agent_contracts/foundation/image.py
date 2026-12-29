"""读取 PNG/JPEG 头部尺寸，按调用方给定的像素上限校验。"""

import re
import struct
import zlib
from mmap import mmap

IMAGE_MAX_PIXELS = 20_000_000
# 单图识别与会话原件分别限流。80 MP 原件的 RGBA 画面约 305 MiB，在隔离进程内缩放。
ATTACHMENT_IMAGE_MAX_PIXELS = 80_000_000

_JPEG_MARKER_CODE = re.compile(rb"[^\xff]")


class ImageHeaderError(ValueError):
    """图像声明与实际头部不匹配，或声明的像素数超过调用方上限。"""


class ImagePixelLimitError(ImageHeaderError):
    """保留原件尺寸，供界面说明可采用的缩放范围。"""

    def __init__(self, width: int, height: int) -> None:
        super().__init__(f"image pixel limit exceeded ({width} × {height})")
        self.width, self.height = width, height


def image_dimensions(content: bytes | mmap, media_type: str, max_pixels: int) -> tuple[int, int]:
    """核对格式、尺寸和像素预算。只读取头部，完整解码由图像读取方负责。"""
    width, height = 0, 0
    if media_type == "image/png":
        if (len(content) < 33 or content[:8] != b"\x89PNG\r\n\x1a\n"
                or content[8:16] != b"\x00\x00\x00\rIHDR"
                or zlib.crc32(content[12:29]) != int.from_bytes(content[29:33], "big")):
            raise ImageHeaderError("invalid PNG header")
        width, height = struct.unpack(">II", content[16:24])
    elif media_type == "image/jpeg" and content[:2] == b"\xff\xd8":
        offset = 2
        while offset < len(content):
            if content[offset] != 255:
                raise ImageHeaderError("invalid JPEG marker")
            code = _JPEG_MARKER_CODE.search(content, offset)
            if code is None:
                break
            offset = code.start()
            marker = content[offset]
            offset += 1
            if marker in {0xD9, 0xDA}:
                break
            if 0xD0 <= marker <= 0xD8:
                raise ImageHeaderError("unexpected JPEG marker before frame")
            if marker == 0x01:
                continue
            if offset + 2 > len(content):
                break
            size = int.from_bytes(content[offset:offset + 2], "big")
            if size < 2 or offset + size > len(content):
                break
            if marker in {0xC0, 0xC1, 0xC2}:
                if size < 8:
                    break
                height, width = struct.unpack(">HH", content[offset + 3:offset + 7])
                break
            offset += size
    if width <= 0 or height <= 0:
        raise ImageHeaderError("missing or invalid image dimensions")
    if width * height > max_pixels:
        raise ImagePixelLimitError(width, height)
    return width, height
