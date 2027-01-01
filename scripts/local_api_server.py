"""Local FlashRush API harness.

Runs the real Lambda handlers behind a loopback-only HTTP server with Moto
emulating DynamoDB, SQS, and SNS inside this process. A background pipeline
thread emulates the managed event source mappings Moto does not provide:

* committed outbox inserts produce synthetic DynamoDB Streams ``INSERT``
  events delivered to the real ``outbox_publisher`` handler;
* messages the publisher sends to the mocked orders queue are received and
  delivered to the real ``process_order`` handler as SQS batch events;
* committed order status changes produce synthetic DynamoDB Streams
  ``INSERT``/``MODIFY``/``REMOVE`` events delivered to the real ``notify``
  handler.

Moto's stream buffer records writes that a later-canceled transaction rolled
back, so events are synthesized from committed backend operations instead of
being read back from Moto's stream API. Moto's in-process DynamoDB backend
also lacks transaction isolation: concurrent ``transact_write_items`` calls
can lose updates. The harness serializes calls into Moto's backends with a
shared re-entrant lock so handlers still run concurrently while each mocked
AWS operation is atomic. This is a local emulation detail, not FlashRush
application behavior.

The ``/_local/*`` routes are harness control endpoints only. They exist in
this process and are never part of the Terraform/API Gateway topology.
``/_local/faults`` can arm a loopback-only ``drop_order_response_after_commit``
fault: the real order handler commits normally, then the HTTP response is
dropped so a client observes an ambiguous transport failure and can retry the
same ``Idempotency-Key``.
"""
from __future__ import annotations

import argparse
import copy
import functools
import inspect
import json
import logging
import os
import re
import signal
import sys
import threading
import time
import uuid
from collections import deque
from datetime import UTC, datetime
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import boto3
from boto3.dynamodb.conditions import Attr
from moto import mock_aws
from moto.core.common_models import BaseModel
from moto.core.model_instances import reset_model_data
from moto.dynamodb.models import DynamoDBBackend
from moto.dynamodb.models.table import StreamShard
from moto.dynamodbstreams.models import DynamoDBStreamsBackend
from moto.sns.models import SNSBackend
from moto.sqs.models import SQSBackend

ROOT_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from common.auth import AuthenticationError, normalize_verified_subject  # noqa: E402
from common.schema import ValidationError  # noqa: E402
from handlers import (  # noqa: E402
    inventory,
    inventory_admin,
    notify,
    order_status,
    outbox_publisher,
    place_order,
    process_order,
)

logger = logging.getLogger("flashrush.local_harness")

DEFAULT_REGION = "us-east-1"
SERVICE_NAME = "flashrush-local-harness"
FAULT_MODE_DROP_ORDER_RESPONSE_AFTER_COMMIT = "drop_order_response_after_commit"
TERMINAL_STATUSES = frozenset(
    {"confirmed", "rejected_out_of_stock", "rejected_price_changed"}
)
VALID_ORDER_STATUSES = TERMINAL_STATUSES | {"queued"}
TERMINAL_FAILURE_STATUSES = frozenset(
    {"rejected_out_of_stock", "rejected_price_changed"}
)

DEFAULT_TABLE_NAMES = {
    "orders": "orders",
    "inventory": "inventory",
    "idempotency": "idempotency",
    "outbox": "outbox",
}
DEFAULT_QUEUE_NAMES = {
    "orders": "orders-queue",
    "orders_dlq": "orders-dlq",
    "outbox_dlq": "outbox-publisher-dlq",
    "notification_verification": "notification-verification-queue",
}
DEFAULT_TOPIC_NAME = "order-notifications"
LOCAL_BEARER_PREFIX = "Bearer local:"
LOCAL_RESOURCE_SERVER_IDENTIFIER = "flashrush-api"
LOCAL_AUTH_SCOPES = (
    f"{LOCAL_RESOURCE_SERVER_IDENTIFIER}/orders:write",
    f"{LOCAL_RESOURCE_SERVER_IDENTIFIER}/orders:read",
    f"{LOCAL_RESOURCE_SERVER_IDENTIFIER}/inventory:read",
)
LOCAL_ROUTE_SCOPES = {
    "POST /sales/{sale_id}/orders": f"{LOCAL_RESOURCE_SERVER_IDENTIFIER}/orders:write",
    "GET /orders/{order_id}": f"{LOCAL_RESOURCE_SERVER_IDENTIFIER}/orders:read",
    "GET /sales/{sale_id}/inventory": f"{LOCAL_RESOURCE_SERVER_IDENTIFIER}/inventory:read",
}

_KEY_SCHEMAS = {
    "orders": ("order_id",),
    "outbox": ("outbox_id",),
}

# ---------------------------------------------------------------------------
# Moto backend serialization + committed-write event capture
# ---------------------------------------------------------------------------

PIPELINE_THREAD_NAME = "flashrush-local-pipeline"


class _PriorityRLock:
    """Reentrant lock that lets the pipeline worker ahead of HTTP threads.

    All mocked AWS backend calls still execute one at a time. Without
    priority, aggressive status polling at high user counts can repeatedly
    reacquire the backend lock from under the single pipeline worker, starving
    async order processing until clients hit poll timeouts. Waiters are queued
    and woken one at a time (avoiding a thundering herd on every backend call);
    prioritization only changes local emulation scheduling, not real handler
    logic, validation, or emulated atomicity.
    """

    _event_factory = threading.Event

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._owner: int | None = None
        self._depth = 0
        self._priority_waiters: deque[tuple[int, threading.Event]] = deque()
        self._normal_waiters: deque[tuple[int, threading.Event]] = deque()

    def __enter__(self) -> _PriorityRLock:
        ident = threading.get_ident()
        with self._guard:
            if self._owner == ident:
                self._depth += 1
                return self
            if (
                self._owner is None
                and not self._priority_waiters
                and not self._normal_waiters
            ):
                self._owner = ident
                self._depth = 1
                return self
            event = self._event_factory()
            waiter = (ident, event)
            if threading.current_thread().name == PIPELINE_THREAD_NAME:
                self._priority_waiters.append(waiter)
            else:
                self._normal_waiters.append(waiter)
        try:
            event.wait()
        except BaseException:
            event_to_wake = None
            with self._guard:
                if not self._remove_waiter_locked(waiter) and self._owner == ident:
                    # Ownership was handed to this waiter just before the
                    # interruption; pass it on instead of stranding the lock.
                    event_to_wake = self._handoff_locked()
            if event_to_wake is not None:
                event_to_wake.set()
            raise
        return self

    def _remove_waiter_locked(self, waiter: tuple[int, threading.Event]) -> bool:
        for queue in (self._priority_waiters, self._normal_waiters):
            try:
                queue.remove(waiter)
                return True
            except ValueError:
                continue
        return False

    def _handoff_locked(self) -> threading.Event | None:
        if self._priority_waiters:
            next_ident, event = self._priority_waiters.popleft()
        elif self._normal_waiters:
            next_ident, event = self._normal_waiters.popleft()
        else:
            self._owner = None
            self._depth = 0
            return None
        self._owner = next_ident
        self._depth = 1
        return event

    def __exit__(self, exc_type, exc, tb) -> bool:
        ident = threading.get_ident()
        with self._guard:
            if self._owner != ident:
                raise RuntimeError("cannot release un-acquired backend lock")
            self._depth -= 1
            if self._depth > 0:
                return False
            event = self._handoff_locked()
        if event is not None:
            event.set()
        return False


_BACKEND_LOCK = _PriorityRLock()
# Admit a bounded number of HTTP request threads into handler execution at
# once. Client-side concurrency can be much higher, but running 100+ Python
# request threads alongside the single pipeline thread on one GIL causes
# severe context-switch contention and starves async order processing.
_HTTP_REQUEST_WORKERS = 8
_WORKER_STOP_TIMEOUT_SECONDS = 5.0
_EVENT_TLS = threading.local()
_ACTIVE_LOCK = threading.Lock()
_PATCH_LOCK = threading.Lock()
_PATCH_REFCOUNT = 0
_PATCH_ORIGINALS: dict[tuple[type, str], object] = {}
_MOTO_BASE_MODEL_NEW_ORIGINAL: object = BaseModel.__dict__["__new__"]
_MOTO_STREAM_SHARD_ADD_ORIGINAL: object = StreamShard.__dict__["add"]
_ACTIVE_HARNESS: LocalHarness | None = None  # type: ignore[name-defined]
_BACKEND_CLASSES = (
    DynamoDBBackend,
    DynamoDBStreamsBackend,
    SQSBackend,
    SNSBackend,
)

_ENV_NAMES = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SECURITY_TOKEN",
    "AWS_SESSION_TOKEN",
    "AWS_REGION",
    "AWS_DEFAULT_REGION",
    "ORDER_QUEUE_URL",
    "ORDERS_TABLE_NAME",
    "INVENTORY_TABLE_NAME",
    "IDEMPOTENCY_TABLE_NAME",
    "OUTBOX_TABLE_NAME",
    "ORDER_NOTIFICATIONS_TOPIC_ARN",
)


def _bind_arguments(original, args, kwargs) -> dict:
    try:
        bound = inspect.signature(original).bind_partial(*args, **kwargs)
    except (TypeError, ValueError):
        return {}
    return dict(bound.arguments)


def _key_fingerprint(key: dict) -> str:
    return json.dumps(key, sort_keys=True, separators=(",", ":"), default=str)


def _tracked_table_role(harness, table_name: object) -> str | None:
    """Resolve an actual (possibly custom) Moto table name to its logical role."""
    if harness is None or not isinstance(table_name, str):
        return None
    if table_name == harness.orders_table_name:
        return "orders"
    if table_name == harness.outbox_table_name:
        return "outbox"
    return None


