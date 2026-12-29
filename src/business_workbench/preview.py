"""资料查看 API：授权读取原文件目录、解析结构与构建切片，续验访问并流式交付原文件。"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import FastAPI, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import Field
from starlette.background import BackgroundTask

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from app.schemas.common import StrictSchema
from business_workbench.content_access import ContentAccess, content_binding_digest
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.http_types import Uuid7
from business_workbench.management_contracts import (
    KnowledgeManagementError,
    ManagementCapability,
)
from business_workbench.preview_io import (
    MaterialContentReader,
    MaterialContentReadError,
)
from business_workbench.security import request_session, require_management_capability
from business_workbench.transport import BUSINESS_WORKBENCH_KNOWLEDGE_PATH
from knowledge_base.application.preview import (
    PREVIEW_PAGE_SIZE,
    PREVIEW_TEXT_BYTES,
    MaterialPreviewError,
    PreviewMaterialV1,
    PreviewOriginalV1,
    authorize_preview_files_v1,
    authorize_preview_page_v1,
    preview_rights_expiries_v1,
)
from knowledge_base.application.query.relations import query_object_field_v1
from knowledge_base.ports.preview import (
    MaterialPreviewPageV1,
    SourceFilesSnapshotV1,
    SourcePreviewCatalogPortV1,
)


class MaterialPreview(StrictSchema):
    """解析节点的材料身份、顺序、位置与有界文本，不公开文件路径、ACL 或内部载荷。"""

    material_ref: Uuid7
    material_kind: str
    text: str = Field(max_length=PREVIEW_TEXT_BYTES)
    truncated: bool
    node_ordinal: int | None = None
    locator: str | None = None


class SourcePreviewPage(ContentAccess):
    """按解析节点顺序分页的授权预览；节点可用于定位，材料游标只在同一资料版本内续读。"""

    source_version_ref: Uuid7
    after_ref: Uuid7 | None
    items: list[MaterialPreview] = Field(max_length=PREVIEW_PAGE_SIZE)
    next_after_ref: Uuid7 | None
    locate_node: int | None = None


class OriginalFileView(StrictSchema):
    """目录允许公开的原件名称与整件读取能力，不公开 CAS 路径或内部摘要。"""

    source_object_ref: Uuid7
    filename: str
    media_type: str
    can_read: bool
    version_label: str | None = None


class SourceFilesPage(ContentAccess):
    """原文件目录及逐件读取能力的访问快照；目录可见不代表整件可读，续验不读取文件正文。"""

    source_version_ref: Uuid7
    items: list[OriginalFileView]


class StoredSliceView(StrictSchema):
    """真实构建切片及其相对材料的原始范围。"""

    evidence_unit_ref: Uuid7
    ordinal: int
    start_byte: int
    end_byte_exclusive: int
    token_count: int
    requires_context: bool
    text: str
    truncated: bool


class StoredSlicePage(ContentAccess):
    """一份材料在所选构建版本中的实际切片页；没有可用切片版本时版本为空。"""

    source_version_ref: Uuid7
    material_ref: Uuid7
    knowledge_version_ref: Uuid7 | None
    knowledge_versions: list[Uuid7]
    items: list[StoredSliceView]
    after_ref: Uuid7 | None
    next_after_ref: Uuid7 | None


def _material_location(page: MaterialPreviewPageV1, reference: str) -> dict[str, object]:
    """位置只取本次目录的原始结构元数据。"""
    for row in page.materials:
        material = row.get("material")
        if isinstance(material, Mapping) and material.get("material_ref") == reference:
            metadata = material.get("metadata")
            locator = metadata.get("parent_locator") if isinstance(metadata, Mapping) else None
            if isinstance(locator, dict):
                return {"node_ordinal": locator.get("node_ordinal"), "locator": json.dumps(locator, ensure_ascii=False)}
    return {}


def _file_access(
    files: SourceFilesSnapshotV1,
    originals: tuple[PreviewOriginalV1, ...],
    *,
    space_ref: str,
    source_version_ref: str,
    snapshot: CurrentUserAccessSnapshotV1,
) -> ContentAccess:
    """原件内容与权限按完整文件集合绑定，不能借某一解析片段的许可续验全文。"""
    return ContentAccess(
        content_binding_digest=content_binding_digest(
            "originals", space_ref, source_version_ref,
            [[item.source_object_ref, item.filename, item.media_type, item.content_object_ref, item.allowed]
             for item in originals],
        ),
        access_revision=str(query_object_field_v1(files.header, "space")["access_revision"]),
        checked_at=files.observed_at,
        expires_at=min(item.expires_at for item in originals) if originals
        else min((snapshot.expires_at, *preview_rights_expiries_v1(files.header))),
    )


def _slice_access(
    page: MaterialPreviewPageV1,
    selected: tuple[PreviewMaterialV1, ...],
    *,
    space_ref: str,
    source_version_ref: str,
    after_ref: str | None,
    snapshot: CurrentUserAccessSnapshotV1,
) -> ContentAccess:
    """切片页绑定实际采用版本、原材料及有序切片身份。"""
    access = _access(
        page,
        selected,
        space_ref=space_ref,
        source_version_ref=source_version_ref,
        after_ref=after_ref,
        snapshot=snapshot,
    )
    return access.model_copy(
        update={
            "content_binding_digest": content_binding_digest(
                "stored-slices",
                access.content_binding_digest,
                page.header.get("knowledge_version_ref"),
                page.header.get("slices"),
            )
        }
    )


def _access(
    page: MaterialPreviewPageV1,
    selected: tuple[PreviewMaterialV1, ...],
    *,
    space_ref: str,
    source_version_ref: str,
    after_ref: str | None,
    snapshot: CurrentUserAccessSnapshotV1,
) -> ContentAccess:
    """内容身份绑定本页材料；账户和权利限制所有读取，成员读取再受所选目录及材料 ACL 限制。"""
    space = query_object_field_v1(page.header, "space")
    expires = [snapshot.expires_at, *preview_rights_expiries_v1(page.header)]
    expires.extend(item.authorization_expires_at for item in selected if item.authorization_expires_at is not None)
    return ContentAccess(
        content_binding_digest=content_binding_digest(
            "preview",
            space_ref,
            source_version_ref,
            after_ref,
            PREVIEW_TEXT_BYTES,
            [[item.material_ref, item.content_object_ref, item.size_bytes, item.material_kind] for item in selected],
        ),
        access_revision=str(space["access_revision"]),
        checked_at=page.observed_at,
        expires_at=min(expires),
    )


@contextmanager
def _preview_errors() -> Iterator[None]:
    """目录、授权与宿主读取的错误只向页面返回固定原因。"""
    try:
        yield
    except MaterialPreviewError as error:
        reason = str(error)
        statuses = {"source_preview_changed": 409, "source_preview_unavailable": 403, "source_preview_invalid": 503}
        if reason not in statuses:
            raise
        raise KnowledgeManagementError(reason, statuses[reason]) from error
    except (MaterialContentReadError, TimeoutError) as error:
        raise KnowledgeManagementError("source_preview_content_unavailable", 503) from error


async def read_preview_page(
    catalog: SourcePreviewCatalogPortV1, material_reader: MaterialContentReader,
    snapshot_provider: Callable[[], Awaitable[CurrentUserAccessSnapshotV1]], space_ref: str, source_version_ref: str,
    *, after_ref: str | None = None, locate_node: int | None = None,
) -> SourcePreviewPage:
    """按预览请求的完整路径读取正文，并在返回前复核资料版本与当前权限。"""
    with _preview_errors():
        async with asyncio.timeout(20):
            snapshot = await snapshot_provider()
            page = await catalog.page(
                space_ref=space_ref,
                source_version_ref=source_version_ref,
                after_ref=after_ref,
                **({"locate_node": locate_node} if locate_node else {}),
            )
            selected = authorize_preview_page_v1(
                page, space_ref=space_ref, source_version_ref=source_version_ref, snapshot=snapshot
            )
            texts = await material_reader.previews(space_ref, selected)
            current_snapshot = await snapshot_provider()
            current = await catalog.page(
                space_ref=space_ref,
                source_version_ref=source_version_ref,
                after_ref=after_ref,
                **({"locate_node": locate_node} if locate_node else {}),
            )
            current_selected = authorize_preview_page_v1(
                current, space_ref=space_ref, source_version_ref=source_version_ref, snapshot=current_snapshot
            )
            if page.next_after_ref != current.next_after_ref or selected != current_selected:
                raise MaterialPreviewError("source_preview_changed")
            access = _access(
                current,
                current_selected,
                space_ref=space_ref,
                source_version_ref=source_version_ref,
                after_ref=after_ref,
                snapshot=current_snapshot,
            )
            return SourcePreviewPage(
                **access.model_dump(),
                source_version_ref=source_version_ref,
                after_ref=after_ref,
                next_after_ref=current.next_after_ref,
                locate_node=locate_node,
                items=[
                    MaterialPreview.model_validate(
                        dict(
                            material_ref=item.material_ref,
                            material_kind=item.material_kind,
                            text=content.text,
                            truncated=content.truncated,
                            **_material_location(current, item.material_ref),
                        )
                    )
                    for item, content in zip(selected, texts, strict=True)
                ],
            )


def register_preview_routes(
    app: FastAPI,
    *,
    contexts: BusinessWorkbenchRequestContextProvider,
    catalog: SourcePreviewCatalogPortV1 | None,
    material_reader: MaterialContentReader | None,
) -> None:
    """注册工作台资料预览路由。"""
    if catalog is not None and material_reader is None:
        raise ValueError("workbench_preview_reader_required")
    parallel_reads = 2
    readers = asyncio.Semaphore(parallel_reads)
    admitted = asyncio.Semaphore(2 * parallel_reads)

    @asynccontextmanager
    async def read_slot() -> AsyncIterator[None]:
        """最多两项读取、两项等待。获得读取位置后才核权，流式响应关闭时归还位置。"""
        if admitted.locked():
            raise KnowledgeManagementError("source_preview_busy", 429)
        async with admitted:
            try:
                async with asyncio.timeout(3):
                    await readers.acquire()
            except TimeoutError as error:
                raise KnowledgeManagementError("source_preview_busy", 429) from error
            try:
                yield
            finally:
                readers.release()

    @app.get(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/source-versions/{source_version_ref}/preview",
        response_model=SourcePreviewPage,
        operation_id="businessWorkbenchSourcePreview",
    )
    async def preview(
        request: Request,
        response: Response,
        space_ref: Uuid7,
        source_version_ref: Uuid7,
        after_ref: Uuid7 | None = None,
        locate_node: Annotated[int | None, Query(ge=1)] = None,
    ) -> SourcePreviewPage:
        require_management_capability(request, ManagementCapability.VIEW)
        if catalog is None:
            raise KnowledgeManagementError("knowledge_not_configured", 409)
        response.headers["Cache-Control"] = "no-store"
        context = contexts.contexts(request_session(request))
        async with read_slot():
            assert material_reader is not None
            return await read_preview_page(
                catalog, material_reader, lambda: contexts.current_knowledge_access_snapshot(context),
                space_ref, source_version_ref, after_ref=after_ref, locate_node=locate_node,
            )

    @app.get(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/source-versions/{source_version_ref}/preview/access",
        response_model=ContentAccess,
        operation_id="businessWorkbenchSourcePreviewAccess",
    )
    async def preview_access(
        request: Request,
        response: Response,
        space_ref: Uuid7,
        source_version_ref: Uuid7,
        after_ref: Uuid7 | None = None,
        locate_node: Annotated[int | None, Query(ge=1)] = None,
    ) -> ContentAccess:
        require_management_capability(request, ManagementCapability.VIEW)
        if catalog is None:
            raise KnowledgeManagementError("knowledge_not_configured", 409)
        response.headers["Cache-Control"] = "no-store"
        context = contexts.contexts(request_session(request))
        with _preview_errors():
            snapshot = await contexts.current_knowledge_access_snapshot(context)
            page = await catalog.page(
                space_ref=space_ref,
                source_version_ref=source_version_ref,
                after_ref=after_ref,
                **({"locate_node": locate_node} if locate_node else {}),
            )
            selected = authorize_preview_page_v1(
                page, space_ref=space_ref, source_version_ref=source_version_ref, snapshot=snapshot
            )
            return _access(
                page,
                selected,
                space_ref=space_ref,
                source_version_ref=source_version_ref,
                after_ref=after_ref,
                snapshot=snapshot,
            )

    async def file_selection(
        request: Request, space_ref: str, source_version_ref: str
    ) -> tuple[tuple[PreviewOriginalV1, ...], ContentAccess]:
        """目录、预览、下载和续验共用原件授权入口。"""
        require_management_capability(request, ManagementCapability.VIEW)
        if catalog is None:
            raise KnowledgeManagementError("knowledge_not_configured", 409)
        snapshot = await contexts.current_knowledge_access_snapshot(contexts.contexts(request_session(request)))
        files = await catalog.files(space_ref=space_ref, source_version_ref=source_version_ref)
        originals = authorize_preview_files_v1(
            files, space_ref=space_ref, source_version_ref=source_version_ref, snapshot=snapshot
        )
        return originals, _file_access(
            files, originals, space_ref=space_ref, source_version_ref=source_version_ref, snapshot=snapshot
        )

    base = BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/source-versions/{source_version_ref}"

    @app.get(base + "/preview/files", response_model=SourceFilesPage, operation_id="businessWorkbenchSourceFiles")
    async def source_files(
        request: Request, response: Response, space_ref: Uuid7, source_version_ref: Uuid7
    ) -> SourceFilesPage:
        """原件列表只返回当前可看见的目录项及完整阅读能力。"""
        response.headers["Cache-Control"] = "no-store"
        with _preview_errors():
            originals, access = await file_selection(request, space_ref, source_version_ref)
            return SourceFilesPage(
                **access.model_dump(),
                source_version_ref=source_version_ref,
                items=[
                    OriginalFileView(
                        source_object_ref=item.source_object_ref,
                        filename=item.filename,
                        media_type=item.media_type,
                        can_read=item.allowed,
                        version_label=item.version_label,
                    )
                    for item in originals
                ],
            )

    @app.get(
        base + "/preview/files/access", response_model=ContentAccess, operation_id="businessWorkbenchSourceFilesAccess"
    )
    async def source_files_access(
        request: Request, response: Response, space_ref: Uuid7, source_version_ref: Uuid7
    ) -> ContentAccess:
        """只核目录及全文权限，不因续验重复读取文件。"""
        response.headers["Cache-Control"] = "no-store"
        with _preview_errors():
            return (await file_selection(request, space_ref, source_version_ref))[1]

    @app.get(
        base + "/originals/{source_object_ref}",
        response_class=StreamingResponse,
        operation_id="businessWorkbenchSourceOriginal",
        responses={200: {"content": {"application/octet-stream": {}}}},
    )
    async def source_original(
        request: Request,
        space_ref: Uuid7,
        source_version_ref: Uuid7,
        source_object_ref: Uuid7,
        disposition: Literal["inline", "attachment"] = "attachment",
    ) -> StreamingResponse:
        """同一受控字节流服务预览与下载；权限复核成功后才发送响应头。"""
        lifetime = AsyncExitStack()
        try:
            with _preview_errors():
                await lifetime.enter_async_context(read_slot())
                originals, _ = await file_selection(request, space_ref, source_version_ref)
                original = next(
                    (item for item in originals if item.source_object_ref == source_object_ref and item.allowed), None
                )
                if original is None:
                    raise MaterialPreviewError("source_preview_unavailable")
                assert material_reader is not None
                content = await lifetime.enter_async_context(
                    material_reader.original(space_ref, original.content_object_ref)
                )

                async def reauthorize() -> float:
                    """下载过程重核同一原件身份和整件许可，不能把目录局部权限当作全文权限。"""
                    started = time.monotonic()
                    current, access = await file_selection(request, space_ref, source_version_ref)
                    selected = next((item for item in current if
                        item.source_object_ref == original.source_object_ref
                        and item.allowed
                        and item.content_object_ref == original.content_object_ref), None)
                    if selected is None:
                        raise MaterialPreviewError("source_preview_unavailable")
                    now = time.monotonic()
                    remaining = (selected.expires_at - access.checked_at).total_seconds() - (now - started)
                    if remaining <= 0:
                        raise MaterialPreviewError("source_preview_unavailable")
                    return now + min(2, remaining)

                next_check = await reauthorize()

                async def stream() -> AsyncIterator[bytes]:
                    """保留有界背压；断连、读取失败或权限改变都关闭读取者及并发槽。"""
                    check_at = next_check
                    try:
                        async for chunk in content.chunks:
                            while time.monotonic() >= check_at:
                                check_at = await reauthorize()
                            yield chunk
                    finally:
                        await lifetime.aclose()

                return StreamingResponse(
                    stream(),
                    media_type=original.media_type,
                    headers={
                        "Content-Length": str(content.size_bytes),
                        "Cache-Control": "no-store",
                        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(original.filename, safe='')}",
                    },
                    background=BackgroundTask(lifetime.aclose),
                )
        except BaseException:
            await lifetime.aclose()
            raise

    async def slice_selection(
        request: Request,
        space_ref: str,
        source_version_ref: str,
        material_ref: str,
        knowledge_version_ref: str | None,
        after_ref: str | None,
    ) -> tuple[MaterialPreviewPageV1, tuple[PreviewMaterialV1, ...], ContentAccess]:
        """切片访问绑定一份当前可读材料及一个实际构建版本。"""
        require_management_capability(request, ManagementCapability.VIEW)
        if catalog is None:
            raise KnowledgeManagementError("knowledge_not_configured", 409)
        snapshot = await contexts.current_knowledge_access_snapshot(contexts.contexts(request_session(request)))
        page = await catalog.slices(
            space_ref=space_ref,
            source_version_ref=source_version_ref,
            material_ref=material_ref,
            knowledge_version_ref=knowledge_version_ref,
            after_ref=after_ref,
        )
        selected = authorize_preview_page_v1(
            page, space_ref=space_ref, source_version_ref=source_version_ref, snapshot=snapshot
        )
        if len(selected) != 1 or selected[0].material_ref != material_ref:
            raise MaterialPreviewError("source_preview_unavailable")
        return (
            page,
            selected,
            _slice_access(
                page,
                selected,
                space_ref=space_ref,
                source_version_ref=source_version_ref,
                after_ref=after_ref,
                snapshot=snapshot,
            ),
        )

    @app.get(
        base + "/preview/materials/{material_ref}/slices",
        response_model=StoredSlicePage,
        operation_id="businessWorkbenchStoredSlices",
    )
    async def stored_slices(
        request: Request,
        response: Response,
        space_ref: Uuid7,
        source_version_ref: Uuid7,
        material_ref: Uuid7,
        knowledge_version_ref: Uuid7 | None = None,
        after_ref: Uuid7 | None = None,
    ) -> StoredSlicePage:
        """读取实际范围后再次核权，切片预览不重新构建或调用模型。"""
        response.headers["Cache-Control"] = "no-store"
        with _preview_errors():
            async with read_slot(), asyncio.timeout(20):
                page, selected, access = await slice_selection(
                    request, space_ref, source_version_ref, material_ref, knowledge_version_ref, after_ref
                )
                units = page.header.get("slices")
                if not isinstance(units, list) or any(not isinstance(item, Mapping) for item in units):
                    raise MaterialPreviewError("source_preview_invalid")
                assert material_reader is not None
                texts = await material_reader.slices(space_ref, selected[0], units) if units else []
                _, _, current = await slice_selection(
                    request, space_ref, source_version_ref, material_ref, knowledge_version_ref, after_ref
                )
                if access.content_binding_digest != current.content_binding_digest:
                    raise MaterialPreviewError("source_preview_changed")
                return StoredSlicePage.model_validate(
                    dict(
                        **current.model_dump(),
                        source_version_ref=source_version_ref,
                        material_ref=material_ref,
                        knowledge_version_ref=page.header.get("knowledge_version_ref"),
                        knowledge_versions=page.header.get("knowledge_versions"),
                        after_ref=after_ref,
                        next_after_ref=page.next_after_ref,
                        items=[
                            StoredSliceView(
                                evidence_unit_ref=unit["evidence_unit_ref"],
                                ordinal=unit["unit_ordinal"],
                                start_byte=unit["content_byte_range"]["start_byte"],
                                end_byte_exclusive=unit["content_byte_range"]["end_byte_exclusive"],
                                token_count=unit["token_count"],
                                requires_context=unit["unit_kind"] == "table_fragment",
                                text=text.text,
                                truncated=text.truncated,
                            )
                            for unit, text in zip(units, texts, strict=True)
                        ],
                    )
                )

    @app.get(
        base + "/preview/materials/{material_ref}/slices/access",
        response_model=ContentAccess,
        operation_id="businessWorkbenchStoredSlicesAccess",
    )
    async def stored_slices_access(
        request: Request,
        response: Response,
        space_ref: Uuid7,
        source_version_ref: Uuid7,
        material_ref: Uuid7,
        knowledge_version_ref: Uuid7 | None = None,
        after_ref: Uuid7 | None = None,
    ) -> ContentAccess:
        """切片续验只核实际目录身份，不重复读取正文。"""
        response.headers["Cache-Control"] = "no-store"
        with _preview_errors():
            return (
                await slice_selection(
                    request, space_ref, source_version_ref, material_ref, knowledge_version_ref, after_ref
                )
            )[2]
