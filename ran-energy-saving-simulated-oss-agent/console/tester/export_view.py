"""Renderers of the arbitration export (reference-workbook shapes).

The functions here are pure: they take the collected batch item data and return cell strings.
Nothing reads the run directory or a transcript file, so the XLSX report stays deterministic.

The reference worksheet the test team arbitrates with uses:

* a nested JSON path with array indices for the intent difference (``A[0].B``);
* three difference classes in the order missing / added / changed;
* a one-line interaction trajectory such as ``R1 Client Task-T | …`` built from the wire frames
  (the exchanges-based milestone trajectory remains the fallback when no wire log is available).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

from ossagent.run import RunState

from console.tester.corpus.compare import (
    INTENT_ROW_ADDED,
    INTENT_ROW_CHANGED,
    INTENT_ROW_MISSING,
    INTENT_ROW_SAME,
    CompareRow,
    flatten_intent,
    structure_diffs,
    structure_equal,
)
from console.tester.corpus.intent_schema import CORPUS_INTENT_KEYS
from console.tester.messages import TesterMessages

#: Direction label of the client side in the trajectory.
_SIDE_CLIENT: Final = "Client"
#: Direction label of the server side in the trajectory.
_SIDE_SERVER: Final = "Server"

#: Inbound message labels kept in the milestone trajectory.
_MILESTONE_TYPES: frozenset[str] = frozenset(
    {
        "PROPOSE",
        "ACCEPT",
        "REJECT",
        "ABORT",
        "TARGET",
        "INFORMATION",
        "FEASIBILITY",
    }
)

#: Score and label of one item status in the arbitration worksheet.
_SCORE_BY_STATUS: dict[str, int | None] = {
    "passed": 10,
    "failed": 0,
    "partial": None,
    "error": 0,
    "cancelled": 0,
}
#: Catalog key of each status label.
_LABEL_KEY_BY_STATUS: dict[str, str] = {
    "passed": "export_label_passed",
    "failed": "export_label_failed",
    "partial": "export_label_partial",
    "error": "export_label_error",
    "cancelled": "export_label_cancelled",
}


#: Terminal states that mean the request succeeded, for the workbook's ``code`` field.
_CODE_BY_FINAL_STATE: dict[str, str] = {
    "task_completed": "SUCCESS",
    "task_failed": "FAILED",
    "failed": "FAILED",
    "incomplete": "INCOMPLETE",
}


def read_traceparent(
    runs_dir: Path | None,
    run_id: str,
    *,
    trace_id: str,
) -> tuple[str, str]:
    """Return the W3C ``traceparent`` of the run's first outbound call and where it came from.

    The wire log is the authority: the vendor EMS client and the a2a-sdk transport both record the
    headers they actually sent. Without one, a traceparent is rebuilt from the run's stable trace
    id; the second value is then ``reconstructed`` so the export can label it as such.
    """
    if runs_dir is not None and run_id:
        try:
            lines = (Path(runs_dir) / run_id / "wire.jsonl").read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, Mapping) or record.get("dir") != "out":
                continue
            headers = record.get("headers")
            if not isinstance(headers, Mapping):
                continue
            for key, value in headers.items():
                if str(key).lower() == "traceparent" and isinstance(value, str) and value:
                    return value, "wire"
    span_id = hashlib.sha256(trace_id.encode("utf-8")).hexdigest()[:16]
    return f"00-{trace_id}-{span_id}-01", "reconstructed"


def build_answer(
    run: RunState,
    *,
    refs: Mapping[str, object],
    traceparent: str,
    messages: TesterMessages | None = None,
) -> dict[str, object]:
    """Build the reference-workbook answer object of one run.

    The object carries the seven keys of the reference answer object. The exchanges are a
    normalized reconstruction from the trace spans and the transcript events, not a raw packet
    capture.
    """
    del refs  # The Task-T is already carried by the outbound message_sent span.
    if messages is None:
        messages = TesterMessages()
    result = run.result
    report = result.report if result is not None and isinstance(result.report, Mapping) else {}
    final_state = result.final_state if result is not None else ""
    code = report.get("code") or _CODE_BY_FINAL_STATE.get(str(final_state), str(final_state).upper())
    message = report.get("message") or (result.error if result is not None and result.error else "")
    final_result = report.get("finalResult")
    if not isinstance(final_result, str):
        final_result = json.dumps(report, ensure_ascii=False) if report else ""
    return {
        "code": str(code),
        "message": str(message),
        "finalResult": final_result,
        "negotiationSummary": _negotiation_summary(run),
        "exchanges": _collect_exchanges(run, messages),
        "traceparent": traceparent,
        "taskId": run.remote_task_id or (result.task_id if result is not None else None) or "",
    }


def _negotiation_summary(run: RunState) -> dict[str, object]:
    """Summarize the negotiation rounds, missing items and filled parameters of one run."""
    rounds = max((proposal.round for proposal in run.proposals), default=0)
    missing: list[object] = []
    if run.proposals:
        parameters = run.proposals[-1].parameters
        if isinstance(parameters, Mapping):
            raw_missing = parameters.get("missingItems")
            if isinstance(raw_missing, list):
                missing = [*raw_missing]
    filled: dict[str, object] = {}
    if run.result is not None and run.result.decisions:
        params = run.result.decisions[-1].filled_params
        filled = dict(params) if isinstance(params, Mapping) else {}
    return {"missingItems": missing, "filledParams": filled, "negotiationRounds": rounds}


def _collect_exchanges(
    run: RunState, messages: TesterMessages | None = None
) -> list[dict[str, object]]:
    """Return the outbound and inbound exchanges of one run in sequence order."""
    if messages is None:
        messages = TesterMessages()
    pending: list[tuple[int, int, dict[str, object]]] = []
    position = 0
    first_outbound = True
    for span in run.traces:
        if span.get("kind") != "message_sent":
            continue
        detail = span.get("detail")
        detail_map = detail if isinstance(detail, Mapping) else {}
        performative = str(detail_map.get("performative") or "")
        message_type = "Task-T" if performative == "TASK_T" else (performative or "Task-T")
        round_number = span.get("round")
        if not isinstance(round_number, int):
            round_number = 1 if first_outbound else 0
        first_outbound = False
        pending.append(
            (
                _seq_of(span, position),
                position,
                {
                    "round": round_number,
                    "step": messages.get("export_step_outbound", message_type=message_type),
                    "direction": "OUT",
                    "messageType": message_type,
                    "templateUri": detail_map.get("templateUri"),
                    "payload": _outbound_payload(detail_map, span),
                    "durationMs": _number(span.get("durationMs")),
                    "timestamp": str(span.get("startedAt") or ""),
                },
            )
        )
        position += 1
    events = run.transcript.events if run.transcript is not None else []
    for entry in events:
        if entry.get("entryType") != "event":
            continue
        if str(entry.get("direction") or "server->client") != "server->client":
            continue
        message_type = _inbound_type(entry)
        pending.append(
            (
                _seq_of(entry, position),
                position,
                {
                    # A status/artifact row has no negotiation round. ``None`` keeps it out of the
                    # milestone trajectory instead of pretending it is round 0.
                    "round": entry.get("round") if isinstance(entry.get("round"), int) else None,
                    "step": messages.get("export_step_inbound", message_type=message_type),
                    "direction": "IN",
                    "messageType": message_type,
                    "templateUri": entry.get("templateUri"),
                    "payload": _inbound_payload(entry),
                    "durationMs": _number(entry.get("durationMs")),
                    "timestamp": str(entry.get("ts") or ""),
                },
            )
        )
        position += 1
    pending.sort(key=lambda item: (item[0], item[1]))
    return [exchange for _seq, _position, exchange in pending]


def _outbound_payload(
    detail: Mapping[str, object], span: Mapping[str, object] | None = None
) -> dict[str, object]:
    """Reconstruct the outbound A2A message body from one ``message_sent`` span detail.

    An A2A-T message carries its task and negotiation bodies in metadata keyed by the extension
    URI; its text part is only a short label. The Exchange tab has no other copy of those bodies,
    so both extension keys and the negotiation context are rebuilt here.
    """
    span_map = span if isinstance(span, Mapping) else {}
    text = detail.get("taskT") or detail.get("summary") or ""
    metadata: dict[str, object] = {}
    if detail.get("templateUri"):
        metadata["templateUri"] = detail["templateUri"]
    if detail.get("extensionUri") and detail.get("taskT"):
        metadata[str(detail["extensionUri"])] = detail["taskT"]
    if detail.get("negotiationUri") and detail.get("negotiationT"):
        metadata[str(detail["negotiationUri"])] = detail["negotiationT"]
    negotiation_context = detail.get("negotiationContext")
    if isinstance(negotiation_context, Mapping) and negotiation_context:
        metadata["negotiationContext"] = dict(negotiation_context)
    message: dict[str, object] = {
        "role": "ROLE_USER",
        "parts": [{"text": str(text)}],
        "metadata": metadata,
    }
    if detail.get("messageId"):
        message["messageId"] = detail["messageId"]
    for key, value in (
        ("contextId", span_map.get("contextId")),
        ("taskId", detail.get("taskId")),
    ):
        if value:
            message[key] = value
    return {"message": message}


def _inbound_payload(entry: Mapping[str, object]) -> dict[str, object]:
    """Reconstruct the inbound A2A body from one normalized transcript event."""
    raw_metadata = entry.get("metadata")
    metadata: dict[str, object] = (
        {str(key): value for key, value in raw_metadata.items()}
        if isinstance(raw_metadata, Mapping)
        else {}
    )
    if entry.get("state"):
        metadata["taskState"] = entry["state"]
    payload: dict[str, object] = {
        "role": "ROLE_AGENT",
        "parts": [{"text": str(entry.get("content") or entry.get("summary") or "")}],
        "metadata": metadata,
    }
    for key, source in (("contextId", "contextId"), ("taskId", "taskId")):
        if entry.get(source):
            payload[key] = entry[source]
    return payload


def _inbound_type(entry: Mapping[str, object]) -> str:
    """Return the reference message type of one inbound event."""
    kind = str(entry.get("kind") or "")
    if kind == "status":
        return str(entry.get("state") or "STATUS")
    if kind == "artifact":
        return "ARTIFACT"
    performative = entry.get("performative")
    return str(performative).upper() if performative else "RESULT"


def _seq_of(entry: Mapping[str, object], fallback: int) -> int:
    """Return the shared run sequence number of one entry."""
    value = entry.get("seq")
    return value if isinstance(value, int) else fallback


def _number(value: object) -> float:
    """Return a numeric duration, zero when absent."""
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def render_intent_diff(
    expected: Mapping[str, object] | None,
    actual: Mapping[str, object] | None,
    messages: TesterMessages | None = None,
) -> str:
    """Render the difference between the reference and the answer intent.

    A corpus intent is compared with the same normalization the pass/fail decision uses, so a
    notation-only difference is reported as an expression difference instead of a value change.
    A document outside the corpus schema falls back to a structural walk. The catalog's
    identical-diff label when both documents agree; ``""`` when the answer intent was not
    collected (pure A2A or a batch that stopped before the SDK stages).

    ``messages`` localizes the difference labels; ``None`` keeps Chinese.
    """
    if messages is None:
        messages = TesterMessages()
    if not isinstance(expected, Mapping) or not isinstance(actual, Mapping):
        return ""
    if _is_corpus_intent(expected) and _is_corpus_intent(actual):
        lines = [
            line
            for row in flatten_intent(expected, actual, messages=messages)
            if (line := _flattened_diff_line(row, messages))
        ]
        return "\n".join(lines) if lines else messages.get("export_diff_identical")
    missing: list[str] = []
    added: list[str] = []
    changed: list[str] = []
    _walk(expected, actual, "", missing, added, changed, messages)
    lines = [*missing, *added, *changed]
    return "\n".join(lines) if lines else messages.get("export_diff_identical")


def intent_structure(
    expected: Mapping[str, object] | None,
    actual: Mapping[str, object] | None,
    messages: TesterMessages | None = None,
) -> dict[str, object]:
    """Return the semantic and structural verdict of one expected-vs-actual intent pair.

    ``semantic`` reuses the same normalization the pass/fail decision uses; ``structure`` asks
    whether both documents carry the same keys, nesting and value types. The test team judges the
    field structure, so a reading that means the same thing in a different shape must not read as
    a full match. ``diffs`` names the keys/types that differ, in ``messages``' language.
    """
    if messages is None:
        messages = TesterMessages()
    if (
        not isinstance(expected, Mapping)
        or not isinstance(actual, Mapping)
        or not expected
        or not actual
    ):
        return {"semantic": "unavailable", "structure": "unavailable", "diffs": []}
    rows = flatten_intent(expected, actual, messages=messages)
    # A document outside the corpus schema has no normalizer: exact equality is the only semantic
    # reading available, and it still keeps a structure-only difference visible below.
    semantic_same = (
        all(row.verdict == INTENT_ROW_SAME for row in rows) if rows else expected == actual
    )
    structure_same = structure_equal(expected, actual)
    return {
        "semantic": "same" if semantic_same else "different",
        "structure": "same" if structure_same else "different",
        "diffs": (
            [] if structure_same else _localized_structure_diffs(expected, actual, messages)
        ),
    }


def _localized_structure_diffs(
    expected: Mapping[str, object],
    actual: Mapping[str, object],
    messages: TesterMessages,
) -> list[dict[str, object]]:
    """Render the structure difference codes of :func:`structure_diffs` as prose."""
    kind_labels = {
        "field": messages.get("export_structure_kind_field"),
        "array": messages.get("export_structure_kind_array"),
        "type": messages.get("export_structure_kind_type"),
    }
    value_labels = {
        "present": messages.get("export_structure_present"),
        "missing": messages.get("export_structure_missing"),
        "empty": messages.get("export_structure_empty"),
    }
    rows: list[dict[str, object]] = []
    for row in structure_diffs(expected, actual):
        rows.append(
            {
                "path": row.get("path", ""),
                "kind": kind_labels.get(str(row.get("kind") or ""), str(row.get("kind") or "")),
                "expected": value_labels.get(
                    str(row.get("expected") or ""), str(row.get("expected") or "")
                ),
                "actual": value_labels.get(
                    str(row.get("actual") or ""), str(row.get("actual") or "")
                ),
            }
        )
    return rows


def intent_structure_label(
    document: Mapping[str, object] | None,
    messages: TesterMessages | None = None,
) -> str:
    """Render one :func:`intent_structure` document as the short workbook label."""
    if not isinstance(document, Mapping):
        return ""
    if messages is None:
        messages = TesterMessages()
    semantic = str(document.get("semantic") or "")
    if semantic == "unavailable":
        return ""
    if semantic != "same":
        return messages.get("export_structure_different")
    return (
        messages.get("export_structure_same")
        if document.get("structure") == "same"
        else messages.get("export_structure_semantic_only")
    )


def _is_corpus_intent(document: Mapping[str, object]) -> bool:
    """Return whether every key of one document belongs to the corpus intent schema."""
    return set(document) <= set(CORPUS_INTENT_KEYS)


def _flattened_diff_line(row: CompareRow, messages: TesterMessages) -> str:
    """Render one normalized intent row in the workbook's diff notation."""
    path = row.path.removeprefix("intent.")
    if row.verdict == INTENT_ROW_MISSING:
        return messages.get("export_diff_missing", path=path, value=_json(row.expected))
    if row.verdict == INTENT_ROW_ADDED:
        return messages.get("export_diff_added", path=path, value=_json(row.actual))
    if row.verdict == INTENT_ROW_CHANGED:
        return messages.get(
            "export_diff_changed",
            path=path,
            expected=_plain(row.expected),
            actual=_plain(row.actual),
        )
    if row.status != INTENT_ROW_SAME:
        return messages.get(
            "export_diff_expression",
            path=path,
            expected=_plain(row.expected),
            actual=_plain(row.actual),
        )
    return ""