def _extract_typed_keys(harness, table_name: str, item: dict | None) -> dict:
    if not isinstance(item, dict):
        return {}
    role = _tracked_table_role(harness, table_name)
    if role is None:
        return {}
    keys = {}
    for attribute in _KEY_SCHEMAS.get(role, ()):
        if attribute in item:
            keys[attribute] = copy.deepcopy(item[attribute])
    return keys


def _active_harness() -> LocalHarness | None:  # type: ignore[name-defined]
    harness = _ACTIVE_HARNESS
    if harness is not None and harness.is_running:
        return harness
    return None


def _capture_pre_images(harness, transact_items: list) -> dict:
    pre_images: dict[tuple[str, str], dict | None] = {}
    for action in transact_items:
        if not isinstance(action, dict):
            continue
        update = action.get("Update")
        if not isinstance(update, dict):
            continue
        table_name = update.get("TableName")
        key = update.get("Key")
        if _tracked_table_role(harness, table_name) is not None and isinstance(key, dict):
            try:
                pre_images[(table_name, _key_fingerprint(key))] = harness._read_raw_item(
                    table_name, key
                )
            except Exception:  # pragma: no cover - defensive local logging
                logger.exception("Failed to capture pre-image for %s", table_name)
    return pre_images


def _emit_transaction_events(harness, transact_items: list, pre_images: dict) -> None:
    for action in transact_items:
        if not isinstance(action, dict):
            continue
        put = action.get("Put")
        if isinstance(put, dict):
            table_name = put.get("TableName")
            if _tracked_table_role(harness, table_name) is not None:
                item = put.get("Item")
                if isinstance(item, dict):
                    harness.emit_stream_event(
                        table_name,
                        "INSERT",
                        None,
                        item,
                        _extract_typed_keys(harness, table_name, item),
                    )
            continue

        update = action.get("Update")
        if not isinstance(update, dict):
            continue
        table_name = update.get("TableName")
        key = update.get("Key")
        if _tracked_table_role(harness, table_name) is None or not isinstance(key, dict):
            continue
        old_image = pre_images.get((table_name, _key_fingerprint(key)))
        try:
            new_image = harness._read_raw_item(table_name, key)
        except Exception:  # pragma: no cover - defensive local logging
            logger.exception("Failed to capture post-image for %s", table_name)
            continue
        if old_image is None and new_image is None:
            continue
        event_name = "INSERT" if old_image is None else (
            "REMOVE" if new_image is None else "MODIFY"
        )
        harness.emit_stream_event(
            table_name,
            event_name,
            old_image,
            new_image,
            copy.deepcopy(key),
        )


def _wrapped_backend_method(name: str, original):
    if name == "transact_write_items":

        @functools.wraps(original)
        def transaction_wrapper(self, *args, **kwargs):
            with _BACKEND_LOCK:
                nested = getattr(_EVENT_TLS, "depth", 0) > 0
                harness = None if nested else _active_harness()
                arguments = _bind_arguments(original, (self, *args), kwargs) if harness else {}
                transact_items = arguments.get("transact_items")
                pre_images: dict = {}
                if harness and isinstance(transact_items, list):
                    pre_images = _capture_pre_images(harness, transact_items)
                depth = getattr(_EVENT_TLS, "depth", 0)
                _EVENT_TLS.depth = depth + 1
                try:
                    result = original(self, *args, **kwargs)
                finally:
                    _EVENT_TLS.depth = depth
                if harness and isinstance(transact_items, list):
                    try:
                        _emit_transaction_events(harness, transact_items, pre_images)
                    except Exception:  # pragma: no cover - defensive local logging
                        logger.exception("Failed to synthesize transaction stream events")
                return result

        return transaction_wrapper

    if name == "update_item":

        @functools.wraps(original)
        def update_wrapper(self, *args, **kwargs):
            with _BACKEND_LOCK:
                nested = getattr(_EVENT_TLS, "depth", 0) > 0
                harness = None if nested else _active_harness()
                arguments = _bind_arguments(original, (self, *args), kwargs) if harness else {}
                table_name = arguments.get("table_name")
                key = arguments.get("key")
                old_image = None
                capture = (
                    harness is not None
                    and _tracked_table_role(harness, table_name) is not None
                    and isinstance(key, dict)
                )
                if capture:
                    try:
                        old_image = harness._read_raw_item(table_name, key)
                    except Exception:  # pragma: no cover - defensive local logging
                        logger.exception("Failed to capture pre-image")
                        capture = False
                depth = getattr(_EVENT_TLS, "depth", 0)
                _EVENT_TLS.depth = depth + 1
                try:
                    result = original(self, *args, **kwargs)
                finally:
                    _EVENT_TLS.depth = depth
                if capture:
                    try:
                        new_image = harness._read_raw_item(table_name, key)
                        if old_image is not None or new_image is not None:
                            event_name = (
                                "INSERT" if old_image is None else (
                                    "REMOVE" if new_image is None else "MODIFY"
                                )
                            )
                            harness.emit_stream_event(
                                table_name,
                                event_name,
                                old_image,
                                new_image,
                                copy.deepcopy(key),
                            )
                    except Exception:  # pragma: no cover - defensive local logging
                        logger.exception("Failed to synthesize update stream event")
                return result

        return update_wrapper

    if name == "put_item":

        @functools.wraps(original)
        def put_wrapper(self, *args, **kwargs):
            with _BACKEND_LOCK:
                nested = getattr(_EVENT_TLS, "depth", 0) > 0
                harness = None if nested else _active_harness()
                arguments = _bind_arguments(original, (self, *args), kwargs) if harness else {}
                depth = getattr(_EVENT_TLS, "depth", 0)
                _EVENT_TLS.depth = depth + 1
                try:
                    result = original(self, *args, **kwargs)
                finally:
                    _EVENT_TLS.depth = depth
                if harness is not None:
                    table_name = arguments.get("table_name")
                    item = arguments.get("item_attrs")
                    if _tracked_table_role(harness, table_name) is not None and isinstance(
                        item, dict
                    ):
                        try:
                            harness.emit_stream_event(
                                table_name,
                                "INSERT",
                                None,
                                item,
                                _extract_typed_keys(harness, table_name, item),
                            )
                        except Exception:  # pragma: no cover
                            logger.exception("Failed to synthesize put stream event")
                return result

        return put_wrapper

    if name == "delete_item":

        @functools.wraps(original)
        def delete_wrapper(self, *args, **kwargs):
            with _BACKEND_LOCK:
                nested = getattr(_EVENT_TLS, "depth", 0) > 0
                harness = None if nested else _active_harness()
                arguments = _bind_arguments(original, (self, *args), kwargs) if harness else {}
                table_name = arguments.get("table_name")
                key = arguments.get("key")
                old_image = None
                capture = (
                    harness is not None
                    and _tracked_table_role(harness, table_name) is not None
                    and isinstance(key, dict)
                )
                if capture:
                    try:
                        old_image = harness._read_raw_item(table_name, key)
                    except Exception:  # pragma: no cover
                        logger.exception("Failed to capture delete pre-image")
                        capture = False
                depth = getattr(_EVENT_TLS, "depth", 0)
                _EVENT_TLS.depth = depth + 1
                try:
                    result = original(self, *args, **kwargs)
                finally:
                    _EVENT_TLS.depth = depth
                if capture and old_image is not None:
                    try:
                        harness.emit_stream_event(
                            table_name,
                            "REMOVE",
                            old_image,
                            None,
                            copy.deepcopy(key),
                        )
                    except Exception:  # pragma: no cover
                        logger.exception("Failed to synthesize delete stream event")
                return result

        return delete_wrapper

    @functools.wraps(original)
    def locked_wrapper(self, *args, **kwargs):
        with _BACKEND_LOCK:
            return original(self, *args, **kwargs)

    return locked_wrapper


def _untracked_base_model_new(cls, *args, **kwargs):
    """Create Moto models without retaining them in ``instances_tracked``.

    Moto's ``BaseModel.__new__`` appends every instance it creates to a
    class-level list that is only cleared when ``mock_aws`` stops. DynamoDB
    transactions deep-copy whole tables for rollback, so every transaction
    leaf model (Table, StreamShard, StreamRecord, Item, ...) would otherwise
    be pinned forever. During a long load test that grows memory superlinearly
    and is the dominant cause of harness degradation. The local harness never
    uses Moto's dashboard/model-introspection APIs, so skipping this registry
    while the harness is active is safe.
    """
    return object.__new__(cls)


def _disabled_stream_shard_add(self, old, new) -> None:
    """Do not accumulate Moto's internal stream history.

    The harness synthesizes DynamoDB Streams records from committed writes
    itself. Moto's stored stream shard is unused and would otherwise be copied
    by every transaction snapshot and grow without bound during a load run.
    """
    return None


def _acquire_backend_patch() -> None:
    global _PATCH_REFCOUNT
    with _PATCH_LOCK:
        if _PATCH_REFCOUNT == 0:
            for cls in _BACKEND_CLASSES:
                for name, attr in list(vars(cls).items()):
                    if name.startswith("_") or not inspect.isfunction(attr):
                        continue
                    if getattr(attr, "_flashrush_patched", False):
                        continue
                    wrapper = _wrapped_backend_method(name, attr)
                    wrapper._flashrush_patched = True  # type: ignore[attr-defined]
                    _PATCH_ORIGINALS[(cls, name)] = attr
                    setattr(cls, name, wrapper)
            BaseModel.__new__ = staticmethod(_untracked_base_model_new)  # type: ignore[method-assign]
            StreamShard.add = _disabled_stream_shard_add  # type: ignore[method-assign]
        _PATCH_REFCOUNT += 1


