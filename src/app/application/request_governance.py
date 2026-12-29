"""定义消息频率窗口与并发租约端口，并提供按非秘密治理键计数的确定性内存实现。

工作台的消息频率按登录账号共同计数，普通消息和协作分支共享额度。
内部评测使用已受理作业与场景的摘要。会话限制使用归属分区和会话引用的摘要。
生产环境使用 PostgreSQL 原生异步事务，客户端地址与代理请求头不参与计数。
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from dataclasses import dataclass, fields
from hashlib import sha256
from threading import Lock, RLock
from typing import Protocol
from uuid import uuid4

from app.schemas.limits import (
    DEFAULT_MESSAGE_ACCOUNT_RATE_LIMIT_PER_MINUTE,
    DEFAULT_MESSAGE_CONCURRENCY_LEASE_SECONDS,
    DEFAULT_MESSAGE_CONVERSATION_CONCURRENCY_LIMIT,
    DEFAULT_MESSAGE_CONVERSATION_RATE_LIMIT_PER_MINUTE,
    DEFAULT_MESSAGE_GLOBAL_CONCURRENCY_LIMIT,
    MESSAGE_RATE_WINDOW_SECONDS,
)


@dataclass(frozen=True)
class LocalRequestGovernanceConfig:
    """请求治理配置。

    字段:
        message_account_rate_limit_per_minute（int）表示同一账号每分钟的消息发送次数上限。
        message_conversation_rate_limit_per_minute（int）表示单会话每分钟消息发送次数上限。
        message_rate_window_seconds（int）表示消息每分钟配额的固定 60 秒统计窗口。
        message_global_concurrency_limit（int）表示全服务同时处理消息请求数量上限。
        message_conversation_concurrency_limit（int）表示单会话同时处理消息请求数量上限，固定为 1。
        message_concurrency_lease_seconds（int）表示持久化并发租约过期秒数，用于进程异常退出后的自动恢复。
    """

    message_account_rate_limit_per_minute: int
    message_conversation_rate_limit_per_minute: int
    message_rate_window_seconds: int
    message_global_concurrency_limit: int
    message_conversation_concurrency_limit: int
    message_concurrency_lease_seconds: int = DEFAULT_MESSAGE_CONCURRENCY_LEASE_SECONDS

    def __post_init__(self) -> None:
        """所有阈值须为正整数，统计窗口固定为一分钟，每个会话最多占用一个并发槽位。"""
        for threshold in fields(LocalRequestGovernanceConfig):
            value = getattr(self, threshold.name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{threshold.name} 必须为正整数")
        if self.message_rate_window_seconds != MESSAGE_RATE_WINDOW_SECONDS:
            raise ValueError("message_rate_window_seconds 必须等于固定分钟窗口 60 秒")
        if self.message_conversation_concurrency_limit != 1:
            raise ValueError("message_conversation_concurrency_limit 必须等于 1")
        if self.message_account_rate_limit_per_minute < self.message_conversation_rate_limit_per_minute:
            raise ValueError("message_account_rate_limit_per_minute 不得小于会话消息限额")


def default_local_request_governance_config() -> LocalRequestGovernanceConfig:
    """显式构造应用与工作台共用的默认请求治理策略。

    返回:
        LocalRequestGovernanceConfig: 使用当前应用默认阈值的完整不可变配置。

    边界:
        DTO 本身仍要求调用方显式传入关键阈值；只有明确选择默认策略的组合入口才调用本函数，避免
        新调用方因漏传配置而静默放宽请求治理。
    """

    return LocalRequestGovernanceConfig(
        message_account_rate_limit_per_minute=DEFAULT_MESSAGE_ACCOUNT_RATE_LIMIT_PER_MINUTE,
        message_conversation_rate_limit_per_minute=DEFAULT_MESSAGE_CONVERSATION_RATE_LIMIT_PER_MINUTE,
        message_rate_window_seconds=MESSAGE_RATE_WINDOW_SECONDS,
        message_global_concurrency_limit=DEFAULT_MESSAGE_GLOBAL_CONCURRENCY_LIMIT,
        message_conversation_concurrency_limit=DEFAULT_MESSAGE_CONVERSATION_CONCURRENCY_LIMIT,
        message_concurrency_lease_seconds=DEFAULT_MESSAGE_CONCURRENCY_LEASE_SECONDS,
    )


def stable_conversation_governance_key(
    authorization_space_ref: str,
    conversation_id: str,
) -> str:
    """生成不暴露授权空间与会话引用的稳定请求治理键。

    参数:
        authorization_space_ref（str）表示认证来源与原分区投影后的共享会话归属分区。
        conversation_id（str）表示授权空间限定的会话引用。

    返回:
        str: 带固定前缀的完整 SHA-256 摘要，供应用准入和存储清理共同定位同一治理状态。
    """

    digest = sha256(f"{authorization_space_ref}\0{conversation_id}".encode()).hexdigest()
    return f"conversation_sha256:{digest}"


def request_governance_logical_time(
    observed_seconds: float,
    *history_high_watermarks: float,
) -> float:
    """把 wall-clock 观测与当前治理键的历史高水位收敛为单调裁决时间。

    参数:
        observed_seconds（float）表示本次读取到的 Unix wall-clock 秒数。
        history_high_watermarks（float）表示当前限流键事件或当前租约 heartbeat 的历史高水位。

    返回:
        float: 不早于本次观测及所有相关历史状态的逻辑时间。

    边界:
        调用方只能传入当前账号、会话或租约自身的高水位；不得扫描无关 key 建立全局时间，避免
        单个异常未来时间清理或延长其他请求的治理状态。租约 ``expires_at`` 是严格截止点，不属于
        已发生的历史时间，禁止纳入本函数。
    """

    return max((observed_seconds, *history_high_watermarks))


@dataclass(frozen=True)
class RateLimitRejection:
    """限流拒绝结果。

    字段:
        retry_after_seconds（int）表示调用方至少等待多少秒后重试，且不得超过固定频率窗口。
        reason（str）表示脱敏拒绝原因，用于错误 details，不包含内部 key。
    """

    retry_after_seconds: int
    reason: str


@dataclass(frozen=True)
class RequestGovernanceLease:
    """请求治理存储中的并发租约快照。

    字段:
        lease_id（str）表示本次消息请求占用的租约引用。
    """

    lease_id: str


class RequestGovernanceStoreBackend(Protocol):
    """同步请求治理状态后端端口。

    职责:
        为确定性内存实现与契约测试提供原子的同步状态变更端口。

    边界:
        只保存频率事件与并发租约，不解析 HTTP、会话消息、身份声明或工具调用。

    实现约束:
        内存实现必须保证同一窗口检查和租约写入在单个临界区完成。HTTP 请求链通过异步适配器
        调用完整方法；正式 PostgreSQL 实现直接提供异步端口。acquire 必须从当前账号与会话
        限流键的事件高水位裁决单一逻辑时间；renew 必须从当前租约 heartbeat 裁决逻辑时间，二者均
        不得因 wall-clock 回拨倒退或污染无关键。
    """

    def acquire_message_send(
        self,
        *,
        config: LocalRequestGovernanceConfig,
        account_key: str,
        conversation_id: str,
        now_seconds: float,
        lease_id: str,
    ) -> RequestGovernanceLease | RateLimitRejection:
        """原子裁决频率额度并占用全局及会话并发槽位。

        ``account_key`` 是当前认证或已受理作业的非秘密治理键，``conversation_id`` 是 owner 与会话引用的摘要。
        ``now_seconds`` 是本次 wall-clock 观测，须与当前两个限流键的事件高水位合并。
        成功返回调用方 ``lease_id`` 对应租约，超限返回脱敏拒绝结果。
        """

    def release_message_send(self, lease_id: str) -> None:
        """释放消息发送并发租约。

        参数:
            lease_id（str）表示需要释放的租约引用。

        返回:
            None: 重复释放必须保持幂等。
        """

    def renew_message_send(self, *, lease_id: str, now_seconds: float, lease_seconds: int) -> bool:
        """以租约引用 CAS 单调续期全局和会话两个并发槽位。

        参数:
            lease_id（str）表示当前执行声称持有的唯一租约引用。
            now_seconds（float）表示本次 CAS 的 wall-clock 观测，须与现有 heartbeat 合并为逻辑时间。
            lease_seconds（int）表示续期成功后新的租约有效秒数。

        返回:
            bool: 两个槽位在逻辑时间严格有效且同时续期成功时返回 `True`；已到期租约必须保持终止，
            否则返回 `False`。成功续期不得倒退 heartbeat 或缩短既有 expiry。
        """


class AsyncRequestGovernanceStorePort(Protocol):
    """请求治理应用链使用的异步状态端口。

    职责:
        异步执行频率窗口裁决、并发租约占用、释放与续期，保证数据库等待不阻塞事件循环。

    边界:
        应用协调器只看本端口，不依赖具体 Store、连接池或系统时钟实现。

    实现约束:
        PostgreSQL 的 acquire 清理、计数和写入必须位于同一异步事务；内存适配器同样保持完整方法原子性。
    """

    async def acquire_message_send(
        self,
        *,
        config: LocalRequestGovernanceConfig,
        account_key: str,
        conversation_id: str,
        now_seconds: float,
        lease_id: str,
    ) -> RequestGovernanceLease | RateLimitRejection:
        """按本次冻结阈值，异步原子裁决频率额度与并发租约。

        ``account_key`` 是当前认证或已受理作业的非秘密治理键，``conversation_id`` 是 owner 与会话引用的摘要。
        ``now_seconds`` 是本次 wall-clock 观测，须在同次裁决中与当前限流键的历史高水位合并。
        成功返回调用方 ``lease_id`` 对应租约，超限返回脱敏拒绝结果。
        """

    async def release_message_send(self, lease_id: str) -> None:
        """异步幂等释放租约。

        参数:
            lease_id（str）表示需要同时释放全局与会话槽位的唯一引用。
        """

    async def renew_message_send(self, *, lease_id: str, now_seconds: float, lease_seconds: int) -> bool:
        """异步单调续期租约。

        参数:
            lease_id（str）表示声称持有两个并发槽位的唯一引用。
            now_seconds（float）表示续期 CAS 使用的 wall-clock 观测。
            lease_seconds（int）表示续期成功后共同延长的秒数。

        返回:
            bool: 全局与会话槽位在各自 heartbeat 高水位上仍严格有效并完成 non-shrink CAS 时返回
            ``True``。
        """


class MessageRequestLease:
    """消息请求并发租约。

    职责:
        表示一次消息请求已经占用全服务和会话并发槽位；请求结束时必须释放。
    """

    def __init__(self, governor: LocalRequestGovernor, lease_id: str) -> None:
        """初始化消息请求租约。

        参数:
            governor（LocalRequestGovernor）表示创建本租约的请求治理器。
            lease_id（str）表示底层治理存储返回的租约引用。
        """

        self._governor = governor
        self._lease_id = lease_id
        self._released = False
        self._lock = Lock()

    async def release(self) -> None:
        """释放消息请求并发槽位。

        返回:
            None: 重复释放会被忽略，避免异常路径二次释放影响治理状态。

        异常:
            BaseException: 底层释放失败或任务被取消时恢复本地未释放状态并原样传播，允许后续重试。
        """

        with self._lock:
            if self._released:
                return
            self._released = True
        try:
            await self._governor.release_message_send(self._lease_id)
        except BaseException:
            # 只有底层确认释放后才固化本地终态；瞬时存储失败或取消必须允许 finally/运维重试。
            with self._lock:
                self._released = False
            raise

    @property
    def lease_id(self) -> str:
        """返回同时作为消息 execution ref 使用的脱敏租约引用。

        返回:
            str: 由请求治理器生成且不包含 owner、会话或客户端原值的租约引用。
        """

        return self._lease_id

    async def renew(self) -> bool:
        """续期全局和会话并发租约。

        返回:
            bool: 租约尚未释放且底层两个槽位均成功 CAS 续期时为 ``True``。
        """

        with self._lock:
            if self._released:
                return False
        return await self._governor.renew_message_send(self._lease_id)


class MessageRequestGovernorPort(Protocol):
    """消息执行协调器依赖的异步请求治理窄端口。

    职责:
        提供账号频率和并发裁决与租约释放、续期能力。

    边界:
        调用方只依赖治理语义，不得看到数据库连接、窗口事件表或系统时钟实现；正式组合根可注入
        lifespan 延迟代理，但代理不得在首次请求时创建治理后端。

    实现约束:
        acquire、release 与 renew 必须保持异步；同一租约的全局槽位和会话槽位必须原子变化，续期失败
        必须返回 ``False`` 以阻止失去执行权的旧请求提交结果。
    """

    async def acquire_message_send(
        self,
        *,
        account_key: str,
        conversation_id: str,
    ) -> MessageRequestLease | RateLimitRejection:
        """执行消息频率裁决并尝试占用全局与单会话并发槽位。

        ``account_key`` 使用当前认证或已受理作业的非秘密治理键；``conversation_id`` 使用 owner 与会话引用的摘要。
        成功返回租约，超限返回脱敏拒绝结果。
        """

    async def release_message_send(self, lease_id: str) -> None:
        """幂等释放指定请求租约。

        参数:
            lease_id（str）表示需要同时释放全局和会话槽位的唯一引用。
        """

    async def renew_message_send(self, lease_id: str) -> bool:
        """以租约引用 CAS 单调续期当前请求执行权。

        参数:
            lease_id（str）表示当前执行声称持有的唯一租约引用。

        返回:
            bool: 全局与会话槽位在自身 heartbeat 高水位上均严格有效并完成 non-shrink 续期时为
            ``True``。
        """


class InMemoryRequestGovernanceStore:
    """进程内请求治理存储。

    职责:
        仅为单测和显式内存运行保存频率窗口、会话并发和全局并发状态。

    边界:
        不提供跨进程一致性；正式运行必须使用基础设施层的原生异步 PostgreSQL 实现。
    """

    def __init__(self) -> None:
        """初始化内存治理状态。"""

        self._lock = RLock()
        self._message_timestamps: dict[tuple[str, str], deque[float]] = {}
        self._leases: dict[str, tuple[str, str, float, float]] = {}

    def acquire_message_send(
        self,
        *,
        config: LocalRequestGovernanceConfig,
        account_key: str,
        conversation_id: str,
        now_seconds: float,
        lease_id: str,
    ) -> RequestGovernanceLease | RateLimitRejection:
        """在同一临界区裁决频率额度并占用并发租约。

        ``account_key`` 是当前认证或已受理作业的非秘密治理键，``conversation_id`` 是 owner 与会话引用的摘要。
        当前两个限流键的事件高水位约束本次逻辑时间；成功返回指定 ``lease_id`` 的租约，超限返回拒绝结果。
        """

        with self._lock:
            # 存储协议沿用固定窗口标签。计数键只由已验证的主体生成，不保存登录凭据。
            account_key_tuple = ("message_token", account_key)
            conversation_key_tuple = ("message_conversation", conversation_id)
            rate_keys = (account_key_tuple, conversation_key_tuple)
            logical_now_seconds = self._rate_logical_now(now_seconds, rate_keys)
            self._compact(
                observed_now_seconds=now_seconds,
                logical_now_seconds=logical_now_seconds,
                config=config,
                rate_keys=rate_keys,
                conversation_id=conversation_id,
            )
            account_retry_after = self._retry_after_seconds(
                account_key_tuple,
                logical_now_seconds,
                config.message_account_rate_limit_per_minute,
                config,
            )
            if account_retry_after is not None:
                return RateLimitRejection(account_retry_after, "account_message_rate_limited")
            conversation_retry_after = self._retry_after_seconds(
                conversation_key_tuple,
                logical_now_seconds,
                config.message_conversation_rate_limit_per_minute,
                config,
            )
            if conversation_retry_after is not None:
                return RateLimitRejection(conversation_retry_after, "conversation_message_rate_limited")
            if self._active_conversation_count(conversation_id) >= config.message_conversation_concurrency_limit:
                return RateLimitRejection(1, "conversation_message_in_flight")
            if self._active_global_count() >= config.message_global_concurrency_limit:
                return RateLimitRejection(1, "service_message_concurrency_limited")
            self._append_timestamp(account_key_tuple, logical_now_seconds, config)
            self._append_timestamp(conversation_key_tuple, logical_now_seconds, config)
            expires_at = logical_now_seconds + config.message_concurrency_lease_seconds
            self._leases[f"{lease_id}:global"] = (
                "global",
                "message_send",
                logical_now_seconds,
                expires_at,
            )
            self._leases[f"{lease_id}:conversation"] = (
                "conversation",
                conversation_id,
                logical_now_seconds,
                expires_at,
            )
            return RequestGovernanceLease(lease_id=lease_id)

    def release_message_send(self, lease_id: str) -> None:
        """释放消息发送并发租约。

        参数:
            lease_id（str）表示需要释放的租约引用。

        返回:
            None: 本方法只修改进程内治理状态。
        """

        with self._lock:
            self._leases.pop(f"{lease_id}:global", None)
            self._leases.pop(f"{lease_id}:conversation", None)

    def renew_message_send(self, *, lease_id: str, now_seconds: float, lease_seconds: int) -> bool:
        """按 heartbeat 高水位原子、单调续期内存中的全局和会话租约。

        参数:
            lease_id（str）表示当前执行持有的唯一租约引用。
            now_seconds（float）表示本次 wall-clock 观测。
            lease_seconds（int）表示从逻辑续期时间计算的新候选有效秒数。

        返回:
            bool: 两个槽位在逻辑时间都严格有效并完成 non-shrink 续期时为 ``True``；到期双行会被
            原子删除以禁止后续回拨复活，其余失败返回 ``False``。
        """

        with self._lock:
            global_key = f"{lease_id}:global"
            conversation_key = f"{lease_id}:conversation"
            global_lease = self._leases.get(global_key)
            conversation_lease = self._leases.get(conversation_key)
            if global_lease is None or conversation_lease is None:
                return False
            logical_now_seconds = request_governance_logical_time(
                now_seconds,
                global_lease[2],
                conversation_lease[2],
            )
            if global_lease[3] <= logical_now_seconds or conversation_lease[3] <= logical_now_seconds:
                # 已经到达严格截止点的租约立即收口；否则后续 wall-clock 回拨会让同一租约复活。
                self._leases.pop(global_key, None)
                self._leases.pop(conversation_key, None)
                return False
            expires_at = max(
                global_lease[3],
                conversation_lease[3],
                logical_now_seconds + lease_seconds,
            )
            self._leases[global_key] = (
                global_lease[0],
                global_lease[1],
                logical_now_seconds,
                expires_at,
            )
            self._leases[conversation_key] = (
                conversation_lease[0],
                conversation_lease[1],
                logical_now_seconds,
                expires_at,
            )
            return True

    def _compact(
        self,
        *,
        observed_now_seconds: float,
        logical_now_seconds: float,
        config: LocalRequestGovernanceConfig,
        rate_keys: tuple[tuple[str, str], tuple[str, str]],
        conversation_id: str,
    ) -> None:
        """按当前键逻辑时间清理频率事件，并收口已过期的成对租约。

        参数:
            observed_now_seconds（float）表示本次 wall-clock 观测，用于安全清理全部自然过期状态。
            logical_now_seconds（float）表示当前账号与会话键合并后的逻辑时间。
            config（LocalRequestGovernanceConfig）表示当前治理阈值。
            rate_keys（tuple[tuple[str, str], tuple[str, str]]）表示本次允许推进的账号与会话限流键。
            conversation_id（str）表示本次允许按逻辑时间收口的会话租约键。

        返回:
            None: 本方法原地删除过期状态。

        隔离:
            全部 key 只按 wall-clock 观测清理；额外的逻辑高水位只推进当前两个频率键和当前会话
            租约，避免未来事件提前删除无关状态，也避免随机 key 永久累积。
        """

        stale_keys: list[tuple[str, str]] = []
        for key, all_timestamps in self._message_timestamps.items():
            _prune_old_timestamps(
                all_timestamps,
                observed_now_seconds,
                config.message_rate_window_seconds,
            )
            if not all_timestamps:
                stale_keys.append(key)
        for key in stale_keys:
            self._message_timestamps.pop(key, None)
        stale_keys.clear()
        for key in rate_keys:
            timestamps = self._message_timestamps.get(key)
            if timestamps is None:
                continue
            _prune_old_timestamps(timestamps, logical_now_seconds, config.message_rate_window_seconds)
            if not timestamps:
                stale_keys.append(key)
        for key in stale_keys:
            self._message_timestamps.pop(key, None)
        expired_lease_ids = {
            lease_key.rsplit(":", 1)[0]
            for lease_key, lease in self._leases.items()
            if lease[3] <= observed_now_seconds
            or (
                lease[0] == "conversation"
                and lease[1] == conversation_id
                and lease[3] <= logical_now_seconds
            )
        }
        for expired_lease_id in expired_lease_ids:
            self._leases.pop(f"{expired_lease_id}:global", None)
            self._leases.pop(f"{expired_lease_id}:conversation", None)

    def _rate_logical_now(
        self,
        observed_now_seconds: float,
        rate_keys: tuple[tuple[str, str], tuple[str, str]],
    ) -> float:
        """读取当前两个限流键的事件高水位并裁决单一逻辑时间。

        参数:
            observed_now_seconds（float）表示本次 wall-clock 观测。
            rate_keys（tuple[tuple[str, str], tuple[str, str]]）表示当前账号与会话限流键。

        返回:
            float: 不早于两个相关事件历史的统一裁决时间。
        """

        high_watermarks = tuple(
            max(timestamps)
            for key in rate_keys
            if (timestamps := self._message_timestamps.get(key))
        )
        return request_governance_logical_time(observed_now_seconds, *high_watermarks)

    def _retry_after_seconds(
        self,
        key: tuple[str, str],
        now_seconds: float,
        limit: int,
        config: LocalRequestGovernanceConfig,
    ) -> int | None:
        """计算限流键是否已经超出窗口阈值。

        参数:
            key（tuple[str, str]）表示内部限流键。
            now_seconds（float）表示当前两个限流键合并后的逻辑时间。
            limit（int）表示当前窗口允许的最大请求数量。
            config（LocalRequestGovernanceConfig）表示当前治理阈值。

        返回:
            int | None: 需要拒绝时返回建议重试秒数；未超限时返回 `None`。
        """

        timestamps = self._message_timestamps.setdefault(key, deque())
        _prune_old_timestamps(timestamps, now_seconds, config.message_rate_window_seconds)
        if len(timestamps) < limit:
            return None
        oldest = timestamps[0]
        retry_after = config.message_rate_window_seconds - (now_seconds - oldest)
        return min(
            config.message_rate_window_seconds,
            max(1, math.ceil(retry_after)),
        )

    def _append_timestamp(
        self,
        key: tuple[str, str],
        now_seconds: float,
        config: LocalRequestGovernanceConfig,
    ) -> None:
        """记录一次已接受的消息请求。

        参数:
            key（tuple[str, str]）表示内部限流键。
            now_seconds（float）表示当前两个限流键合并后的逻辑时间。
            config（LocalRequestGovernanceConfig）表示当前治理阈值。

        返回:
            None: 本方法只更新当前窗口计数。
        """

        timestamps = self._message_timestamps.setdefault(key, deque())
        _prune_old_timestamps(timestamps, now_seconds, config.message_rate_window_seconds)
        timestamps.append(now_seconds)

    def _active_conversation_count(self, conversation_id: str) -> int:
        """按 owner 限定的会话治理键统计当前未释放的租约。"""

        return sum(
            1
            for scope, key, _heartbeat_at, _expires_at in self._leases.values()
            if scope == "conversation" and key == conversation_id
        )

    def _active_global_count(self) -> int:
        """统计全服务当前占用的消息租约数量。

        返回:
            int: 全服务未释放租约数量。
        """

        return sum(1 for scope, _key, _heartbeat_at, _expires_at in self._leases.values() if scope == "global")


class LocalRequestGovernor:
    """在消息进入应用服务前裁决频率及全局、会话并发限制。

    限流键由服务端消息主体和会话归属确定；本类只使用注入的阈值与异步存储，不解析业务正文或客户端地址。
    """

    def __init__(
        self,
        config: LocalRequestGovernanceConfig,
        store: AsyncRequestGovernanceStorePort,
    ) -> None:
        """绑定消息频率、并发和租约阈值，以及组合根提供的异步治理存储。"""

        self._config = config
        self._store = store

    async def acquire_message_send(
        self,
        *,
        account_key: str,
        conversation_id: str,
    ) -> MessageRequestLease | RateLimitRejection:
        """尝试占用一次消息发送额度和并发槽位。

        使用当前认证或已受理作业的非秘密治理键与 owner 限定的会话摘要。成功返回租约，超限返回脱敏拒绝结果；
        等待取消时按预生成租约引用完成幂等补偿，再传播原取消。
        """

        lease_id = f"lease_{uuid4().hex}"
        try:
            result = await self._store.acquire_message_send(
                config=self._config,
                account_key=account_key,
                conversation_id=conversation_id,
                now_seconds=time.time(),
                lease_id=lease_id,
            )
        except asyncio.CancelledError as cancellation:
            # 异步 Store 可能先完成不可撤销事务再传播等待者取消；此时返回值不可见，但预生成引用
            # 仍证明本调用拥有补偿权。幂等释放同时覆盖未提交、拒绝和已经提交的三种底层终态。
            await self._release_cancelled_acquire(lease_id)
            raise cancellation from None
        if isinstance(result, RateLimitRejection):
            return result
        return MessageRequestLease(self, result.lease_id)

    async def _release_cancelled_acquire(self, lease_id: str) -> None:
        """收口 acquire 取消后可能已经提交的租约。

        参数:
            lease_id（str）表示本次 acquire 在进入异步 Store 前生成的唯一租约引用。

        返回:
            None: 幂等释放真实结束且子任务结果已消费后返回。

        取消语义:
            释放任务独立拥有补偿过程；父任务的重复取消只能中断 ``shield`` 等待，不能取消释放本身。
            acquire 取消是已经确定的主控制流；补偿任务的普通失败或后续控制流均不得替换它，调用方
            在本方法返回后传播最先到达的取消。释放未成功时，持久租约仍由既有到期边界回收。
        """

        release_task = asyncio.create_task(
            self._store.release_message_send(lease_id),
            name="request-governance-cancelled-acquire-release",
        )
        while not release_task.done():
            try:
                await asyncio.shield(release_task)
            except asyncio.CancelledError:
                # 父任务已进入取消分支；后续取消不能越过唯一租约补偿的真实收口点。
                continue
            except BaseException:
                # 子任务异常已保存在 task 中，统一在下方读取并消费，保持首次取消的主控制流。
                break
        try:
            release_task.result()
        except BaseException:
            # 子任务异常必须被读取，避免未检索告警；已经确定的 acquire 取消继续保持主控制流优先。
            return

    async def release_message_send(self, lease_id: str) -> None:
        """释放一次消息发送并发占用。

        参数:
            lease_id（str）表示需要释放的底层租约引用。

        返回:
            None: 本方法只调用注入的治理存储。
        """

        await self._store.release_message_send(lease_id)

    async def renew_message_send(self, lease_id: str) -> bool:
        """续期一次消息请求的全局和会话租约。

        参数:
            lease_id（str）表示消息协调器当前持有的唯一租约引用。

        返回:
            bool: 底层全局与会话槽位仍归该租约所有并成功续期时为 ``True``。
        """

        return await self._store.renew_message_send(
            lease_id=lease_id,
            now_seconds=time.time(),
            lease_seconds=self._config.message_concurrency_lease_seconds,
        )


def _prune_old_timestamps(timestamps: deque[float], now_seconds: float, window_seconds: int) -> None:
    """清理已滑出统计窗口的请求时间。

    参数:
        timestamps（deque[float]）表示某个内部限流键的请求时间队列。
        now_seconds（float）表示当前限流键的逻辑时间。
        window_seconds（int）表示频率统计窗口秒数。

    返回:
        None: 本方法原地裁剪时间队列。
    """

    cutoff = now_seconds - window_seconds
    while timestamps and timestamps[0] <= cutoff:
        timestamps.popleft()
