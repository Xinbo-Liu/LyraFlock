"""密封并重读知识版本构建使用的候选分词器身份。"""

from __future__ import annotations

import hmac
import re
from collections.abc import Mapping
from pathlib import Path

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_MODEL_ROOT_PATH, KNOWLEDGE_RUNTIME_ROOT_PATH
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)
from knowledge_base.adapters.filesystem.worker_runtime_binding_file import (
    read_worker_runtime_binding_file_v1,
)
from knowledge_base.domain.build.build_broker import ImportBuildWorkerInputV1
from knowledge_base.domain.execution.local_launcher import LauncherContextV1, LocalCommandFamilyV1
from knowledge_base.domain.foundation.canonical import is_sha256_v1
from knowledge_base.domain.foundation.content import (
    TokenizerIdentityV1,
    TokenizerModelFileV1,
    TokenizerRuntimeBehaviorV1,
    TokenizerRuntimeBindingV1,
)

__all__ = [
    "TOKENIZER_RUNTIME_BINDING_PATH_V1",
    "read_tokenizer_runtime_binding_v1",
    "tokenizer_runtime_binding_bytes_v1",
    "tokenizer_binding_from_candidate_v1",
    "control_tokenizer_runtime_binding_bytes_v1",
    "parse_control_tokenizer_runtime_binding_v1",
]

TOKENIZER_RUNTIME_BINDING_PATH_V1 = Path(KNOWLEDGE_RUNTIME_ROOT_PATH / "embedding-tokenizer-binding.json")


