"""a2at_client_call: transport-agnostic manual client protocol-call API（spec §3.1 A1）.

给非 a2a-sdk 传输（自定义 httpx / 厂商 SDK / 消息队列）一行接入与官方客户端同口径
的协议 span。headers 复用约定：**每次调用新建 dict**（复用同一 dict 时，下一次调用
会以本 span 为 parent——与装饰器 service_parameters 语义一致，文档化行为）。
"""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from a2a_t.observability import _otel_compat
from a2a_t.observability.call_core import (
    ClientCallFields,
    inject_traceparent_from_span,
    record_client_call_metrics,
    set_call_status,
    write_client_call_attributes,
)
from a2a_t.observability.config import A2ATObservabilityConfig

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, MutableMapping
    from contextlib import AbstractContextManager

logger = logging.getLogger("a2at.observability")


class _AttributeSnapshot:
    """set_attribute collector: exact span-attribute snapshot for the F span_filter.

    Built through the SAME writer (``write_client_call_attributes``) so the
    filter's view can never drift from the real span attributes.
    """

    __slots__ = ("attributes",)

    def __init__(self) -> None:
        self.attributes: dict[str, Any] = {}

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value


@dataclass
class A2ATClientCall:
    span: Any | None
    headers: MutableMapping[str, str]


def a2at_client_call(
    operation: str,
    *,
    headers: MutableMapping[str, str] | None = None,
    task_id: str | None = None,
    context_id: str | None = None,
    message_id: str | None = None,
    role: str | None = None,
    message_metadata: Mapping[str, Any] | None = None,
    extensions: tuple[str, ...] = (),
    parts_count: int | None = None,
    protocol: str | None = None,
    attributes: Mapping[str, Any] | None = None,
    config: A2ATObservabilityConfig | None = None,
) -> AbstractContextManager[A2ATClientCall]:
    """Context manager yielding A2ATClientCall(span, headers)（spec §3.1 契约）.

    parent 次序：headers 已有 traceparent → 当前 Context → 新根。
    进入后 span 为 current（leak-proof 激活；跨 async task 边界不保证——见 docstring 顶部）。
    退出按 M1 语义设状态并记录双 duration 指标（trace 关时指标照记，信号独立）。
    OTel 未装 / 总开关关 / trace 关：no-op（headers 原样、span=None）。
    """
    resolved_config = config or A2ATObservabilityConfig()
    owned_headers: MutableMapping[str, str] = {} if headers is None else headers

    @contextmanager
    def _cm() -> Iterator[A2ATClientCall]:
        if not _otel_compat.is_enabled() or not resolved_config.enabled:
            yield A2ATClientCall(span=None, headers=owned_headers)
            return
        # Auto-config BEFORE the trace gate: the metrics-only path (trace off,
        # no user providers) must also get a real meter provider - otherwise
        # metrics silently land on the proxy meter (guide §4 degradation table).
        try:
            from a2a_t.observability.setup import ensure_otel_configured

            ensure_otel_configured(config=resolved_config)
        except Exception:  # noqa: BLE001
            logger.warning("a2at: ensure_otel_configured failed", exc_info=True)
        span: Any | None = None
        activation: Any = nullcontext()
        if _otel_compat.is_trace_enabled() and resolved_config.trace_enabled:
            try:
                from a2a_t.observability.propagation import context_from_traceparent

                parent: Any | None = None
                existing = owned_headers.get("traceparent")
                if existing:
                    parent = context_from_traceparent(existing)  # 非法 → None
                fields = ClientCallFields(
                    operation=operation, task_id=task_id, context_id=context_id,
                    message_id=message_id, role=role, extensions=extensions,
                    parts_count=parts_count, protocol=protocol,
                    message_metadata=message_metadata, config=resolved_config,
                )
                allowed = True
                if resolved_config.span_filter is not None:
                    # F: 创建前 gate——经同一 writer 生成属性快照（防口径漂移）；
                    # 异常吞掉 + WARN + 默认创建。False → 不建 span，headers 不注入。
                    snapshot = _AttributeSnapshot()
                    write_client_call_attributes(snapshot, fields, extra=attributes)
                    allowed = resolved_config.invoke_span_filter(operation, snapshot.attributes)
                if allowed:
                    tracer: Any = _otel_compat.get_tracer()
                    kwargs: dict[str, Any] = {"kind": _otel_compat.SpanKind.CLIENT}
                    if parent is not None:
                        kwargs["context"] = parent
                    span = tracer.start_span(operation, **kwargs)
                    write_client_call_attributes(
                        span,
                        fields,
                        extra=attributes,
                    )
                    inject_traceparent_from_span(owned_headers, span)
            except Exception:  # noqa: BLE001
                logger.warning("a2at: a2at_client_call span setup failed", exc_info=True)
                span = None
            if span is not None:
                activation = _otel_compat.use_span_leakproof(span)
        started = time.perf_counter()
        error: BaseException | None = None
        try:
            with activation:
                yield A2ATClientCall(span=span, headers=owned_headers)
        except BaseException as exc:
            error = exc
            raise
        finally:
            if span is not None:
                set_call_status(span, error)
                try:
                    span.end()
                except Exception:  # noqa: BLE001
                    logger.warning("a2at: failed to end client call span", exc_info=True)
            record_client_call_metrics(operation, started, resolved_config)

    return _cm()
