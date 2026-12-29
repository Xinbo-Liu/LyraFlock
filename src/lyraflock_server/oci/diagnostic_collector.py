"""从本机 OCI 引擎读取登记实例的容器状态和日志，只向临时索引写入安全投影。"""

import hashlib
import http.client
import json
import os
import re
import socket
import sqlite3
import struct
import time
from collections.abc import Generator, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from urllib.parse import urlencode

from agent_contracts.deployment.runtime_layout import ISOLATED_KNOWLEDGE_RUN_LABEL
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.observability.runtime_logs import (
    LogSourceV1,
    RuntimeLogEventV1,
    project_source_runtime_log_message_v1,
)
from lyraflock_server.diagnostic_query import json_bytes
from lyraflock_server.oci.diagnostic_index import RETENTION, instant

ENGINE_SOCKET = "/run/lyraflock-engine/docker.sock"
_STAMP = re.compile(rb"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\.(\d{9})Z ")
_CID = re.compile(r"[0-9a-f]{64}")
_STATES = {"created", "running", "paused", "restarting", "removing", "exited", "dead"}
_APP: dict[str, LogSourceV1] = {
    "web": "workbench",
    "gateway": "https",
    "operations": "task",
    "imports": "workbench",
    "materials": "workbench",
}
_DATA: dict[str, LogSourceV1] = {"postgres": "postgres", "qdrant": "qdrant", "tei": "tei"}
BATCH_ROWS = 256
INDEX_PAYLOAD_BYTES = 24 * 1024**2


class _Engine(http.client.HTTPConnection):
    """仅连接部署层挂载的本机引擎，连接器内部固定请求方法和资源。"""

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(ENGINE_SOCKET)


@contextmanager
def _get(path: str, params: dict[str, str]) -> Iterator[http.client.HTTPResponse]:
    connection = _Engine("localhost", timeout=2)
    try:
        connection.request("GET", path + "?" + urlencode(params))
        with connection.getresponse() as response:
            if response.status != 200:
                raise OSError("container_observation_unavailable")
            yield response
    finally:
        connection.close()


def installed_sources() -> dict[tuple[str, str], LogSourceV1]:
    app = os.environ["LYRAFLOCK_LOG_APP_PROJECT"]
    data = os.environ["LYRAFLOCK_LOG_DATA_PROJECT"]
    names = os.environ["LYRAFLOCK_LOG_DATA_SERVICES"].split(",")
    if app == data or not all(name in _DATA for name in names):
        raise ValueError("diagnostic_source_binding_invalid")
    return {(app, key): value for key, value in _APP.items()} | {(data, key): _DATA[key] for key in names}


def _containers(
    run: str, instance: str, sources: dict[tuple[str, str], LogSourceV1]
) -> dict[tuple[str, str], tuple[str, str | None]]:
    filters = json.dumps({"label": [ISOLATED_KNOWLEDGE_RUN_LABEL + "=" + run]})
    with _get("/containers/json", {"all": "1", "filters": filters}) as response:
        raw = response.read(512 * 1024 + 1)
        if len(raw) > 512 * 1024:
            raise ValueError("diagnostic_container_inventory_oversized")
    selected: dict[tuple[str, str], tuple[str, str | None]] = {}
    inventory = loads_strict_json(raw.decode())
    if not isinstance(inventory, list):
        raise ValueError("diagnostic_container_inventory_invalid")
    for row in inventory:
        if not isinstance(row, dict) or not isinstance(labels := row.get("Labels"), dict):
            continue
        key = labels.get("com.docker.compose.project"), labels.get("com.docker.compose.service")
        if key not in sources or labels.get(ISOLATED_KNOWLEDGE_RUN_LABEL) != run:
            continue
        if key[0] == os.environ["LYRAFLOCK_LOG_APP_PROJECT"] and labels.get("com.lyraflock.instance") != instance:
            continue
        if str(labels.get("com.docker.compose.oneoff")).lower() != "false":
            continue
        cid, state = row.get("Id"), row.get("State")
        if key in selected or not isinstance(cid, str) or not _CID.fullmatch(cid) or state not in _STATES:
            selected[key] = ("unavailable", None)
        else:
            selected[key] = (state, cid)
    return selected