def _walk(
    expected: object,
    actual: object,
    path: str,
    missing: list[str],
    added: list[str],
    changed: list[str],
    messages: TesterMessages,
) -> None:
    """Collect missing, added and changed leaves below ``path``."""
    if isinstance(expected, Mapping) and isinstance(actual, Mapping):
        for key, value in expected.items():
            child = _child_path(path, str(key))
            if key not in actual:
                missing.append(
                    messages.get("export_diff_missing", path=child, value=_json(value))
                )
            else:
                _walk(value, actual[key], child, missing, added, changed, messages)
        for key, value in actual.items():
            if key not in expected:
                added.append(
                    messages.get(
                        "export_diff_added",
                        path=_child_path(path, str(key)),
                        value=_json(value),
                    )
                )
        return
    if isinstance(expected, list) and isinstance(actual, list):
        for index, value in enumerate(expected):
            child = f"{path}[{index}]"
            if index >= len(actual):
                missing.append(
                    messages.get("export_diff_missing", path=child, value=_json(value))
                )
            else:
                _walk(value, actual[index], child, missing, added, changed, messages)
        for index in range(len(expected), len(actual)):
            added.append(
                messages.get(
                    "export_diff_added",
                    path=f"{path}[{index}]",
                    value=_json(actual[index]),
                )
            )
        return
    if expected != actual:
        changed.append(
            messages.get(
                "export_diff_changed",
                path=path or "<root>",
                expected=_plain(expected),
                actual=_plain(actual),
            )
        )