def _release_backend_patch() -> None:
    global _PATCH_REFCOUNT
    with _PATCH_LOCK:
        if _PATCH_REFCOUNT <= 0:
            return
        _PATCH_REFCOUNT -= 1
        if _PATCH_REFCOUNT == 0:
            for (cls, name), attr in list(_PATCH_ORIGINALS.items()):
                setattr(cls, name, attr)
            _PATCH_ORIGINALS.clear()
            BaseModel.__new__ = _MOTO_BASE_MODEL_NEW_ORIGINAL  # type: ignore[method-assign]
            StreamShard.add = _MOTO_STREAM_SHARD_ADD_ORIGINAL  # type: ignore[method-assign]
            reset_model_data()


# ---------------------------------------------------------------------------
# LocalHarness: Moto topology + asynchronous pipeline emulation
# ---------------------------------------------------------------------------


class LocalHarness:
    """Owns an in-process Moto AWS topology and the background pipeline loop.

    Only one harness may be active in a Python process at a time because Moto
    mocks global boto3 traffic and the backend serialization patch is
    process-wide.
    """

    def __init__(
        self,
        *,
        region: str = DEFAULT_REGION,
        visibility_timeout_seconds: int = 120,
        max_receive_count: int = 3,
        enable_worker: bool = True,
        poll_interval: float = 0.01,
        table_names: dict[str, str] | None = None,
        queue_names: dict[str, str] | None = None,
        topic_name: str = DEFAULT_TOPIC_NAME,
    ) -> None:
        self.region = region
        self.visibility_timeout_seconds = int(visibility_timeout_seconds)
        self.max_receive_count = int(max_receive_count)
        self.enable_worker = bool(enable_worker)
        self.poll_interval = max(float(poll_interval), 0.001)
        self.table_names = dict(DEFAULT_TABLE_NAMES)
        if table_names:
            self.table_names.update(table_names)
        self.queue_names = dict(DEFAULT_QUEUE_NAMES)
        if queue_names:
            self.queue_names.update(queue_names)
        self.topic_name = topic_name

        self._started = False
        self._running = False
        self._mock = None
        self._saved_env: dict[str, str | None] = {}
        self._backend_patch_acquired = False

        self._dynamodb = None
        self._dynamodb_client = None
        self._sqs = None
        self._sns = None
        self._orders_table = None
        self._inventory_table = None
        self._idempotency_table = None
        self._outbox_table = None

        self.orders_table_name = self.table_names["orders"]
        self.inventory_table_name = self.table_names["inventory"]
        self.idempotency_table_name = self.table_names["idempotency"]
        self.outbox_table_name = self.table_names["outbox"]
        self.orders_queue_url: str | None = None
        self.orders_queue_arn: str | None = None
        self.orders_dlq_url: str | None = None
        self.orders_dlq_arn: str | None = None
        self.outbox_dlq_url: str | None = None
        self.notification_queue_url: str | None = None
        self.notification_queue_arn: str | None = None
        self.topic_arn: str | None = None
        self._stream_arns: dict[str, str] = {}

        self._stream_events: deque[tuple[str, dict]] = deque()
        self._stream_cond = threading.Condition()
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._sequence = 0
        self._stats_lock = threading.Lock()
        self.stats: dict[str, object] = {}
        self._reset_pipeline_stats()
        self._fault_lock = threading.Lock()
        self._fault_state = {
            "drop_order_responses_remaining": 0,
            "drop_order_responses_injected": 0,
        }

    def _reset_pipeline_stats(self) -> None:
        with self._stats_lock:
            self.stats = {
                "stream_events_emitted": 0,
                "stream_events_processed": 0,
                "outbox_batches": 0,
                "notify_batches": 0,
                "sqs_batches": 0,
                "sqs_messages_received": 0,
                "sqs_messages_deleted": 0,
                "sqs_messages_failed": 0,
                "pipeline_errors": [],
            }

    # -- lifecycle ---------------------------------------------------------

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_started(self) -> bool:
        return self._started

    def start(self) -> LocalHarness:
        global _ACTIVE_HARNESS
        with _ACTIVE_LOCK:
            if self._started:
                return self
            if _ACTIVE_HARNESS is not None:
                raise RuntimeError(
                    "Another LocalHarness is already active in this process; stop it first"
                )
            self._save_and_set_environment()
            try:
                self._mock = mock_aws()
                self._mock.start()
                _acquire_backend_patch()
                self._backend_patch_acquired = True
                self._create_topology()
                self._set_resource_env()
                self._dynamodb_client = boto3.client(
                    "dynamodb", region_name=self.region
                )
                self._running = True
                _ACTIVE_HARNESS = self
                self._started = True
                self._stop_event.clear()
                if self.enable_worker:
                    self._worker_thread = threading.Thread(
                        target=self._pipeline_loop,
                        name=PIPELINE_THREAD_NAME,
                        daemon=True,
                    )
                    self._worker_thread.start()
            except Exception:
                self._cleanup_after_failed_start()
                raise
        return self

    def _cleanup_after_failed_start(self) -> None:
        global _ACTIVE_HARNESS
        self._running = False
        if _ACTIVE_HARNESS is self:
            _ACTIVE_HARNESS = None
        self._stop_event.set()
        worker = self._worker_thread
        if worker is not None:
            if worker.is_alive():
                worker.join(timeout=_WORKER_STOP_TIMEOUT_SECONDS)
            if worker.is_alive():
                logger.error(
                    "Local pipeline worker did not stop during failed-start "
                    "cleanup; leaving Moto state and patches in place"
                )
                return
        self._worker_thread = None
        if self._mock is not None:
            try:
                self._mock.stop()
            finally:
                self._mock = None
        if self._backend_patch_acquired:
            _release_backend_patch()
            self._backend_patch_acquired = False
        self._restore_environment()
        self._started = False

    def stop(self) -> None:
        global _ACTIVE_HARNESS
        with _ACTIVE_LOCK:
            if not self._started and not self._running and self._mock is None:
                return
            self._running = False
            self._stop_event.set()
            self._wake_pipeline()
            worker = self._worker_thread
            if worker is not None:
                if worker.is_alive():
                    worker.join(timeout=_WORKER_STOP_TIMEOUT_SECONDS)
                if worker.is_alive():
                    logger.error(
                        "Local pipeline worker did not stop within %.1fs; "
                        "refusing to tear down active Moto state",
                        _WORKER_STOP_TIMEOUT_SECONDS,
                    )
                    raise RuntimeError(
                        "LocalHarness pipeline worker did not stop; "
                        "leaving Moto state active so stop() can be retried"
                    )
            self._worker_thread = None
            if _ACTIVE_HARNESS is self:
                _ACTIVE_HARNESS = None
            if self._mock is not None:
                try:
                    self._mock.stop()
                finally:
                    self._mock = None
            if self._backend_patch_acquired:
                _release_backend_patch()
                self._backend_patch_acquired = False
            self._restore_environment()
            self._started = False
            self._reset_runtime_state_for_restart()

    def _reset_runtime_state_for_restart(self) -> None:
        self._dynamodb = None
        self._dynamodb_client = None
        self._sqs = None
        self._sns = None
        self._orders_table = None
        self._inventory_table = None
        self._idempotency_table = None
        self._outbox_table = None
        self._stream_events.clear()
        self._stream_arns.clear()
        self.orders_queue_url = None
        self.orders_queue_arn = None
        self.orders_dlq_url = None
        self.orders_dlq_arn = None
        self.outbox_dlq_url = None
        self.notification_queue_url = None
        self.notification_queue_arn = None
        self.topic_arn = None
        self._sequence = 0
        self._reset_pipeline_stats()
        self._reset_fault_state()

    def _save_and_set_environment(self) -> None:
        self._saved_env = {name: os.environ.get(name) for name in _ENV_NAMES}
        os.environ.update(
            {
                "AWS_ACCESS_KEY_ID": "testing",
                "AWS_SECRET_ACCESS_KEY": "testing",
                "AWS_SECURITY_TOKEN": "testing",
                "AWS_SESSION_TOKEN": "testing",
                "AWS_REGION": self.region,
                "AWS_DEFAULT_REGION": self.region,
            }
        )
        os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")

    def _restore_environment(self) -> None:
        for name, value in self._saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        self._saved_env = {}

    def _set_resource_env(self) -> None:
        os.environ.update(
            {
                "ORDER_QUEUE_URL": self.orders_queue_url or "",
                "ORDERS_TABLE_NAME": self.orders_table_name,
                "INVENTORY_TABLE_NAME": self.inventory_table_name,
                "IDEMPOTENCY_TABLE_NAME": self.idempotency_table_name,
                "OUTBOX_TABLE_NAME": self.outbox_table_name,
                "ORDER_NOTIFICATIONS_TOPIC_ARN": self.topic_arn or "",
            }
        )

    # -- topology ----------------------------------------------------------

    def _create_topology(self) -> None:
        self._dynamodb = boto3.resource("dynamodb", region_name=self.region)
        self._dynamodb_client = boto3.client("dynamodb", region_name=self.region)
        self._sqs = boto3.client("sqs", region_name=self.region)
        self._sns = boto3.client("sns", region_name=self.region)

        self._orders_table = self._dynamodb.create_table(
            TableName=self.orders_table_name,
            KeySchema=[{"AttributeName": "order_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "order_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
            StreamSpecification={
                "StreamEnabled": True,
                "StreamViewType": "NEW_AND_OLD_IMAGES",
            },
        )
        self._orders_table.wait_until_exists()

        self._inventory_table = self._dynamodb.create_table(
            TableName=self.inventory_table_name,
            KeySchema=[
                {"AttributeName": "sale_id", "KeyType": "HASH"},
                {"AttributeName": "sku", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "sale_id", "AttributeType": "S"},
                {"AttributeName": "sku", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        self._inventory_table.wait_until_exists()

        self._idempotency_table = self._dynamodb.create_table(
            TableName=self.idempotency_table_name,
            KeySchema=[
                {"AttributeName": "sale_id", "KeyType": "HASH"},
                {"AttributeName": "idempotency_key", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "sale_id", "AttributeType": "S"},
                {"AttributeName": "idempotency_key", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        self._idempotency_table.wait_until_exists()
        self._dynamodb_client.update_time_to_live(
            TableName=self.idempotency_table_name,
            TimeToLiveSpecification={"Enabled": True, "AttributeName": "expires_at"},
        )

        self._outbox_table = self._dynamodb.create_table(
            TableName=self.outbox_table_name,
            KeySchema=[{"AttributeName": "outbox_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "outbox_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
            StreamSpecification={"StreamEnabled": True, "StreamViewType": "NEW_IMAGE"},
        )
        self._outbox_table.wait_until_exists()

        for table_name in (self.orders_table_name, self.outbox_table_name):
            description = self._dynamodb_client.describe_table(
                TableName=table_name
            )["Table"]
            stream_arn = description.get("LatestStreamArn")
            if not stream_arn:
                raise RuntimeError(f"Table {table_name} did not expose a stream ARN")
            self._stream_arns[table_name] = stream_arn

        dlq = self._sqs.create_queue(QueueName=self.queue_names["orders_dlq"])
        self.orders_dlq_url = dlq["QueueUrl"]
        self.orders_dlq_arn = self._queue_arn(self.orders_dlq_url)

        outbox_dlq = self._sqs.create_queue(QueueName=self.queue_names["outbox_dlq"])
        self.outbox_dlq_url = outbox_dlq["QueueUrl"]

        main_queue = self._sqs.create_queue(
            QueueName=self.queue_names["orders"],
            Attributes={
                "RedrivePolicy": json.dumps(
                    {
                        "deadLetterTargetArn": self.orders_dlq_arn,
                        "maxReceiveCount": str(self.max_receive_count),
                    }
                ),
                "VisibilityTimeout": str(self.visibility_timeout_seconds),
                "MessageRetentionPeriod": "345600",
            },
        )
        self.orders_queue_url = main_queue["QueueUrl"]
        self.orders_queue_arn = self._queue_arn(self.orders_queue_url)

        verification_queue = self._sqs.create_queue(
            QueueName=self.queue_names["notification_verification"]
        )
        self.notification_queue_url = verification_queue["QueueUrl"]
        self.notification_queue_arn = self._queue_arn(self.notification_queue_url)

        topic = self._sns.create_topic(Name=self.topic_name)
        self.topic_arn = topic["TopicArn"]
        self._sns.subscribe(
            TopicArn=self.topic_arn,
            Protocol="sqs",
            Endpoint=self.notification_queue_arn,
        )

    def _queue_arn(self, queue_url: str) -> str:
        attributes = self._sqs.get_queue_attributes(
            QueueUrl=queue_url, AttributeNames=["QueueArn"]
        )["Attributes"]
        return str(attributes["QueueArn"])

    # -- synthetic streams and pipeline worker -----------------------------

    def _read_raw_item(self, table_name: str, key: dict) -> dict | None:
        if self._dynamodb_client is None:
            return None
        response = self._dynamodb_client.get_item(
            TableName=table_name,
            Key=key,
            ConsistentRead=True,
        )
        item = response.get("Item")
        return copy.deepcopy(item) if isinstance(item, dict) else None

    def emit_stream_event(
        self,
        table_name: str,
        event_name: str,
        old_image: dict | None,
        new_image: dict | None,
        keys: dict,
    ) -> None:
        """Append a correctly structured DynamoDB Streams record for a handler."""
        with self._stream_cond:
            self._sequence += 1
            sequence_number = f"{self._sequence:021d}"
            image = new_image if new_image is not None else old_image
            size_bytes = len(json.dumps(image or {}, default=str).encode("utf-8"))
            view_type = (
                "NEW_AND_OLD_IMAGES"
                if table_name == self.orders_table_name
                else "NEW_IMAGE"
            )
            dynamodb: dict[str, object] = {
                "ApproximateCreationDateTime": int(time.time()),
                "Keys": copy.deepcopy(keys),
                "SequenceNumber": sequence_number,
                "SizeBytes": size_bytes,
                "StreamViewType": view_type,
            }
            # Match DynamoDB's per-view image rules: NEW_IMAGE tables never
            # include OldImage (and REMOVE records carry only Keys).
            if view_type == "NEW_AND_OLD_IMAGES" and old_image is not None:
                dynamodb["OldImage"] = copy.deepcopy(old_image)
            if new_image is not None:
                dynamodb["NewImage"] = copy.deepcopy(new_image)
            stream_arn = self._stream_arns.get(table_name)
            record = {
                "eventID": str(uuid.uuid4()),
                "eventName": event_name,
                "eventVersion": "1.1",
                "eventSource": "aws:dynamodb",
                "awsRegion": self.region,
                "eventSourceARN": stream_arn,
                "dynamodb": dynamodb,
            }
            self._stream_events.append((table_name, record))
            self._increment_stat("stream_events_emitted", 1)
            self._stream_cond.notify_all()
        self._wake_pipeline()

    def _wake_pipeline(self) -> None:
        self._wake_event.set()

    def _increment_stat(self, name: str, delta: int = 1) -> None:
        with self._stats_lock:
            value = self.stats.get(name)
            if isinstance(value, int):
                self.stats[name] = value + delta

    def _record_pipeline_error(self, message: str) -> None:
        entry = {
            "timestamp": datetime.now(UTC).isoformat(),
            "message": message,
        }
        with self._stats_lock:
            errors = self.stats.get("pipeline_errors")
            if isinstance(errors, list):
                errors.append(entry)
                if len(errors) > 50:
                    del errors[:-50]

    def pipeline_stats(self) -> dict:
        with self._stats_lock:
            snapshot = copy.deepcopy(self.stats)
        with self._stream_cond:
            snapshot["pending_stream_events"] = len(self._stream_events)
        return snapshot

    def _pipeline_loop(self) -> None:
        while not self._stop_event.is_set():
            worked = False
            try:
                worked = self._drain_stream_events() > 0 or worked
            except Exception:  # pragma: no cover - defensive worker guard
                logger.exception("Local pipeline stream drain failed")
                self._record_pipeline_error("stream drain raised unexpectedly")
            if self._stop_event.is_set():
                break
            try:
                worked = self._process_sqs_batch() or worked
            except Exception:  # pragma: no cover - defensive worker guard
                logger.exception("Local pipeline SQS processing failed")
                self._record_pipeline_error("SQS batch processing raised unexpectedly")
            if not worked:
                self._wake_event.wait(self.poll_interval)
                self._wake_event.clear()

    def _drain_stream_events(self) -> int:
        with self._stream_cond:
            if not self._stream_events:
                return 0
            pending: list[tuple[str, dict]] = []
            while self._stream_events and len(pending) < 100:
                pending.append(self._stream_events.popleft())

        orders_records = [
            record for table, record in pending if table == self.orders_table_name
        ]
        outbox_records = [
            record for table, record in pending if table == self.outbox_table_name
        ]
        if orders_records:
            self._invoke_stream_batch(
                self.orders_table_name, notify.lambda_handler, orders_records
            )
        if outbox_records:
            self._invoke_stream_batch(
                self.outbox_table_name, outbox_publisher.lambda_handler, outbox_records
            )
        return len(pending)

    def _invoke_stream_batch(self, table_name: str, handler, records: list[dict]) -> None:
        stat_name = (
            "outbox_batches" if table_name == self.outbox_table_name else "notify_batches"
        )
        self._increment_stat(stat_name, 1)
        try:
            result = handler({"Records": records}, None)
        except Exception as exc:
            logger.exception("Stream handler failed for %s", table_name)
            self._record_pipeline_error(
                f"{handler.__module__} failed: {type(exc).__name__}: {exc}"
            )
            self._requeue_stream_events(table_name, records)
            self._stop_event.wait(0.05)
            return

        failures = []
        if isinstance(result, dict):
            raw_failures = result.get("batchItemFailures")
            if isinstance(raw_failures, list):
                failures = raw_failures
        if not failures:
            self._increment_stat("stream_events_processed", len(records))
            return

        failed_sequences = {
            failure.get("itemIdentifier")
            for failure in failures
            if isinstance(failure, dict)
        }
        first_failed_index = None
        for index, record in enumerate(records):
            sequence = record.get("dynamodb", {}).get("SequenceNumber")
            if sequence in failed_sequences:
                first_failed_index = index
                break
        if first_failed_index is None:
            first_failed_index = 0
        retry_records = records[first_failed_index:]
        self._increment_stat(
            "stream_events_processed", len(records) - len(retry_records)
        )
        self._record_pipeline_error(
            f"{handler.__module__} reported {len(retry_records)} record(s) to retry"
        )
        self._requeue_stream_events(table_name, retry_records)
        self._stop_event.wait(0.05)

    def _requeue_stream_events(self, table_name: str, records: list[dict]) -> None:
        with self._stream_cond:
            for record in reversed(records):
                self._stream_events.appendleft((table_name, record))
        self._wake_pipeline()

    def _release_sqs_messages(self, messages: list[dict]) -> None:
        """Make failed messages immediately visible again for local retries.

        AWS would wait out the queue's VisibilityTimeout; waiting 120s per
        retry in a local test run would make redrive testing impractical. The
        queue's maxReceiveCount still drives DLQ redrive as configured.
        """
        if self._sqs is None or not self.orders_queue_url:
            return
        for message in messages:
            receipt_handle = message.get("ReceiptHandle")
            message_id = message.get("MessageId", "")
            if not receipt_handle:
                continue
            try:
                self._sqs.change_message_visibility(
                    QueueUrl=self.orders_queue_url,
                    ReceiptHandle=receipt_handle,
                    VisibilityTimeout=0,
                )
            except Exception as exc:
                logger.exception(
                    "Failed to release failed SQS message %s", message_id
                )
                self._record_pipeline_error(
                    f"change_message_visibility failed for {message_id}: "
                    f"{type(exc).__name__}"
                )

    def _process_sqs_batch(self) -> bool:
        if not self.orders_queue_url or self._sqs is None:
            return False
        response = self._sqs.receive_message(
            QueueUrl=self.orders_queue_url,
            MaxNumberOfMessages=10,
            WaitTimeSeconds=0,
            AttributeNames=["All"],
        )
        messages = response.get("Messages", [])
        if not isinstance(messages, list) or not messages:
            return False

        self._increment_stat("sqs_batches", 1)
        self._increment_stat("sqs_messages_received", len(messages))
        records = []
        for message in messages:
            records.append(
                {
                    "messageId": message.get("MessageId", ""),
                    "receiptHandle": message.get("ReceiptHandle", ""),
                    "body": message.get("Body", ""),
                    "attributes": message.get("Attributes", {}),
                    "messageAttributes": message.get("MessageAttributes", {}),
                    "md5OfBody": message.get("MD5OfBody", ""),
                    "eventSource": "aws:sqs",
                    "eventSourceARN": self.orders_queue_arn,
                    "awsRegion": self.region,
                }
            )

        try:
            result = process_order.lambda_handler({"Records": records}, None)
        except Exception as exc:
            logger.exception("process_order invocation failed")
            self._record_pipeline_error(
                f"process_order failed: {type(exc).__name__}: {exc}"
            )
            self._increment_stat("sqs_messages_failed", len(messages))
            self._release_sqs_messages(messages)
            self._stop_event.wait(0.05)
            return True

        failures = set()
        if isinstance(result, dict):
            raw_failures = result.get("batchItemFailures")
            if isinstance(raw_failures, list):
                for failure in raw_failures:
                    if isinstance(failure, dict) and failure.get("itemIdentifier"):
                        failures.add(failure["itemIdentifier"])

        failed_messages = []
        for message in messages:
            message_id = message.get("MessageId", "")
            if message_id in failures:
                failed_messages.append(message)
                continue
            try:
                self._sqs.delete_message(
                    QueueUrl=self.orders_queue_url,
                    ReceiptHandle=message["ReceiptHandle"],
                )
                self._increment_stat("sqs_messages_deleted", 1)
            except Exception as exc:
                logger.exception("Failed to delete processed SQS message %s", message_id)
                self._record_pipeline_error(
                    f"delete_message failed for {message_id}: {type(exc).__name__}"
                )
        if failed_messages:
            self._increment_stat("sqs_messages_failed", len(failed_messages))
            self._record_pipeline_error(
                f"process_order reported {len(failed_messages)} batch item failure(s)"
            )
            self._release_sqs_messages(failed_messages)
            self._stop_event.wait(0.05)
        return True

    # -- control operations ------------------------------------------------

    def _reset_fault_state(self) -> None:
        with self._fault_lock:
            self._fault_state = {
                "drop_order_responses_remaining": 0,
                "drop_order_responses_injected": 0,
            }

    def _fault_status_locked(self) -> dict:
        return {
            "mode": FAULT_MODE_DROP_ORDER_RESPONSE_AFTER_COMMIT,
            "drop_order_responses_remaining": int(
                self._fault_state["drop_order_responses_remaining"]
            ),
            "drop_order_responses_injected": int(
                self._fault_state["drop_order_responses_injected"]
            ),
        }

    def arm_order_response_drop(self, count: int = 1) -> dict:
        """Arm the loopback harness to drop N committed new-order replies.

        Only successful new-order commits (HTTP 202 from the real handler)
        consume the fault; validation failures and duplicate replays behave
        normally. The order and outbox event have already committed by the
        time the HTTP response is dropped.
        """
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError("count must be a non-negative integer")
        with self._fault_lock:
            self._fault_state["drop_order_responses_remaining"] = count
            return self._fault_status_locked()

    def consume_order_response_drop(self) -> bool:
        with self._fault_lock:
            remaining = int(self._fault_state["drop_order_responses_remaining"])
            if remaining <= 0:
                return False
            self._fault_state["drop_order_responses_remaining"] = remaining - 1
            self._fault_state["drop_order_responses_injected"] = (
                int(self._fault_state["drop_order_responses_injected"]) + 1
            )
            return True

    def fault_status(self) -> dict:
        with self._fault_lock:
            return self._fault_status_locked()

    def health(self) -> dict:
        return {
            "status": "ok",
            "service": SERVICE_NAME,
            "region": self.region,
            "sale_queue_redrive_max_receive_count": self.max_receive_count,
            "pipeline": self.pipeline_stats(),
            "fault_injection": self.fault_status(),
        }

    def seed_inventory(self, payload: object) -> dict:
        """Invoke the real inventory_admin trusted create_inventory path."""
        if not isinstance(payload, dict):
            return {
                "statusCode": 400,
                "headers": {"Content-Type": "application/json"},
                "body": json.dumps({"errors": ["request body must be a JSON object"]}),
            }
        sale_id = payload.get("sale_id")
        items = payload.get("items")
        if items is None:
            items = [
                {
                    "sku": payload.get("sku"),
                    "stock": payload.get("stock"),
                    "unit_price": payload.get("unit_price"),
                }
            ]
        event = {
            "operation": "create_inventory",
            "sale_id": sale_id,
            "items": items,
        }
        return inventory_admin.lambda_handler(event, None)

    def _scan_all(self, table, **kwargs) -> list[dict]:
        items: list[dict] = []
        scan_kwargs = dict(kwargs)
        while True:
            response = table.scan(**scan_kwargs)
            page_items = response.get("Items", [])
            if isinstance(page_items, list):
                items.extend(page_items)
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                break
            scan_kwargs["ExclusiveStartKey"] = last_key
        return items

    @staticmethod
    def _coerce_int(value: object) -> int | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, Decimal):
            if not value.is_finite() or value != value.to_integral_value():
                return None
            return int(value)
        return None

    def verify_inventory(
        self,
        sale_id: object,
        *,
        sku: str | None = None,
        expected_order_ids: list[str] | None = None,
        expected_order_count: int | None = None,
    ) -> dict:
        """Read actual DB state and evaluate FlashRush inventory invariants.

        Reads occur under the shared Moto backend lock so the inventory,
        orders, and idempotency snapshots cannot interleave with a concurrent
        handler transaction.
        """
        normalized_sale_id = inventory.validate_sale_id(sale_id)
        if expected_order_count is not None and (
            isinstance(expected_order_count, bool)
            or not isinstance(expected_order_count, int)
            or expected_order_count < 0
        ):
            raise ValidationError(
                ["expected_order_count must be a non-negative integer"]
            )

        expected_ids: list[str] = []
        for order_id in expected_order_ids or []:
            if isinstance(order_id, str) and order_id.strip():
                expected_ids.append(order_id.strip())

        with _BACKEND_LOCK:
            inventory_items = self._scan_all(
                self._inventory_table,
                FilterExpression=Attr("sale_id").eq(normalized_sale_id),
            )
            order_items = self._scan_all(
                self._orders_table,
                FilterExpression=Attr("sale_id").eq(normalized_sale_id),
            )
            idempotency_items = self._scan_all(
                self._idempotency_table,
                FilterExpression=Attr("sale_id").eq(normalized_sale_id),
            )

        checks: dict[str, bool] = {
            "inventory_non_negative": True,
            "available_plus_reserved_equals_total": True,
            "confirmed_quantities_match_reserved": True,
            "no_double_reservation": True,
            "no_duplicate_idempotency_orders": True,
            "idempotency_records_consistent": True,
            "all_orders_terminal": True,
            "no_unfinished_queued_orders": True,
            "expected_orders_terminal": True,
        }
        if sku:
            checks["sku_present"] = True
        if expected_order_count is not None:
            checks["expected_order_count_matches"] = True
        errors: list[str] = []

        def fail(check_name: str, message: str) -> None:
            checks[check_name] = False
            errors.append(message)

        inventory_rows: list[dict] = []
        row_by_sku: dict[str, dict] = {}
        reserved_by_sku: dict[str, int] = {}
        total_by_sku: dict[str, int] = {}
        for item in sorted(
            inventory_items,
            key=lambda row: str(row.get("sku", "")),
        ):
            item_sku = item.get("sku")
            if not isinstance(item_sku, str) or not item_sku:
                fail("inventory_non_negative", "inventory row has invalid sku")
                continue
            if item_sku in row_by_sku:
                fail("inventory_non_negative", f"duplicate inventory row for {item_sku}")
                continue
            total_stock = self._coerce_int(item.get("total_stock"))
            available = self._coerce_int(item.get("available"))
            reserved = self._coerce_int(item.get("reserved"))
            if total_stock is None or available is None or reserved is None:
                fail(
                    "inventory_non_negative",
                    f"inventory row for {item_sku} has invalid stock counters",
                )
                continue
            if available < 0 or reserved < 0 or total_stock < 0:
                fail(
                    "inventory_non_negative",
                    f"inventory row for {item_sku} has a negative stock value",
                )
            if available + reserved != total_stock:
                fail(
                    "available_plus_reserved_equals_total",
                    f"inventory row for {item_sku}: available {available} + "
                    f"reserved {reserved} != total_stock {total_stock}",
                )
            price = item.get("unit_price")
            price_text = format(price, "f") if isinstance(price, Decimal) else str(price)
            row_summary = {
                "sku": item_sku,
                "total_stock": total_stock,
                "available": available,
                "reserved": reserved,
                "unit_price": price_text,
            }
            inventory_rows.append(row_summary)
            row_by_sku[item_sku] = row_summary
            reserved_by_sku[item_sku] = reserved
            total_by_sku[item_sku] = total_stock

        if not inventory_rows:
            return {
                "ok": False,
                "error": "inventory_not_found",
                "sale_id": normalized_sale_id,
                "checks": checks,
                "errors": errors + [f"no inventory found for sale {normalized_sale_id}"],
            }

        if sku is not None:
            normalized_sku = sku.strip() if isinstance(sku, str) else ""
            if normalized_sku not in row_by_sku:
                fail("sku_present", f"inventory for sale does not contain SKU {sku!r}")
            else:
                checks["sku_present"] = True

        orders_by_id: dict[str, dict] = {}
        status_counts: dict[str, int] = {
            "queued": 0,
            "confirmed": 0,
            "rejected_out_of_stock": 0,
            "rejected_price_changed": 0,
        }
        unfinished_orders: list[dict] = []
        unfinished_queued_orders: list[str] = []
        confirmed_by_sku: dict[str, int] = {}
        order_keys: dict[str, list[str]] = {}
        order_key_pairs: list[tuple[str, str]] = []

        for item in sorted(order_items, key=lambda row: str(row.get("order_id", ""))):
            order_id = item.get("order_id")
            if not isinstance(order_id, str) or not order_id:
                fail("all_orders_terminal", "order row has invalid order_id")
                continue
            status = item.get("status")
            if isinstance(status, str):
                status_counts[status] = status_counts.get(status, 0) + 1
            else:
                status = str(status)
                fail("all_orders_terminal", f"order {order_id} has invalid status")
            orders_by_id[order_id] = item
            if status not in VALID_ORDER_STATUSES:
                fail(
                    "all_orders_terminal",
                    f"order {order_id} has unsupported status {status!r}",
                )
            if status not in TERMINAL_STATUSES:
                unfinished_orders.append({"order_id": order_id, "status": status})
                if status == "queued":
                    unfinished_queued_orders.append(order_id)

            order_idempotency_key = item.get("idempotency_key")
            if isinstance(order_idempotency_key, str) and order_idempotency_key:
                order_keys.setdefault(order_idempotency_key, []).append(order_id)
                order_key_pairs.append((order_idempotency_key, order_id))

            if status == "confirmed":
                raw_items = item.get("items")
                if not isinstance(raw_items, list):
                    fail(
                        "confirmed_quantities_match_reserved",
                        f"confirmed order {order_id} has invalid items",
                    )
                    continue
                seen_skus: set[str] = set()
                for index, raw_item in enumerate(raw_items):
                    if not isinstance(raw_item, dict):
                        fail(
                            "confirmed_quantities_match_reserved",
                            f"confirmed order {order_id} item {index} is invalid",
                        )
                        continue
                    item_sku = raw_item.get("sku")
                    quantity = self._coerce_int(raw_item.get("quantity"))
                    if not isinstance(item_sku, str) or not item_sku or quantity is None:
                        fail(
                            "confirmed_quantities_match_reserved",
                            f"confirmed order {order_id} item {index} is invalid",
                        )
                        continue
                    if quantity <= 0:
                        fail(
                            "confirmed_quantities_match_reserved",
                            f"confirmed order {order_id} item {index} has non-positive quantity",
                        )
                        continue
                    if item_sku in seen_skus:
                        fail(
                            "no_double_reservation",
                            f"confirmed order {order_id} lists SKU {item_sku} more than once",
                        )
                    seen_skus.add(item_sku)
                    confirmed_by_sku[item_sku] = (
                        confirmed_by_sku.get(item_sku, 0) + quantity
                    )

        if unfinished_orders:
            fail(
                "all_orders_terminal",
                f"{len(unfinished_orders)} order(s) have not reached a terminal state",
            )
        if unfinished_queued_orders:
            fail(
                "no_unfinished_queued_orders",
                f"{len(unfinished_queued_orders)} queued order(s) remain unfinished",
            )

        duplicate_key_entries = [
            {"idempotency_key": key, "order_ids": order_ids}
            for key, order_ids in sorted(order_keys.items())
            if len(order_ids) > 1
        ]
        if duplicate_key_entries:
            fail(
                "no_duplicate_idempotency_orders",
                f"{len(duplicate_key_entries)} idempotency key(s) map to multiple orders",
            )

        idempotency_by_key: dict[str, dict] = {}
        for row in idempotency_items:
            key = row.get("idempotency_key")
            if not isinstance(key, str) or not key:
                fail(
                    "idempotency_records_consistent",
                    "idempotency row has invalid idempotency_key",
                )
                continue
            if key in idempotency_by_key:
                fail(
                    "no_duplicate_idempotency_orders",
                    f"duplicate idempotency record for key {key!r}",
                )
            idempotency_by_key[key] = row
            referenced_order_id = row.get("order_id")
            if not isinstance(referenced_order_id, str) or referenced_order_id not in orders_by_id:
                fail(
                    "idempotency_records_consistent",
                    f"idempotency key {key!r} references missing order {referenced_order_id!r}",
                )

        missing_idempotency_records = []
        for key, order_id in order_key_pairs:
            record = idempotency_by_key.get(key)
            if record is None:
                missing_idempotency_records.append(
                    {"idempotency_key": key, "order_id": order_id}
                )
                fail(
                    "idempotency_records_consistent",
                    f"order {order_id} has no idempotency record for key {key!r}",
                )
            elif record.get("order_id") != order_id:
                fail(
                    "idempotency_records_consistent",
                    f"idempotency key {key!r} points to {record.get('order_id')!r}, "
                    f"not order {order_id}",
                )

        for item_sku, confirmed_quantity in sorted(confirmed_by_sku.items()):
            if item_sku not in row_by_sku:
                fail(
                    "confirmed_quantities_match_reserved",
                    f"confirmed quantity exists for unknown SKU {item_sku!r}",
                )
                continue
            reserved_quantity = reserved_by_sku.get(item_sku, 0)
            if confirmed_quantity != reserved_quantity:
                fail(
                    "confirmed_quantities_match_reserved",
                    f"SKU {item_sku}: confirmed quantity {confirmed_quantity} != "
                    f"reserved {reserved_quantity}",
                )
            if confirmed_quantity > total_by_sku.get(item_sku, 0):
                fail(
                    "no_double_reservation",
                    f"SKU {item_sku}: confirmed quantity {confirmed_quantity} exceeds "
                    "total stock",
                )
        for item_sku, reserved_quantity in sorted(reserved_by_sku.items()):
            confirmed_quantity = confirmed_by_sku.get(item_sku, 0)
            if reserved_quantity != confirmed_quantity:
                fail(
                    "confirmed_quantities_match_reserved",
                    f"SKU {item_sku}: reserved {reserved_quantity} != confirmed quantity "
                    f"{confirmed_quantity}",
                )
        if not checks["confirmed_quantities_match_reserved"]:
            checks["no_double_reservation"] = False

        if expected_order_count is not None and len(orders_by_id) != expected_order_count:
            fail(
                "expected_order_count_matches",
                f"expected {expected_order_count} order(s), found {len(orders_by_id)}",
            )

        expected_statuses: dict[str, str | None] = {}
        missing_expected_orders: list[str] = []
        nonterminal_expected_orders: list[dict] = []
        if expected_ids:
            for order_id in expected_ids:
                item = orders_by_id.get(order_id)
                if item is None:
                    missing_expected_orders.append(order_id)
                    expected_statuses[order_id] = None
                    continue
                status = item.get("status")
                status_text = str(status)
                expected_statuses[order_id] = status_text
                if status not in TERMINAL_STATUSES:
                    nonterminal_expected_orders.append(
                        {"order_id": order_id, "status": status_text}
                    )
            if missing_expected_orders:
                fail(
                    "expected_orders_terminal",
                    f"expected order(s) not found: {', '.join(missing_expected_orders)}",
                )
            if nonterminal_expected_orders:
                fail(
                    "expected_orders_terminal",
                    f"{len(nonterminal_expected_orders)} expected order(s) are not terminal",
                )

        ok = all(checks.values()) and not errors
        return {
            "ok": ok,
            "sale_id": normalized_sale_id,
            "sku": sku,
            "inventory": inventory_rows,
            "summary": {
                "inventory_rows": len(inventory_rows),
                "total_stock": sum(row["total_stock"] for row in inventory_rows),
                "available": sum(row["available"] for row in inventory_rows),
                "reserved": sum(row["reserved"] for row in inventory_rows),
                "orders_total": len(orders_by_id),
                "orders_confirmed": status_counts.get("confirmed", 0),
                "orders_rejected_out_of_stock": status_counts.get(
                    "rejected_out_of_stock", 0
                ),
                "orders_rejected_price_changed": status_counts.get(
                    "rejected_price_changed", 0
                ),
                "orders_queued": status_counts.get("queued", 0),
                "orders_terminal": len(orders_by_id) - len(unfinished_orders),
                "unfinished_orders": len(unfinished_orders),
                "unfinished_queued_orders": len(unfinished_queued_orders),
                "confirmed_quantity_by_sku": confirmed_by_sku,
                "reserved_by_sku": reserved_by_sku,
                "idempotency_records": len(idempotency_items),
                "duplicate_idempotency_keys": len(duplicate_key_entries),
                "expected_orders": len(expected_ids),
                "missing_expected_orders": len(missing_expected_orders),
                "nonterminal_expected_orders": len(nonterminal_expected_orders),
                "expected_order_count": expected_order_count,
            },
            "checks": checks,
            "errors": errors,
            "unfinished_orders": unfinished_orders,
            "unfinished_queued_orders": unfinished_queued_orders,
            "duplicate_idempotency_entries": duplicate_key_entries,
            "missing_idempotency_records": missing_idempotency_records,
            "expected_order_statuses": expected_statuses,
            "missing_expected_orders": missing_expected_orders,
            "nonterminal_expected_orders": nonterminal_expected_orders,
        }

# ---------------------------------------------------------------------------
# Loopback HTTP server
# ---------------------------------------------------------------------------

_SALE_ORDERS_ROUTE = re.compile(r"^/sales/([^/]+)/orders/?$")
_ORDER_STATUS_ROUTE = re.compile(r"^/orders/([^/]+)/?$")
_SALE_INVENTORY_ROUTE = re.compile(r"^/sales/([^/]+)/inventory/?$")
_MAX_REQUEST_BODY_BYTES = 1_048_576


def _json_default(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return str(value)


def _lambda_response_to_http(response: object) -> tuple[int, dict, dict[str, str]]:
    if not isinstance(response, dict):
        return 500, {"error": "invalid_handler_response"}, {}
    status = response.get("statusCode", 500)
    if isinstance(status, bool) or not isinstance(status, int):
        status = 500
    headers_raw = response.get("headers")
    headers: dict[str, str] = {}
    if isinstance(headers_raw, dict):
        headers = {str(k): str(v) for k, v in headers_raw.items() if v is not None}
    raw_body = response.get("body", "")
    if isinstance(raw_body, (bytes, bytearray)):
        try:
            body_text = bytes(raw_body).decode("utf-8")
        except UnicodeDecodeError:
            return 500, {"error": "invalid_handler_body"}, headers
    elif isinstance(raw_body, str):
        body_text = raw_body
    elif raw_body is None:
        body_text = ""
    else:
        body_text = json.dumps(raw_body, default=_json_default)
    if not body_text:
        return status, {}, headers
    try:
        parsed_body = json.loads(body_text)
    except ValueError:
        parsed_body = {"raw_body": body_text}
    return status, parsed_body, headers


def _local_authorizer(
    headers: dict[str, str], *, required_scope: str
) -> dict | None:
    """Synthesize API Gateway JWT authorizer context for a local test token.

    Local API routes mimic API Gateway's JWT authorizer: clients send
    ``Authorization: Bearer local:<subject>``. Missing or malformed headers
    produce no authorizer context (and thus a 401 before the handler runs).
    The route's required scope is checked against the token's scope set before
    dispatch; local test tokens are granted all three resource-server scopes,
    so the check pins the route-to-scope mapping locally (production mapping is
    also asserted by Terraform static tests). The real handlers still read
    identity only from the synthesized
    ``requestContext.authorizer.jwt.claims.sub`` claim, never from headers or
    the request body.
    """
    authorization: str | None = None
    for name, value in headers.items():
        if isinstance(name, str) and name.lower() == "authorization":
            authorization = value if isinstance(value, str) else None
            break
    if authorization is None:
        return None
    parts = authorization.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    credential = parts[1]
    if not credential.startswith("local:"):
        return None
    try:
        subject = normalize_verified_subject(credential[len("local:"):])
    except AuthenticationError:
        return None
    scopes = list(LOCAL_AUTH_SCOPES)
    if required_scope not in scopes:
        return None
    return {
        "jwt": {
            "claims": {
                "sub": subject,
                "token_use": "access",
                "scope": " ".join(scopes),
                "client_id": "local-harness-app-client",
                "aud": "local-harness-app-client",
                "iss": f"https://cognito-idp.{DEFAULT_REGION}.amazonaws.com/local-harness",
            },
            "scopes": scopes,
        }
    }


def _api_gateway_event(
    *,
    method: str,
    raw_path: str,
    path_parameters: dict[str, str],
    headers: dict[str, str],
    body: str | None,
    query_parameters: dict[str, str] | None = None,
    authorizer: dict | None = None,
) -> dict:
    request_context: dict[str, object] = {
        "http": {
            "method": method,
            "path": raw_path,
            "sourceIp": "127.0.0.1",
        }
    }
    if authorizer is not None:
        request_context["authorizer"] = authorizer
    event: dict[str, object] = {
        "version": "2.0",
        "routeKey": f"{method} {raw_path}",
        "rawPath": raw_path,
        "rawQueryString": "",
        "headers": headers,
        "pathParameters": path_parameters,
        "requestContext": request_context,
        "isBase64Encoded": False,
    }
    if query_parameters:
        event["queryStringParameters"] = query_parameters
    if body is not None:
        event["body"] = body
    return event


class _DropHTTPResponse(Exception):
    """Internal signal: the order committed, but omit the HTTP response."""


class LocalHarnessRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FlashRushLocalHarness/1.0"
    sys_version = ""
    # Bound how long an idle keep-alive connection can hold a handler thread
    # during server_close(), so graceful shutdown never hangs on open clients.
    timeout = 2.0

    def log_message(self, format: str, *args) -> None:
        logger.debug("%s - %s", self.address_string(), format % args)

    def do_GET(self) -> None:
        self._dispatch()

    def do_POST(self) -> None:
        self._dispatch()

    def do_PUT(self) -> None:
        self._dispatch()

    def do_PATCH(self) -> None:
        self._dispatch()

    def do_DELETE(self) -> None:
        self._dispatch()

    def _read_body(self) -> str | None:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return None
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise ValueError("invalid Content-Length") from exc
        if length < 0 or length > _MAX_REQUEST_BODY_BYTES:
            raise ValueError("request body is too large or has an invalid Content-Length")
        if length == 0:
            return ""
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError("incomplete request body")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("request body must be UTF-8") from exc

    def _dispatch(self) -> None:
        try:
            body_text = self._read_body()
        except ValueError as exc:
            self._send_json(400, {"errors": [str(exc)]})
            return

        parsed_url = urlsplit(self.path)
        path = parsed_url.path
        query = parse_qs(parsed_url.query, keep_blank_values=True)
        method = self.command.upper()
        headers = {str(k): str(v) for k, v in self.headers.items()}

        try:
            with self.server.request_slots:  # type: ignore[attr-defined]
                status, response_body, extra_headers = self._route(
                    method, path, query, headers, body_text
                )
        except _DropHTTPResponse:
            logger.debug(
                "Dropping HTTP response for committed order after %s %s",
                method,
                path,
            )
            self.close_connection = True
            return
        except Exception:
            logger.exception("Unhandled error serving %s %s", method, path)
            status, response_body, extra_headers = (
                500,
                {"error": "internal_harness_error"},
                {},
            )
        self._send_json(status, response_body, extra_headers)

    def _route(
        self,
        method: str,
        path: str,
        query: dict[str, list[str]],
        headers: dict[str, str],
        body_text: str | None,
    ) -> tuple[int, dict, dict[str, str]]:
        harness: LocalHarness = self.server.harness  # type: ignore[attr-defined]

        if path == "/_local/health":
            if method != "GET":
                return 405, {"error": "method_not_allowed"}, {"Allow": "GET"}
            return 200, harness.health(), {}

        if path == "/_local/inventory":
            if method != "POST":
                return 405, {"error": "method_not_allowed"}, {"Allow": "POST"}
            if body_text is None or not body_text.strip():
                return 400, {"errors": ["request body is required"]}, {}
            try:
                payload = json.loads(body_text)
            except ValueError:
                return 400, {"errors": ["request body is not valid JSON"]}, {}
            if not isinstance(payload, dict):
                return 400, {"errors": ["request body must be a JSON object"]}, {}
            response = harness.seed_inventory(payload)
            return _lambda_response_to_http(response)

        if path == "/_local/verify":
            if method not in ("GET", "POST"):
                return 405, {"error": "method_not_allowed"}, {"Allow": "GET, POST"}
            sku = None
            expected_order_ids: list[str] = []
            expected_order_count: int | None = None
            if method == "POST":
                if body_text is None or not body_text.strip():
                    return 400, {"errors": ["request body is required"]}, {}
                try:
                    payload = json.loads(body_text)
                except ValueError:
                    return 400, {"errors": ["request body is not valid JSON"]}, {}
                if not isinstance(payload, dict):
                    return 400, {"errors": ["request body must be a JSON object"]}, {}
                sale_id = payload.get("sale_id")
                if not isinstance(sale_id, str) or not sale_id.strip():
                    return 400, {"errors": ["sale_id is required"]}, {}
                sale_id = sale_id.strip()
                raw_sku = payload.get("sku")
                if raw_sku is not None:
                    if not isinstance(raw_sku, str):
                        return 400, {"errors": ["sku must be a string"]}, {}
                    sku = raw_sku.strip() or None
                raw_expected = payload.get("expected_order_ids") or []
                if not isinstance(raw_expected, list) or not all(
                    isinstance(item, str) for item in raw_expected
                ):
                    return 400, {"errors": ["expected_order_ids must be a list of strings"]}, {}
                expected_order_ids = [
                    item.strip() for item in raw_expected if item.strip()
                ]
                raw_count = payload.get("expected_order_count")
                if raw_count is not None:
                    if (
                        isinstance(raw_count, bool)
                        or not isinstance(raw_count, int)
                        or raw_count < 0
                    ):
                        return 400, {
                            "errors": ["expected_order_count must be a non-negative integer"]
                        }, {}
                    expected_order_count = raw_count
            else:
                sale_values = query.get("sale_id") or []
                if not sale_values or not sale_values[0].strip():
                    return 400, {"errors": ["sale_id query parameter is required"]}, {}
                sale_id = sale_values[0].strip()
                sku_values = query.get("sku") or []
                sku = (
                    sku_values[0].strip()
                    if sku_values and sku_values[0].strip()
                    else None
                )
                for key in ("expected_order_ids", "expected_order_id", "order_id"):
                    for raw_value in query.get(key, []):
                        expected_order_ids.extend(
                            part.strip()
                            for part in raw_value.split(",")
                            if part.strip()
                        )
                count_values = query.get("expected_order_count") or []
                if count_values and count_values[0].strip():
                    try:
                        expected_order_count = int(count_values[0])
                    except ValueError:
                        return 400, {
                            "errors": ["expected_order_count must be a non-negative integer"]
                        }, {}
                    if expected_order_count < 0:
                        return 400, {
                            "errors": ["expected_order_count must be a non-negative integer"]
                        }, {}
            try:
                result = harness.verify_inventory(
                    sale_id,
                    sku=sku,
                    expected_order_ids=expected_order_ids,
                    expected_order_count=expected_order_count,
                )
            except ValidationError as exc:
                return 400, {"errors": exc.errors}, {}
            if result.get("error") == "inventory_not_found":
                return 404, result, {}
            return 200, result, {}

        if path == "/_local/stats":
            if method != "GET":
                return 405, {"error": "method_not_allowed"}, {"Allow": "GET"}
            return 200, harness.pipeline_stats(), {}

        if path == "/_local/faults":
            if method == "GET":
                return 200, harness.fault_status(), {}
            if method != "POST":
                return 405, {"error": "method_not_allowed"}, {"Allow": "GET, POST"}
            if body_text is None or not body_text.strip():
                return 400, {"errors": ["request body is required"]}, {}
            try:
                payload = json.loads(body_text)
            except ValueError:
                return 400, {"errors": ["request body is not valid JSON"]}, {}
            if not isinstance(payload, dict):
                return 400, {"errors": ["request body must be a JSON object"]}, {}
            mode = payload.get("mode")
            if mode != FAULT_MODE_DROP_ORDER_RESPONSE_AFTER_COMMIT:
                return 400, {
                    "errors": [
                        f"mode must be {FAULT_MODE_DROP_ORDER_RESPONSE_AFTER_COMMIT!r}"
                    ]
                }, {}
            raw_count = payload.get("count", 1)
            if (
                isinstance(raw_count, bool)
                or not isinstance(raw_count, int)
                or raw_count < 0
            ):
                return 400, {
                    "errors": ["count must be a non-negative integer"]
                }, {}
            try:
                fault_state = harness.arm_order_response_drop(raw_count)
            except ValueError as exc:
                return 400, {"errors": [str(exc)]}, {}
            return 200, fault_state, {}

        if path == "/_local/shutdown":
            if method != "POST":
                return 405, {"error": "method_not_allowed"}, {"Allow": "POST"}
            server = self.server

            def _stop_later() -> None:
                time.sleep(0.05)
                server.shutdown()

            threading.Thread(
                target=_stop_later, name="flashrush-local-shutdown", daemon=True
            ).start()
            return 202, {"status": "shutting_down"}, {}

        match = _SALE_ORDERS_ROUTE.match(path)
        if match:
            authorizer = _local_authorizer(
                headers,
                required_scope=LOCAL_ROUTE_SCOPES["POST /sales/{sale_id}/orders"],
            )
            if authorizer is None:
                return 401, {"error": "unauthorized"}, {}
            sale_id = unquote(match.group(1))
            query_parameters = {
                key: values[0] for key, values in query.items() if values
            }
            event = _api_gateway_event(
                method=method,
                raw_path=path,
                path_parameters={"sale_id": sale_id},
                headers=headers,
                body=body_text,
                query_parameters=query_parameters,
                authorizer=authorizer,
            )
            response = place_order.lambda_handler(event, None)
            if (
                method == "POST"
                and isinstance(response, dict)
                and response.get("statusCode") == 202
                and harness.consume_order_response_drop()
            ):
                raise _DropHTTPResponse()
            return _lambda_response_to_http(response)

        match = _ORDER_STATUS_ROUTE.match(path)
        if match:
            authorizer = _local_authorizer(
                headers,
                required_scope=LOCAL_ROUTE_SCOPES["GET /orders/{order_id}"],
            )
            if authorizer is None:
                return 401, {"error": "unauthorized"}, {}
            order_id = unquote(match.group(1))
            query_parameters = {
                key: values[0] for key, values in query.items() if values
            }
            event = _api_gateway_event(
                method=method,
                raw_path=path,
                path_parameters={"order_id": order_id},
                headers=headers,
                body=body_text,
                query_parameters=query_parameters,
                authorizer=authorizer,
            )
            return _lambda_response_to_http(order_status.lambda_handler(event, None))

        match = _SALE_INVENTORY_ROUTE.match(path)
        if match:
            authorizer = _local_authorizer(
                headers,
                required_scope=LOCAL_ROUTE_SCOPES["GET /sales/{sale_id}/inventory"],
            )
            if authorizer is None:
                return 401, {"error": "unauthorized"}, {}
            sale_id = unquote(match.group(1))
            query_parameters = {
                key: values[0] for key, values in query.items() if values
            }
            event = _api_gateway_event(
                method=method,
                raw_path=path,
                path_parameters={"sale_id": sale_id},
                headers=headers,
                body=body_text,
                query_parameters=query_parameters,
                authorizer=authorizer,
            )
            return _lambda_response_to_http(inventory.lambda_handler(event, None))

        return 404, {"error": "not_found"}, {}

    def _send_json(
        self,
        status: int,
        body: dict,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        try:
            payload = json.dumps(body, default=_json_default).encode("utf-8")
        except (TypeError, ValueError):
            payload = json.dumps({"error": "response_serialization_failed"}).encode(
                "utf-8"
            )
        extra = dict(extra_headers or {})
        merged = {"Content-Type": "application/json"}
        for key, value in extra.items():
            if key.lower() == "content-type":
                merged["Content-Type"] = value
            elif key.lower() != "content-length":
                merged[key] = value
        try:
            self.send_response(status)
            for key, value in merged.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if payload:
                self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, OSError):
            logger.debug("Client disconnected before response was sent")


class LocalHarnessHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = False
    block_on_close = True
    # The stdlib default listen backlog (5) drops/resets connections when a
    # load-test profile ramps dozens of concurrent clients. Keep enough queued
    # handshakes for the configured profiles while request threads still wait
    # on the serialized Moto backend lock.
    request_queue_size = 256

    def __init__(self, server_address, handler_class, harness: LocalHarness):
        self.harness = harness
        self.request_slots = threading.BoundedSemaphore(_HTTP_REQUEST_WORKERS)
        super().__init__(server_address, handler_class)

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(
            exc,
            (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, TimeoutError),
        ):
            logger.debug("Client connection closed: %s", type(exc).__name__)
            return
        super().handle_error(request, client_address)

    @property
    def base_url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"


def create_http_server(
    harness: LocalHarness,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
) -> LocalHarnessHTTPServer:
    """Create a loopback-only server for an already-started harness."""
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("local harness must bind to the loopback address 127.0.0.1")
    if not harness.is_running:
        raise RuntimeError("LocalHarness must be started before creating its HTTP server")
    return LocalHarnessHTTPServer(
        ("127.0.0.1", int(port)),
        LocalHarnessRequestHandler,
        harness,
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Run the local FlashRush API harness (real handlers + Moto, "
            "loopback-only HTTP)."
        )
    )
    parser.add_argument("--host", default="127.0.0.1", help="loopback host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="HTTP port (default: 8000)")
    parser.add_argument("--region", default=DEFAULT_REGION, help="mock AWS region")
    parser.add_argument(
        "--visibility-timeout",
        type=int,
        default=120,
        help="orders SQS visibility timeout in seconds (default: 120)",
    )
    parser.add_argument(
        "--max-receive-count",
        type=int,
        default=3,
        help="orders SQS redrive maxReceiveCount (default: 3)",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=0.01,
        help="idle pipeline poll interval in seconds (default: 0.01)",
    )
    parser.add_argument(
        "--log-level",
        default="WARNING",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="logging level (default: WARNING)",
    )
    args = parser.parse_args(argv)
    if args.host not in ("127.0.0.1", "localhost"):
        parser.error("--host must be 127.0.0.1 (loopback only)")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(levelname)s %(name)s: %(message)s",
    )
    harness = LocalHarness(
        region=args.region,
        visibility_timeout_seconds=args.visibility_timeout,
        max_receive_count=args.max_receive_count,
        poll_interval=args.poll_interval,
    )
    harness.start()
    try:
        server = create_http_server(harness, host=args.host, port=args.port)
    except Exception:
        harness.stop()
        raise
    stop_requested = threading.Event()

    def _handle_stop_signal(signum, _frame) -> None:
        logger.info("Received signal %s; shutting down local harness", signum)
        stop_requested.set()

    previous_handlers: dict[int, object] = {}
    for signal_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, signal_name, None)
        if sig is None:
            continue
        try:
            previous_handlers[sig] = signal.signal(sig, _handle_stop_signal)
        except (ValueError, OSError):
            pass

    server_thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        name="flashrush-local-http",
        daemon=False,
    )
    server_thread.start()
    print(f"FlashRush local harness listening on {server.base_url}", flush=True)
    try:
        while not stop_requested.is_set() and server_thread.is_alive():
            stop_requested.wait(0.2)
    finally:
        try:
            server.shutdown()
        except Exception:  # pragma: no cover - shutdown best effort
            pass
        server_thread.join(timeout=5)
        try:
            server.server_close()
        finally:
            harness.stop()
        for sig, handler in previous_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
