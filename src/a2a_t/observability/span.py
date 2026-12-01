# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# All Rights Reserved.
#
# SPDX-License-Identifier: Apache-2.0
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""A2ATSpan: manual span API (context manager) for user-created spans; NoOp when OTel is off."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from a2a_t.observability import _otel_compat

logger = logging.getLogger("a2at.observability")

_VALID_KINDS = frozenset({"INTERNAL", "CLIENT", "SERVER", "PRODUCER", "CONSUMER"})


class A2ATSpan:
    """Manual A2A-T span. Absorbs all calls when OpenTelemetry is unavailable."""

    def __init__(
        self,
        name: str,
        *,
        kind: str = "INTERNAL",
        attributes: Mapping[str, str | int | bool] | None = None,
        context: Any | None = None,
        parent_traceparent: str | None = None,
        link_traceparents: tuple[str, ...] = (),
    ) -> None:
        if kind not in _VALID_KINDS:
            raise ValueError(f"invalid span kind: {kind}")
        if context is not None and parent_traceparent is not None:
            raise ValueError("provide either context or parent_traceparent, not both")
        self._name = name
        self._kind = kind
        self._attributes = dict(attributes) if attributes else {}
        self._context = context
        self._parent_traceparent = parent_traceparent
        # link_traceparents 预解析为 Link 列表（非法项忽略）
        from a2a_t.observability.propagation import span_context_from_traceparent

        self._links: list[Any] = []
        if _otel_compat.is_enabled():
            from opentelemetry.trace import Link

            for tp in link_traceparents:
                sc = span_context_from_traceparent(tp)
                if sc is not None:
                    self._links.append(Link(sc))
        self._span: Any = None
        self._cm: Any = None
        self._ended = False

    def _start(self) -> Any:
        if not _otel_compat.is_enabled():
            return None
        from a2a_t.observability.propagation import _coerce_parent_context

        tracer: Any = _otel_compat.get_tracer()
        kwargs: dict[str, Any] = {}
        span_kind = getattr(_otel_compat.SpanKind, self._kind, None)
        if span_kind is not None:
            kwargs["kind"] = span_kind
        if self._links:
            kwargs["links"] = list(self._links)
        parent = _coerce_parent_context(self._context if self._context is not None else self._parent_traceparent)
        if parent is not None:
            kwargs["context"] = parent
        self._span = tracer.start_span(self._name, **kwargs)
        if self._attributes:
            try:
                self._span.set_attributes(self._attributes)
            except Exception:  # noqa: BLE001
                logger.warning("a2at: failed to set span attributes", exc_info=True)
        self._cm = _otel_compat.use_span_leakproof(self._span)
        self._cm.__enter__()
        return self._span

    def _end(self, exc: BaseException | None) -> None:
        if self._span is None or self._ended:
            return
        self._ended = True
        try:
            if exc is not None:
                self._span.record_exception(exc)
                error = getattr(_otel_compat.StatusCode, "ERROR", None)
                if error is not None:
                    self._span.set_status(error, str(exc))
            else:
                ok = getattr(_otel_compat.StatusCode, "OK", None)
                if ok is not None:
                    self._span.set_status(ok)
        finally:
            if self._span is not None:
                try:
                    self._span.end()
                except Exception:  # noqa: BLE001
                    logger.warning("a2at: failed to end span", exc_info=True)
            cm, self._cm = self._cm, None
            if cm is not None:
                cm.__exit__(None, None, None)

    def __enter__(self) -> A2ATSpan:
        if self._cm is not None or self._ended:
            raise RuntimeError("A2ATSpan is single-use; create a new instance for each span")
        self._start()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._end(exc_val)

    def set_attribute(self, key: str, value: str | int | bool) -> None:
        if self._span is not None:
            self._span.set_attribute(key, value)

    def add_link(self, other: A2ATSpan) -> None:
        """Link another A2ATSpan. Before enter: applied at creation; after enter: span.add_link."""
        if other._span is None:
            return
        other_context = other._span.get_span_context()
        if other_context is None:
            return
        if self._span is not None:
            add_link = getattr(self._span, "add_link", None)
            if callable(add_link):
                add_link(other_context)
            return
        if _otel_compat.is_enabled():
            from opentelemetry.trace import Link

            self._links.append(Link(other_context))

    @property
    def traceparent(self) -> str | None:
        from a2a_t.observability.propagation import traceparent_from_span_context

        if self._span is None:
            return None
        try:
            return traceparent_from_span_context(self._span.get_span_context())
        except Exception:  # noqa: BLE001
            return None

    def add_link_traceparent(self, traceparent: str) -> None:
        """LINK by traceparent string（激活前入列表；激活后 add_link；已 end 忽略）。"""
        if self._ended:
            return
        from a2a_t.observability.propagation import span_context_from_traceparent

        sc = span_context_from_traceparent(traceparent)
        if sc is None:
            return
        if self._span is not None:
            add_link = getattr(self._span, "add_link", None)
            if callable(add_link):
                try:
                    add_link(sc)
                except Exception:  # noqa: BLE001
                    logger.warning("a2at: add_link failed", exc_info=True)
            return
        if _otel_compat.is_enabled():
            from opentelemetry.trace import Link

            self._links.append(Link(sc))