def _child_path(path: str, key: str) -> str:
    """Append one mapping key to a JSON path."""
    return f"{path}.{key}" if path else key


def _json(value: object) -> str:
    """Render one value as compact JSON (strings quoted, Unicode kept)."""
    return json.dumps(value, ensure_ascii=False)


def _plain(value: object) -> str:
    """Render one changed scalar for the ``ref → ans`` clause."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def render_trajectory(exchanges: Sequence[Mapping[str, object]]) -> str:
    """Render the milestone trajectory column of one item."""
    lines: list[str] = []
    for exchange in exchanges:
        direction = str(exchange.get("direction") or "").upper()
        label = str(exchange.get("messageType") or "").strip()
        if direction == "OUT":
            side = _SIDE_CLIENT
            label = label or "Task-T"
        elif direction == "IN":
            side = _SIDE_SERVER
            # Only a Task state or a negotiation performative is a milestone; a plain RESULT
            # message repeats what the Task-T exchange already showed.
            if not (label.startswith("TASK_STATE_") or label in _MILESTONE_TYPES):
                continue
        else:
            continue
        round_number = exchange.get("round")
        # A Task state is an observation, not a negotiation round; printing ``Round 0`` for it
        # would read as a zero-th round in the arbitration workbook.
        prefix = f"Round {round_number} | " if isinstance(round_number, int) else ""
        lines.append(f"### {prefix}{side} | {label}")
    return "\n\n".join(lines)


#: Prefix the vendor repeats on every Task state; the trajectory shows the bare state name.
_TASK_STATE_PREFIX: Final = "TASK_STATE_"

#: Heading that opens the fixed tail of every Task-T message (the boilerplate sections).
_TASK_T_FIXED_HEADING: Final = re.compile(r"^#{1,6}\s*Terminology\b", re.MULTILINE)


def render_wire_trajectory(records: Sequence[Mapping[str, object]]) -> str:
    """Render the interaction trajectory from the raw wire frames, one hop per line.

    The interaction column prints every frame verbatim; this column answers "who said what, in
    which order" at a glance. Each business frame becomes one line: the round and side, the
    message title (Task-T, a negotiation performative or a Task state) and the core body. A frame
    wrapped in a JSON-RPC ``result``, a vendor ``data``/``payload`` envelope or a JSON array is
    unwrapped first, so every core frame the interaction column shows also reaches this column.
    Header frames, blank SSE lines, heartbeats and dropped duplicate pushes stay in the
    interaction column only. A rejected frame is kept as an ``ERROR`` line because it explains a
    negotiation that never reached the wire log.
    """
    lines: list[str] = []
    current_round: int | None = None
    for record in records:
        record_lines, current_round = _wire_trajectory_lines(record, current_round)
        lines.extend(record_lines)
    return "\n".join(lines)


def _is_wire_error(record: Mapping[str, object]) -> bool:
    """Return whether one record comes from ``wire-error.jsonl``."""
    return "type" in record and "message" in record and "dir" not in record


def _wire_trajectory_lines(
    record: Mapping[str, object], current_round: int | None
) -> tuple[list[str], int | None]:
    """Return one wire record's trajectory lines and the round the next frame belongs to."""
    if _is_wire_error(record):
        label = str(record.get("type") or "")
        message = str(record.get("message") or "")
        detail = f"{label}: {message}" if label and message else (label or message)
        line = f"ERROR | {_one_line(detail)}" if detail.strip() else "ERROR"
        return [line], current_round
    sse_line = record.get("line")
    if isinstance(sse_line, str):
        summaries = _sse_trajectory_summaries(sse_line)
        return _summary_lines(summaries, _SIDE_SERVER, current_round)
    source = record.get("source")
    if isinstance(source, str) and source:
        if record.get("dropped"):
            return [], current_round
        body = _decoded_body(record.get("body"))
        summaries = _frame_summaries(body)
        if not summaries:
            # A push without a recognizable frame (or a body that is not JSON) still names the hop.
            return [f"{_SIDE_SERVER} {source}"], current_round
        return _summary_lines(summaries, _SIDE_SERVER, current_round, fallback_title=source)
    body = _decoded_body(record.get("body"))
    side = _SIDE_SERVER if str(record.get("dir") or "").lower() == "in" else _SIDE_CLIENT
    return _summary_lines(_frame_summaries(body), side, current_round)


