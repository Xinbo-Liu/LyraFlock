"""OCI 运行诊断端口。宿主采集进程没有请求入口，查询进程降权后只读实例索引。"""

import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from agent_contracts.deployment.instance_spec import decode_configuration_object
from agent_contracts.deployment.runtime_layout import RUNTIME_GID, RUNTIME_UID
from agent_contracts.observability.runtime_logs import (
    RUNTIME_DIAGNOSTICS_RESPONSE_MAX_BYTES_V1,
    LogReadStateV1,
    RuntimeCapacityV1,
    RuntimeComponentV1,
    RuntimeContainerComponentV1,
    RuntimeDiagnosticExportV1,
    RuntimeLogPageV1,
    RuntimeLogQueryV1,
    RuntimeOverviewV1,
)
from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1, StorageCapacitySnapshotV1
from lyraflock_server.diagnostic_query import CAPACITY_NAMES, json_bytes
from lyraflock_server.oci.diagnostic_collector import ENGINE_SOCKET, Collector, installed_sources
from lyraflock_server.oci.diagnostic_index import (
    POLL_SECONDS,
    RETENTION,
    STALE_SECONDS,
    initialize,
    instant,
    open_index,
    read_events,
    source_status,
)
from lyraflock_server.oci.unix_http import PortRequest, read_json, serve_port

VOLUME = Path("/run/lyraflock-log-volume")
PROFILE = Path("/run/lyraflock-log-capacity.json")
INSTALLATION = Path("/run/lyraflock-log-binding.json")


def _installation_commit() -> str | None:
    try:
        key = decode_configuration_object(INSTALLATION.read_text(encoding="utf-8"))["evidence"]["source_commit"]
        return key if isinstance(key, str) and re.fullmatch(r"[0-9a-f]{40,64}", key) else None
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _capacity() -> RuntimeCapacityV1 | None:
    try:
        profile = StorageCapacityProfileV1.from_installation_value(
            decode_configuration_object(PROFILE.read_text(encoding="utf-8"))["storage_capacity_profile"]
        )
        fs = os.statvfs(VOLUME)
        snapshot = StorageCapacitySnapshotV1(fs.f_bavail * fs.f_frsize, fs.f_favail, profile)
        return RuntimeCapacityV1(
            profile.value,
            snapshot.available_bytes,
            snapshot.available_inodes,
            CAPACITY_NAMES[snapshot.tier.name],
            profile.thresholds_gib,
        )
    except (OSError, ValueError, TypeError, KeyError):
        return None


def overview(db: sqlite3.Connection | None) -> RuntimeOverviewV1:
    """安装绑定、数据盘、容器和索引各自取证，单项缺失保留其余实测值。"""
    components: list[RuntimeComponentV1] = []
    first = last = None
    state: LogReadStateV1 = "unavailable"
    rows: list[sqlite3.Row] = []
    if db is not None:
        try:
            rows, missing = source_status(db)
            first, last = db.execute("SELECT min(stamp),max(stamp) FROM events").fetchone()
            if rows:
                if missing:
                    state = "partial" if first is not None or len(missing) < len(rows) else "unavailable"
                else:
                    state = "available" if first is not None else "empty"
        except sqlite3.Error:
            pass
    observed = {r["unit"]: r for r in rows}
    for scope in installed_sources():
        unit = "/".join(scope)
        row = observed.get(unit)
        if row is not None and row["checked"] < time.time() - STALE_SECONDS:
            row = None
        components.append(
            RuntimeContainerComponentV1(
                unit,
                row["state"] if row is not None else "unavailable",
                row["cid"] if row is not None else None,
                "container",
            )
        )
    return RuntimeOverviewV1(
        datetime.now(UTC),
        _installation_commit(),
        os.environ["LYRAFLOCK_LOG_RUN"],
        components,
        _capacity(),
        os.environ["LYRAFLOCK_LOG_INSTANCE"],
        state,
        instant(first) if first is not None else None,
        instant(last) if last is not None else None,
        RETENTION,
        "configured",
    )


class _Request(PortRequest):
    def do_POST(self) -> None:
        if self.path not in ("/events", "/overview", "/export"):
            self.send_error(404)
            return
        try:
            fields = read_json(self, maximum=8192)
            if not isinstance(fields, dict):
                raise ValueError("diagnostics_query_invalid")
            for name in ("since", "until"):
                if fields.get(name) is not None:
                    fields[name] = datetime.fromisoformat(fields[name])
            query = RuntimeLogQueryV1(**fields)
            try:
                db = open_index()
            except sqlite3.Error:
                if self.path != "/overview":
                    raise
                result: RuntimeOverviewV1 | RuntimeLogPageV1 | RuntimeDiagnosticExportV1 = overview(None)
            else:
                with closing(db):
                    summary = None if self.path == "/events" else overview(db)
                    if self.path == "/overview":
                        assert summary is not None
                        result = summary
                    else:
                        logs = read_events(db, query, summary)
                        result = logs if summary is None else RuntimeDiagnosticExportV1(summary, logs)
            raw = json_bytes(result)
            if len(raw) > RUNTIME_DIAGNOSTICS_RESPONSE_MAX_BYTES_V1:
                raise OSError("diagnostics_response_exceeds_limit")
        except (ValueError, TypeError, OverflowError):
            self.send_error(422)
            return
        except (OSError, sqlite3.Error):
            self.send_error(503)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def main() -> int:
    directory = Path(ENGINE_SOCKET).parent.stat()
    if os.geteuid() != 0 or directory.st_uid != 0 or directory.st_mode & 0o777 != 0o700:
        raise RuntimeError("diagnostic_engine_directory_invalid")
    collector = Collector()
    os.umask(0o022)
    with closing(open_index(writer=True)) as db:
        initialize(db, collector.sources)
    child = os.fork()
    if child == 0:
        os.setgroups([])
        os.setgid(RUNTIME_GID)
        os.setuid(RUNTIME_UID)
        if os.access(ENGINE_SOCKET, os.F_OK):
            raise RuntimeError("diagnostic_reader_engine_access")
        return serve_port("diagnostics", _Request, owner_uid=RUNTIME_UID)
    with closing(open_index(writer=True)) as db:
        while not os.waitpid(child, os.WNOHANG)[0]:
            more = collector.refresh(db)
            time.sleep(0.1 if more else POLL_SECONDS)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
