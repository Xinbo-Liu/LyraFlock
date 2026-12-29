"""在已认证的解析连接上逐幅移交密封像素，保持原解析任务的身份、顺序及截止时间。"""

import hashlib
import hmac
import os
import socket
import stat
from collections.abc import Callable, Mapping
from dataclasses import asdict
from typing import TYPE_CHECKING

from agent_contracts.foundation.image import IMAGE_MAX_PIXELS, image_dimensions
from agent_contracts.foundation.visual_index import VISUAL_FRAME_BYTES, VISUAL_PIXEL_BYTES, VisualReading
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, decode_canonical_json_object_v1
from knowledge_base.adapters.execution._posix_scm_rights import (
    close_descriptors_v1,
    receive_seqpacket_v1,
    send_seqpacket_v1,
)

if TYPE_CHECKING or os.name == "posix":
    import fcntl

__all__ = [
    "MAX_VISUAL_UNITS",
    "ForwardPixels",
    "ParserPixelClient",
    "RecognizePixels",
    "read_pixels",
    "receive_parser_result",
]

_VISUAL_DOMAIN = b"lyraflock/document-pixels/v1\x00"
MAX_VISUAL_UNITS = 2000
type RecognizePixels = Callable[[bytes, bool], VisualReading]
type ForwardPixels = Callable[[Mapping[str, object], int], VisualReading]


def _proof(key: bytes, frame: Mapping[str, object]) -> str:
    return hmac.new(key, _VISUAL_DOMAIN + canonical_json_bytes_v1(frame), hashlib.sha256).hexdigest()


def _seals() -> int:
    return fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL


def read_pixels(descriptor: int, digest: object) -> bytes:
    """只在受控宿主读取已封存的单幅 PNG，另核对尺寸与实际摘要。"""
    info = os.fstat(descriptor)
    if (
        not stat.S_ISREG(info.st_mode)
        or not 0 < info.st_size <= VISUAL_PIXEL_BYTES
        or fcntl.fcntl(descriptor, fcntl.F_GET_SEALS) & _seals() != _seals()
    ):
        raise ValueError("visual_pixels_unsealed")
    pixels = os.pread(descriptor, info.st_size, 0)
    if len(pixels) != info.st_size or digest != "sha256:" + hashlib.sha256(pixels).hexdigest():
        raise ValueError("visual_pixels_digest_mismatch")
    image_dimensions(pixels, "image/png", IMAGE_MAX_PIXELS)
    return pixels


class ParserPixelClient:
    """通过任务绑定的认证连接交换密封像素与识别回执。"""

    def __init__(
        self, connection: socket.socket, key: bytes, task: str, source_digest: str, remaining: Callable[[], float]
    ) -> None:
        self.connection, self.key, self.task, self.source = connection, key, task, source_digest
        self.remaining, self.sequence = remaining, 0

    def recognize(self, pixels: bytes, describe: bool) -> VisualReading:
        """封存单幅像素并核对回执序列与认证码；超出像素或幅数预算时返回空回执。"""
        if not pixels or len(pixels) > VISUAL_PIXEL_BYTES:
            return VisualReading()
        self.sequence += 1
        if self.sequence > MAX_VISUAL_UNITS:
            return VisualReading()
        frame = {
            "task_ref": self.task,
            "input_digest": self.source,
            "pixel_sequence": self.sequence,
            "pixel_digest": "sha256:" + hashlib.sha256(pixels).hexdigest(),
            "describe": describe,
        }
        descriptor = os.memfd_create("document-pixels", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        try:
            with os.fdopen(os.dup(descriptor), "wb") as output:
                output.write(pixels)
            fcntl.fcntl(descriptor, fcntl.F_ADD_SEALS, _seals())
            self.connection.settimeout(self.remaining())
            send_seqpacket_v1(
                self.connection,
                canonical_json_bytes_v1({**frame, "proof": _proof(self.key, frame)}),
                descriptors=(descriptor,),
                maximum_payload_bytes=VISUAL_FRAME_BYTES,
            )
        finally:
            os.close(descriptor)
        self.connection.settimeout(self.remaining())
        raw, _ = receive_seqpacket_v1(self.connection, maximum_payload_bytes=VISUAL_FRAME_BYTES, maximum_descriptors=0)
        reply = dict(decode_canonical_json_object_v1(raw, field_name="visual reply"))
        if set(reply) != {"pixel_sequence", "reading", "proof"} or reply["pixel_sequence"] != self.sequence:
            raise ValueError("visual_reply_invalid")
        proof = reply.pop("proof")
        if not isinstance(proof, str) or not hmac.compare_digest(proof, _proof(self.key, reply)):
            raise ValueError("visual_reply_invalid")
        return VisualReading.from_object(reply["reading"])


def receive_parser_result(
    connection: socket.socket,
    *,
    key: bytes,
    task: str,
    source: object,
    forward: ForwardPixels | None,
    configure: Callable[[socket.socket], None],
) -> tuple[bytes, tuple[int, ...]]:
    """普通文件直接交还最终归档，视觉请求在同一条已核验连接上按顺序转发。"""
    sequence = 0
    while True:
        configure(connection)
        raw, descriptors = receive_seqpacket_v1(
            connection, maximum_payload_bytes=VISUAL_FRAME_BYTES, maximum_descriptors=1
        )
        try:
            frame = dict(decode_canonical_json_object_v1(raw, field_name="parser frame"))
            if "pixel_sequence" not in frame:
                result, descriptors = descriptors, ()
                return raw, result
            sequence += 1
            proof = frame.pop("proof", None)
            if (
                forward is None
                or sequence > MAX_VISUAL_UNITS
                or len(descriptors) != 1
                or set(frame) != {"task_ref", "input_digest", "pixel_sequence", "pixel_digest", "describe"}
                or frame["task_ref"] != task
                or frame["input_digest"] != source
                or type(frame["describe"]) is not bool
                or type(frame["pixel_sequence"]) is not int
                or frame["pixel_sequence"] != sequence
                or not isinstance(proof, str)
                or not hmac.compare_digest(proof, _proof(key, frame))
            ):
                raise ValueError("visual_request_invalid")
            reading = forward(frame, descriptors[0])
            body = {"pixel_sequence": sequence, "reading": asdict(reading)}
            configure(connection)
            send_seqpacket_v1(
                connection,
                canonical_json_bytes_v1({**body, "proof": _proof(key, body)}),
                maximum_payload_bytes=VISUAL_FRAME_BYTES,
            )
        finally:
            close_descriptors_v1(descriptors)