def _summary_lines(
    summaries: Sequence[tuple[str, str, int | None]],
    side: str,
    current_round: int | None,
    *,
    fallback_title: str = "",
) -> tuple[list[str], int | None]:
    """Turn the summaries of one record into trajectory lines, carrying the round forward."""
    lines: list[str] = []
    for title, text, round_number in summaries:
        line, current_round = _rounded_row(
            round_number, side, title or fallback_title, text, current_round
        )
        lines.append(line)
    return lines, current_round


def _sse_trajectory_summaries(line: str) -> list[tuple[str, str, int | None]]:
    """Return the business frames of one SSE ``data:`` line; blank lines and heartbeats end here."""
    stripped = line.strip()
    if not stripped.startswith("data:"):
        return []
    payload = stripped[len("data:") :].strip()
    if not payload:
        return []
    try:
        body = json.loads(payload)
    except json.JSONDecodeError:
        return []
    return _frame_summaries(body)


def _rounded_row(
    round_number: int | None,
    side: str,
    title: str,
    body: str,
    current_round: int | None,
) -> tuple[str, int | None]:
    """Render one row and carry the current round forward, defaulting the first Task-T to round 1."""
    if round_number is not None:
        current_round = round_number
    elif title == "Task-T" and current_round is None:
        current_round = 1
    return _trajectory_row(current_round, side, title, body), current_round


