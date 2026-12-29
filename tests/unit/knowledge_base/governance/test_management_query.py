"""管理目录的构建范围请求在进入适配器前保持明确。"""

import pytest

from knowledge_base.domain.governance.management import ManagementQueryV1, ManagementViewV1

_SPACE = "01940000-0000-7000-8000-000000000001"
_SOURCE = "01940000-0000-7000-8000-000000000002"


@pytest.mark.parametrize("view", [ManagementViewV1.BUILD_PREPARATION, ManagementViewV1.VERSIONS])
@pytest.mark.parametrize("source_ref", [None, _SOURCE])
def test_optional_subject_views_accept_space_and_document_scope(
    view: ManagementViewV1, source_ref: str | None,
) -> None:
    query = ManagementQueryV1(
        view, "test-organization", _SPACE, source_ref,
    )

    assert query.to_json_object()["subject_ref"] == source_ref


def test_unrelated_catalog_cannot_gain_subject_scope() -> None:
    with pytest.raises(ValueError, match="management_subject_invalid"):
        ManagementQueryV1(ManagementViewV1.SOURCES, "test-organization", _SPACE, _SOURCE)


def test_source_release_candidates_require_source_scope_and_uuid_cursor() -> None:
    with pytest.raises(ValueError, match="management_subject_invalid"):
        ManagementQueryV1(ManagementViewV1.SOURCE_RELEASE_CANDIDATES, "test-organization", _SPACE)
    query = ManagementQueryV1(ManagementViewV1.SOURCE_RELEASE_CANDIDATES,
                              "test-organization", _SPACE, _SOURCE, _SOURCE, 50)
    assert query.to_json_object() == {
        "view": "source_release_candidates", "organization_context_ref": "test-organization",
        "space_ref": _SPACE, "subject_ref": _SOURCE, "after_ref": _SOURCE,
        "limit": 50, "content_digest": None,
    }
    with pytest.raises(ValueError, match="limit"):
        ManagementQueryV1(ManagementViewV1.SOURCE_RELEASE_CANDIDATES,
                          "test-organization", _SPACE, _SOURCE, limit=51)