def tokenizer_binding_from_candidate_v1(document: Mapping[str, object]) -> TokenizerRuntimeBindingV1:
    """从已验候选的同一模型、四文件和已冻结 wheel 解析构建与查询共用的绑定。

    这里只解析身份，不授予候选信任；宿主先完成基线核验，再把结果密封到当前任务。
    包版本和摘要来自既有精确 wheel 清单，行为只采用本地适配器可执行的闭集。

    参数:
        document（Mapping[str, object]）表示调用方已经核验的完整候选机器锁。

    返回:
        TokenizerRuntimeBindingV1: 同一精确模型和冻结本地运行库的规范绑定。
    """

    def mapping(value: object) -> Mapping[str, object]:
        """把缺失或非对象的登记项作为身份错误，不能用默认值补齐。"""
        if not isinstance(value, dict):
            raise KnowledgeContractError("tokenizer candidate object invalid")
        return value

    policies = mapping(document.get("fixed_policies"))
    component_id = _require_string(mapping(policies.get("chunking")).get("tokenizer_component_id"))
    components = mapping(document.get("components"))
    component = mapping(components.get(component_id))
    artifact = mapping(component.get("artifact"))
    if component.get("champion_role_code") != "embedding_model" or artifact.get("kind") != "huggingface_model":
        raise KnowledgeContractError("tokenizer candidate component invalid")
    identity = TokenizerIdentityV1(
        component_id=component_id,
        repository=_require_string(artifact.get("repository")),
        revision=_require_string(artifact.get("revision")),
    )
    purposes = {
        "tokenizer_graph": "tokenizer_model",
        "tokenizer_runtime_config": "tokenizer_configuration",
        "tokenizer_vocabulary": "vocabulary",
        "tokenizer_merge_ranks": "merge_ranks",
    }
    files: list[TokenizerModelFileV1] = []
    for file_id, raw in mapping(document.get("model_files")).items():
        item = mapping(raw)
        purpose = item.get("purpose_code")
        if item.get("component_id") != component_id or not isinstance(purpose, str) or purpose not in purposes:
            continue
        relative = _require_string(item.get("repository_path"))
        if (
            item.get("repository") != identity.repository
            or item.get("revision") != identity.revision
            or item.get("model_file_id") != file_id
            or item.get("mount_path") != component_id + "/" + relative
        ):
            raise KnowledgeContractError("tokenizer candidate file identity mismatch")
        files.append(
            TokenizerModelFileV1(
                semantic_code=purposes[str(purpose)],
                relative_path=relative,
                file_id=file_id,
                content_digest=_require_digest("sha256:" + _require_string(item.get("sha256"))),
                maximum_bytes=67_108_864,
            )
        )
    services = mapping(mapping(policies.get("deployment")).get("services"))
    tei = mapping(services.get("kb-tei"))
    mounts = tei.get("mounts")
    mounted_components = tei.get("component_ids")
    if (
        not isinstance(mounts, list)
        or len(mounts) != 1
        or not isinstance(mounted_components, list)
        or component_id not in mounted_components
    ):
        raise KnowledgeContractError("tokenizer candidate mount invalid")
    mount = mapping(mounts[0])
    root = "/data/" + component_id
    if (
        mount.get("container_target") != root
        or mount.get("read_only") is not True
        or mount.get("host_source") != str(KNOWLEDGE_MODEL_ROOT_PATH / component_id / identity.revision)
        or mount.get("allowed_subtree") != "exact_embedding_revision_only"
    ):
        raise KnowledgeContractError("tokenizer candidate mount identity mismatch")
    worker_mounts = mapping(services.get("kb-import-build-worker")).get("mounts")
    if not isinstance(worker_mounts, list):
        raise KnowledgeContractError("tokenizer candidate worker mount missing")
    worker_tokenizer_mounts = [
        mapping(item) for item in worker_mounts if mapping(item).get("mount_code") == "embedding_tokenizer_model"
    ]
    if worker_tokenizer_mounts != [
        {"mount_code": "embedding_tokenizer_model", **mount, "recursive": False, "propagation": "rprivate"}
    ]:
        raise KnowledgeContractError("tokenizer candidate worker mount mismatch")
    parser_components = [
        mapping(raw) for raw in components.values() if mapping(raw).get("champion_role_code") == "document_parser"
    ]
    if len(parser_components) != 1:
        raise KnowledgeContractError("tokenizer candidate wheel owner invalid")
    resolution = mapping(mapping(parser_components[0].get("artifact")).get("wheel_resolution"))
    wheels = resolution.get("wheels")
    if not isinstance(wheels, list):
        raise KnowledgeContractError("tokenizer candidate wheels invalid")
    tokenizer_wheels = [
        mapping(raw) for raw in wheels if str(mapping(raw).get("filename", "")).startswith("tokenizers-")
    ]
    if len(tokenizer_wheels) != 1:
        raise KnowledgeContractError("tokenizer candidate wheel ambiguous")
    wheel = tokenizer_wheels[0]
    filename = _require_string(wheel.get("filename"))
    match = re.fullmatch(
        r"tokenizers-([0-9]+\.[0-9]+\.[0-9]+)-cp310-abi3-manylinux_2_17_x86_64.manylinux2014_x86_64\.whl", filename
    )
    if match is None:
        raise KnowledgeContractError("tokenizer candidate wheel platform invalid")
    return TokenizerRuntimeBindingV1(
        identity=identity,
        tokenizer_layout=_require_string(mapping(component.get("fixed_parameters")).get("tokenizer_layout", "BPE")),
        runtime_package="tokenizers",
        runtime_version=match.group(1),
        runtime_wheel_filename=filename,
        runtime_wheel_digest=_require_digest("sha256:" + _require_string(wheel.get("sha256"))),
        runtime_behavior=TokenizerRuntimeBehaviorV1(
            file_open_code="single_stable_directory_fd_openat_O_NOFOLLOW_regular_single_link_exact_digest",
            loading_code="verified_tokenizer_json_bytes_via_Tokenizer_from_str",
            offset_unit="python_unicode_scalar_index",
            add_special_tokens=False,
            truncation_or_padding_forbidden=True,
            runtime_download=False,
            remote_tokenizer_service_forbidden=True,
        ),
        container_root=root,
        model_files=tuple(sorted(files, key=lambda item: item.semantic_code)),
    )


def tokenizer_runtime_binding_bytes_v1(
    binding: TokenizerRuntimeBindingV1,
    *,
    task_input: ImportBuildWorkerInputV1,
    worker_profile_digest: str,
) -> bytes:
    """把候选登记身份绑定到当前密封父任务，不复制供应商常量。

    参数:
        binding（TokenizerRuntimeBindingV1）表示候选登记解析出的分词器包、模型和行为身份。
        task_input（ImportBuildWorkerInputV1）表示绑定文件唯一服务的密封父任务输入。
        worker_profile_digest（str）表示启动器选定工作容器 profile 的 SHA-256 身份。

    返回:
        bytes: 同时绑定发布基线、父任务、工作 profile 与分词器身份的规范 JSON 字节。
    """

    if not isinstance(binding, TokenizerRuntimeBindingV1) or not isinstance(task_input, ImportBuildWorkerInputV1):
        raise KnowledgeContractError("tokenizer runtime binding input invalid")
    _require_digest(worker_profile_digest)
    return canonical_json_bytes_v1(
        {
            "schema_version": 1,
            "launcher_invocation_ref": task_input.launcher_invocation_ref,
            "parent_input_digest": task_input.input_digest,
            "candidate_lock_digest": task_input.candidate_lock_digest,
            "version_manifest_digest": task_input.version_manifest_digest,
            "worker_profile_digest": worker_profile_digest,
            **_tokenizer_binding_object_v1(binding),
        }
    )


