"""Shared client-protocol-call core: decorator 与 a2at_client_call 的同一口径（spec §3.1）。

字段写入 / 状态语义（M1）/ 双指标 / traceparent 注入——两处入口共用，防口径分叉。
全部吞异常（观测失败不改业务）。OTel 惰性导入。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass
from typing import Any

from a2a_t.observability import _otel_compat
from a2a_t.observability.attributes import (
    ATTR_A2A_CONTEXT_ID,
    ATTR_A2A_EXTENSIONS,
    ATTR_A2A_MESSAGE_ID,
    ATTR_A2A_PARTS_NUMBER,
    ATTR_A2A_PROTOCOL,
    ATTR_A2A_ROLE,
    ATTR_A2A_TASK_ID,
    ATTR_GEN_AI_OPERATION_NAME,
    ATTR_SPAN_SIDE,
    extract_negotiation_attributes,
    normalize_metadata,
)
from a2a_t.observability.config import A2ATObservabilityConfig

logger = logging.getLogger("a2at.observability")

_METRIC_GEN_AI_DURATION = "gen_ai.client.operation.duration"
_METRIC_TASK_DURATION = "a2at.task.request.duration"
_METRICS: dict[str, Any] = {}


@dataclass
class ClientCallFields:
    """一次客户端协议调用的标准化字段（decorator 从请求提取；手工 API 由参数给出）。"""
    operation: str
    task_id: str | None = None
    context_id: str | None = None
    message_id: str | None = None
    role: str | None = None
    extensions: tuple[str, ...] = ()
    parts_count: int | None = None
    protocol: str | None = None
    message_metadata: Mapping[str, Any] | None = None
    config: A2ATObservabilityConfig | None = None


def write_client_call_attributes(
    span: Any, fields: ClientCallFields, *, extra: Mapping[str, Any] | None = None
) -> None:
    """写与 A2ATClientTransportDecorator entry span 同口径的属性集（spec §3.1.1 parity 表）。"""
    try:
        span.set_attribute(ATTR_GEN_AI_OPERATION_NAME, fields.operation)
        if fields.task_id:
            span.set_attribute(ATTR_A2A_TASK_ID, fields.task_id)
        if fields.context_id:
            span.set_attribute(ATTR_A2A_CONTEXT_ID, fields.context_id)
        if fields.message_id:
            span.set_attribute(ATTR_A2A_MESSAGE_ID, fields.message_id)
        if fields.role:
            span.set_attribute(ATTR_A2A_ROLE, fields.role)
        if fields.extensions:
            span.set_attribute(ATTR_A2A_EXTENSIONS, ",".join(fields.extensions))
        if fields.parts_count is not None:
            span.set_attribute(ATTR_A2A_PARTS_NUMBER, str(fields.parts_count))
        if fields.protocol:
            span.set_attribute(ATTR_A2A_PROTOCOL, fields.protocol)
        if fields.message_metadata:
            for key, value in extract_negotiation_attributes(normalize_metadata(fields.message_metadata)).items():
                span.set_attribute(key, value)
        if extra:
            for key, value in extra.items():
                span.set_attribute(key, value)
    except Exception:  # noqa: BLE001 - never break business flow
        logger.warning("a2at: failed to write client call attributes", exc_info=True)


def set_call_status(span: Any, error: BaseException | None) -> None:
    """M1 语义：GeneratorExit→UNSET；CancelledError→ERROR+"cancelled"；Exception→record+ERROR；None→OK。"""
    import asyncio

    try:
        if isinstance(error, GeneratorExit):
            return  # 消费方中止是正常关闭：保持 UNSET
        if isinstance(error, asyncio.CancelledError):
            status_error = getattr(_otel_compat.StatusCode, "ERROR", None)
            if status_error is not None:
                span.set_status(status_error, "cancelled")
            return
        if error is not None:
            span.record_exception(error)
            status_error = getattr(_otel_compat.StatusCode, "ERROR", None)
            if status_error is not None:
                span.set_status(status_error, str(error))
            return
        status_ok = getattr(_otel_compat.StatusCode, "OK", None)
        if status_ok is not None:
            span.set_status(status_ok)
    except Exception:  # noqa: BLE001
        logger.warning("a2at: failed to set call status", exc_info=True)


def _histogram(name: str, unit: str, description: str) -> Any | None:
    instrument = _METRICS.get(name)
    if instrument is None:
        meter: Any = _otel_compat.get_meter()
        instrument = meter.create_histogram(name, unit=unit, description=description)
        _METRICS[name] = instrument
    return instrument


def record_client_call_metrics(method: str, started: float, config: A2ATObservabilityConfig) -> None:
    """双指标：gen_ai.client.operation.duration + a2at.task.request.duration（side=client）。"""
    try:
        if not _otel_compat.is_metric_enabled() or not config.metric_enabled:
            return
        duration = time.perf_counter() - started
        attrs = {ATTR_GEN_AI_OPERATION_NAME: method}
        gen_ai = _histogram(_METRIC_GEN_AI_DURATION, "s", "GenAI client operation duration")
        if gen_ai is not None:
            gen_ai.record(duration, attributes=attrs)
        task = _histogram(_METRIC_TASK_DURATION, "s", "A2A-T task request duration")
        if task is not None:
            task.record(duration, attributes={**attrs, ATTR_SPAN_SIDE: "client"})
    except Exception:  # noqa: BLE001
        logger.warning("a2at: failed to record client metrics", exc_info=True)


def inject_traceparent_from_span(headers: MutableMapping[str, str], span: Any) -> None:
    """把 span 自身的 traceparent 写入 headers（原地；span None/无效时不动）。"""
    if span is None or not _otel_compat.is_enabled():
        return
    try:
        from a2a_t.observability.propagation import traceparent_from_span_context

        tp = traceparent_from_span_context(span.get_span_context())
        if tp is not None:
            headers["traceparent"] = tp
    except Exception:  # noqa: BLE001
        logger.warning("a2at: failed to inject traceparent", exc_info=True)