#: Keys a JSON-RPC response or a vendor push may wrap the real frame payload in.
_PAYLOAD_ENVELOPE_KEYS: Final = ("result", "response", "payload", "data")

#: How deep a nested envelope is unwrapped before it is treated as an opaque frame.
_ENVELOPE_DEPTH_LIMIT: Final = 4


def _frame_summaries(payload: object, depth: int = 0) -> list[tuple[str, str, int | None]]:
    """Return one summary per business frame inside a payload.

    A frame may arrive as a JSON array, or wrapped in a JSON-RPC ``result`` or a vendor
    ``data``/``payload`` envelope. Every recognized frame becomes one summary, so a record the
    interaction column prints verbatim also reaches the trajectory as one line per frame.
    """
    if depth > _ENVELOPE_DEPTH_LIMIT:
        return []
    if isinstance(payload, (list, tuple)):
        summaries: list[tuple[str, str, int | None]] = []
        for item in payload:
            summaries.extend(_frame_summaries(item, depth + 1))
        return summaries
    if not isinstance(payload, Mapping):
        return []
    title, text, round_number = _direct_frame_summary(payload)
    if title:
        return [(title, text, round_number)]
    for key in _PAYLOAD_ENVELOPE_KEYS:
        nested = payload.get(key)
        if isinstance(nested, (Mapping, list, tuple)):
            summaries = _frame_summaries(nested, depth + 1)
            if summaries:
                return summaries
    return []