def read_tokenizer_runtime_binding_v1(
    task_input: ImportBuildWorkerInputV1,
    *,
    path: Path = TOKENIZER_RUNTIME_BINDING_PATH_V1,
) -> TokenizerRuntimeBindingV1:
    """稳定重读任务私有绑定，并逐项拒绝父任务、基线或字段换绑。

    参数:
        task_input（ImportBuildWorkerInputV1）表示必须与文件身份逐项匹配的当前密封父任务。
        path（Path）表示运行容器内由启动器只读挂载的分词器绑定文件绝对路径。

    返回:
        TokenizerRuntimeBindingV1: 通过闭集字段、规范编码和父任务重绑定的分词器运行身份。
    """

    if not isinstance(task_input, ImportBuildWorkerInputV1):
        raise KnowledgeContractError("tokenizer runtime parent input invalid")
    payload = read_worker_runtime_binding_file_v1(path)
    value = decode_canonical_json_object_v1(payload, field_name="tokenizer runtime binding")
    if (
        set(value)
        != {
            "schema_version",
            "launcher_invocation_ref",
            "parent_input_digest",
            "candidate_lock_digest",
            "version_manifest_digest",
            "worker_profile_digest",
            "runtime_package",
            "runtime_version",
            "runtime_wheel_filename",
            "runtime_wheel_digest",
            "runtime_behavior",
            "container_root",
            "identity",
            "model_files",
            "tokenizer_layout",
        }
        or value.get("schema_version") != 1
    ):
        raise KnowledgeContractError("tokenizer runtime binding fields invalid")
    for name, expected in (
        ("launcher_invocation_ref", task_input.launcher_invocation_ref),
        ("parent_input_digest", task_input.input_digest),
        ("candidate_lock_digest", task_input.candidate_lock_digest),
        ("version_manifest_digest", task_input.version_manifest_digest),
    ):
        observed = value.get(name)
        if not isinstance(observed, str) or not hmac.compare_digest(observed, expected):
            raise KnowledgeContractError("tokenizer runtime binding replaced")
    profile_digest = _require_digest(value.get("worker_profile_digest"))
    binding = _parse_tokenizer_binding_object_v1(value)
    if (
        tokenizer_runtime_binding_bytes_v1(
            binding,
            task_input=task_input,
            worker_profile_digest=profile_digest,
        )
        != payload
    ):
        raise KnowledgeContractError("tokenizer runtime binding is not canonical")
    return binding


def _require_digest(value: object) -> str:
    if not is_sha256_v1(value):
        raise KnowledgeContractError("worker profile digest invalid")
    return value


