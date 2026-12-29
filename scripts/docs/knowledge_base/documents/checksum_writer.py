"""发布固定知识库合同的 SHA-256 清单，并执行 CAS 写后复核与失败回滚。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from scripts.common import repository_outputs
from scripts.docs.knowledge_base.documents.filesystem_snapshot import (
    bind_safe_directory_chain,
    render_checksum_manifest,
    require_knowledge_release_identity_unchanged,
    require_unchanged_directory_identities,
    selected_knowledge_version,
    snapshot_contract,
    snapshot_knowledge_release_identity,
    validate_knowledge_root,
)
from scripts.docs.knowledge_base.documents.paths import (
    CHECKSUM_RELATIVE_PATH,
    CONTRACT_RELATIVE_PATH,
    KNOWLEDGE_ROOT_RELATIVE_PATH,
)
from scripts.docs.knowledge_base.schema.primitives import KnowledgePackageError


def _publish_checksum(
    repository_root: Path,
    output_path: Path,
    rendered: str,
    current_payload: bytes | None,
) -> None:
    """以仓库输出事务发布清单，并对发布前字节执行 CAS。"""

    repository_outputs.write_repository_text_files(
        repository_root,
        ((output_path, rendered),),
        expected_current_bytes={output_path: current_payload},
    )


def _restore_checksum(
    repository_root: Path,
    output_path: Path,
    *,
    published_payload: bytes,
    previous_payload: bytes | None,
    input_guard: Callable[[], None],
) -> None:
    """只在目标仍是本次发布字节且输入身份未漂移时恢复发布前状态。"""

    expected = {output_path: published_payload}
    if previous_payload is None:
        repository_outputs.write_repository_text_files(
            repository_root,
            (),
            remove_paths=(output_path,),
            expected_current_bytes=expected,
            input_guard=input_guard,
        )
        return
    repository_outputs.write_repository_text_files(
        repository_root,
        ((output_path, previous_payload.decode("utf-8")),),
        expected_current_bytes=expected,
        input_guard=input_guard,
    )


def synchronize_contract_checksum(repository_root: Path) -> bool:
    """同步唯一固定合同摘要，并用独立快照完成写后复核。

    参数:
        repository_root（Path）表示包含发布身份与 ``docs/knowledge_base/contract`` 的可信仓库根。

    返回:
        bool: 摘要发生变化并成功发布时为真，原字节已一致时为假。
    """

    release_identity = snapshot_knowledge_release_identity(repository_root)
    document_version = selected_knowledge_version(release_identity)
    parent_bindings = bind_safe_directory_chain(repository_root, CONTRACT_RELATIVE_PATH)
    contract_root = repository_root / CONTRACT_RELATIVE_PATH
    rendered, snapshot = render_checksum_manifest(
        contract_root,
        expected_document_version=document_version,
    )
    current_payload = snapshot.payloads.get(CHECKSUM_RELATIVE_PATH)
    rendered_payload = rendered.encode("utf-8")

    def require_inputs_unchanged() -> None:
        """复核发布身份与固定合同目录父链仍绑定同一对象。"""

        require_knowledge_release_identity_unchanged(release_identity)
        require_unchanged_directory_identities(parent_bindings)

    if current_payload == rendered_payload:
        snapshot.require_unchanged()
        require_inputs_unchanged()
        return False

    snapshot.require_unchanged()
    require_inputs_unchanged()
    output_path = CONTRACT_RELATIVE_PATH / CHECKSUM_RELATIVE_PATH
    _publish_checksum(repository_root, output_path, rendered, current_payload)
    try:
        verified = snapshot_contract(
            contract_root,
            require_checksum=True,
            strict_contract=True,
            expected_document_version=document_version,
        )
        if verified.payloads[CHECKSUM_RELATIVE_PATH] != rendered_payload:
            raise KnowledgePackageError("知识库摘要写入后字节与固定合同输入不一致")
        require_inputs_unchanged()
        validate_knowledge_root(
            repository_root / KNOWLEDGE_ROOT_RELATIVE_PATH,
            repository_root=repository_root,
        ).require_unchanged()
    except BaseException as verification_error:
        try:
            _restore_checksum(
                repository_root,
                output_path,
                published_payload=rendered_payload,
                previous_payload=current_payload,
                input_guard=require_inputs_unchanged,
            )
        except BaseException as rollback_error:
            raise BaseExceptionGroup(
                "知识库摘要写后复核与发布回滚均失败",
                [verification_error, rollback_error],
            ) from None
        raise
    return True