def _direct_frame_summary(body: Mapping[str, object]) -> tuple[str, str, int | None]:
    """Return the title, core body and round of one inbound frame or webhook push."""
    for key in ("task", "statusUpdate"):
        envelope = body.get(key)
        if isinstance(envelope, Mapping):
            status = envelope.get("status")
            if isinstance(status, Mapping):
                state = str(status.get("state") or "")
                return _state_title(state), _status_text(status), _negotiation_round(envelope)
    status = body.get("status")
    if isinstance(status, Mapping):
        state = str(status.get("state") or "")
        return _state_title(state), _status_text(status), None
    artifact = body.get("artifactUpdate")
    if isinstance(artifact, Mapping):
        return "ARTIFACT", _parts_text(artifact.get("artifact")), None
    message = body.get("message")
    if isinstance(message, Mapping):
        return _message_summary(message)
    # The normalized transcript shape kept by older fixtures.
    state = body.get("state")
    if isinstance(state, str) and state:
        return _state_title(state), _message_text(body.get("message")), None
    return "", "", None


def _message_summary(message: Mapping[str, object]) -> tuple[str, str, int | None]:
    """Return the title and core body of one A2A message (outbound or inbound)."""
    metadata = message.get("metadata")
    performative = _performative(message)
    negotiation = _metadata_text(metadata, "Negotiation-T")
    task_t = _metadata_text(metadata, "Task-T")
    round_number = _negotiation_round(message)
    if performative and performative != "TASK_T":
        return performative, negotiation or _parts_text(message), round_number
    if task_t:
        return "Task-T", _before_task_t_fixed_sections(task_t), round_number
    if negotiation:
        return "Negotiation-T", negotiation, round_number
    return "Message", _parts_text(message), round_number