def _require_string(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise KnowledgeContractError("tokenizer runtime string invalid")
    return value


def _require_bool(value: object) -> bool:
    if type(value) is not bool:
        raise KnowledgeContractError("tokenizer runtime boolean invalid")
    return value



def control_tokenizer_runtime_binding_bytes_v1(
    binding: TokenizerRuntimeBindingV1, *, context: LauncherContextV1,
) -> bytes:
    """把同一分词器投影绑定到完整控制调用身份；不能由 JSON 重新取得宿主能力。

    参数:
        binding（TokenizerRuntimeBindingV1）表示从已核候选唯一解析的分词器身份。
        context（LauncherContextV1）表示已受理知识版本构建调用的完整受信上下文。

    返回:
        bytes: 根安装且容器独立重读的固定四字段规范绑定。
    """
    from hashlib import sha256

    if (not isinstance(binding, TokenizerRuntimeBindingV1) or not isinstance(context, LauncherContextV1)
            or context.command_family is not LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING):
        raise KnowledgeContractError("control tokenizer binding input invalid")
    return canonical_json_bytes_v1({
        "schema_version": 1,
        "command_code": "process-knowledge-version-build",
        "launcher_context_digest": "sha256:"+sha256(context.canonical_bytes).hexdigest(),
        "tokenizer": _tokenizer_binding_object_v1(binding),
    })


def parse_control_tokenizer_runtime_binding_v1(
    payload: bytes, *, context: LauncherContextV1,
) -> TokenizerRuntimeBindingV1:
    """重绑完整当前调用，并复用工作器的同一分词器字段解析算法。

    参数:
        payload（bytes）表示从固定只读控制文件稳定读取的完整规范字节。
        context（LauncherContextV1）表示当前实际 launcher 上下文。

    返回:
        TokenizerRuntimeBindingV1: 四字段与全部嵌套身份逐字复核后的原绑定。
    """
    value = decode_canonical_json_object_v1(payload, field_name="control tokenizer binding")
    tokenizer = value.get("tokenizer")
    if not isinstance(tokenizer, dict):
        raise KnowledgeContractError("control tokenizer binding fields invalid")
    binding = _parse_tokenizer_binding_object_v1(tokenizer)
    if not hmac.compare_digest(payload, control_tokenizer_runtime_binding_bytes_v1(binding, context=context)):
        raise KnowledgeContractError("control tokenizer binding replaced")
    return binding


def _tokenizer_binding_object_v1(binding: TokenizerRuntimeBindingV1) -> dict[str, object]:
    """生成工作器和控制消费者共同使用的分词器身份对象，保持原字段与字节语义。"""
    return {
        "runtime_package": binding.runtime_package,
        "runtime_version": binding.runtime_version,
        "runtime_wheel_filename": binding.runtime_wheel_filename,
        "runtime_wheel_digest": binding.runtime_wheel_digest,
        "runtime_behavior": {
            "file_open_code": binding.runtime_behavior.file_open_code,
            "loading_code": binding.runtime_behavior.loading_code,
            "offset_unit": binding.runtime_behavior.offset_unit,
            "add_special_tokens": binding.runtime_behavior.add_special_tokens,
            "truncation_or_padding_forbidden": (binding.runtime_behavior.truncation_or_padding_forbidden),
            "runtime_download": binding.runtime_behavior.runtime_download,
            "remote_tokenizer_service_forbidden": (binding.runtime_behavior.remote_tokenizer_service_forbidden),
        },
        "container_root": binding.container_root,
        "identity": {
            "component_id": binding.identity.component_id,
            "repository": binding.identity.repository,
            "revision": binding.identity.revision,
        },
        "tokenizer_layout": binding.tokenizer_layout,
        "model_files": [
            {
                "semantic_code": item.semantic_code,
                "relative_path": item.relative_path,
                "file_id": item.file_id,
                "content_digest": item.content_digest,
                "maximum_bytes": item.maximum_bytes,
            }
            for item in binding.model_files
        ],
    }


def _parse_tokenizer_binding_object_v1(value: Mapping[str, object]) -> TokenizerRuntimeBindingV1:
    """解析工作器或控制消费者输入中的同一分词器绑定；两条读取入口分别复核完整规范字节。"""
    raw_identity = value.get("identity")
    expected_identity_fields = {
        "component_id",
        "repository",
        "revision",
    }
    if not isinstance(raw_identity, dict) or set(raw_identity) != expected_identity_fields:
        raise KnowledgeContractError("tokenizer runtime identity fields invalid")
    try:
        identity = TokenizerIdentityV1(**raw_identity)
    except (TypeError, ValueError):
        raise KnowledgeContractError("tokenizer runtime identity invalid") from None
    raw_files = value.get("model_files")
    raw_behavior = value.get("runtime_behavior")
    if not isinstance(raw_files, list) or not isinstance(raw_behavior, dict):
        raise KnowledgeContractError("tokenizer runtime files invalid")
    try:
        binding = TokenizerRuntimeBindingV1(
            identity=identity,
            tokenizer_layout=_require_string(value.get("tokenizer_layout")),
            runtime_package=_require_string(value.get("runtime_package")),
            runtime_version=_require_string(value.get("runtime_version")),
            runtime_wheel_filename=_require_string(value.get("runtime_wheel_filename")),
            runtime_wheel_digest=_require_digest(value.get("runtime_wheel_digest")),
            runtime_behavior=TokenizerRuntimeBehaviorV1(
                file_open_code=_require_string(raw_behavior.get("file_open_code")),
                loading_code=_require_string(raw_behavior.get("loading_code")),
                offset_unit=_require_string(raw_behavior.get("offset_unit")),
                add_special_tokens=_require_bool(raw_behavior.get("add_special_tokens")),
                truncation_or_padding_forbidden=_require_bool(raw_behavior.get("truncation_or_padding_forbidden")),
                runtime_download=_require_bool(raw_behavior.get("runtime_download")),
                remote_tokenizer_service_forbidden=_require_bool(
                    raw_behavior.get("remote_tokenizer_service_forbidden")
                ),
            ),
            container_root=_require_string(value.get("container_root")),
            model_files=tuple(TokenizerModelFileV1(**raw_file) for raw_file in raw_files if isinstance(raw_file, dict)),
        )
    except (TypeError, ValueError):
        raise KnowledgeContractError("tokenizer runtime binding invalid") from None
    if len(binding.model_files) != len(raw_files):
        raise KnowledgeContractError("tokenizer runtime files invalid")
    return binding
