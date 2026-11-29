"""FastAPI REST and SSE surfaces."""

import asyncio
import contextlib
import dataclasses
import functools
import hashlib
import logging
import os
import random
import re
import threading
import time
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from serverpilot import API_CAPABILITIES, SCHEMA_VERSION, __version__, job_runner
from serverpilot.adapters import (
    AdapterCommandError,
    clear_control_sockets,
    endpoint_keepalive_adapter,
)
from serverpilot.collector import SSHCollector
from serverpilot.config import SSH_BUDGETS, Settings, load_inventory, project_root_override
from serverpilot.database import Database
from serverpilot.keepalive_protocol import KEEPALIVE_WORKER_MARKER
from serverpilot.mcp_entry import mcp_entry_status
from serverpilot.process_stop import Card, StopPlan, StopTarget, sealed_runner, stop_processes
from serverpilot.provider_contract import ProviderConnectionUpdate
from serverpilot.runtime_identity import package_build_id
from serverpilot.schemas import (
    ApplyBody,
    CollectorSettingsUpdate,
    ControlPlaneSnapshot,
    EndpointCreate,
    EndpointKeepaliveRequest,
    EndpointUpdate,
    HeartbeatBody,
    JobCancelBody,
    JobsBody,
    LeaseGPUAssignment,
    ReleaseBody,
    RequestCreate,
    ResizeBody,
    ServerGroupCreate,
    ServerGroupUpdate,
    SessionOpen,
    TakeOverBody,
)
from serverpilot.service import (
    SYSTEM_ACTOR_ID,
    UNDECLARED_DURATION_SECONDS,
    ActorContext,
    BrokerError,
    BrokerService,
)
from serverpilot.sleep_guard import SleepGuard
from serverpilot.timeutil import utcnow

logger = logging.getLogger(__name__)

# How often the supervisor notices an endpoint that was added or removed.
COLLECTOR_SUPERVISOR_INTERVAL_SECONDS = 10
#: How often the job queue looks at what ended and what can start.
JOB_DISPATCH_INTERVAL_SECONDS = 10
#: A server failing this long is probed every LONG_FAILURE_PROBE_SECONDS.
LONG_FAILURE_SECONDS = 30 * 60
LONG_FAILURE_PROBE_SECONDS = 5 * 60


def probe_delay(interval: float, failing_for: float | None) -> float:
    """Seconds until an endpoint's next probe.

    A server that has failed every probe for half an hour is usually a
    container whose port moved or a host that is off; asking every few seconds
    found nothing new and wrote tens of thousands of log lines a day. It is
    asked every five minutes instead, and a person can still collect it at
    once from the App; the first success restores the normal interval.
    """

    if failing_for is not None and failing_for >= LONG_FAILURE_SECONDS:
        return max(interval, LONG_FAILURE_PROBE_SECONDS)
    return interval * random.uniform(0.9, 1.1)

#: Claims that may succeed on a later pass; anything else fails the job.
RETRYABLE_JOB_CLAIM_CODES = frozenset({"no_capacity", "keepalive_helper_unreachable", "allocation_unconfirmed"})


class RateLimiter:
    def __init__(self, per_minute: int) -> None:
        self.per_minute = per_minute
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, actor_id: str) -> None:
        now = time.monotonic()
        with self._lock:
            hits = self._hits[actor_id]
            while hits and hits[0] <= now - 60:
                hits.popleft()
            if len(hits) >= self.per_minute:
                raise BrokerError(
                    "rate_limited",
                    "rate limit exceeded; retry after one minute",
                    status_code=429,
                )
            hits.append(now)


