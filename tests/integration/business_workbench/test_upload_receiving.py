"""使用真实上传账本和暂存文件验证接收、发布租约、取消及清理恢复。"""

import asyncio
import hashlib
import shutil
from collections.abc import AsyncIterator
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from unittest.mock import DEFAULT, Mock, patch

import pytest

from agent_contracts.knowledge.context import KnowledgeAudienceKind
from app.infrastructure.postgres import PostgresDatabase, PostgresUnavailableError
from business_workbench import upload_contracts, upload_files
from business_workbench.management_contracts import KnowledgeManagementError
from business_workbench.upload_contracts import UploadRequest, UploadView, new_reference
from business_workbench.upload_files import (
    UploadError,
)
from business_workbench.uploads import (
    UploadStore,
    receive_content,
)
from host_filesystem import durability
from tests.workbench_postgres_test_support import create_upload_store
from tests.workbench_upload_test_support import _CONTENT, _body

pytestmark = pytest.mark.anyio


_PendingUpload = tuple[UploadStore, list[float], str, str]


@pytest.fixture
async def pending_upload(tmp_path: Path, workbench_upload_database: PostgresDatabase) -> _PendingUpload:
    """复用正式创建入口及可控时钟，只准备当前 HTTP 接收身份，不伪造解析成功。"""
    now = [datetime(2026, 9, 15, tzinfo=UTC).timestamp()]
    store = await create_upload_store(tmp_path / "uploads", workbench_upload_database, clock=lambda: now[0])
    request = UploadRequest(
        operation_ref=new_reference(), expected_access_revision="1", filename="source.pdf", size_bytes=len(_CONTENT)
    )
    account = "internal-admin"
    view = await store.create(
        request, new_reference(), account, audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE
    )
    return store, now, view.upload_ref, account


@pytest.mark.parametrize("elapsed", [600, 601])
async def test_expired_receiver_cannot_publish_without_maintenance(
    pending_upload: _PendingUpload,
    elapsed: float,
) -> None:
    """到期本身撤销发布权，不依赖另一个请求或维护动作先修改数据库。"""
    store, now, ref, account = pending_upload
    _, receiver, path = await store.begin_receive(ref, account)
    path.write_bytes(_CONTENT)
    now[0] += elapsed
    with pytest.raises(UploadError, match="upload_receiver_conflict"):
        await store.finish_receive(ref, account, receiver, "sha256:" + hashlib.sha256(_CONTENT).hexdigest())
    assert path.read_bytes() == _CONTENT
    assert not (path.parent / "document.pdf").exists()
    assert not (path.parent / "manifest.json").exists()
    assert (await store.read(ref, account)).state == "receiving"