def _before_task_t_fixed_sections(text: str) -> str:
    """Keep the task-specific Task-T prose and drop the fixed Terminology Explanation tail."""
    match = _TASK_T_FIXED_HEADING.search(text)
    return text[: match.start()].strip() if match else text


def _state_title(state: str) -> str:
    """Return the bare Task state name (``TASK_STATE_SUBMITTED`` -> ``SUBMITTED``)."""
    value = state.strip()
    if value.startswith(_TASK_STATE_PREFIX):
        value = value[len(_TASK_STATE_PREFIX) :]
    return value


def _status_text(status: Mapping[str, object]) -> str:
    """Return the short status sentence; the structured task reading is a separate column."""
    return _before_structured(_one_line(_parts_text(status.get("message"))))


def _parts_text(message: object) -> str:
    """Return every text part of one A2A message joined by newlines."""
    if not isinstance(message, Mapping):
        return ""
    parts = message.get("parts")
    if not isinstance(parts, list):
        return ""
    return "\n".join(
        str(part["text"])
        for part in parts
        if isinstance(part, Mapping)
        and isinstance(part.get("text"), str)
        and str(part.get("text")).strip()
    )


def _message_text(value: object) -> str:
    """Return a message body that may be a plain string or an A2A message object."""
    if isinstance(value, Mapping):
        return _parts_text(value)
    return _one_line(str(value)) if isinstance(value, str) else ""


def _metadata_text(metadata: object, marker: str) -> str:
    """Return the first metadata value whose key names ``marker`` (Task-T / Negotiation-T)."""
    if not isinstance(metadata, Mapping):
        return ""
    for key, value in metadata.items():
        if isinstance(key, str) and marker in key and isinstance(value, str) and value.strip():
            return value
    return ""


def _performative(message: Mapping[str, object]) -> str:
    """Return the negotiation performative of one A2A message, empty when it is not a negotiation."""
    metadata = message.get("metadata")
    if not isinstance(metadata, Mapping):
        return ""
    context = metadata.get("negotiationContext")
    if not isinstance(context, Mapping):
        return ""
    value = context.get("performative")
    return str(value).upper() if isinstance(value, str) and value else ""


def _negotiation_round(message: Mapping[str, object]) -> int | None:
    """Return the negotiation round of one A2A message, ``None`` when it carries none."""
    metadata = message.get("metadata")
    if not isinstance(metadata, Mapping):
        return None
    context = metadata.get("negotiationContext")
    if not isinstance(context, Mapping):
        return None
    value = context.get("round")
    if isinstance(value, int | float) and not isinstance(value, bool):
        return int(value)
    return None


def _trajectory_row(round_number: int | None, side: str, title: str, body: str) -> str:
    """Return one compact ``R1 Client Task-T | body`` line."""
    prefix = f"R{round_number} {side}" if isinstance(round_number, int) else side
    head = f"{prefix} {title}".strip()
    text = _one_line(body)
    return f"{head} | {text}" if text else head


