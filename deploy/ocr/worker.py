"""独占 CUDA 上下文的原生单图工作进程；主应用不导入模型依赖。"""

import contextlib
import importlib
import io
import json
import math
import os
import time
import warnings
from multiprocessing.connection import Connection
from typing import Any


def _load_decoder_module(model: Any) -> Any:
    """只装配本地 AutoModel 已加载的 Unlimited-OCR-2 同包解码实现。"""
    model_type = type(model)
    package, _, entry = model_type.__module__.rpartition(".")
    if (model_type.__name__ != "UnlimitedOCRForCausalLM" or entry != "modeling_unlimitedocr"
            or not package.startswith("transformers_modules.")):
        raise ValueError("ocr_model_class_invalid")
    decoder: Any = importlib.import_module(".modeling_deepseekv2", package=package)
    if (not callable(decoder._block_scores_infer)
            or decoder._block_scores_infer.__module__ != decoder.__name__
            or not math.isfinite(decoder._ACT_CLAMP) or decoder._ACT_CLAMP <= 0
            or not math.isfinite(decoder._SCORE_NEG) or decoder._SCORE_NEG >= 0):
        raise ValueError("ocr_decoder_contract_invalid")
    return decoder


def run_worker(connection: Connection, model_directory: str,
               max_pixels: int, memory_fraction: float) -> None:
    """父进程唯一持有通信端口；进程退出才表示 CUDA 资源已交还驱动。"""
    # 此文件在专用锁定镜像中导入；不把 GPU 依赖加入主应用依赖声明。
    with open(os.devnull, "w", encoding="utf-8") as sink, contextlib.redirect_stdout(sink), (
        contextlib.redirect_stderr(sink)
    ):
        try:
            from PIL import Image, ImageOps
            from torch import bfloat16, cuda, inference_mode
            from transformers import AutoModel, AutoTokenizer

            from deploy.ocr.unlimited_decode import cache_decode_block_summaries

            cuda.set_per_process_memory_fraction(memory_fraction)
            tokenizer = AutoTokenizer.from_pretrained(model_directory, trust_remote_code=True, local_files_only=True)
            model = AutoModel.from_pretrained(model_directory, trust_remote_code=True, local_files_only=True,
                use_safetensors=True, torch_dtype=bfloat16).eval().cuda()
            decoder = _load_decoder_module(model)
            Image.MAX_IMAGE_PIXELS = max_pixels
            connection.send_bytes(b'{"ready":true}')
        except Exception:
            connection.send_bytes(b'{"error":"model_load_failed"}')
            return
        try:
            while True:
                parameters = json.loads(connection.recv_bytes(4096))
                content = connection.recv_bytes(10 * 1024 * 1024)
                started = time.monotonic()
                try:
                    with warnings.catch_warnings(), Image.open(io.BytesIO(content)) as source:
                        warnings.simplefilter("error", Image.DecompressionBombWarning)
                        if (source.format not in {"PNG", "JPEG"} or source.width * source.height > max_pixels
                                or getattr(source, "n_frames", 1) != 1):
                            raise ValueError("image_invalid")
                        source.load()
                        image = ImageOps.exif_transpose(source).convert("RGB")
                except Exception:
                    connection.send_bytes(b'{"error":"image_invalid"}')
                    continue
                try:
                    with image, inference_mode(), cache_decode_block_summaries(decoder):
                        result: dict[str, Any] = model.infer(tokenizer, image_file=image, save_results=False,
                            eval_mode=True, return_dict=True, **parameters)
                    cuda.synchronize()
                    response = {key: result[key] for key in (
                        "text", "finish_reason", "num_pages_out", "expected_pages")}
                    response["elapsed_seconds"] = time.monotonic() - started
                    encoded = json.dumps(response, ensure_ascii=False, allow_nan=False).encode("utf-8")
                    if len(encoded) > 2 * 1024 * 1024 - 8192:
                        connection.send_bytes(b'{"error":"output_too_large"}')
                    else:
                        connection.send_bytes(encoded)
                except Exception:
                    # CUDA 状态是否可复用不可可靠推断，失败后由父进程结束并重建本进程。
                    connection.send_bytes(b'{"error":"inference_failed"}')
                    return
        except (EOFError, BrokenPipeError, OSError):
            return
        finally:
            connection.close()