async def test_receiver_deadline_is_rechecked_after_manifest_preparation(
    pending_upload: _PendingUpload,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """清单准备消耗原租约；进入磁盘发布前须再核对，不能只检查函数入口。"""
    store, now, ref, account = pending_upload
    _, receiver, path = await store.begin_receive(ref, account)
    path.write_bytes(_CONTENT)

    def expire_during_preparation(*_args: object, **_kwargs: object) -> object:
        now[0] += 600
        return DEFAULT

    monkeypatch.setattr(
        upload_contracts,
        "create_import_manifest",
        Mock(
            wraps=upload_contracts.create_import_manifest,
            side_effect=expire_during_preparation,
        ),
    )
    with pytest.raises(UploadError, match="upload_receiver_conflict"):
        await store.finish_receive(ref, account, receiver, "sha256:" + hashlib.sha256(_CONTENT).hexdigest())
    assert path.exists()
    assert not (path.parent / "document.pdf").exists()


async def test_receiver_deadline_is_rechecked_before_database_adoption(
    pending_upload: _PendingUpload,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """落盘耗尽租约后不能把目录采用为可交接状态；留下未采用记录供同身份清理。"""
    store, now, ref, account = pending_upload
    _, receiver, path = await store.begin_receive(ref, account)
    path.write_bytes(_CONTENT)
    original = durability.fsync_directory

    def sync(directory: Path) -> None:
        original(directory)
        now[0] += 600

    monkeypatch.setattr(durability, "fsync_directory", sync)
    with pytest.raises(UploadError, match="upload_receiver_conflict"):
        await store.finish_receive(ref, account, receiver, "sha256:" + hashlib.sha256(_CONTENT).hexdigest())
    assert (await store.read(ref, account)).state == "receiving"


@pytest.mark.parametrize("elapsed", [0, 599.5])
async def test_current_receiver_can_publish_before_deadline(
    pending_upload: _PendingUpload,
    elapsed: float,
) -> None:
    """正常边界不被到期检查扩大拒绝。"""
    store, now, ref, account = pending_upload
    _, receiver, path = await store.begin_receive(ref, account)
    path.write_bytes(_CONTENT)
    now[0] += elapsed
    received = await store.finish_receive(ref, account, receiver, "sha256:" + hashlib.sha256(_CONTENT).hexdigest())
    assert received.state == "ready_to_accept"
    assert (path.parent / "document.pdf").read_bytes() == _CONTENT


@pytest.mark.parametrize("cleanup_path", ["request", "maintenance"])
async def test_receiving_cleanup_removes_unadopted_publication_files(
    pending_upload: _PendingUpload,
    cleanup_path: str,
) -> None:
    """落盘后采用前中断的正文和半份清单也属于该领取，不得在释放名额后遗留。"""
    store, now, ref, account = pending_upload
    _, receiver, path = await store.begin_receive(ref, account)
    path.write_bytes(_CONTENT)
    (path.parent / "document.pdf").write_bytes(_CONTENT)
    (path.parent / "manifest.json").write_bytes(b'{"unfinished":')
    if cleanup_path == "request":
        await store.fail_receive(ref, receiver, "upload_interrupted")
    else:
        now[0] += 600
        await store.maintain()
    assert (await store.read(ref, account)).state == "awaiting_content"
    assert not path.parent.exists()
    _, next_receiver, next_path = await store.begin_receive(ref, account)
    assert next_receiver != receiver
    assert next_path.parent.is_dir()


@pytest.mark.parametrize("cleanup_path", ["request", "maintenance"])
async def test_failed_file_cleanup_keeps_receiving_identity(
    pending_upload: _PendingUpload,
    cleanup_path: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """清理失败不能提前发布 awaiting_content；恢复后仍沿原身份完成清理。"""
    store, now, ref, account = pending_upload
    _, receiver, path = await store.begin_receive(ref, account)
    path.write_bytes(_CONTENT)
    before = await store.read(ref, account)

    def deny(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("cleanup_denied")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", deny)
        patch.setattr(shutil, "rmtree", deny)
        with pytest.raises(PermissionError, match="cleanup_denied"):
            if cleanup_path == "request":
                await store.fail_receive(ref, receiver, "upload_interrupted")
            else:
                now[0] += 600
                await store.maintain()
    assert (await store.read(ref, account)) == before
    assert path.read_bytes() == _CONTENT
    await store.fail_receive(ref, receiver, "upload_interrupted")
    assert (await store.read(ref, account)).state == "awaiting_content"
    assert not path.parent.exists()


@pytest.mark.parametrize("state", ["receiving", "ready_to_accept", "accepted"])
async def test_late_failure_does_not_delete_successor_or_adopted_files(
    pending_upload: _PendingUpload,
    state: str,
) -> None:
    """旧接收者的迟到清理只能删除自身叶子，不能删除后继领取或已采用目录。"""
    store, now, ref, account = pending_upload
    _, old_receiver, old_path = await store.begin_receive(ref, account)
    old_path.write_bytes(b"old-content")
    now[0] += 600
    _, receiver, path = await store.begin_receive(ref, account)
    path.write_bytes(_CONTENT)
    if state != "receiving":
        await store.finish_receive(ref, account, receiver, "sha256:" + hashlib.sha256(_CONTENT).hexdigest())
        if state == "accepted":
            await store.mark_accepted(ref, account)
    before = await store.read(ref, account)
    saved = {item.name: item.read_bytes() for item in path.parent.iterdir()}
    old_path.write_bytes(b"late-private-write")
    await store.fail_receive(ref, old_receiver, "upload_interrupted")
    assert (await store.read(ref, account)) == before
    assert {item.name: item.read_bytes() for item in path.parent.iterdir()} == saved


async def test_failed_adoption_cleanup_removes_files_and_allows_retry(
    pending_upload: _PendingUpload,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实正文重命名后触发同步失败，不能让旧正文在下一次接收时重复占用容量。"""
    store, _, ref, account = pending_upload
    _, receiver, path = await store.begin_receive(ref, account)
    path.write_bytes(_CONTENT)

    def deny(_directory: Path) -> None:
        raise OSError("sync_failed")

    with monkeypatch.context() as patch:
        patch.setattr(durability, "fsync_directory", deny)
        with pytest.raises(OSError, match="sync_failed"):
            await store.finish_receive(ref, account, receiver, "sha256:" + hashlib.sha256(_CONTENT).hexdigest())
    assert (path.parent / "document.pdf").is_file()
    assert (await store.read(ref, account)).state == "receiving"
    await store.fail_receive(ref, receiver, "upload_interrupted")
    assert not path.parent.exists()
    _, new_receiver, new_path = await store.begin_receive(ref, account)
    new_path.write_bytes(_CONTENT)
    assert (
        await store.finish_receive(ref, account, new_receiver, "sha256:" + hashlib.sha256(_CONTENT).hexdigest())
    ).state == ("ready_to_accept")


async def _receive_checkpoint() -> None:
    """推进取消和 Future 回调，不以真实时间等待猜测线程状态。"""
    loop = asyncio.get_running_loop()
    checkpoint = loop.create_future()
    loop.call_soon(loop.call_soon, checkpoint.set_result, None)
    await checkpoint


@pytest.mark.parametrize("cancellations", [1, 2, 3])
async def test_receive_cancellation_after_claim_releases_original_identity(
    pending_upload: _PendingUpload,
    monkeypatch: pytest.MonkeyPatch,
    cancellations: int,
) -> None:
    """真实领取已提交但尚未交付协程时取消，仍即时收回原名额且不读取请求正文。"""
    store, _, ref, account = pending_upload
    consumed = Event()
    original = store.begin_receive

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = Event()

        async def claim(upload_ref: str, account_ref: str) -> tuple[UploadRequest, str, Path]:
            result = await original(upload_ref, account_ref)
            loop.call_soon_threadsafe(started.set)
            await asyncio.to_thread(release.wait)
            return result

        async def body() -> AsyncIterator[bytes]:
            consumed.set()
            yield _CONTENT

        monkeypatch.setattr(store, "begin_receive", claim)
        task = asyncio.create_task(receive_content(store, ref, account, body()))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            for number in range(cancellations):
                task.cancel(f"cancel_{number}")
                await _receive_checkpoint()
            still_owned = not task.done()
        finally:
            release.set()
            results = await asyncio.gather(task, return_exceptions=True)
        assert still_owned
        assert isinstance(results[0], asyncio.CancelledError)

    await exercise()
    assert not consumed.is_set()
    assert (await store.read(ref, account)).state == "awaiting_content"
    assert not (store.root / ref).exists()
    monkeypatch.setattr(store, "begin_receive", original)
    assert (await receive_content(store, ref, account, _body())).state == "ready_to_accept"


async def test_rejected_receive_does_not_clean_another_claim(
    pending_upload: _PendingUpload,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未取得身份的请求没有清理权，不能因进入异常保护而清理正在接收的另一请求。"""
    store, _, ref, account = pending_upload
    _, _, path = await store.begin_receive(ref, account)
    path.write_bytes(_CONTENT)
    before = await store.read(ref, account)
    cleanup = Mock(wraps=store.fail_receive)
    monkeypatch.setattr(store, "fail_receive", cleanup)
    with pytest.raises(UploadError, match="upload_content_already_received_or_receiving"):
        await receive_content(store, ref, account, _body())
    cleanup.assert_not_called()
    assert (await store.read(ref, account)) == before
    assert path.read_bytes() == _CONTENT


@pytest.mark.parametrize("cancelled", [False, True])
async def test_receive_cleanup_failure_preserves_primary_outcome_and_logs_identity(
    pending_upload: _PendingUpload,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cancelled: bool,
) -> None:
    """清理技术故障只增加诊断，不覆盖业务失败或取消，也不向日志泄露正文和异常原文。"""
    store, _, ref, account = pending_upload
    failure = (
        asyncio.CancelledError("original_cancel") if cancelled else KnowledgeManagementError("request_body_failed", 422)
    )

    async def body() -> AsyncIterator[bytes]:
        yield _CONTENT[:5]
        raise failure

    async def deny(_upload_ref: str, _receiver: str, _reason: str) -> None:
        raise PermissionError("private-file-path-and-body-must-not-be-logged")

    monkeypatch.setattr(store, "fail_receive", deny)
    with pytest.raises(type(failure)) as captured:
        await receive_content(store, ref, account, body())
    assert captured.value is failure
    assert (await store.read(ref, account)).state == "receiving"
    records = [record for record in caplog.records if "workbench_upload_cleanup_failed" in record.getMessage()]
    assert len(records) == 1
    message = records[0].getMessage()
    assert f"upload_ref={ref}" in message and "receiver_ref=" in message and "failure_type=PermissionError" in message
    assert "private-file-path-and-body" not in message
    assert _CONTENT.decode() not in message


@pytest.mark.parametrize("initial_failure", ["business", "cancel", "control_group"])
async def test_receive_waits_for_cleanup_despite_further_cancellation(
    pending_upload: _PendingUpload,
    monkeypatch: pytest.MonkeyPatch,
    initial_failure: str,
) -> None:
    """清理已开始后再次取消也等待真实结束；原控制异常及其分组优先于新取消。"""
    store, _, ref, account = pending_upload
    original = store.fail_receive
    observed: list[BaseException] = []
    failure: BaseException = KnowledgeManagementError("request_body_failed", 422)
    if initial_failure == "cancel":
        failure = asyncio.CancelledError("original_cancel")
    elif initial_failure == "control_group":
        failure = BaseExceptionGroup("original_control", [asyncio.CancelledError("original_cancel"), SystemExit(1)])

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = Event()

        async def cleanup(upload_ref: str, receiver: str, reason: str) -> None:
            loop.call_soon_threadsafe(started.set)
            await asyncio.to_thread(release.wait)
            await original(upload_ref, receiver, reason)

        async def body() -> AsyncIterator[bytes]:
            yield _CONTENT[:5]
            raise failure

        async def run() -> None:
            try:
                await receive_content(store, ref, account, body())
            except BaseException as error:
                observed.append(error)
                raise

        monkeypatch.setattr(store, "fail_receive", cleanup)
        task = asyncio.create_task(run())
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            for number in range(3):
                task.cancel(f"cleanup_cancel_{number}")
                await _receive_checkpoint()
            still_owned = not task.done()
        finally:
            release.set()
            results = await asyncio.gather(task, return_exceptions=True)
        assert still_owned
        assert isinstance(
            results[0], BaseExceptionGroup if initial_failure == "control_group" else asyncio.CancelledError
        )

    await exercise()
    if initial_failure == "business":
        assert len(observed) == 1 and observed[0].args == ("cleanup_cancel_0",)
    else:
        assert observed == [failure]
    assert (await store.read(ref, account)).state == "awaiting_content"
    assert not (store.root / ref).exists()


async def test_cancellation_after_adoption_keeps_recoverable_upload(
    pending_upload: _PendingUpload,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """数据库已经采用而响应取消，只传播取消，不把成功上传回滚或删除。"""
    store, _, ref, account = pending_upload
    original = store.finish_receive

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = Event()

        async def finish(upload_ref: str, account_ref: str, receiver: str, digest: str) -> UploadView:
            result = await original(upload_ref, account_ref, receiver, digest)
            loop.call_soon_threadsafe(started.set)
            await asyncio.to_thread(release.wait)
            return result

        monkeypatch.setattr(store, "finish_receive", finish)
        task = asyncio.create_task(receive_content(store, ref, account, _body()))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            task.cancel()
            await _receive_checkpoint()
        finally:
            release.set()
            results = await asyncio.gather(task, return_exceptions=True)
        assert isinstance(results[0], asyncio.CancelledError)

    await exercise()
    assert (await store.read(ref, account)).state == "ready_to_accept"
    assert (store.root / ref / "document.pdf").read_bytes() == _CONTENT
    assert (store.root / ref / "manifest.json").is_file()


async def test_receiving_cleanup_holds_writer_until_files_are_removed(
    pending_upload: _PendingUpload,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """另一连接不能在文件回收期间取得写锁，避免后继领取与当前目录删除交错。"""
    store, _, ref, account = pending_upload
    _, receiver, path = await store.begin_receive(ref, account)
    path.write_bytes(_CONTENT)
    original = upload_files.discard_upload_directory
    observed: list[str] = []

    loop = asyncio.get_running_loop()

    def cleanup(root: Path, upload_ref: str) -> None:
        asyncio.run_coroutine_threadsafe(_assert_receiving_fenced(store, ref), loop).result(timeout=5)
        observed.append(upload_ref)
        original(root, upload_ref)

    monkeypatch.setattr(upload_files, "discard_upload_directory", cleanup)
    await store.fail_receive(ref, receiver, "upload_interrupted")
    assert observed == [ref]
    assert (await store.read(ref, account)).state == "awaiting_content"
    assert not path.parent.exists()


async def test_receiving_cleanup_resumes_after_partial_filesystem_effect(
    pending_upload: _PendingUpload,
) -> None:
    """文件删除后数据库提交前中断，保留的原身份仍能收尾；重复清理不再增加修订。"""
    store, _, ref, account = pending_upload
    _, receiver, path = await store.begin_receive(ref, account)
    path.write_bytes(_CONTENT)
    path.unlink()
    path.parent.rmdir()
    assert (await store.read(ref, account)).state == "receiving"
    await store.fail_receive(ref, receiver, "upload_interrupted")
    before = await store.read(ref, account)
    await store.fail_receive(ref, receiver, "upload_interrupted")
    assert before.state == "awaiting_content" and (await store.read(ref, account)) == before


@pytest.mark.parametrize("initial_cancel", [False, True])
async def test_cleanup_failure_is_logged_even_when_its_waiter_is_cancelled(
    pending_upload: _PendingUpload,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    initial_cancel: bool,
) -> None:
    """真实清理动作和取消同时失败时，首次取消与清理诊断必须分别保留。"""
    store, _, ref, account = pending_upload
    observed: list[tuple[object, ...]] = []

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = Event()

        async def cleanup(_upload_ref: str, _receiver: str, _reason: str) -> None:
            loop.call_soon_threadsafe(started.set)
            await asyncio.to_thread(release.wait)
            raise PermissionError("private-cleanup-detail")

        async def body() -> AsyncIterator[bytes]:
            yield _CONTENT[:5]
            if initial_cancel:
                raise asyncio.CancelledError("primary_cancel")
            raise KnowledgeManagementError("request_body_failed", 422)

        async def run() -> None:
            try:
                await receive_content(store, ref, account, body())
            except asyncio.CancelledError as error:
                observed.append(error.args)
                raise

        monkeypatch.setattr(store, "fail_receive", cleanup)
        task = asyncio.create_task(run())
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            task.cancel("cleanup_cancel")
            await _receive_checkpoint()
            still_owned = not task.done()
        finally:
            release.set()
            results = await asyncio.gather(task, return_exceptions=True)
        assert still_owned
        assert isinstance(results[0], asyncio.CancelledError)

    await exercise()
    assert observed == [("primary_cancel" if initial_cancel else "cleanup_cancel",)]
    assert (await store.read(ref, account)).state == "receiving"
    records = [record for record in caplog.records if "workbench_upload_cleanup_failed" in record.getMessage()]
    assert len(records) == 1
    message = records[0].getMessage()
    assert f"upload_ref={ref}" in message and "receiver_ref=" in message
    assert "failure_type=PermissionError" in message
    assert "private-cleanup-detail" not in message and records[0].exc_info is None


@pytest.mark.parametrize("cleanup_path", ["request", "maintenance"])
@pytest.mark.parametrize("already_removed", [False, True])
async def test_cleanup_parent_sync_failure_preserves_claim_for_recovery(
    pending_upload: _PendingUpload,
    monkeypatch: pytest.MonkeyPatch,
    cleanup_path: str,
    already_removed: bool,
) -> None:
    """目录删除必须先持久化再放行；前次删除已发生也要补齐同步才能更新数据库。"""
    store, now, ref, account = pending_upload
    _, receiver, path = await store.begin_receive(ref, account)
    path.write_bytes(_CONTENT)
    before = await store.read(ref, account)
    if already_removed:
        path.unlink()
        path.parent.rmdir()
    original = durability.fsync_directory
    observed: list[Path] = []
    loop = asyncio.get_running_loop()

    def sync(directory: Path) -> None:
        if directory == store.root:
            observed.append(directory)
            assert not path.parent.exists()
            asyncio.run_coroutine_threadsafe(_assert_receiving_fenced(store, ref), loop).result(timeout=5)
            raise OSError("cleanup_parent_sync_failed")
        original(directory)

    with monkeypatch.context() as patch:
        patch.setattr(durability, "fsync_directory", sync)
        with pytest.raises(OSError, match="cleanup_parent_sync_failed"):
            if cleanup_path == "request":
                await store.fail_receive(ref, receiver, "upload_interrupted")
            else:
                now[0] += 600
                await store.maintain()
    assert observed == [store.root]
    assert (await store.read(ref, account)) == before
    await store.fail_receive(ref, receiver, "upload_interrupted")
    assert (await store.read(ref, account)).state == "awaiting_content"
    assert not path.parent.exists()


async def test_expiry_purge_does_not_forget_unsynced_directory_removal(
    pending_upload: _PendingUpload,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一暂存目录的到期清理也先完成父目录同步，失败时保留原登记供维护重试。"""
    store, now, ref, account = pending_upload
    await receive_content(store, ref, account, _body())
    now[0] += 24 * 60 * 60
    original = durability.fsync_directory

    def sync(directory: Path) -> None:
        if directory == store.root:
            raise OSError("cleanup_parent_sync_failed")
        original(directory)

    with monkeypatch.context() as patch:
        patch.setattr(durability, "fsync_directory", sync)
        with pytest.raises(OSError, match="cleanup_parent_sync_failed"):
            await store.maintain()
    async with store.database.transaction() as connection:
        row = await connection.fetch_one("SELECT state FROM upload WHERE upload_ref=%s", (ref,))
        assert row is not None and row["state"] == "ready_to_accept"
    assert not (store.root / ref).exists()
    assert (await store.maintain()) == 1


async def _assert_receiving_fenced(store: UploadStore, upload_ref: str) -> None:
    """独立连接读到原登记，且不能在文件回收完成前取得同一上传的发布锁。"""
    async with store.database.transaction() as connection:
        row = await connection.fetch_one("SELECT state FROM upload WHERE upload_ref=%s", (upload_ref,))
        assert row is not None and row["state"] == "receiving"
        await connection.execute("SET LOCAL lock_timeout = '25ms'")
        with pytest.raises(PostgresUnavailableError) as failure:
            await connection.lock("wb_upload_publication", upload_ref)
        assert failure.value.sqlstate == "55P03"


async def test_publication_lease_survives_reopen_without_holding_a_transaction(
    pending_upload: _PendingUpload,
) -> None:
    """复制阶段只保存持久租约，池中的两个连接仍可同时服务其他请求。"""
    store, _, ref, account = pending_upload
    await receive_content(store, ref, account, _body())
    lease = await store.begin_publication(ref, account)
    reopened = UploadStore(store.root, store.database, clock=store.clock)
    await reopened.astart()
    assert await reopened.read_publication(ref) == lease
    async with store.database.transaction() as first, store.database.transaction() as second:
        assert await first.fetch_one("SELECT 1 AS ready") == {"ready": 1}
        assert await second.fetch_one("SELECT 2 AS ready") == {"ready": 2}
    with pytest.raises(UploadError, match="upload_publication_busy"):
        await store.begin_publication(ref, account)
    async with reopened.finalize_publication(lease):
        assert (store.root / ref / "manifest.json").read_bytes() == lease.manifest_bytes
    await store.release_publication(lease)
    with pytest.raises(UploadError, match="upload_publication_unavailable"):
        await reopened.read_publication(ref)


async def test_old_publication_cannot_finalize_or_release_successor(
    pending_upload: _PendingUpload,
) -> None:
    """过期任务不能发布，也不能清除相同上传后来领取的代次。"""
    store, now, ref, account = pending_upload
    await receive_content(store, ref, account, _body())
    old = await store.begin_publication(ref, account)
    now[0] = old.expires_at
    with pytest.raises(UploadError, match="upload_publication_conflict"):
        async with store.finalize_publication(old):
            pytest.fail("到期复制不能进入原子发布窗口")
    successor = await store.begin_publication(ref, account)
    assert successor.epoch == old.epoch + 1 and successor.publication_ref != old.publication_ref
    await store.release_publication(old)
    assert await store.read_publication(ref) == successor
    with pytest.raises(UploadError, match="upload_publication_conflict"):
        async with store.finalize_publication(old):
            pytest.fail("旧代次不能发布")
    async with store.finalize_publication(successor):
        pass


async def test_final_publication_holds_maintenance_fence(pending_upload: _PendingUpload) -> None:
    """原子重命名期间，独立的维护事务遇到锁冲突。释放发布锁后可继续清理。"""
    store, _, ref, account = pending_upload
    await receive_content(store, ref, account, _body())
    lease = await store.begin_publication(ref, account)
    async with store.finalize_publication(lease):
        with pytest.raises(PostgresUnavailableError) as failure:
            async with store.database.transaction() as contender:
                await contender.execute("SET LOCAL lock_timeout = '25ms'")
                with patch.object(store.database, "transaction", return_value=nullcontext(contender)):
                    await store.maintain()
        assert failure.value.sqlstate == "55P03"
    await store.release_publication(lease)
    assert await store.maintain() == 0
