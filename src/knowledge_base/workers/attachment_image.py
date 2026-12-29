"""在隔离进程内生成完整的会话图片识别副本。原件及其摘要由会话存储保管。"""

import io
import math

from PIL import Image, ImageOps, TiffImagePlugin  # noqa: F401

from agent_contracts.foundation.document_media import BINARY_INPUT_MAX_BYTES, DocumentPage
from agent_contracts.foundation.image import ATTACHMENT_IMAGE_MAX_PIXELS, IMAGE_MAX_PIXELS, image_dimensions

# 短命进程先导入本模块再禁止文件访问。提前完成 Image.open 的基础驱动加载和 EXIF 注册。
Image.preinit()
_JPEG_MAX_DIMENSION = 65_500  # libjpeg 的单边编码上限


def _resize_rgb(source: Image.Image, width: int, height: int) -> Image.Image:
    """分块合成白底并缩放，避免透明原图的整幅中间副本。相邻块共享 Lanczos 的三像素滤波边缘。"""
    gray_levels = None
    if source.mode == "I;16":
        # 按高八位映射扫描件灰度。PNG 的透明色须按原始 16 位值匹配，再合成白底。
        gray_levels = bytearray().join(bytes([level]) * 256 for level in range(256))
        if "transparency" in source.info:
            gray_levels[source.info["transparency"]] = 255
    elif source.size == (width, height) and not source.has_transparency_data:
        return source.convert("RGB")
    frame = Image.new("RGB", (width, height))
    x_scale, y_scale = source.width / width, source.height / height
    step = max(1, int(1024 / max(x_scale, y_scale)))
    for top in range(0, height, step):
        for left in range(0, width, step):
            right, bottom = min(left + step, width), min(top + step, height)
            x0 = max(0, math.floor((left - 3) * x_scale))
            y0 = max(0, math.floor((top - 3) * y_scale))
            x1 = min(source.width, math.ceil((right + 3) * x_scale))
            y1 = min(source.height, math.ceil((bottom + 3) * y_scale))
            region = source.crop((x0, y0, x1, y1))
            if gray_levels is not None:
                tile = region.convert("I").point(gray_levels, "L")
            elif region.has_transparency_data:
                rgba = region.convert("RGBA")
                tile = Image.new("RGB", region.size, "white")
                tile.paste(rgba, mask=rgba.getchannel("A"))
            else:
                tile = region if region.mode == "RGB" else region.convert("RGB")
            box = (left * x_scale - x0, top * y_scale - y0,
                   min(region.width, right * x_scale - x0), min(region.height, bottom * y_scale - y0))
            frame.paste(tile.resize((right - left, bottom - top), Image.Resampling.LANCZOS, box), (left, top))
    return frame


def recognition_image(content: bytes, kind: str) -> tuple[DocumentPage, bytes]:
    """遵循识别器的像素和字节预算，保持整图方向和比例；长边也须能用 JPEG 编码。"""
    width, height = image_dimensions(content, f"image/{kind}", ATTACHMENT_IMAGE_MAX_PIXELS)
    scale = min(1.0, math.sqrt(IMAGE_MAX_PIXELS / (width * height)), _JPEG_MAX_DIMENSION / max(width, height))
    target = max(1, int(width * scale)), max(1, int(height * scale))
    with Image.open(io.BytesIO(content), formats=[kind.upper()]) as original:
        original.draft("RGB", target)
        frame = _resize_rgb(original, *target)
        orientation = original.getexif().get(274)
    with frame:
        if orientation in range(2, 9):
            frame.getexif()[274] = orientation
            ImageOps.exif_transpose(frame, in_place=True)
        while True:
            encoded = io.BytesIO()
            frame.save(encoded, format="JPEG", quality=88)
            if encoded.tell() <= BINARY_INPUT_MAX_BYTES:
                return DocumentPage((), 1, 1, image_type="image/jpeg", image_location={"page": 1}), encoded.getvalue()
            scale = 0.95 * math.sqrt(BINARY_INPUT_MAX_BYTES / encoded.tell())
            frame.thumbnail((max(1, int(frame.width * scale)), max(1, int(frame.height * scale))),
                            Image.Resampling.LANCZOS)