class RequestBodyLimitMiddleware:
    """Enforce the configured limit against bytes actually received."""

    def __init__(self, app: Any, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        content_length = headers.get(b"content-length")
        if content_length is not None:
            try:
                declared_length = int(content_length)
            except ValueError:
                declared_length = None
            if declared_length is not None and declared_length > self.max_bytes:
                await self._reject(scope, receive, send)
                return

        received = 0
        messages: list[dict[str, Any]] = []
        while True:
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    await self._reject(scope, receive, send)
                    return
            messages.append(message)
            if message.get("type") != "http.request" or not message.get("more_body", False):
                break

        message_iterator = iter(messages)
        sentinel = object()

        async def replay_receive() -> dict[str, Any]:
            message = next(message_iterator, sentinel)
            if message is sentinel:
                # Keep forwarding lifecycle events such as http.disconnect
                # after the buffered request body has been replayed.
                return await receive()
            return message

        await self.app(scope, replay_receive, send)

    @staticmethod
    async def _reject(scope: dict[str, Any], receive: Any, send: Any) -> None:
        response = JSONResponse(
            status_code=413,
            content={
                "schema_version": SCHEMA_VERSION,
                "error": {"code": "body_too_large", "message": "请求内容过大。"},
            },
        )
        await response(scope, receive, send)


def _idempotency_key(value: str | None) -> str:
    if not value:
        raise BrokerError(
            "idempotency_key_required",
            "Idempotency-Key header is required for every mutation",
            status_code=422,
        )
    return value


def _public_error_message(exc: BrokerError) -> str:
    messages = {
        "no_capacity": "当前没有满足本次申请的可用 GPU；本次申请未排队。",
        "keepalive_cuda_target_unavailable": (
            "远端占卡程序已启动，但 PyTorch/CUDA 没有识别出唯一目标 GPU；"
            "请检查这台服务器的 CUDA 运行环境。"
        ),
        "keepalive_cuda_runtime_unavailable": (
            "远端 PyTorch 已安装 CUDA 支持，但无法初始化目标 GPU；"
            "请检查这台服务器的驱动与 CUDA 运行环境。"
        ),
        "keepalive_cuda_architecture_unsupported": (
            "远端 PyTorch 的 CUDA 内核不支持这台服务器的 GPU 架构。"
        ),
        "keepalive_pytorch_cuda_required": ("远端占卡程序使用的 Python 缺少支持 CUDA 的 PyTorch。"),
        "keepalive_cuda_index_mapping_failed": (
            "远端占卡程序无法把目标 GPU UUID 映射到当前 CUDA 设备编号。"
        ),
        "keepalive_cuda_uuid_not_found": ("远端当前 PCI GPU 清单中找不到目标 GPU UUID。"),
        "keepalive_helper_incompatible": (
            "远端占卡 helper 版本或能力不匹配；请先完成该服务器的 helper 升级。"
        ),
        "keepalive_helper_unreachable": (
            "暂时连不上这台服务器的占卡 helper，没有改动任何占卡；稍后重试。"
        ),
        "keepalive_attestation_invalid": "远端占卡程序的身份校验未通过；该 GPU 暂不可申请。",
        "keepalive_outcome_uncertain": "占卡程序返回结果不确定，本次没有分配任务。",
        "keepalive_adapter_failed": "占卡程序启动或停止失败；下一采集周期会继续尝试。",
        "keepalive_cleanup_failed": "占卡异常且未能完成清理；请在 APP 中确认该 GPU 的实际状态。",
        "keepalive_observation_stale": "占卡操作后没有取得完整的新状态；下一采集周期会继续尝试。",
        "keepalive_observation_incomplete": "占卡操作后没有取得完整的新状态；下一采集周期会继续尝试。",
        "keepalive_process_missing": "未检测到占卡程序；该卡仍按可用显示，下一采集周期会继续尝试。",
        "keepalive_process_still_running": "占卡程序仍在运行，本次没有分配任务。",
        "keepalive_partial_stop": "部分 GPU 未能确认让位；本次没有分配任务。",
        "gpu_already_assigned": "选中的 GPU 已分给其他任务。",
        "lease_not_found": "找不到这个 GPU 租约。",
        "lease_forbidden": "不能操作其他 Agent 的 GPU 租约。",
        "lease_already_released": "这个 GPU 租约已经结束。",
        "workload_process_not_observed": "每张已分配 GPU 都检测到新的任务进程后才能完成绑定。",
        "idempotency_key_required": "本次写操作缺少 idempotency_key。",
        "endpoint_not_found": "这台服务器已经不在本机资源池中。",
        "endpoint_has_active_leases": "这台服务器上还有进行中的任务，请先在“任务”页归还后再删除。",
        "endpoint_keepalive_active": "这台服务器正在占卡，请先结束占卡后再删除。",
        "endpoint_has_active_allocations": "这台服务器上还有进行中的资源分配，请先结束后再删除。",
        "group_selection_required": "请先选择服务器分组后再申请 GPU。",
        "ungrouped_endpoint_required": "未分组申请请选择一台未分组服务器。",
        "server_group_not_found": "找不到这个服务器分组。",
        "server_group_exists": "这个服务器分组编号已经存在。",
        "server_group_has_members": "这个分组下还有服务器，请先解绑后再删除。",
        "endpoint_workspace_required": "服务器需要工作目录，或加入带默认工作目录的分组。",
    }
    if exc.code in messages:
        return messages[exc.code]
    if re.search(r"[\u4e00-\u9fff]", exc.message):
        return exc.message
    return f"操作未完成（{exc.code}）。"


def _keepalive_failure_details(code: str | None, details: dict[str, Any]) -> dict[str, Any]:
    """Tell a caller when to retry a failure that left the host untouched."""

    if code == "keepalive_helper_unreachable":
        return {**details, "retry_after_seconds": SSH_BUDGETS.probe_deadline_seconds}
    return details


def _keepalive_adapter_failure_code(exc: AdapterCommandError) -> str:
    """Preserve a known actionable helper failure without exposing remote stderr."""

    message = str(exc)
    if "keepalive_helper_unreachable" in message:
        return "keepalive_helper_unreachable"
    if "keepalive_helper_incompatible" in message:
        return "keepalive_helper_incompatible"
    if "PyTorch with CUDA support is required" in message:
        return "keepalive_pytorch_cuda_required"
    if "PyTorch CUDA runtime could not initialize the selected GPU" in message:
        return "keepalive_cuda_runtime_unavailable"
    if "no kernel image is available for execution on the device" in message:
        return "keepalive_cuda_architecture_unsupported"
    if "does not contain requested GPU UUID" in message:
        return "keepalive_cuda_uuid_not_found"
    if "keepalive CUDA PCI ordinal mapping" in message:
        return "keepalive_cuda_index_mapping_failed"
    if (
        "exactly one CUDA GPU must be visible" in message
        or "CUDA visible device count is" in message
    ):
        return "keepalive_cuda_target_unavailable"
    return "keepalive_outcome_uncertain" if exc.uncertain else "keepalive_adapter_failed"


def _public_keepalive_result(
    endpoint_id: str,
    keepalive: dict[str, Any],
    *,
    event_id: int | None = None,
    snapshot_revision: int | None = None,
) -> dict[str, Any]:
    """Return the occupancy policy and current per-GPU coverage."""

    policy = keepalive.get("policy")
    if not isinstance(policy, str) or policy not in {"disabled", "idle_keepalive"}:
        raise BrokerError(
            "invalid_keepalive_protocol",
            "服务返回了无法识别的空闲占卡策略。",
            status_code=500,
        )
    desired = keepalive.get("desired")
    actual = keepalive.get("actual")
    if desired not in {"ON", "OFF"} or actual not in {"ON", "OFF", "ERROR"}:
        raise BrokerError(
            "invalid_keepalive_protocol",
            "服务返回了无法识别的空闲占卡状态。",
            status_code=500,
        )
    public = {
        "endpoint_id": endpoint_id,
        "enabled": policy == "idle_keepalive",
        "policy": policy,
        "desired": desired,
        "actual": actual,
        # Compatibility alias for clients that have not yet switched to the
        # explicit desired/actual pair.
        "state": actual,
        "configured": bool(keepalive.get("configured", False)),
        "active_gpu_count": max(0, int(keepalive.get("active_gpu_count") or 0)),
        "error_gpu_count": max(0, int(keepalive.get("error_gpu_count") or 0)),
        "eligible_idle_gpu_count": max(0, int(keepalive.get("eligible_idle_gpu_count") or 0)),
    }
    message = keepalive.get("message")
    if isinstance(message, str) and message:
        public["message"] = message
    reasons = keepalive.get("reasons")
    if isinstance(reasons, list):
        public_reasons: list[str] = []
        for item in reasons:
            if isinstance(item, str):
                public_reasons.append(item)
            elif isinstance(item, dict) and isinstance(item.get("reason"), str):
                # Domain diagnostics may be keyed by an internal GPU ID.  The
                # endpoint API intentionally exposes the explanation only.
                public_reasons.append(item["reason"])
        if public_reasons:
            public["reasons"] = public_reasons[:16]
    return {
        "event_id": event_id,
        "snapshot_revision": snapshot_revision,
        "keepalive": public,
    }


def _plugin_overlay_gpu_ids(endpoint_id: str, overlay: Mapping[str, Any]) -> list[str]:
    gpus = overlay.get("gpus")
    if not isinstance(gpus, list):
        return []
    gpu_ids: list[str] = []
    for item in gpus:
        if not isinstance(item, dict):
            continue
        uuid = item.get("gpu_uuid")
        if isinstance(uuid, str) and uuid:
            gpu_ids.append(f"{endpoint_id}:{uuid}")
    return gpu_ids


def claim_candidate_endpoint_ids(
    request_data: RequestCreate,
    endpoints: list[Any],
) -> set[str]:
    """Endpoints this claim might select; lock them before the allocator runs.

    The keeper-start / claim race is per endpoint. Pinning or a group narrows
    the lock to that set. With neither constraint the allocator may pick any
    host, so every candidate endpoint stays locked.

    A host with no keepalive adapter has no keeper to race with, and a claim
    can never reclaim from it. Locking it buys nothing and costs the whole
    reconcile pass for that host, which is skipped while the lock is held.
    """

    candidates = [
        endpoint for endpoint in endpoints if getattr(endpoint, "keepalive_adapter_id", None)
    ]
    pinned = set(request_data.constraints.endpoint_ids)
    if pinned:
        return {endpoint.id for endpoint in candidates if endpoint.id in pinned}
    group_ids = set(request_data.constraints.server_group_ids)
    if group_ids:
        return {endpoint.id for endpoint in candidates if endpoint.server_group_id in group_ids}
    return {endpoint.id for endpoint in candidates}


def create_app(
    settings: Settings,
    *,
    collector: SSHCollector | None = None,
    keepalive_adapter_resolver: Callable[[str], Any] = endpoint_keepalive_adapter,
) -> FastAPI:
    build_id = package_build_id()
    inventory = load_inventory(settings.inventory_path)
    project_root = settings.project_root or _find_project_root()
    service = BrokerService(Database(settings.database_url, project_root), inventory)
    service.initialize()
    shared_collector = collector or SSHCollector(inventory)
    keepalive_reconcile_locks: dict[str, asyncio.Lock] = {}
    keepalive_reconcile_tasks: set[asyncio.Task[None]] = set()

    def keepalive_reconcile_lock(endpoint_id: str) -> asyncio.Lock:
        lock = keepalive_reconcile_locks.get(endpoint_id)
        if lock is None:
            lock = asyncio.Lock()
            keepalive_reconcile_locks[endpoint_id] = lock
        return lock

    @contextlib.asynccontextmanager
    async def keepalive_endpoint_locks(endpoint_ids: set[str]) -> AsyncIterator[None]:
        """Hold a stable endpoint set across reclaim and the ordinary claim."""

        locks = [keepalive_reconcile_lock(endpoint_id) for endpoint_id in sorted(endpoint_ids)]
        for lock in locks:
            await lock.acquire()
        try:
            yield
        finally:
            for lock in reversed(locks):
                lock.release()

    async def collect_keepalive_endpoint(endpoint: Any) -> None:
        """Require a post-action, endpoint-scoped fresh collection."""

        try:
            collected = await shared_collector.collect_selected(service, [endpoint])
        except Exception:
            raise BrokerError(
                "keepalive_observation_failed",
                "endpoint keepalive state could not be observed",
                status_code=503,
            ) from None
        endpoint_result = collected.get(endpoint.id)
        if not isinstance(endpoint_result, dict) or "error" in endpoint_result:
            raise BrokerError(
                "keepalive_observation_failed",
                "endpoint keepalive state could not be observed",
                status_code=503,
            )

    def result_by_gpu_uuid(
        adapter_result: Any,
        gpu_uuids: list[str],
        *,
        enabled: bool,
    ) -> dict[str, Any]:
        """Read one result for every requested GPU."""

        results = getattr(adapter_result, "results", None)
        if not isinstance(results, tuple) or len(results) != len(gpu_uuids):
            raise BrokerError(
                "keepalive_adapter_failed",
                "endpoint keepalive operation could not be verified",
                status_code=503,
            )
        by_uuid: dict[str, Any] = {}
        expected_status = "running" if enabled else "stopped"
        for result in results:
            gpu_uuid = getattr(result, "gpu_uuid", None)
            status = getattr(result, "status", None)
            if not isinstance(gpu_uuid, str) or gpu_uuid in by_uuid or status != expected_status:
                raise BrokerError(
                    "keepalive_adapter_failed",
                    "endpoint keepalive operation could not be verified",
                    status_code=503,
                )
            by_uuid[gpu_uuid] = result
        if set(by_uuid) != set(gpu_uuids):
            raise BrokerError(
                "keepalive_adapter_failed",
                "endpoint keepalive operation could not be verified",
                status_code=503,
            )
        return by_uuid

    def attested_worker_identities_by_gpu_uuid(
        adapter_result: Any,
        gpu_uuids: list[str],
    ) -> dict[str, tuple[int, str]]:
        """Validate exact sealed-helper worker evidence for a GPU set.

        The adapter is the only caller of the remote helper.  This function
        deliberately keeps the REST/MCP surface out of that trust boundary:
        callers can neither provide a PID nor ask the helper to inspect an
        arbitrary process.  The service subsequently matches these narrow
        identities to its own fresh collector observation before it writes an
        expected process identity.
        """

        workers = getattr(adapter_result, "workers", None)
        if not isinstance(workers, tuple) or len(workers) != len(gpu_uuids):
            raise BrokerError(
                "keepalive_attestation_invalid",
                "endpoint keepalive worker evidence could not be verified",
                status_code=503,
            )
        by_uuid: dict[str, tuple[int, str]] = {}
        for worker in workers:
            gpu_uuid = getattr(worker, "gpu_uuid", None)
            pid = getattr(worker, "pid", None)
            driver_pid = getattr(worker, "driver_pid", None)
            boot_id = getattr(worker, "boot_id", None)
            start_time_ticks = getattr(worker, "start_time_ticks", None)
            worker_marker = getattr(worker, "worker_marker", None)
            if (
                not isinstance(gpu_uuid, str)
                or gpu_uuid in by_uuid
                or type(pid) is not int
                or pid <= 0
                or type(driver_pid) is not int
                or driver_pid <= 0
                or not isinstance(boot_id, str)
                or not boot_id
                or type(start_time_ticks) is not int
                or start_time_ticks <= 0
                or worker_marker != KEEPALIVE_WORKER_MARKER
            ):
                raise BrokerError(
                    "keepalive_attestation_invalid",
                    "endpoint keepalive worker evidence could not be verified",
                    status_code=503,
                )
            # ``pid`` is the helper's PID-namespace identity used for its
            # safe local signalling.  NVIDIA may report the host/driver PID
            # instead, so the collector match deliberately uses the helper's
            # separately attested driver-visible PID.
            by_uuid[gpu_uuid] = (driver_pid, boot_id)
        if set(by_uuid) != set(gpu_uuids):
            raise BrokerError(
                "keepalive_attestation_invalid",
                "endpoint keepalive worker evidence could not be verified",
                status_code=503,
            )
        return by_uuid

    async def reconcile_endpoint_keepalive(
        actor: ActorContext,
        endpoint_id: str,
        *,
        idempotency_key: str,
    ) -> None:
        """Execute a service-produced per-GPU keepalive transition plan.

        Service planning and ownership writes are separated from adapter calls;
        every remote action is followed by a fresh endpoint observation before
        the corresponding lease is confirmed or released.  This callable is
        intentionally endpoint-level so the collector loop and the explicit
        API toggle use the same fail-closed orchestration path.
        """

        async with keepalive_reconcile_lock(endpoint_id):
            endpoint = await service.in_domain(service.collector_endpoint, endpoint_id)
            plan = await service.in_domain(service.list_keepalive_transitions, endpoint_id)
            transitions = plan.get("transitions")
            if not isinstance(transitions, list):
                raise BrokerError(
                    "keepalive_transition_plan_invalid",
                    "endpoint keepalive reconciliation plan is invalid",
                    status_code=503,
                )
            transitions = [
                transition
                for transition in transitions
                if isinstance(transition, dict) and transition.get("endpoint_id") == endpoint_id
            ]
            starts = [
                transition for transition in transitions if transition.get("action") == "start"
            ]
            stops = [transition for transition in transitions if transition.get("action") == "stop"]
            recovers = [
                transition for transition in transitions if transition.get("action") == "recover"
            ]
            cleanups = [
                transition for transition in transitions if transition.get("action") == "cleanup"
            ]
            if not starts and not stops and not recovers and not cleanups:
                return
            adapter_id = endpoint.keepalive_adapter_id
            if adapter_id is None:
                raise BrokerError(
                    "keepalive_not_configured",
                    "endpoint keepalive is not configured",
                    status_code=409,
                )
            try:
                adapter = keepalive_adapter_resolver(adapter_id)
            except (KeyError, ValueError):
                raise BrokerError(
                    "keepalive_not_configured",
                    "endpoint keepalive adapter is unavailable",
                    status_code=409,
                ) from None

            if cleanups:
                cleanup_targets: list[tuple[str, str]] = []
                for transition in cleanups:
                    gpu_id = transition.get("gpu_id")
                    gpu_uuid = transition.get("gpu_uuid")
                    if not isinstance(gpu_id, str) or not isinstance(gpu_uuid, str):
                        raise BrokerError(
                            "keepalive_transition_plan_invalid",
                            "endpoint keepalive cleanup target is invalid",
                            status_code=503,
                        )
                    cleanup_targets.append((gpu_id, gpu_uuid))
                cleanup_gpu_uuids = [gpu_uuid for _gpu_id, gpu_uuid in cleanup_targets]
                try:
                    # The helper stops only a worker it recorded for these
                    # UUIDs, and answers "stopped" when there is none, so a
                    # foreign process on the card is never touched.
                    cleaned = await adapter.set_enabled(endpoint, False, cleanup_gpu_uuids)
                    result_by_gpu_uuid(cleaned, cleanup_gpu_uuids, enabled=False)
                except Exception:
                    # Keep the mark; the next collection tries again. Other
                    # cards on this endpoint still get their own work below.
                    logger.warning(
                        "keepalive cleanup still pending for %s",
                        endpoint_id,
                        exc_info=True,
                    )
                else:
                    with contextlib.suppress(BrokerError):
                        await collect_keepalive_endpoint(endpoint)
                    await service.in_domain(
                        service.finish_keepalive_cleanup,
                        actor,
                        endpoint_id,
                        [gpu_id for gpu_id, _gpu_uuid in cleanup_targets],
                    )

            if starts:
                start_targets: list[tuple[str, str]] = []
                for transition in starts:
                    gpu_id = transition.get("gpu_id")
                    gpu_uuid = transition.get("gpu_uuid")
                    if not isinstance(gpu_id, str) or not isinstance(gpu_uuid, str):
                        raise BrokerError(
                            "keepalive_transition_plan_invalid",
                            "endpoint keepalive start target is invalid",
                            status_code=503,
                        )
                    start_targets.append((gpu_id, gpu_uuid))
                gpu_uuids = [gpu_uuid for _gpu_id, gpu_uuid in start_targets]

                async def cleanup_failed_start(code: str, *, cleanup_remote: bool = True) -> None:
                    cleanup_unfinished = False
                    if cleanup_remote:
                        try:
                            cleanup = await adapter.set_enabled(endpoint, False, gpu_uuids)
                            result_by_gpu_uuid(cleanup, gpu_uuids, enabled=False)
                        except Exception:
                            # The start may have left a worker that no lease
                            # will ever point at; remember to stop it later.
                            code = "keepalive_cleanup_failed"
                            cleanup_unfinished = True
                    try:
                        await collect_keepalive_endpoint(endpoint)
                    except BrokerError:
                        if code != "keepalive_cleanup_failed":
                            code = "keepalive_observation_failed"
                    await service.in_domain(
                        service.set_keepalive_error,
                        endpoint_id,
                        [gpu_id for gpu_id, _gpu_uuid in start_targets],
                        _public_error_message(
                            BrokerError(code, "keepalive start failed", status_code=503)
                        ),
                        cleanup_pending=cleanup_unfinished,
                    )
                    raise BrokerError(
                        code,
                        "空闲占卡未能启动，将在下一次采集后重试。",
                        status_code=503,
                        details={"failed_gpu_ids": [gpu_id for gpu_id, _gpu_uuid in start_targets]},
                    )

                try:
                    adapter_result = await adapter.set_enabled(endpoint, True, gpu_uuids)
                    result_by_gpu_uuid(adapter_result, gpu_uuids, enabled=True)
                except AdapterCommandError as exc:
                    await cleanup_failed_start(
                        _keepalive_adapter_failure_code(exc), cleanup_remote=exc.uncertain
                    )
                except BrokerError as exc:
                    await cleanup_failed_start(exc.code)
                except Exception:
                    await cleanup_failed_start("keepalive_adapter_failed")

                try:
                    # The helper attests its own sealed v3 state first; the
                    # following normal collection must independently observe
                    # the same PID/boot identity before the service persists
                    # it.  A process-only collector observation can therefore
                    # never re-adopt a foreign workload.
                    observation_not_before = utcnow()
                    attested = await adapter.attest_workers(endpoint, gpu_uuids)
                    identities_by_uuid = attested_worker_identities_by_gpu_uuid(attested, gpu_uuids)
                    await collect_keepalive_endpoint(endpoint)
                    confirmed_worker_identities = {
                        gpu_id: identities_by_uuid[gpu_uuid] for gpu_id, gpu_uuid in start_targets
                    }
                    await service.in_domain(
                        service.confirm_keepalive_workers,
                        actor,
                        endpoint_id,
                        [gpu_id for gpu_id, _gpu_uuid in start_targets],
                        confirmed_worker_identities=confirmed_worker_identities,
                        observation_not_before=observation_not_before,
                        idempotency_key=f"{idempotency_key}:activate-batch",
                    )
                except AdapterCommandError as exc:
                    await cleanup_failed_start(_keepalive_adapter_failure_code(exc))
                except BrokerError as exc:
                    await cleanup_failed_start(exc.code)
                except Exception:
                    await cleanup_failed_start("keepalive_activation_failed")
            if recovers:
                recover_targets: list[tuple[str, str]] = []
                for transition in recovers:
                    gpu_id = transition.get("gpu_id")
                    gpu_uuid = transition.get("gpu_uuid")
                    if not isinstance(gpu_id, str) or not isinstance(gpu_uuid, str):
                        raise BrokerError(
                            "keepalive_transition_plan_invalid",
                            "endpoint keepalive recovery target is invalid",
                            status_code=503,
                        )
                    recover_targets.append((gpu_id, gpu_uuid))
                recover_gpu_uuids = [gpu_uuid for _gpu_id, gpu_uuid in recover_targets]
                try:
                    # Recovery has no mutation: it accepts an existing worker
                    # only when a sealed helper proof and a *new* normal
                    # observation agree.  A mismatch stays fail-closed.
                    observation_not_before = utcnow()
                    attested = await adapter.attest_workers(endpoint, recover_gpu_uuids)
                    identities_by_uuid = attested_worker_identities_by_gpu_uuid(
                        attested, recover_gpu_uuids
                    )
                    await collect_keepalive_endpoint(endpoint)
                    await service.in_domain(
                        service.confirm_keepalive_workers,
                        actor,
                        endpoint_id,
                        [gpu_id for gpu_id, _gpu_uuid in recover_targets],
                        confirmed_worker_identities={
                            gpu_id: identities_by_uuid[gpu_uuid]
                            for gpu_id, gpu_uuid in recover_targets
                        },
                        observation_not_before=observation_not_before,
                        idempotency_key=f"{idempotency_key}:recover-batch",
                    )
                except AdapterCommandError as exc:
                    raise BrokerError(
                        _keepalive_adapter_failure_code(exc),
                        "空闲占卡身份校验失败，将在下一次采集后重试。",
                        status_code=503,
                    ) from None
                except BrokerError:
                    raise
                except Exception:
                    raise BrokerError(
                        "keepalive_attestation_invalid",
                        "空闲占卡身份校验失败，将在下一次采集后重试。",
                        status_code=503,
                    ) from None
            if stops:
                prepared_stops: list[tuple[dict[str, Any], str]] = []
                stop_failures: list[dict[str, str]] = []
                for transition in stops:
                    lease_id = transition.get("lease_id")
                    gpu_uuid = transition.get("gpu_uuid")
                    if not isinstance(lease_id, str) or not isinstance(gpu_uuid, str):
                        raise BrokerError(
                            "keepalive_transition_plan_invalid",
                            "endpoint keepalive stop target is invalid",
                            status_code=503,
                        )
                    # Resolve the lease through the service before remote I/O;
                    # a stale plan must never ask the helper to stop a GPU.
                    try:
                        pending = await service.in_domain(
                            service.prepare_keepalive_stop,
                            actor,
                            endpoint_id,
                            transition.get("gpu_id"),
                        )
                        resolved_lease_id = pending.get("keepalive", {}).get("lease_id")
                        if resolved_lease_id != lease_id:
                            raise BrokerError(
                                "keepalive_transition_plan_invalid",
                                "endpoint keepalive stop reservation changed before execution",
                                status_code=409,
                            )
                    except BrokerError as exc:
                        stop_failures.append(
                            {"gpu_id": str(transition.get("gpu_id")), "code": exc.code}
                        )
                        continue
                    prepared_stops.append((transition, lease_id))
                for transition, lease_id in prepared_stops:
                    gpu_id = transition["gpu_id"]
                    gpu_uuid = transition["gpu_uuid"]
                    try:
                        # Stop is deliberately one GPU at a time.  The remote
                        # helper mutates each GPU before it reports a later
                        # failure, so a batch response cannot safely describe
                        # which local leases were actually released.
                        adapter_result = await adapter.set_enabled(endpoint, False, [gpu_uuid])
                        result_by_gpu_uuid(adapter_result, [gpu_uuid], enabled=False)
                    except AdapterCommandError as exc:
                        adapter_code = _keepalive_adapter_failure_code(exc)
                    except BrokerError as exc:
                        adapter_code = exc.code
                    except Exception:
                        adapter_code = "keepalive_adapter_failed"
                    else:
                        adapter_code = ""

                    # Even an adapter exception can mean that the helper
                    # stopped this GPU before failing on a later target.  A
                    # fresh observation is therefore mandatory on both the
                    # success and error paths; finalize only if it proves the
                    # target empty.
                    try:
                        observation_not_before = utcnow()
                        await collect_keepalive_endpoint(endpoint)
                        await service.in_domain(
                            service.finalize_keepalive_stop,
                            actor,
                            endpoint_id,
                            lease_id,
                            observation_not_before=observation_not_before,
                            idempotency_key=f"{idempotency_key}:stop:{gpu_id}",
                        )
                    except BrokerError as exc:
                        stop_failures.append(
                            {
                                "gpu_id": gpu_id,
                                "code": exc.code if adapter_code == "" else adapter_code,
                            }
                        )

                if stop_failures:
                    # A preflight failure stops before any mutation, so when
                    # every card failed the same way it is the whole answer,
                    # not a partial stop the caller must clean up after.
                    failed_gpu_ids = [item["gpu_id"] for item in stop_failures]
                    failure_codes = {item["code"] for item in stop_failures}
                    if failure_codes == {"keepalive_helper_unreachable"}:
                        raise BrokerError(
                            "keepalive_helper_unreachable",
                            "暂时连不上这台服务器的占卡 helper，没有改动任何占卡，稍后重试。",
                            status_code=503,
                            details=_keepalive_failure_details(
                                "keepalive_helper_unreachable", {"failed_gpu_ids": failed_gpu_ids}
                            ),
                        )
                    if failure_codes == {"keepalive_helper_incompatible"}:
                        raise BrokerError(
                            "keepalive_helper_incompatible",
                            "占卡 helper 版本或能力不匹配，请先完成该服务器的 helper 升级。",
                            status_code=503,
                            details={"failed_gpu_ids": failed_gpu_ids},
                        )
                    raise BrokerError(
                        "keepalive_partial_stop",
                        "已逐卡结束占卡；仍有 GPU 未能确认释放，请确认这些 GPU 上没有运行中的进程后再清理。",
                        status_code=409,
                        details={"failed_gpu_ids": [item["gpu_id"] for item in stop_failures]},
                    )

    async def reclaim_keepalive_for_claim(
        actor: ActorContext,
        request_data_provider: Callable[[], RequestCreate],
        claim: Callable[[], Awaitable[dict[str, Any]]],
        *,
        idempotency_key: str | None,
        locked_endpoint_ids: set[str] | None = None,
    ) -> dict[str, Any] | None:
        """Make only a fully matching, verified keeper placement claimable.

        This is not generic preemption: the service's regular allocator first
        computes one complete placement made solely from ACTIVE per-GPU
        keepalive leases.  The API then stops exactly that physical set,
        verifies it empty, and runs the ordinary immediate claim. Any partial
        match, legacy worker, foreign process, or remote uncertainty leaves
        the claim blocked rather than broadening the set.
        """

        async def execute_locked() -> dict[str, Any] | None:
            request_data = request_data_provider()
            plan = await service.in_domain(service.plan_keepalive_reclaim, request_data)
            transitions = plan.get("transitions")
            if (
                plan.get("complete") is not True
                or not isinstance(transitions, list)
                or not transitions
            ):
                return None
            targets: list[dict[str, str]] = []
            for transition in transitions:
                if not isinstance(transition, dict) or transition.get("action") != "reclaim":
                    return None
                endpoint_id = transition.get("endpoint_id")
                gpu_id = transition.get("gpu_id")
                gpu_uuid = transition.get("gpu_uuid")
                lease_id = transition.get("lease_id")
                if not all(
                    isinstance(value, str) and value
                    for value in (endpoint_id, gpu_id, gpu_uuid, lease_id)
                ):
                    return None
                targets.append(
                    {
                        "endpoint_id": endpoint_id,
                        "gpu_id": gpu_id,
                        "gpu_uuid": gpu_uuid,
                        "lease_id": lease_id,
                    }
                )
            if len({target["gpu_id"] for target in targets}) != len(targets):
                return None
            by_endpoint: dict[str, list[dict[str, str]]] = defaultdict(list)
            for target in targets:
                by_endpoint[target["endpoint_id"]].append(target)
            for endpoint_id, endpoint_targets in by_endpoint.items():
                endpoint = await service.in_domain(service.collector_endpoint, endpoint_id)
                adapter_id = endpoint.keepalive_adapter_id
                if adapter_id is None:
                    return None
                try:
                    adapter = keepalive_adapter_resolver(adapter_id)
                except (KeyError, ValueError):
                    return None
                prepared: list[dict[str, str]] = []
                for target in endpoint_targets:
                    pending = await service.in_domain(
                        service.prepare_keepalive_stop,
                        actor,
                        endpoint_id,
                        target["gpu_id"],
                    )
                    observed_lease_id = pending.get("keepalive", {}).get("lease_id")
                    if observed_lease_id != target["lease_id"]:
                        return None
                    prepared.append(target)
                gpu_uuids = [target["gpu_uuid"] for target in prepared]
                adapter_code: str | None = None
                # One helper call covers every target, so a failure cannot be
                # attributed to one card.  Report the whole targeted set rather
                # than naming an arbitrary member of it.
                targeted_gpu_ids = [target["gpu_id"] for target in prepared]
                try:
                    # One helper call can stop every target on this host. The
                    # remote helper may mutate then fail; observation after
                    # this call is what proves each GPU empty.
                    adapter_result = await adapter.set_enabled(endpoint, False, gpu_uuids)
                    result_by_gpu_uuid(adapter_result, gpu_uuids, enabled=False)
                except AdapterCommandError as exc:
                    adapter_code = _keepalive_adapter_failure_code(exc)
                except BrokerError as exc:
                    adapter_code = exc.code
                except Exception:
                    adapter_code = "keepalive_adapter_failed"
                # After the stop has been issued, before this collection.
                # finalize_keepalive_stop requires a snapshot newer than the stop.
                observation_not_before = utcnow()
                try:
                    await collect_keepalive_endpoint(endpoint)
                except BrokerError as exc:
                    raise BrokerError(
                        adapter_code or exc.code,
                        "占卡 GPU 未能确认释放，本次没有分配任务。",
                        status_code=503,
                        details=_keepalive_failure_details(
                            adapter_code, {"failed_gpu_ids": targeted_gpu_ids}
                        ),
                    ) from None
                for target in prepared:
                    try:
                        await service.in_domain(
                            service.finalize_keepalive_stop,
                            actor,
                            endpoint_id,
                            target["lease_id"],
                            observation_not_before=observation_not_before,
                            idempotency_key=(
                                f"{idempotency_key}:reclaim:{target['gpu_id']}"
                                if idempotency_key is not None
                                else None
                            ),
                        )
                    except BrokerError as exc:
                        raise BrokerError(
                            adapter_code or exc.code,
                            "占卡 GPU 未能确认释放，本次没有分配任务。",
                            status_code=503,
                            details=_keepalive_failure_details(
                                adapter_code, {"gpu_id": target["gpu_id"]}
                            ),
                        ) from None
                if adapter_code is not None:
                    raise BrokerError(
                        adapter_code,
                        "占卡程序停止失败，本次没有分配任务。",
                        status_code=503,
                        details=_keepalive_failure_details(
                            adapter_code, {"failed_gpu_ids": targeted_gpu_ids}
                        ),
                    )
            # Keep the endpoint locks through the ordinary claim.
            # Otherwise collector reconciliation could observe the fresh
            # empty GPU and restart its keeper in the gap.
            return await claim()

        if locked_endpoint_ids is not None:
            return await execute_locked()
        endpoint_ids = claim_candidate_endpoint_ids(
            request_data_provider(),
            await service.in_domain(service.collector_endpoints),
        )
        async with keepalive_endpoint_locks(endpoint_ids):
            return await execute_locked()

    async def claim_request_now(
        actor: ActorContext,
        request_data: RequestCreate,
        *,
        idempotency_key: str | None,
        persistent_lease: bool = False,
    ) -> dict[str, Any]:
        """Claim through the one shared per-GPU occupancy handoff."""

        endpoint_ids = claim_candidate_endpoint_ids(
            request_data,
            await service.in_domain(service.collector_endpoints),
        )
        # A keeper start and an ordinary claim must not race between remote
        # start and ownership persistence. Keep this lock through a possible
        # exact keeper handoff and the ordinary claim. The race is per
        # endpoint, so only hosts this request could select are locked.
        async with keepalive_endpoint_locks(endpoint_ids):
            try:
                return await service.in_domain(
                    service.create_request,
                    actor,
                    request_data,
                    idempotency_key=idempotency_key,
                    persistent_lease=persistent_lease,
                )
            except BrokerError as exc:
                if exc.code != "no_capacity":
                    raise
                claimed = await reclaim_keepalive_for_claim(
                    actor,
                    lambda: request_data,
                    functools.partial(
                        service.in_domain,
                        service.create_request,
                        actor,
                        request_data,
                        idempotency_key=idempotency_key,
                        persistent_lease=persistent_lease,
                    ),
                    idempotency_key=idempotency_key,
                    locked_endpoint_ids=endpoint_ids,
                )
                if claimed is not None:
                    return claimed
                claimed = await service.claim_provider(
                    actor,
                    request_data,
                    idempotency_key=idempotency_key,
                    persistent_lease=persistent_lease,
                )
                if claimed is None:
                    raise exc
                return claimed

    # Reconcile tasks outlive the collection cycle that spawned them, so the
    # identity they run under is bound once instead of per cycle.
    collector_state: dict[str, float] = {"next_prune_at": 0.0}

    collector_system_actor = ActorContext(
        id=SYSTEM_ACTOR_ID,
        role="admin",
        project_ids=frozenset(),
    )

    # Throttle repeated identical keepalive reconcile failures per endpoint so
    # a broken helper does not flood daemon.log every collection cycle while
    # still preserving the first diagnostic and any change in cause.
    reconcile_failure_log: dict[str, tuple[str, float]] = {}

    async def reconcile_collected(endpoint: Any, result: dict[str, Any]) -> None:
        # An explicit action or the previous collection cycle may still be
        # coordinating this endpoint. Do not queue a duplicate; the next
        # ordinary collection will see it.
        if keepalive_reconcile_lock(endpoint.id).locked():
            return
        revision = result.get("snapshot_revision")
        key_suffix = revision if isinstance(revision, int) else int(time.time())
        try:
            await reconcile_endpoint_keepalive(
                collector_system_actor,
                endpoint.id,
                idempotency_key=f"keepalive-reconcile:{endpoint.id}:{key_suffix}",
            )
        except BrokerError as exc:
            cause = str(exc.__context__) if exc.__context__ is not None else exc.message
            signature = f"{exc.code}:{cause}"
            now_mono = time.monotonic()
            previous = reconcile_failure_log.get(endpoint.id)
            if previous is None or previous[0] != signature or now_mono - previous[1] >= 300.0:
                logger.warning(
                    "keepalive reconcile failed for %s (%s): %s",
                    endpoint.id,
                    exc.code,
                    cause,
                )
                reconcile_failure_log[endpoint.id] = (signature, now_mono)
        except Exception:
            # The next collection tries again; say so rather than fail in silence.
            logger.exception("keepalive reconcile failed for %s", endpoint.id)
        else:
            reconcile_failure_log.pop(endpoint.id, None)

    async def observe_endpoint_forever(endpoint: Any) -> None:
        """One endpoint's own probe loop. Nothing here is shared with another.

        The phase is derived from the endpoint id so the hosts spread out over
        the interval deterministically, and the small jitter keeps them from
        re-converging after they were all held up by the same stall. Correlated
        probes were what turned any local hiccup into "every server is down".
        """

        interval = service.collector_interval_seconds()
        phase = interval * (
            int.from_bytes(hashlib.sha256(endpoint.id.encode()).digest()[:4], "big") % 1000
        ) / 1000
        await asyncio.sleep(phase)
        failing_since: float | None = None
        while True:
            result = await shared_collector.observe_and_ingest(service, endpoint)
            failed = not isinstance(result, dict) or "error" in result
            failing_since = (failing_since or time.monotonic()) if failed else None
            if not failed:
                # A reconcile outlives the probe that noticed it needed doing.
                # Awaited inline, a shutdown that cancels this probe loop would
                # cancel a helper start already in flight, leaving a worker
                # holding a GPU with nothing in the ledger pointing at it.
                # Shutdown waits on this set instead.
                task = asyncio.create_task(
                    reconcile_collected(endpoint, result),
                    name=f"serverpilot-keepalive-{endpoint.id}",
                )
                keepalive_reconcile_tasks.add(task)
                task.add_done_callback(keepalive_reconcile_tasks.discard)
            interval = service.collector_interval_seconds()
            await asyncio.sleep(probe_delay(
                interval, None if failing_since is None else time.monotonic() - failing_since,
            ))

    async def collector_supervisor() -> None:
        """Keep one probe task alive per endpoint, and prune the retired ones.

        Each endpoint's own task paces itself (``probe_delay``): a briefly
        failing host is retried at the normal interval, since there is no shared
        cycle for it to hold up, and only one failing for half an hour is asked
        less often.
        """

        tasks: dict[str, asyncio.Task[None]] = {}
        try:
            while True:
                try:
                    endpoints = await service.in_domain(service.collector_endpoints)
                except Exception:
                    logger.exception("could not list endpoints to collect")
                    endpoints = []
                current = {endpoint.id for endpoint in endpoints}
                for endpoint in endpoints:
                    task = tasks.get(endpoint.id)
                    if task is None or task.done():
                        tasks[endpoint.id] = asyncio.create_task(
                            observe_endpoint_forever(endpoint),
                            name=f"serverpilot-observe-{endpoint.id}",
                        )
                for endpoint_id in [key for key in tasks if key not in current]:
                    tasks.pop(endpoint_id).cancel()
                if time.monotonic() >= collector_state["next_prune_at"]:
                    try:
                        await service.in_domain(service.prune_expired)
                    except Exception:
                        logger.exception("pruning expired records failed")
                    collector_state["next_prune_at"] = time.monotonic() + 3600
                await asyncio.sleep(COLLECTOR_SUPERVISOR_INTERVAL_SECONDS)
        finally:
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)

    async def connection_supervisor() -> None:
        while True:
            try:
                await service.maintain_connections()
            except Exception:
                logging.getLogger(__name__).exception("connection state maintenance failed")
            await asyncio.sleep(COLLECTOR_SUPERVISOR_INTERVAL_SECONDS)

    # ---- the job queue ---------------------------------------------------------
    #
    # The only place ServerPilot starts and stops a workload: a command handed
    # to its queue. Each pass first reads back the jobs already started, so
    # the cards of one that ended are free for the next, then starts the jobs
    # whose turn has come through the same claim an agent makes.

    sleep_guard = SleepGuard()

    async def finish_job(job_id: str, state: str, *, reason: str, exit_code: int | None = None) -> None:
        await service.in_domain(service.finish_job, job_id, state, reason=reason, exit_code=exit_code)

    async def settle_job(endpoint: Any, flight: dict[str, Any], seen: job_runner.Observed) -> None:
        job_id = flight["job_id"]
        stopping = flight["state"] == "stopping"
        ended_by_itself = "cancelled" if stopping else "lost"
        if seen.boot_id != flight["boot_id"]:
            await finish_job(job_id, ended_by_itself, reason="the server restarted while it ran")
            return
        sighting = seen.jobs.get(flight["run_id"])
        if sighting is None:
            return
        if sighting.kind == "exit":
            code = sighting.value
            state = "cancelled" if stopping else "succeeded" if code == 0 else "failed"
            await finish_job(job_id, state, reason=f"exited with code {code}", exit_code=code)
            return
        same = sighting.kind == "alive" and flight["start_ticks"] in (None, sighting.value)
        if not same:
            await finish_job(job_id, ended_by_itself, reason="its process ended without leaving an exit code")
            return
        if stopping:
            await job_runner.stop(
                app.state.job_command_runner, endpoint, pid=flight["pid"],
                boot_id=flight["boot_id"], start_ticks=flight["start_ticks"],
            )
            await finish_job(job_id, "cancelled", reason="stopped on request")

    async def adopt_job(flight: dict[str, Any]) -> None:
        """A job whose cards were claimed but whose start was never heard back.

        Only a pass of this loop launches, so the daemon stopped mid-start.
        What the launch left on the server says which: a PID means it runs
        and is taken back; nothing means it never started and goes back in line.
        """

        try:
            endpoint = await service.in_domain(service.collector_endpoint, flight["server_id"])
            launched = await job_runner.recover(app.state.job_command_runner, endpoint, flight["run_id"])
        except Exception:
            logger.warning("could not check a starting job on %s", flight["server_id"], exc_info=True)
            return
        if launched is None:
            await service.in_domain(service.requeue_unstarted, flight["job_id"])
            return
        await service.in_domain(
            service.job_launched, flight["job_id"], pid=launched.pid, boot_id=launched.boot_id,
            start_ticks=launched.start_ticks, log_path=launched.log_path,
        )

    async def watch_jobs() -> None:
        by_server: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for flight in await service.in_domain(service.jobs_in_flight):
            if flight["pid"] is None:
                await adopt_job(flight)
                continue
            by_server[flight["server_id"]].append(flight)
        for server_id, flights in by_server.items():
            try:
                endpoint = await service.in_domain(service.collector_endpoint, server_id)
                seen = await job_runner.observe(
                    app.state.job_command_runner, endpoint,
                    [(flight["run_id"], flight["pid"]) for flight in flights],
                )
            except Exception:
                # An unreachable server says nothing about its jobs; ask again next pass.
                logger.warning("could not check queued jobs on %s", server_id, exc_info=True)
                continue
            for flight in flights:
                await settle_job(endpoint, flight, seen)

    async def start_jobs() -> None:
        for start in await service.in_domain(service.jobs_to_start):
            job_id = start["job_id"]
            constraints: dict[str, Any] = {
                "gpu_count": start["gpu_count"], "same_host": True, "endpoint_ids": [start["server_id"]],
            }
            if start["server_group_id"] is not None:
                constraints["server_group_ids"] = [start["server_group_id"]]
            request = RequestCreate(
                project_id=start["project_id"], task_ref=start["task"],
                purpose=f"queued job {start['task']}"[:1000],
                duration_seconds=start["duration_seconds"] or UNDECLARED_DURATION_SECONDS,
                constraints=constraints,
            )
            try:
                claimed = await claim_request_now(
                    start["actor"], request, idempotency_key=None, persistent_lease=True,
                )
            except BrokerError as exc:
                if exc.code in RETRYABLE_JOB_CLAIM_CODES:
                    continue
                await finish_job(job_id, "failed", reason=f"its cards could not be claimed: {exc}")
                continue
            launch = await service.in_domain(service.begin_job, job_id, claimed["lease"]["id"])
            if launch is None:
                # Cancelled between the plan and the claim.
                await service.in_domain(
                    service.release_lease, start["actor"], claimed["lease"]["id"],
                    reason="workload_abandoned", idempotency_key=None,
                )
                continue
            try:
                endpoint = await service.in_domain(service.collector_endpoint, launch["endpoint_id"])
                launched = await job_runner.launch(app.state.job_command_runner, endpoint, **launch["launch"])
            except Exception as exc:
                logger.warning("could not start queued job %s", job_id, exc_info=True)
                await finish_job(job_id, "failed", reason=f"it could not be started: {exc}")
                continue
            await service.in_domain(
                service.job_launched, job_id, pid=launched.pid, boot_id=launched.boot_id,
                start_ticks=launched.start_ticks, log_path=launched.log_path,
            )

    async def dispatch_jobs() -> None:
        await watch_jobs()
        await service.in_domain(service.settle_queue)
        await start_jobs()

    async def job_supervisor() -> None:
        try:
            while True:
                try:
                    await dispatch_jobs()
                    sleep_guard.hold(await service.in_domain(service.queue_is_active))
                except Exception:
                    logger.exception("job queue pass failed")
                await asyncio.sleep(JOB_DISPATCH_INTERVAL_SECONDS)
        finally:
            sleep_guard.hold(False)

    @contextlib.asynccontextmanager
    async def lifespan(application: FastAPI):
        task = None
        if inventory.collector.enabled:
            # A socket left behind by a killed daemon makes ControlMaster=auto
            # refuse to multiplex for as long as the file exists, which would
            # silently put every probe back on a full handshake.
            with contextlib.suppress(OSError):
                clear_control_sockets(shared_collector.control_dir)
            task = asyncio.create_task(collector_supervisor(), name="serverpilot-collector")
        application.state.collector_task = task
        connection_task = asyncio.create_task(connection_supervisor(), name="serverpilot-connections")
        # Without collection there are no free cards to start anything on.
        job_task = (
            asyncio.create_task(job_supervisor(), name="serverpilot-jobs")
            if inventory.collector.enabled else None
        )
        try:
            yield
        finally:
            if job_task is not None:
                job_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await job_task
            connection_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await connection_task
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            reconcile_tasks = tuple(keepalive_reconcile_tasks)
            if reconcile_tasks:
                await asyncio.gather(*reconcile_tasks, return_exceptions=True)
            service.shutdown()

    app = FastAPI(title="ServerPilot", version=__version__, lifespan=lifespan)
    app.state.service = service

    async def run_job_command(endpoint: Any, command: str) -> Any:
        return await job_runner.sealed_runner(shared_collector.control_dir)(endpoint, command)

    app.state.job_command_runner = run_job_command
    app.state.dispatch_jobs = dispatch_jobs
    app.state.settings = settings
    # A narrow integration hook for the collector/recovery path.  It accepts
    # an endpoint only; callers cannot inject a remote target or worker
    # identity, and all execution stays behind the service transition plan.
    app.state.reconcile_endpoint_keepalive = reconcile_endpoint_keepalive
    limiter = RateLimiter(settings.rate_limit_per_minute)
    app.add_middleware(
        RequestBodyLimitMiddleware,
        max_bytes=settings.request_body_limit_bytes,
    )

    @app.exception_handler(BrokerError)
    async def broker_error_handler(_request: Request, exc: BrokerError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "schema_version": SCHEMA_VERSION,
                "error": {
                    "code": exc.code,
                    "message": _public_error_message(exc),
                    "details": exc.details,
                },
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "schema_version": SCHEMA_VERSION,
                "error": {
                    "code": "validation_error",
                    "message": "请求内容不完整或格式不正确。",
                    "details": jsonable_encoder(exc.errors()),
                },
            },
        )

    def api_actor(request: Request) -> ActorContext:
        actor = service.local_actor(request.headers.get("x-serverpilot-actor", "agent"))
        limiter.check(actor.id)
        client_version = request.headers.get("x-serverpilot-mcp-version")
        if client_version is not None and client_version != __version__:
            # The startup check cannot reach a client that outlived an upgrade.
            raise BrokerError(
                "restart_client",
                "MCP 客户端版本与控制面不一致，请重启客户端",
                status_code=426,
                details={"client_version": client_version, "server_version": __version__},
            )
        session_id = request.headers.get("x-serverpilot-session")
        if not session_id:
            return actor
        return dataclasses.replace(
            actor, session_id=session_id, session_project=service.session_project(session_id)
        )

    ApiActor = Annotated[ActorContext, Depends(api_actor)]

    # ---- health and REST read routes ------------------------------------------

    @app.get("/health/live")
    def health_live() -> dict[str, Any]:
        return {
            "status": "live",
            "schema_version": SCHEMA_VERSION,
            "version": __version__,
            "build_id": build_id,
            "capabilities": list(API_CAPABILITIES),
        }

    @app.get("/health/ready")
    def health_ready() -> JSONResponse:
        ready = service.database.ready()
        return JSONResponse(
            status_code=200 if ready else 503,
            content={
                "status": "ready" if ready else "not_ready",
                "database_ready": ready,
                "inventory_readable": settings.inventory_path.exists(),
                "single_writer": True,
                "daemon_instance_id": settings.daemon_instance_id,
                "process_id": os.getpid(),
                "build_id": build_id,
            },
        )

    @app.get("/api/v2/snapshot")
    def snapshot(
        actor: ApiActor,
        compact: bool = False,
        endpoint_id: str | None = None,
        state: str | None = None,
        only_available: bool = False,
    ) -> dict[str, Any]:
        return service.snapshot(
            actor,
            compact=compact,
            endpoint_id=endpoint_id,
            state=state,
            only_available=only_available,
        )

    @app.get("/api/v2/state", response_model=ControlPlaneSnapshot)
    def control_plane_state(
        actor: ApiActor,
    ) -> dict[str, Any]:
        return service.control_plane_state(actor)

    @app.get("/api/v2/observation-profiles")
    def observation_profiles(actor: ApiActor) -> dict[str, Any]:
        from serverpilot.plugins import list_observation_profiles

        _ = actor
        return {"data": list_observation_profiles()}

    @app.get("/api/v2/mcp-entry")
    def mcp_entry(actor: ApiActor) -> dict[str, Any]:
        _ = actor
        return {"data": mcp_entry_status()}

    @app.get("/api/v2/endpoints")
    def endpoints(actor: ApiActor) -> dict[str, Any]:
        return service.list_endpoints(actor)

    @app.get("/api/v2/endpoints/{endpoint_id}/history")
    def endpoint_history(
        endpoint_id: str,
        actor: ApiActor,
        window_seconds: int = 3600,
        points: int = 120,
    ) -> dict[str, Any]:
        return service.endpoint_history(
            actor,
            endpoint_id,
            window_seconds=window_seconds,
            max_points=points,
        )

    @app.get("/api/v2/gpus")
    def gpus(
        actor: ApiActor,
        state: str | None = None,
        endpoint_id: str | None = None,
        only_available: bool = False,
        compact: bool = False,
    ) -> dict[str, Any]:
        return service.list_gpus(
            actor,
            state=state,
            endpoint_id=endpoint_id,
            only_available=only_available,
            compact=compact,
        )

    @app.get("/api/v2/leases")
    def leases(actor: ApiActor) -> dict[str, Any]:
        return service.list_leases(actor)


    @app.get("/api/v2/events")
    def events(actor: ApiActor, after_id: int = 0, limit: int = 200) -> dict[str, Any]:
        return service.list_events(actor, after_id=after_id, limit=limit)

    @app.get("/api/v2/settings/collector")
    def collector_settings(actor: ApiActor) -> dict[str, Any]:
        return service.collector_settings(actor)

    @app.get("/api/v2/doctor")
    def doctor(actor: ApiActor) -> dict[str, Any]:
        return service.doctor(actor)

    # ---- REST mutation routes --------------------------------------------------

    @app.patch("/api/v2/settings/collector")
    def update_collector_settings(
        settings_data: CollectorSettingsUpdate,
        actor: ApiActor,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        return service.update_collector_settings(
            actor,
            settings_data,
            idempotency_key=_idempotency_key(idempotency_key),
        )

    # ---- task sessions (v2) ------------------------------------------------------

    RELEASE_REASONS = {
        "completed": "workload_completed",
        "failed": "workload_failed",
        "abandoned": "workload_abandoned",
    }

    def explained_no_capacity(actor: ActorContext, exc: BrokerError, needed: int) -> BrokerError:
        details = {**(exc.details or {}), **service.explain_no_capacity(actor, needed, exc.details or {})}
        return BrokerError(exc.code, exc.message, status_code=exc.status_code, details=details)

    @app.post("/api/v2/sessions")
    def open_session(body: SessionOpen, actor: ApiActor) -> dict[str, Any]:
        return service.register_agent_session(
            actor, session_id=body.session_id, client=body.client,
            client_version=body.client_version, project_id=body.project,
        )

    @app.get("/api/v2/utilization-trends")
    def utilization_trends(actor: ApiActor) -> dict[str, Any]:
        return service.utilization_trends(actor)

    @app.get("/api/v2/pulse")
    def pulse() -> dict[str, Any]:
        return service.pulse()

    @app.get("/api/v2/capacity")
    def capacity(actor: ApiActor) -> dict[str, Any]:
        return {"groups": service.capacity_groups(actor)}

    async def change_cards(
        actor: ActorContext,
        lease_id: str,
        *,
        add_count: int = 0,
        server_id: str | None = None,
        server_group_id: str | None = None,
        remove_gpu_ids: list[str] | None = None,
        expected_epoch: int | None = None,
    ) -> dict[str, Any]:
        removals = remove_gpu_ids or []
        if not add_count:
            return await service.in_domain(
                service.resize_lease, actor, lease_id, add_request=None,
                remove_gpu_ids=removals, expected_epoch=expected_epoch,
            )
        request_data = await service.in_domain(
            service.resize_request_data, actor, lease_id, add_count=add_count,
            server_id=server_id, server_group_id=server_group_id,
        )
        endpoint_ids = claim_candidate_endpoint_ids(
            request_data, await service.in_domain(service.collector_endpoints)
        )
        resize = functools.partial(
            service.in_domain, service.resize_lease, actor, lease_id, add_request=request_data,
            remove_gpu_ids=removals, expected_epoch=expected_epoch,
        )
        # The same handoff a claim uses: a keeper must not start on a card in
        # the gap between stopping its neighbour and writing the new owner.
        async with keepalive_endpoint_locks(endpoint_ids):
            try:
                return await resize()
            except BrokerError as exc:
                if exc.code != "no_capacity":
                    raise
                resized = await reclaim_keepalive_for_claim(
                    actor, lambda: request_data, resize,
                    idempotency_key=None, locked_endpoint_ids=endpoint_ids,
                )
                if resized is not None:
                    return resized
                raise explained_no_capacity(actor, exc, add_count) from None

    async def redeclare_task(actor: ActorContext, body: ApplyBody, holding: dict[str, Any]) -> dict[str, Any]:
        """Apply for a task that already has cards: the answer depends on the count."""

        lease_id = holding["lease_id"]
        if not holding["mine"]:
            if not body.take_over:
                raise BrokerError(
                    "task_already_held", "这个任务已有租约", status_code=409,
                    details={"gpu_count": holding["gpu_count"], "held_by_you": False},
                )
            await service.in_domain(
                service.take_over_lease, actor, lease_id=lease_id, task=None,
                project_id=body.project, reason="session took over the task",
            )
        wanted = body.gpu_count - holding["gpu_count"]
        if wanted == 0:
            # Asking again for what it holds says the holder still wants it,
            # idle cards included.
            view = await service.in_domain(
                service.lease_view, actor, lease_id=lease_id, task=None,
                project_id=body.project, keep_idle=True, include_entry=True,
            )
            return {"lease": view["lease"], "existing": True}
        if not body.change:
            raise BrokerError(
                "task_already_held", "这个任务已有租约，卡数不同", status_code=409,
                details={"gpu_count": holding["gpu_count"], "held_by_you": True},
            )
        if wanted > 0:
            return await change_cards(
                actor, lease_id, add_count=wanted,
                server_id=body.server_id, server_group_id=body.server_group_id,
            )
        idle = await service.in_domain(service.idle_card_ids, lease_id)
        if len(idle) < -wanted:
            raise BrokerError(
                "card_in_use", "空闲的卡不够归还", status_code=409,
                details={"idle_cards": len(idle), "to_return": -wanted},
            )
        return await change_cards(actor, lease_id, remove_gpu_ids=idle[:-wanted])

    @app.post("/api/v2/leases")
    async def apply_lease(body: ApplyBody, actor: ApiActor) -> dict[str, Any]:
        """Declare what a task needs. The same call starts, repeats and changes it."""

        holding = await service.in_domain(service.task_holding, actor, body.project, body.task)
        if holding is not None:
            claimed = await redeclare_task(actor, body, holding)
        else:
            if body.take_over:
                # Taking over means continuing work that already holds cards.
                # Claiming fresh cards instead would hand the caller new cards
                # while the task it meant keeps its own.
                elsewhere = await service.in_domain(
                    service.task_held_elsewhere, body.project, body.task
                )
                if elsewhere is not None:
                    raise BrokerError(
                        "takeover_project_mismatch", "这个任务属于其他项目，不能接管",
                        status_code=409, details=elsewhere,
                    )
            constraints: dict[str, Any] = {"gpu_count": body.gpu_count, "same_host": True}
            if body.server_group_id is not None:
                constraints["server_group_ids"] = [body.server_group_id]
            if body.server_id is not None:
                constraints["endpoint_ids"] = [body.server_id]
            request_data = RequestCreate(
                project_id=body.project, task_ref=body.task, purpose=body.task,
                duration_seconds=body.duration_seconds or UNDECLARED_DURATION_SECONDS,
                constraints=constraints,
            )
            try:
                claimed = await claim_request_now(
                    actor, request_data, idempotency_key=None, persistent_lease=True
                )
            except BrokerError as exc:
                if exc.code != "no_capacity":
                    raise
                raise explained_no_capacity(actor, exc, body.gpu_count) from None
        # Only a quiet lease needs this, and a holder cannot pace itself
        # against a limit nobody told it. Keepalive servers also carry a strict
        # idle-reclaim cap that heartbeats cannot extend.
        response: dict[str, Any] = {
            **claimed,
            "heartbeat_within_seconds": service.inventory.idle_lease_reclaim_seconds,
        }
        lease_data = claimed.get("lease")
        if isinstance(lease_data, dict) and isinstance(lease_data.get("id"), str):
            strict_idle = await service.in_domain(
                service.lease_keepalive_idle_reclaim_seconds, lease_data["id"]
            )
            if strict_idle is not None:
                response["idle_reclaim_seconds"] = strict_idle
        return response

    @app.post("/api/v2/jobs")
    def submit_jobs(body: JobsBody, actor: ApiActor) -> dict[str, Any]:
        return service.submit_jobs(actor, project_id=body.project, jobs=body.jobs)

    @app.get("/api/v2/jobs")
    def list_jobs(actor: ApiActor, project: str | None = None) -> dict[str, Any]:
        return {"jobs": service.jobs(actor, project)}

    @app.post("/api/v2/jobs/cancel")
    def cancel_job(body: JobCancelBody, actor: ApiActor) -> dict[str, Any]:
        return {"job": service.cancel_job(actor, project_id=body.project, task=body.task)}

    @app.post("/api/v2/leases/heartbeat")
    def heartbeat(body: HeartbeatBody, actor: ApiActor) -> dict[str, Any]:
        return service.lease_view(
            actor, lease_id=body.lease_id, task=body.task, project_id=body.project,
            keep_idle=body.keep_idle, include_entry=body.include_entry,
        )

    @app.get("/api/v2/leases/mine")
    def my_leases(actor: ApiActor, project: str | None = None) -> dict[str, Any]:
        return service.agent_leases(actor, project)

    @app.post("/api/v2/leases/take-over")
    def take_over(body: TakeOverBody, actor: ApiActor) -> dict[str, Any]:
        return service.take_over_lease(
            actor, lease_id=body.lease_id, task=body.task, project_id=body.project,
            reason=body.reason, force=body.force,
        )

    @app.post("/api/v2/leases/{lease_id}/resize")
    async def resize_lease(lease_id: str, body: ResizeBody, actor: ApiActor) -> dict[str, Any]:
        return await change_cards(
            actor, lease_id, add_count=body.add_count, server_id=body.server_id,
            server_group_id=body.server_group_id, remove_gpu_ids=body.remove_gpu_ids,
            expected_epoch=body.expected_epoch,
        )

    @app.post("/api/v2/leases/{lease_id}/release")
    def release_v2(lease_id: str, body: ReleaseBody, actor: ApiActor) -> dict[str, Any]:
        return service.release_lease(
            actor, lease_id, reason=RELEASE_REASONS[body.outcome], idempotency_key=None
        )

    @app.post("/api/v2/claims")
    async def claim_now(
        request_data: RequestCreate,
        actor: ApiActor,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        """Create an immediate claim, reclaiming only its selected keepers once."""

        return await claim_request_now(
            actor,
            request_data,
            idempotency_key=_idempotency_key(idempotency_key),
        )

    @app.post("/api/v2/operator/leases/{lease_id}/release")
    async def operator_release_lease(
        request: Request,
        lease_id: str,
        body: dict[str, str],
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        """A person returning a task in the App, which ends it.

        The processes last seen on its cards are stopped first (process_stop
        says which ones and how), then the ledger lets the cards go whether or
        not every process could be stopped: a person asked for the cards back,
        and the answer names each process and what happened to it.
        """

        if request.headers.get("x-serverpilot-client") != "desktop-app":
            raise BrokerError(
                "operator_client_required",
                "human lease correction is only available to the local App",
                status_code=403,
            )
        label = request.headers.get("x-serverpilot-actor", "human").strip() or "human"
        local = await service.in_domain(service.local_actor, label)
        actor = ActorContext(id=local.id, role="operator", project_ids=local.project_ids)
        key = _idempotency_key(idempotency_key)
        targets = await service.in_domain(service.lease_process_targets, lease_id)
        run = sealed_runner(shared_collector.control_dir)
        stopped: list[dict[str, Any]] = []
        endpoints = []
        for server_id, target in targets.items():
            here = [item for item in target["processes"] if item["node_id"] == "self"]
            elsewhere = [item for item in target["processes"] if item["node_id"] != "self"]
            endpoint = await service.in_domain(service.collector_endpoint, server_id)
            endpoints.append(endpoint)
            outcomes = await stop_processes(
                endpoint,
                StopPlan(
                    seen=[
                        StopTarget(item["pid"], item["boot_id"], item["started_at"], item["executable"])
                        for item in here if item["named"]
                    ],
                    unseen=[(item["pid"], item["executable"]) for item in here if not item["named"]],
                    cards=[Card(card["index"], card["uuid"]) for card in target["cards"] if card["node_id"] == "self"],
                    task_age_seconds=target["task_age_seconds"],
                ),
                run=run,
            )
            # A cluster node's processes are its scheduler's to end.
            outcomes += [
                {"pid": item["pid"], "executable": item["executable"], "result": "skipped",
                 "detail": "集群节点上的进程由调度器管理"}
                for item in elsewhere
            ]
            stopped += [{**item, "server_id": server_id} for item in outcomes]
        if stopped:
            await service.in_domain(service.record_process_stop, actor, lease_id, stopped)
        released = await service.in_domain(
            service.release_lease,
            actor,
            lease_id,
            reason=body.get("reason", ""),
            idempotency_key=key,
            operator_override=True,
        )
        if endpoints:
            # So the App sees the cards free now, not at the next cycle.
            await shared_collector.collect_selected(service, endpoints)
        return {**released, "stopped_processes": stopped}

    async def apply_lease_gpu_reassignment(
        actor: ActorContext,
        lease_id: str,
        assignment: LeaseGPUAssignment,
        *,
        mutation_key: str,
        operator_override: bool,
    ) -> dict[str, Any]:
        endpoint_ids = {
            endpoint.id for endpoint in await service.in_domain(service.collector_endpoints)
        }
        async with keepalive_endpoint_locks(endpoint_ids):
            try:
                return await service.in_domain(
                    service.reassign_lease_gpus,
                    actor,
                    lease_id,
                    assignment.gpu_ids,
                    idempotency_key=mutation_key,
                    operator_override=operator_override,
                )
            except BrokerError as exc:
                if exc.code != "gpu_already_assigned":
                    raise
                reclaim_request = await service.in_domain(
                    service.keepalive_reclaim_request_for_reassignment,
                    actor,
                    lease_id,
                    assignment.gpu_ids,
                    operator_override=operator_override,
                )
                if reclaim_request is None:
                    raise exc
                reassigned = await reclaim_keepalive_for_claim(
                    actor,
                    lambda: reclaim_request,
                    functools.partial(
                        service.in_domain,
                        service.reassign_lease_gpus,
                        actor,
                        lease_id,
                        assignment.gpu_ids,
                        idempotency_key=mutation_key,
                        operator_override=operator_override,
                    ),
                    idempotency_key=mutation_key,
                    locked_endpoint_ids=endpoint_ids,
                )
                if reassigned is None:
                    raise exc
                return reassigned

    @app.patch("/api/v2/operator/leases/{lease_id}/gpus")
    async def operator_reassign_lease_gpus(
        request: Request,
        lease_id: str,
        assignment: LeaseGPUAssignment,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        """Human GPU reassignment correction surface for the loopback App."""

        if request.headers.get("x-serverpilot-client") != "desktop-app":
            raise BrokerError(
                "operator_client_required",
                "human lease correction is only available to the local App",
                status_code=403,
            )
        label = request.headers.get("x-serverpilot-actor", "human").strip() or "human"
        local = await service.in_domain(service.local_actor, label)
        actor = ActorContext(id=local.id, role="operator", project_ids=local.project_ids)
        return await apply_lease_gpu_reassignment(
            actor,
            lease_id,
            assignment,
            mutation_key=_idempotency_key(idempotency_key),
            operator_override=True,
        )

    @app.post("/api/v2/endpoints/{endpoint_id}/leases/{lease_id}/release-empty")
    @app.post("/api/v2/endpoints/{endpoint_id}/conflicted-leases/{lease_id}/release-empty")
    async def release_empty_conflicted_lease(
        endpoint_id: str,
        lease_id: str,
        actor: ApiActor,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        """Clear an empty workload/keepalive lease, on proof or on unreachability.

        The collection still runs first, and a host that answers must still
        show the cards empty. A failed collection is no longer refused here:
        that refusal is what made a withdrawn container unrecoverable, because
        the proof this path demands can only come from the machine that is
        gone. The domain decides on the recorded reachability instead, so a
        single flaky probe still cannot clear a lease on a live host.
        """

        mutation_key = _idempotency_key(idempotency_key)
        observation_not_before = utcnow()
        endpoint = await service.in_domain(service.collector_endpoint, endpoint_id)
        await shared_collector.collect_selected(service, [endpoint])
        return await service.in_domain(
            service.release_empty_conflicted_lease,
            actor,
            endpoint_id,
            lease_id,
            observation_not_before=observation_not_before,
            idempotency_key=mutation_key,
        )

    @app.post("/api/v2/endpoints")
    async def create_endpoint(
        endpoint_data: EndpointCreate,
        actor: ApiActor,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        """Register one endpoint, then observe it once and report the result.

        A host that is registered but has never answered is not a usable
        server, and nothing used to say so: the record appeared, the answer
        said created, and the failure surfaced minutes later as a red row in
        the app that the caller had already stopped looking at. The collection
        that would have run anyway is run here, so "registered" arrives as an
        observed fact instead of a promise.

        The endpoint is kept either way. It is the operator's record of a
        machine they mean to use, a host key or a port is theirs to fix, and
        the next cycle picks it up with no second registration.
        """

        created = await service.in_domain(
            service.create_endpoint,
            actor,
            endpoint_data,
            idempotency_key=_idempotency_key(idempotency_key),
        )
        endpoint = await service.in_domain(service.collector_endpoint, endpoint_data.id)
        await shared_collector.collect_selected(service, [endpoint])
        observation = await service.in_domain(service.endpoint_reachability, endpoint_data.id)
        return {**created, "observation": observation}

    @app.post("/api/v2/server-groups")
    def create_server_group(
        group_data: ServerGroupCreate,
        actor: ApiActor,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        return service.create_server_group(
            actor,
            group_data,
            idempotency_key=_idempotency_key(idempotency_key),
        )

    @app.patch("/api/v2/server-groups/{group_id}")
    def update_server_group(
        group_id: str,
        group_data: ServerGroupUpdate,
        actor: ApiActor,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        return service.update_server_group(
            actor,
            group_id,
            group_data,
            idempotency_key=_idempotency_key(idempotency_key),
        )

    @app.delete("/api/v2/server-groups/{group_id}")
    def delete_server_group(
        group_id: str,
        actor: ApiActor,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        return service.delete_server_group(
            actor,
            group_id,
            idempotency_key=_idempotency_key(idempotency_key),
        )

    @app.get("/api/v2/endpoints/{endpoint_id}/connection")
    def endpoint_connection(endpoint_id: str, actor: ApiActor) -> dict[str, Any]:
        return service.connection_status(actor, endpoint_id)

    @app.put("/api/v2/endpoints/{endpoint_id}/connection")
    async def update_endpoint_connection(
        endpoint_id: str, update: ProviderConnectionUpdate, actor: ApiActor,
    ) -> dict[str, Any]:
        return await service.set_connection(actor, endpoint_id, enabled=update.enabled)

    @app.patch("/api/v2/endpoints/{endpoint_id}")
    def update_endpoint(
        endpoint_id: str,
        endpoint_data: EndpointUpdate,
        actor: ApiActor,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        return service.update_endpoint(
            actor,
            endpoint_id,
            endpoint_data,
            idempotency_key=_idempotency_key(idempotency_key),
        )

    @app.delete("/api/v2/endpoints/{endpoint_id}")
    def delete_endpoint(
        endpoint_id: str,
        actor: ApiActor,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        return service.delete_endpoint(
            actor,
            endpoint_id,
            idempotency_key=_idempotency_key(idempotency_key),
        )

    @app.post("/api/v2/endpoints/{endpoint_id}/keepalive")
    async def set_endpoint_keepalive(
        endpoint_id: str,
        state: EndpointKeepaliveRequest,
        actor: ApiActor,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict[str, Any]:
        """Set endpoint desired policy, then reconcile independent GPU keepers.

        ``enabled`` is deliberately the only caller input.  It maps to the
        endpoint desired policy and never permits a client to name a worker,
        a GPU UUID, a PID, or arbitrary remote parameters.
        """

        mutation_key = _idempotency_key(idempotency_key)
        policy = "idle_keepalive" if state.enabled else "disabled"
        restart = await service.in_domain(
            service.set_keepalive_targets, actor, endpoint_id, state.targets
        )
        if restart and state.enabled:
            # A running worker keeps the targets it started with. Stop them
            # through the path that turns occupancy off, so each stop is
            # observed and its lease released, then the reconcile below starts
            # them again.
            await service.in_domain(
                service.configure_keepalive_policy, actor, endpoint_id, "disabled",
                idempotency_key=f"{mutation_key}:retarget",
            )
            await reconcile_endpoint_keepalive(
                actor, endpoint_id, idempotency_key=f"{mutation_key}:retarget"
            )
        configured = await service.in_domain(
            service.configure_keepalive_policy,
            actor,
            endpoint_id,
            policy,
            idempotency_key=mutation_key,
        )
        await reconcile_endpoint_keepalive(
            actor,
            endpoint_id,
            idempotency_key=mutation_key,
        )
        # Only this caller reads the aggregate. The collector reconciles after
        # every probe and used to compute it too, then throw it away -- about a
        # third of the domain thread's time, contending for the GIL with every
        # state read.
        reconciled = await service.in_domain(service.get_endpoint_keepalive_summary, endpoint_id)
        keepalive = reconciled.get("keepalive")
        if not isinstance(keepalive, dict):
            raise BrokerError(
                "keepalive_endpoint_observation_missing",
                "endpoint keepalive state could not be projected after reconciliation",
                status_code=503,
            )
        event_id = configured.get("event_id")
        revision = reconciled.get("snapshot_revision")
        return _public_keepalive_result(
            endpoint_id,
            keepalive,
            event_id=event_id if isinstance(event_id, int) else None,
            snapshot_revision=revision if isinstance(revision, int) else None,
        )

    return app


def _find_project_root() -> Path:
    """Find the source release root, falling back to packaged migrations."""

    configured = project_root_override()
    candidates = [configured] if configured is not None else []
    candidates.extend([Path.cwd(), *Path.cwd().parents])
    for candidate in candidates:
        if (candidate / "alembic.ini").is_file() and (
            candidate / "src" / "serverpilot" / "migrations"
        ).is_dir():
            return candidate
    return Path(__file__).resolve().parent