def _messages(cid: str, since: int) -> Generator[tuple[int, str], None, None]:
    if not _CID.fullmatch(cid):
        raise ValueError("diagnostic_container_identity_invalid")
    seconds, nanos = divmod(since, 10**9)
    params = {"timestamps": "1", "stdout": "1", "stderr": "1", "since": f"{seconds}.{nanos:09}"}
    with _get(f"/containers/{cid}/logs", params) as response:
        while header := response.read(8):
            if len(header) != 8 or header[0] not in (1, 2) or header[1:4] != b"\0\0\0":
                raise ValueError("diagnostic_log_frame_invalid")
            (size,) = struct.unpack(">I", header[4:])
            if not 0 < size <= 4 * 1024**2:
                raise ValueError("diagnostic_log_frame_oversized")
            record = response.read(size)
            match = _STAMP.match(record)
            if len(record) != size or match is None:
                raise ValueError("diagnostic_log_timestamp_invalid")
            seconds = int(datetime.fromisoformat(match[1].decode()).replace(tzinfo=UTC).timestamp())
            yield (
                seconds * 10**9 + int(match[2]),
                record[match.end() :].rstrip(b"\r\n").decode("utf-8", errors="replace"),
            )


def _sample(
    db: sqlite3.Connection, unit: str, source: LogSourceV1, cid: str, previous: tuple[int, int]
) -> tuple[tuple[int, int], str]:
    since, consumed = previous
    last, ordinal = since, 0
    checkpoint = previous
    processed = 0
    started = time.monotonic()
    process = {"postgres": "docker", "qdrant": "docker", "tei": "docker", "https": "caddy"}.get(source, "python")
    with closing(_messages(cid, since)) as messages:
        for stamp, message in messages:
            if stamp < since:
                continue
            if stamp < last:
                raise ValueError("diagnostic_log_clock_regressed")
            ordinal = ordinal + 1 if stamp == last else 1
            last = stamp
            if stamp == since and ordinal <= consumed:
                continue
            metadata = project_source_runtime_log_message_v1(message, source=source, process_name=process)
            identity = hashlib.sha256(f"{cid}:{stamp}:{ordinal}".encode()).hexdigest()[:24]
            event = RuntimeLogEventV1(identity, instant(stamp), source, unit=unit, **{"level": "unknown", **metadata})
            db.execute(
                "INSERT OR IGNORE INTO events(id,stamp,source,payload) VALUES(?,?,?,?)",
                (identity, stamp, source, json_bytes(event)),
            )
            checkpoint = (stamp, ordinal)
            processed += 1
            if processed >= BATCH_ROWS or time.monotonic() - started >= 1.5:
                return checkpoint, "collecting"
    return checkpoint, "ready"


class Collector:
    def __init__(self) -> None:
        self.sources = installed_sources()
        self.offsets: dict[str, tuple[int, int]] = {}

    def refresh(self, db: sqlite3.Connection) -> bool:
        """每项独立提交，故障或轮换的容器不撤销其他来源的样本。"""
        floor = time.time_ns() - RETENTION.maximum_age_seconds * 10**9
        try:
            rows = _containers(os.environ["LYRAFLOCK_LOG_RUN"], os.environ["LYRAFLOCK_LOG_INSTANCE"], self.sources)
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
            rows = None
        backlog = False
        for key, source in self.sources.items():
            unit = "/".join(key)
            state, cid = ("unavailable", None) if rows is None else rows.get(key, ("missing", None))
            status = "unavailable"
            checkpoint = None
            with db:
                if cid:
                    try:
                        previous = max(self.offsets.get(cid, (floor, 0)), (floor, 0))
                        checkpoint, status = _sample(db, unit, source, cid, previous)
                    except (OSError, ValueError, TypeError, http.client.HTTPException):
                        status = "unavailable"
                db.execute(
                    "INSERT OR REPLACE INTO sources VALUES(?,?,?,?,?,?)",
                    (unit, source, state, cid, status, time.time()),
                )
            if cid and checkpoint:
                self.offsets[cid] = checkpoint
            backlog |= status == "collecting"
        if rows is not None:
            live = {cid for _, cid in rows.values()}
            self.offsets = {cid: value for cid, value in self.offsets.items() if cid in live}
        with db:
            db.execute("DELETE FROM events WHERE stamp<?", (floor,))
            db.execute(
                "DELETE FROM events WHERE seq IN "
                "(SELECT seq FROM events ORDER BY stamp DESC,seq DESC LIMIT -1 OFFSET ?)",
                (RETENTION.maximum_events,),
            )
            if db.execute("SELECT coalesce(sum(length(payload)),0) FROM events").fetchone()[0] > INDEX_PAYLOAD_BYTES:
                db.execute(
                    """DELETE FROM events WHERE seq IN (SELECT seq FROM
                    (SELECT seq,sum(length(payload)) OVER (ORDER BY stamp DESC,seq DESC) AS used FROM events)
                    WHERE used>?)""",
                    (INDEX_PAYLOAD_BYTES,),
                )
        return backlog


__all__ = ['Collector', 'ENGINE_SOCKET', 'installed_sources']