def _decoded_body(value: object) -> object:
    """Return a wire body decoded from JSON when it was logged as a string."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _one_line(text: str) -> str:
    """Collapse one message body to a single line so every hop stays on one row."""
    return " ".join(text.split())


def _before_structured(text: str) -> str:
    """Keep the sentence before a structured task reading (``Task creation succeeded{...}``)."""
    return text.split("{", 1)[0].strip()


def wire_frame_documents(
    records: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    """Return every raw wire record as one numbered JSON object.

    Every field of the record is kept verbatim (unknown fields included); only the frame number
    is added. Nothing is summarized, so the documents are the complete evidence.
    """
    return [{**dict(record), "i": index} for index, record in enumerate(records, start=1)]


def render_wire_json(
    records: Sequence[Mapping[str, object]],
    *,
    run_id: str = "",
) -> str:
    """Render one run's wire records as a single compact JSON document.

    The whole interaction column is one JSON value, so a reader can format it once instead of
    formatting each frame separately. Every frame is kept verbatim inside ``frames``.
    """
    document = {
        "runId": run_id,
        "frameCount": len(records),
        "sources": ["wire.jsonl", "wire-oss.jsonl", "wire-error.jsonl"],
        "frames": wire_frame_documents(records),
    }
    return json.dumps(document, ensure_ascii=False, separators=(",", ":"))


def render_wire_frame_json(record: Mapping[str, object], index: int) -> str:
    """Render one frame as compact JSON for the overflow worksheet."""
    return json.dumps({**dict(record), "i": index}, ensure_ascii=False, separators=(",", ":"))


#: Stage names in execution order, used to name the first unexplained stage of a row.
_STAGE_ORDER: Final[tuple[str, ...]] = (
    "intent",
    "task_t",
    "validate",
    "send",
    "negotiate",
    "accepted",
    "working",
    "final",
)

#: Stage statuses whose message explains why the row is not a clean pass.
_EXPLAINING_STAGE_STATUSES: Final[frozenset[str]] = frozenset(
    {"waiting", "warning", "error", "failed"}
)

#: Record-only stages whose message still explains a non-green row.
_RECORDED_REASON_STAGES: Final[frozenset[str]] = frozenset({"intent", "final"})


def verdict_reason(
    item: Mapping[str, object], messages: TesterMessages | None = None
) -> str:
    """Explain why one row is not ``passed``.

    The arbitration workbook used to leave the whole column empty for a ``partial`` row: the
    evidence was spread across the stage-difference sheet and the run console. The reason is built
    from the same snapshot the UI shows, in the order a reviewer needs it: the run's own error, the
    first non-green stage message, then the human-review trigger of an undecided intent.

    ``messages`` is the batch's message set; the reason is rendered once at snapshot time in the
    language the batch was created in (D9).
    """
    if messages is None:
        messages = TesterMessages()
    status = str(item.get("status") or "")
    if status in {"", "passed"}:
        return ""
    reasons: list[str] = []
    error = item.get("error")
    if isinstance(error, str) and error.strip():
        reasons.append(error.strip())
    stages = item.get("stages")
    if isinstance(stages, Mapping):
        for stage_name in reversed(_STAGE_ORDER):
            stage = stages.get(stage_name)
            if not isinstance(stage, Mapping):
                continue
            stage_status = str(stage.get("status") or "")
            message = str(stage.get("message") or "").strip()
            if message and any(message in reason for reason in reasons):
                # The run error and the stage message often carry the same sentence; one copy is
                # enough.
                continue
            if stage_status in _EXPLAINING_STAGE_STATUSES:
                reasons.append(
                    messages.get("verdict_stage", stage=stage_name, message=message)
                    if message
                    else stage_name
                )
            elif stage_status == "recorded" and stage_name in _RECORDED_REASON_STAGES:
                reasons.append(
                    messages.get("verdict_stage", stage=stage_name, message=message)
                    if message
                    else messages.get("verdict_recorded", stage=stage_name)
                )
    review_label = messages.get("verdict_needs_review_base")
    if item.get("needsReview") and not any(review_label in reason for reason in reasons):
        paths = _residual_paths(item.get("intentVerdict"))
        suffix = (
            messages.get("verdict_review_paths", paths=", ".join(paths[:3])) if paths else ""
        )
        reasons.append(messages.get("verdict_needs_review", suffix=suffix))
    return messages.get("verdict_separator").join(_unique_reasons(reasons))


def _residual_paths(verdict: object) -> list[str]:
    """Return the field paths of one persisted intent verdict's residual rows."""
    if not isinstance(verdict, Mapping):
        return []
    residual = verdict.get("residual")
    if not isinstance(residual, list):
        return []
    return [
        str(row.get("path") or "")
        for row in residual
        if isinstance(row, Mapping) and row.get("path")
    ]


def _unique_reasons(reasons: Sequence[str]) -> list[str]:
    """Drop empty and repeated reasons while keeping their priority order."""
    unique: list[str] = []
    for reason in reasons:
        if reason and reason not in unique:
            unique.append(reason)
    return unique


def score_for(status: str) -> int | None:
    """Return the automatic score of one item status, ``None`` when not judged."""
    return _SCORE_BY_STATUS.get(status)


def result_label(status: str, messages: TesterMessages | None = None) -> str:
    """Return the summary label of one item status in the resolved message set's language."""
    resolved = messages if messages is not None else TesterMessages()
    key = _LABEL_KEY_BY_STATUS.get(status)
    return resolved.get(key) if key is not None else ""


__all__ = [
    "intent_structure",
    "intent_structure_label",
    "render_intent_diff",
    "render_trajectory",
    "render_wire_frame_json",
    "render_wire_json",
    "result_label",
    "score_for",
    "verdict_reason",
]
