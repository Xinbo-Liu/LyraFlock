"""为注册 probe 与只读消费者解析候选对象引用并投影绑定身份摘要。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1

KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_BINDING_ID_V1 = "knowledge-local-command-launcher"
KNOWLEDGE_PROJECT_SERVICE_IMAGE_BINDING_ID_V1 = "knowledge-project-service-image-digest"
KNOWLEDGE_DOCLING_WORKER_IMAGE_BINDING_ID_V1 = "docling-worker-image-digest"
KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_PROCEDURE_ID_V1 = (
    f"bind:{KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_BINDING_ID_V1}:v1"
)
KNOWLEDGE_PROJECT_SERVICE_IMAGE_PROCEDURE_ID_V1 = (
    f"bind:{KNOWLEDGE_PROJECT_SERVICE_IMAGE_BINDING_ID_V1}:v1"
)
KNOWLEDGE_DOCLING_WORKER_IMAGE_PROCEDURE_ID_V1 = (
    f"bind:{KNOWLEDGE_DOCLING_WORKER_IMAGE_BINDING_ID_V1}:v1"
)


class BindingEvidenceMismatch(ValueError):
    """已核身份和完整性的安装记录与当前证据不一致；不推断具体变化原因。"""


def resolve_binding_object_ref_v1(document: Mapping[str, object], pointer: str) -> object:
    """解析候选中的内部对象引用；数字仍是对象键，不接受数组或外部文档。

    参数:
        document（Mapping[str, object]）表示已由调用边界读取的候选对象。
        pointer（str）表示以 ``#/`` 开始的引用；只解码 RFC 6901 转义，不解码 URL 百分号。

    返回:
        object: 引用所指的原始值；不复制、不生成校验通过事实。

    异常:
        ValueError: 引用、转义、经过的对象或成员无效时抛出，不回显候选内容。
    """
    if not pointer.startswith("#/"):
        raise ValueError("identity ref 不是内部绝对 JSON Pointer")
    current: object = document
    for raw_token in pointer[2:].split("/"):
        if "~" in raw_token.replace("~0", "").replace("~1", ""):
            raise ValueError("identity ref escape 无效")
        token = raw_token.replace("~1", "/").replace("~0", "~")
        if not isinstance(current, Mapping) or any(not isinstance(key, str) or not key for key in current):
            raise ValueError("identity ref 不是有效对象")
        if token not in current:
            raise ValueError("identity ref 未解析")
        current = current[token]
    return current


def binding_candidate_input_digest_v1(value: Mapping[str, object]) -> str:
    """候选输入允许有限小数，使用独立的排序键 JSON 编码计算摘要。

    参数:
        value（Mapping[str, object]）表示同一候选中按登记 JSON Pointer 取得的完整固定输入。

    返回:
        str: 按键排序、使用紧凑分隔符并以 UTF-8 编码所得的 SHA-256；不证明输入已通过验证。
    """
    payload = json.dumps(
        value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def binding_runner_identity_v1(
    *,
    provider_entrypoint_sha256: str,
    source_commit: str | None = None,
    project_service_image_digest: str | None = None,
) -> str:
    """制品执行器绑定源提交，环境执行器绑定实际镜像；两种输入不能同时存在。

    参数:
        provider_entrypoint_sha256（str）表示实际固定 provider 入口的文件摘要。
        source_commit（str | None）表示制品执行器对应的源码提交，与镜像输入互斥。
        project_service_image_digest（str | None）表示环境执行器实际运行的项目镜像摘要。

    返回:
        str: 执行器身份与入口摘要的规范 JSON 字节所对应的 SHA-256 摘要。
    """
    if (source_commit is None) == (project_service_image_digest is None):
        raise ValueError("binding runner requires exactly one identity")
    identity = (
        {"source_commit": source_commit}
        if source_commit is not None
        else {"project_service_image_digest": project_service_image_digest}
    )
    return _digest({**identity, "provider_entrypoint_sha256": provider_entrypoint_sha256})


def binding_verifier_identity_v1(
    *,
    runner_artifact_digest: str,
    provider_entrypoint: str,
    provider_entrypoint_sha256: str,
    procedure_id: str,
    probe_function: str,
) -> str:
    """以五字段规范 JSON 计算 verifier 身份，绑定执行器、实际入口和验证步骤。

    参数:
        runner_artifact_digest（str）表示同一执行器的规范身份摘要。
        provider_entrypoint（str）表示已登记 provider 的固定安装入口。
        provider_entrypoint_sha256（str）表示该入口实际文件摘要。
        procedure_id（str）表示本次登记验证步骤身份。
        probe_function（str）表示该步骤唯一选择的探针函数名。

    返回:
        str: 五字段规范 JSON 字节的 SHA-256 verifier 身份摘要。
    """
    return _digest(
        {
            "runner_artifact_identity": runner_artifact_digest,
            "provider_entrypoint": provider_entrypoint,
            "provider_entrypoint_sha256": provider_entrypoint_sha256,
            "procedure_id": procedure_id,
            "probe_function": probe_function,
        }
    )


def _digest(value: Mapping[str, object]) -> str:
    """纯规范投影不访问外部状态，也不产生通过事实。"""
    return "sha256:" + hashlib.sha256(canonical_json_bytes_v1(value)).hexdigest()
