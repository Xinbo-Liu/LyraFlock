"""发布开始的来源登记与核心受理顺序。"""

from business_workbench.management_contracts import ManagementOperationOrigin
from knowledge_base.domain.governance.publication import PublicationViewV1, publication_request_digest_v1
from knowledge_base.ports.publication import PublicationRepositoryPortV1


async def start_publication(
    repository: PublicationRepositoryPortV1, publication_ref: str, space_ref: str,
    snapshot_digest: str, draft_revision: str, *, origin: ManagementOperationOrigin, caller_uid: int,
) -> PublicationViewV1:
    """登记候选成功后才进入核心；拒绝或未知结果不删除候选、不更换原发布引用。"""
    await origin.bind(
        publication_ref, publication_request_digest_v1(space_ref, snapshot_digest, draft_revision),
    )
    return await repository.start(
        publication_ref, space_ref, snapshot_digest, draft_revision, origin.authority, caller_uid=caller_uid,
    )
