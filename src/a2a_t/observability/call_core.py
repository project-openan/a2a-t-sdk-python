"""Shared client-protocol-call core: decorator 与 a2at_client_call 的同一口径（spec §3.1）。

字段写入 / 状态语义（M1）/ 双指标 / traceparent 注入——两处入口共用，防口径分叉。
全部吞异常（观测失败不改业务）。OTel 惰性导入。
"""

from __future__ import annotations

import dataclasses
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
    ATTR_A2A_OPERATION_NAME,
    ATTR_A2A_PARTS_NUMBER,
    ATTR_A2A_PROTOCOL,
    ATTR_A2A_ROLE,
    ATTR_A2A_TASK_ID,
    ATTR_AUTHORIZATION_POLICY_OPERATION_TYPE,
    ATTR_EXTENSION_NAME,
    ATTR_GEN_AI_CONVERSATION_ID,
    ATTR_GEN_AI_OPERATION_NAME,
    ATTR_NOTIFICATION_TOPIC,
    ATTR_SPAN_SIDE,
    ATTR_TASK_ID,
    ATTR_TASK_TYPE,
    DEFAULT_AUTHORIZATION_POLICY_OPERATION_TYPE_REGEX,
    DEFAULT_NOTIFICATION_TOPIC_REGEX,
    DEFAULT_TASK_TYPE_REGEX,
    extension_name_from_uri,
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
    """一次客户端协议调用的标准化字段（decorator 从请求提取；手工 API 由参数给出）。

    ``config`` 供 regex 业务属性提取（task.type / notification.topic /
    authorization.policy.operation.type，未配置时回退 DEFAULT_*_REGEX——与
    A2ATClientTransportDecorator 同口径）。
    """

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


def _write_regex_attributes(span: Any, metadata: Mapping[str, Any], config: A2ATObservabilityConfig) -> None:
    """Regex business attributes, mirroring the decorator's ``_set_regex_attributes``.

    未设置的 regex 字段回退 DEFAULT_*_REGEX（空串 opt-out）；消费
    ``ClientCallFields.config``——这是该字段唯一被消费的入口。
    """
    try:
        regex_config = dataclasses.replace(
            config,
            task_type_regex=(
                config.task_type_regex if config.task_type_regex is not None else DEFAULT_TASK_TYPE_REGEX
            ),
            notification_topic_regex=(
                config.notification_topic_regex
                if config.notification_topic_regex is not None
                else DEFAULT_NOTIFICATION_TOPIC_REGEX
            ),
            authorization_policy_operation_type_regex=(
                config.authorization_policy_operation_type_regex
                if config.authorization_policy_operation_type_regex is not None
                else DEFAULT_AUTHORIZATION_POLICY_OPERATION_TYPE_REGEX
            ),
        )
        task_type = regex_config.invoke_task_type_provider(metadata)
        if task_type:
            span.set_attribute(ATTR_TASK_TYPE, task_type)
        topic = regex_config.invoke_notification_topic_provider(metadata)
        if topic:
            span.set_attribute(ATTR_NOTIFICATION_TOPIC, topic)
        authorization = regex_config.invoke_authorization_provider(metadata)
        if authorization:
            operation_type = authorization.get(ATTR_AUTHORIZATION_POLICY_OPERATION_TYPE)
            if operation_type:
                span.set_attribute(ATTR_AUTHORIZATION_POLICY_OPERATION_TYPE, operation_type)
    except Exception:  # noqa: BLE001 - spec 8.1: regex failure -> DEBUG + omit
        logger.debug("a2at: regex attribute extraction failed", exc_info=True)


def write_client_call_attributes(
    span: Any, fields: ClientCallFields, *, extra: Mapping[str, Any] | None = None
) -> None:
    """写与 A2ATClientTransportDecorator entry span 完全一致的属性集（spec §3.1.1 parity 表）。

    与装饰器 ``_set_request_attributes`` / ``_set_message_double_attributes`` /
    ``_set_regex_attributes`` 逐键对齐：``gen_ai.operation.name`` 与
    ``gen_ai.agent.a2a.operation.name``；task_id / context_id 双写
    （``gen_ai.agent.a2at.task.id`` / ``gen_ai.conversation.id`` 单形态 +
    ``gen_ai.agent.a2a.task_id`` / ``gen_ai.agent.a2a.context_id`` 面板双写）；
    metadata 提取 extension.name、negotiation.* 与 regex 业务属性
    （task.type / notification.topic / authorization.*，经 ``fields.config``）。
    """
    try:
        span.set_attribute(ATTR_GEN_AI_OPERATION_NAME, fields.operation)
        span.set_attribute(ATTR_A2A_OPERATION_NAME, fields.operation)
        if fields.task_id:
            span.set_attribute(ATTR_A2A_TASK_ID, fields.task_id)
            span.set_attribute(ATTR_TASK_ID, fields.task_id)
        if fields.context_id:
            span.set_attribute(ATTR_A2A_CONTEXT_ID, fields.context_id)
            span.set_attribute(ATTR_GEN_AI_CONVERSATION_ID, fields.context_id)
        if fields.message_id:
            span.set_attribute(ATTR_A2A_MESSAGE_ID, fields.message_id)
        if fields.role:
            span.set_attribute(ATTR_A2A_ROLE, fields.role)
        if fields.extensions:
            span.set_attribute(ATTR_A2A_EXTENSIONS, ",".join(fields.extensions))
        if fields.parts_count is not None:
            span.set_attribute(ATTR_A2A_PARTS_NUMBER, fields.parts_count)
        if fields.protocol:
            span.set_attribute(ATTR_A2A_PROTOCOL, fields.protocol)
        metadata = normalize_metadata(fields.message_metadata)
        if metadata:
            extension = next(
                (name for name in (extension_name_from_uri(str(key)) for key in metadata) if name),
                None,
            )
            if extension:
                span.set_attribute(ATTR_EXTENSION_NAME, extension)
            for key, value in extract_negotiation_attributes(metadata).items():
                span.set_attribute(key, value)
            if fields.config is not None:
                _write_regex_attributes(span, metadata, fields.config)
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
