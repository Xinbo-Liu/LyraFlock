"""上传资料的可读性、发布方式和撤权状态共同决定任务是否继续等待。"""

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from agent_contracts.knowledge.primitives import new_uuidv7_v1
from agent_contracts.knowledge.sources import ActiveSourceSnapshotV1, SourceDirectorySummaryV1, VisibleSourceVersionV1
from app.application.tasks.upload_questions import UploadedVersion, UploadImportOutcomes, UploadQuestionSources


def test_upload_wait_only_requests_manual_publication_for_an_outstanding_readable_version() -> None:
    """已收录的人工发布件不会阻塞同批自动件，未启用就撤权的文件也不能提示继续发布。"""
    first, second = (UploadedVersion(operation_ref=new_uuidv7_v1(), source_ref=new_uuidv7_v1(),
                                     source_version_ref=new_uuidv7_v1(),
                                     filename=f"资料{index}.pdf") for index in range(2))
    selected = UploadQuestionSources(space_ref=new_uuidv7_v1(), versions=(first, second))
    sources = tuple(SourceDirectorySummaryV1(v.source_ref, "资料", v.source_version_ref, "readable", "confirmed",
                                             active_rights_valid=True) for v in selected.versions)
    members = tuple(VisibleSourceVersionV1(v.source_ref, v.source_version_ref, "confirmed", True)
                    for v in selected.versions)
    snapshot = ActiveSourceSnapshotV1(
        selected.space_ref, new_uuidv7_v1(), datetime(2026, 10, 8, tzinfo=UTC), (), sources,
    )
    outcomes = UploadImportOutcomes(frozenset(v.operation_ref for v in selected.versions),
                                   frozenset({first.operation_ref}))
    assert selected.status(snapshot, outcomes) == "waiting_for_manual_publication"
    assert selected.status(replace(snapshot, source_versions=members[:1]), outcomes) == "waiting_for_uploads"
    assert selected.status(replace(snapshot, source_versions=members), outcomes) == "ready"
    withdrawn = (replace(sources[0], state="revoked"), sources[1])
    assert selected.status(replace(snapshot, selected_sources=withdrawn), outcomes) == "access_revoked"


@pytest.mark.parametrize("filename", [None, "", "x" * 256])
def test_each_upload_version_requires_a_filename(filename: str | None) -> None:
    """回执缺少文件名或文件名超限时不得形成问答委托。"""

    record = {"source_ref": new_uuidv7_v1(), "source_version_ref": new_uuidv7_v1(), "operation_ref": new_uuidv7_v1()}
    with pytest.raises(ValidationError):
        UploadedVersion.model_validate(record)
    with pytest.raises(ValidationError):
        UploadedVersion.model_validate({**record, "filename": filename})


def test_filename_is_bound_to_the_question_digest() -> None:
    """相同操作引用下也不能换名沿用问答委托。"""

    version = UploadedVersion(operation_ref=new_uuidv7_v1(), source_ref=new_uuidv7_v1(),
                              source_version_ref=new_uuidv7_v1(), filename="报告.pdf")
    sources = UploadQuestionSources(space_ref=new_uuidv7_v1(), versions=(version,))
    restored = UploadQuestionSources.model_validate_json(sources.model_dump_json())
    assert restored.digest == sources.digest
    renamed = version.model_copy(update={"filename": "明细.pdf"})
    assert UploadQuestionSources(space_ref=sources.space_ref, versions=(renamed,)).digest != sources.digest
