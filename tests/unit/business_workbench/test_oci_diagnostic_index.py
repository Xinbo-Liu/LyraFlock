"""容器日志按实例采集。筛选、游标及不完整来源均使用工作台实际的查询入口。"""

import io
import json
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from agent_contracts.deployment.runtime_layout import ISOLATED_KNOWLEDGE_RUN_LABEL
from agent_contracts.observability.runtime_logs import LogSourceV1, RuntimeLogQueryV1
from lyraflock_server.oci import diagnostic_collector as collector
from lyraflock_server.oci import diagnostic_index as index


def test_inventory_requires_enrolled_project_instance_and_unambiguous_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LYRAFLOCK_LOG_APP_PROJECT", "app")
    labels = {
        ISOLATED_KNOWLEDGE_RUN_LABEL: "run",
        "com.docker.compose.project": "app",
        "com.docker.compose.service": "web",
        "com.docker.compose.oneoff": "False",
        "com.lyraflock.instance": "one",
    }
    rows = []

    def append(**changes: str) -> None:
        rows.append({"Labels": labels | changes, "State": "running", "Id": "a" * 64})

    append()
    append(**{"com.lyraflock.instance": "other"})
    append(**{"com.docker.compose.service": "private"})
    append(**{ISOLATED_KNOWLEDGE_RUN_LABEL: "previous"})
    append(**{"com.docker.compose.oneoff": "True"})

    @contextmanager
    def inventory(path: str, params: dict[str, str]) -> Iterator[io.BytesIO]:
        assert path == "/containers/json" and json.loads(params["filters"]) == {
            "label": [ISOLATED_KNOWLEDGE_RUN_LABEL + "=run"]
        }
        yield io.BytesIO(json.dumps(rows).encode())

    monkeypatch.setattr(collector, "_get", inventory)
    scopes: dict[tuple[str, str], LogSourceV1] = {("app", "web"): "workbench"}
    assert collector._containers("run", "one", scopes) == {("app", "web"): ("running", "a" * 64)}
    append()
    assert collector._containers("run", "one", scopes) == {("app", "web"): ("unavailable", None)}


def test_source_outage_keeps_other_events_safe_and_cursors_stable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(index, "INDEX", tmp_path / "events.sqlite")
    for key in ("RUN", "INSTANCE", "APP_PROJECT", "DATA_PROJECT", "DATA_SERVICES"):
        monkeypatch.setenv("LYRAFLOCK_LOG_" + key, {"DATA_SERVICES": "postgres"}.get(key, key))
    sampler = collector.Collector()
    monkeypatch.setattr(collector, "_containers", lambda *_: {("APP_PROJECT", "web"): ("running", "a" * 64)})
    stamp = time.time_ns() - 3_000_000_000
    records = [(stamp, "unregistered secret"), (stamp, "another secret")]

    def messages(_: str, since: int) -> Iterator[tuple[int, str]]:
        yield from (r for r in records if r[0] >= since)

    monkeypatch.setattr(collector, "_messages", messages)
    with closing(index.open_index(writer=True)) as db:
        index.initialize(db, sampler.sources)
        sampler.refresh(db)
        sampler.refresh(db)
        stored = [row[0] for row in db.execute("SELECT payload FROM events")]
        assert len(stored) == 2 and all(b"secret" not in item for item in stored)
        query = RuntimeLogQueryV1(limit=1)
        page = index.read_events(db, query, None)
        assert page.state == "partial" and "DATA_PROJECT/postgres" in page.missing_sources
        assert page.next_cursor and page.follow_cursor and len(page.events) == 1
        history = index.read_events(db, replace(query, cursor=page.next_cursor), None)
        assert len(history.events) == 1 and page.events[0].event_id != history.events[0].event_id
        records.append((stamp + 1, "third secret"))
        sampler.refresh(db)
        follow = replace(query, cursor=page.follow_cursor, direction="newer")
        assert len(index.read_events(db, follow, None).events) == 1
        with pytest.raises(ValueError, match="cursor_invalid"):
            index.read_events(db, replace(follow, source="postgres"), None)
        assert (
            index.read_events(db, RuntimeLogQueryV1(operation_ref="01a2404d-6234-71dd-9d54-8faaba26653f"), None).events
            == []
        )
        index.initialize(db, sampler.sources)
        assert index.read_events(db, follow, None).state == "cursor_expired"
