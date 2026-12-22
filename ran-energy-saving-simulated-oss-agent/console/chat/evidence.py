"""Build one run's self-contained forensic evidence package.

The restricted zone asks one question per incident: *what happened in this run?* The answer is
spread over four stores -- the redacted wire log, the negotiation-event table, the ADK decision
sessions and the transcript -- and every ad-hoc script that reads them picks a different field.
This module assembles one deterministic document from those stores.

The package is evidence, not analysis: it reports what the run recorded and never concludes a root
cause. It is read-only, redacted, bounded by ``maxChars`` and repeatable: two calls for the same
terminal run return the same text.

The JSON document is the single source of truth; :func:`render_evidence_text` is a rendering of the
same document, so a tool and a human see the same facts.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from infra.build_info import git_commit, sdk_version
from console.shared.wire_records import read_wire_records
from ossagent.run import HANDED_OVER
from ossagent.store.adapters.reader import read_run_evidence

#: Stable schema identifier tools can pin.
EVIDENCE_SCHEMA: Final[str] = "run-evidence/v1"

#: Default output budget; the restricted-zone tool refuses anything above the hard limit.
EVIDENCE_DEFAULT_MAX_CHARS: Final[int] = 60_000
EVIDENCE_MAX_CHARS_LIMIT: Final[int] = 63_000

#: Below this a package cannot name the run and say why it is empty; reject instead of pretending.
EVIDENCE_MIN_MAX_CHARS: Final[int] = 300

#: Excerpt length used only when the document is over budget (D4: no excerpt by default).
_TIMELINE_EXCERPT_CHARS: Final[int] = 400

#: A string this short is left alone; shrink stops instead of rewriting it forever.
_MIN_SHRINK_CHARS: Final[int] = 200

#: Negotiation-event and model-call transcript kinds that explain a stopped or retried run.
_KEY_EVENT_KINDS: Final[frozenset[str]] = frozenset(
    {
        "answer_repeated",
        "answer_unavailable",
        "counter_converted_to_accept",
        "decision_annotated",
        "decision_basis_recorded",
        "decision_reask",
        "decision_ungrounded",
        "ems_bug_empty_question",
        "observation_ended",
        "round_budget_exhausted",
        "task_tracking",
    }
)

#: Reasonability order used to annotate one model call with the diagnostic that caused it.
_REASON_KINDS: Final[tuple[str, ...]] = (
    "decision_reask",
    "decision_ungrounded",
    "answer_repeated",
    "answer_unavailable",
    "ems_bug_empty_question",
    "counter_converted_to_accept",
    "round_budget_exhausted",
)

_ROUND_PATTERN: Final[re.Pattern[str]] = re.compile(r"Round:\s*(\d+)\s+of\s+(\d+)", re.IGNORECASE)

#: Credential-bearing keys. Deliberately not a wildcard on ``token``: usage counters are evidence.
_SECRET_KEYS: Final[frozenset[str]] = frozenset(
    {
        "authorization",
        "x-auth-token",
        "cookie",
        "set-cookie",
        "accesssession",
        "access_session",
        "access_token",
        "refresh_token",
        "id_token",
        "api_key",
        "apikey",
        "secret",
        "password",
        "credential",
        "credentials",
        "auth_token",
        "session_token",
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "apikey",
        "xauthtoken",
        "client_secret",
        "clientsecret",
    }
)

_INLINE_BEARER: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]+"
)
_INLINE_QUERY_TOKEN: Final[re.Pattern[str]] = re.compile(
    r"(?i)([?&](?:token|access_token|api_key)=)[^&\s]+"
)

_TRUE_VALUES: Final[frozenset[str]] = frozenset({"true", "1", "yes", "on"})
_FALSE_VALUES: Final[frozenset[str]] = frozenset({"false", "0", "no", "off"})


@dataclass(frozen=True)
class EvidenceOptions:
    """Validated request options of one evidence call."""

    max_chars: int = EVIDENCE_DEFAULT_MAX_CHARS
    include_full_prompt: bool = False
    include_observations: bool = True
    output_format: str = "text"


def parse_evidence_options(query: Mapping[str, str]) -> EvidenceOptions:
    """Parse and validate the query string of ``GET /api/runs/{id}/evidence``.

    Args:
        query: request query parameters.

    Returns:
        The validated options.

    Raises:
        ValueError: when a value is malformed or outside the documented range.
    """
    max_chars = EVIDENCE_DEFAULT_MAX_CHARS
    raw_max = query.get("maxChars")
    if raw_max is not None:
        try:
            max_chars = int(raw_max)
        except (TypeError, ValueError) as exc:
            raise ValueError("maxChars must be an integer.") from exc
        if max_chars < EVIDENCE_MIN_MAX_CHARS or max_chars > EVIDENCE_MAX_CHARS_LIMIT:
            raise ValueError(
                f"maxChars must be between {EVIDENCE_MIN_MAX_CHARS} and "
                f"{EVIDENCE_MAX_CHARS_LIMIT}."
            )

    output_format = (query.get("format") or "text").strip().lower()
    if output_format not in {"text", "json"}:
        raise ValueError("format must be text or json.")

    include_full_prompt = _query_bool(query, "includeFullPrompt", default=False)
    include_observations = _query_bool(query, "includeObservations", default=True)
    return EvidenceOptions(
        max_chars=max_chars,
        include_full_prompt=include_full_prompt,
        include_observations=include_observations,
        output_format=output_format,
    )


def _query_bool(query: Mapping[str, str], name: str, *, default: bool) -> bool:
    """Return one boolean query parameter, raising on an unrecognized spelling."""
    raw = query.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    raise ValueError(f"{name} must be true or false.")


def build_evidence_document(
    *,
    run_id: str,
    runs_dir: Path,
    client_db_path: str | None,
    live: Mapping[str, object] | None,
    options: EvidenceOptions,
) -> dict[str, object] | None:
    """Build one run's evidence document.

    Args:
        run_id: run to inspect.
        runs_dir: directory holding ``<runId>/wire*.jsonl``.
        client_db_path: client SQLite path, or ``None`` when persistence is off.
        live: optional live snapshot collected by the caller (``snapshot`` plus the run fields
            that are not in :meth:`RunState.snapshot`).
        options: validated request options, including the output budget.

    Returns:
        The evidence document, or ``None`` when neither the database, the live manager nor the
        wire directory knows this run.
    """
    persisted = (
        read_run_evidence(client_db_path, run_id)
        if client_db_path
        else {"found": False, "reason": "the client database is not configured"}
    )
    live_snapshot = _live_snapshot(live)
    wire_records = read_wire_records(Path(runs_dir), run_id, include_errors=True)
    wire_present = _wire_present(Path(runs_dir), run_id)
    if not persisted.get("found") and live_snapshot is None and not wire_present:
        return None

    transcript, transcript_origin = _read_transcript(persisted, live_snapshot, Path(runs_dir))
    meta = _build_meta(
        run_id=run_id,
        persisted=persisted,
        live=live,
        live_snapshot=live_snapshot,
        transcript=transcript,
    )
    sources = _build_sources(
        persisted=persisted,
        live_snapshot=live_snapshot,
        wire_records=wire_records,
        wire_present=wire_present,
        transcript=transcript,
        transcript_origin=transcript_origin,
        runs_dir=Path(runs_dir),
        run_id=run_id,
    )
    negotiation_events = _list_of_mappings(persisted.get("negotiationEvents"))
    timeline = _build_timeline(wire_records, negotiation_events, transcript)
    calls = _build_model_calls(persisted, transcript)
    key_events = _key_transcript_events(transcript)
    appendix = _build_prompt_appendix(transcript, meta, options)
    observations = (
        _build_observations(
            meta=meta,
            timeline=timeline,
            negotiation_events=negotiation_events,
            calls=calls,
            key_events=key_events,
            sources=sources,
        )
        if options.include_observations
        else []
    )
    document: dict[str, object] = {
        "schema": EVIDENCE_SCHEMA,
        "run": meta,
        "sources": sources,
        "timeline": timeline,
        "negotiationEvents": negotiation_events,
        "clientModelCalls": calls,
        "transcriptEvents": key_events,
        "observations": observations,
        "promptAppendix": appendix,
        "appendixA": [],
        "truncation": {
            "maxChars": options.max_chars,
            "applied": False,
            "dropped": [],
            "notes": [],
            "utf8Bytes": 0,
        },
    }
    document = redact_evidence(document)
    return _fit_document(document, options)


def render_evidence_json(document: Mapping[str, object]) -> str:
    """Render the canonical document as compact JSON for tooling."""
    return json.dumps(document, ensure_ascii=False, separators=(",", ":"))


def render_evidence_text(document: Mapping[str, object]) -> str:
    """Render the canonical document as the text package a reviewer reads."""
    run = _mapping(document.get("run"))
    truncation = _mapping(document.get("truncation"))
    lines: list[str] = [f"# Run evidence {_text(run.get('runId'))}", ""]
    if truncation.get("applied"):
        lines.append(_truncation_banner(truncation))
        lines.append("")

    lines.extend(["## 1. Metadata", ""])
    for label, value in _metadata_rows(run):
        lines.append(f"{label}: {value}")
    lines.append("")

    lines.extend(["## 2. Core interaction timeline", ""])
    timeline = _list_of_mappings(document.get("timeline"))
    if not timeline:
        lines.append("_No wire record was found for this run._")
    else:
        for entry in timeline:
            lines.append(_timeline_line(entry))
    lines.append("")

    lines.extend(["## 3. Negotiation events", ""])
    sources = _mapping(document.get("sources"))
    negotiation_source = _mapping(sources.get("negotiationEvents"))
    events = _list_of_mappings(document.get("negotiationEvents"))
    if not negotiation_source.get("available", False):
        lines.append(
            f"_Negotiation events unavailable: {_text(negotiation_source.get('reason')) or 'unknown reason'}._"
        )
    elif not events:
        lines.append(
            "_This run has no negotiation events: the query succeeded and returned 0 rows, so the "
            "run did not negotiate._"
        )
    else:
        for event in events:
            lines.extend(_negotiation_lines(event))
    lines.append("")

    lines.extend(["## 4. Client model calls", ""])
    calls = _list_of_mappings(document.get("clientModelCalls"))
    if not calls:
        lines.append("_No client-model call was recorded for this run._")
    else:
        for call in calls:
            lines.extend(_model_call_lines(call))
    lines.append("")

    lines.extend(["## 5. Key transcript events", ""])
    key_events = _list_of_mappings(document.get("transcriptEvents"))
    if not key_events:
        lines.append("_No key diagnostic event was recorded._")
    else:
        for event in key_events:
            lines.extend(_key_event_lines(event))
    lines.append("")

    lines.extend(["## 6. Observations", ""])
    observations = _list_of_mappings(document.get("observations"))
    if not observations:
        lines.append("_No deterministic observation was found._")
    else:
        for item in observations:
            lines.append(f"- {_text(item.get('code'))}: {_text(item.get('fact'))}")
    lines.append("")

    appendix_a = _list_of_mappings(document.get("appendixA"))
    if appendix_a:
        lines.extend(["## Appendix A. Full message bodies", ""])
        for index, item in enumerate(appendix_a, start=1):
            direction = _arrow(_text(item.get("direction")))
            lines.append(f"### A{index} · {_text(item.get('at'))} · {direction}")
            lines.append(_text(item.get("text")))
            lines.append("")

    appendix = _mapping(document.get("promptAppendix"))
    if appendix.get("included") or appendix.get("available") or appendix.get("reason"):
        lines.extend(["## Appendix B. Full system instruction", ""])
        lines.append(f"version: {_text(appendix.get('version')) or 'not recorded'}")
        lines.append(f"sha256: {_text(appendix.get('sha256')) or 'not recorded'}")
        lines.append(f"length: {appendix.get('length', 0)} chars")
        lines.append(f"copies: {appendix.get('copies', 0)}")
        lines.append(f"distinct: {appendix.get('distinct', 0)}")
        note = _text(appendix.get("note"))
        if note:
            lines.append(note)
        if appendix.get("included"):
            lines.append("")
            lines.append(_text(appendix.get("text")))
        elif appendix.get("hint"):
            lines.append(_text(appendix.get("hint")))
        elif appendix.get("reason"):
            lines.append(f"not available: {_text(appendix.get('reason'))}")
        lines.append("")

    if truncation.get("applied"):
        lines.extend(["## Truncation", ""])
        lines.append(f"maxChars: {truncation.get('maxChars')}")
        lines.append(f"utf8Bytes: {truncation.get('utf8Bytes')}")
        for item in _list_of_texts(truncation.get("dropped")):
            lines.append(f"- dropped: {item}")
        for item in _list_of_texts(truncation.get("notes")):
            lines.append(f"- note: {item}")
        lines.append("")

    text = "\n".join(lines).rstrip() + "\n"
    hard_cut = truncation.get("hardCutChars")
    if isinstance(hard_cut, int) and len(text) > hard_cut:
        note = f"\n[truncated at {hard_cut} characters]\n"
        text = text[: max(0, hard_cut - len(note))] + note
    return text


def _build_meta(
    *,
    run_id: str,
    persisted: Mapping[str, object],
    live: Mapping[str, object] | None,
    live_snapshot: Mapping[str, object] | None,
    transcript: Mapping[str, object] | None,
) -> dict[str, object]:
    """Build the run metadata block from the persisted row, live snapshot and transcript."""
    persisted_run = _mapping(persisted.get("run")) if persisted.get("found") else {}
    prefer_live = bool(live_snapshot and live_snapshot.get("status") == "running")
    primary = live_snapshot if prefer_live else (persisted_run or live_snapshot or {})
    source = _mapping(primary.get("source"))
    transcript_doc = transcript or {}
    trace_meta = _trace_detail(transcript_doc, "decision_basis_recorded")
    model = _model_label(transcript_doc)

    version = _text(trace_meta.get("principlesVersion")) or _text(
        _mapping(live).get("principlesVersion")
    )
    sha256 = _text(trace_meta.get("principlesSha256"))
    principles_text = _text(_mapping(live).get("negotiationPrinciples"))
    if not sha256 and principles_text:
        sha256 = hashlib.sha256(principles_text.encode("utf-8")).hexdigest()

    error = _text(primary.get("error")) or None
    handed_over = error == HANDED_OVER
    task_id = (
        _text(persisted_run.get("serverTaskId"))
        or _text(persisted_run.get("downstreamTaskId"))
        or _text(primary.get("taskId"))
        or _text(primary.get("targetTaskId"))
    )
    successor = _text(persisted.get("successorRunId")) if persisted.get("found") else ""
    if not successor and handed_over and task_id:
        live_task_runs = _mapping(_mapping(live).get("liveTaskRuns"))
        candidates = live_task_runs.get(task_id)
        if isinstance(candidates, list):
            successor = next(
                (
                    str(candidate)
                    for candidate in candidates
                    if isinstance(candidate, str) and candidate != run_id
                ),
                "",
            )

    case_id = source.get("caseId")
    case_name = _text(source.get("caseName"))
    run_mode = (
        _text(transcript_doc.get("runMode"))
        or _text(_mapping(live).get("runMode"))
        or _text(primary.get("runMode"))
    )
    channel = _text(source.get("channel"))
    request_role = _text(source.get("requestRole"))
    if request_role:
        run_role = request_role
    elif channel.startswith("tester-baseline-"):
        run_role = "baseline"
    elif run_mode == "modify":
        run_role = "modify"
    else:
        run_role = "create"
    return {
        "runId": _text(primary.get("runId")) or run_id,
        "batchId": _text(source.get("batchId")),
        "caseId": case_id if isinstance(case_id, (int, str)) else None,
        "caseName": case_name,
        "protocol": _text(primary.get("protocol")),
        "runMode": run_mode,
        "runRole": run_role,
        "decisionMode": _text(primary.get("mode")),
        "scenario": _text(primary.get("scenario")),
        "conversationId": _text(primary.get("conversationId")),
        "traceId": _text(primary.get("traceId")),
        "startedAt": _text(primary.get("createdAt"))
        or _text(transcript_doc.get("startedAt")),
        "finishedAt": _text(primary.get("finishedAt"))
        or _text(transcript_doc.get("finishedAt")),
        "status": _text(primary.get("status")),
        "finalState": _text(primary.get("finalState")),
        "error": error,
        "transport": _text(primary.get("transport")),
        "discovery": _text(primary.get("discovery")),
        "principlesVersion": version,
        "principlesSha256": sha256,
        "model": model,
        "gitCommit": git_commit(),
        "sdkVersion": sdk_version(),
        "live": prefer_live or bool(live_snapshot and not persisted_run),
        "handedOver": handed_over,
        "successorRunId": successor or None,
        "targetTaskId": _text(transcript_doc.get("targetTaskId")) or _text(
            primary.get("targetTaskId")
        )
        or None,
        "userRequest": _text(primary.get("userRequest"))
        or _text(transcript_doc.get("userRequest"))
        or _text(_trace_detail(transcript_doc, "run_started").get("userRequest")),
    }


def _build_sources(
    *,
    persisted: Mapping[str, object],
    live_snapshot: Mapping[str, object] | None,
    wire_records: Sequence[Mapping[str, object]],
    wire_present: bool,
    transcript: Mapping[str, object] | None,
    transcript_origin: str | None,
    runs_dir: Path,
    run_id: str,
) -> dict[str, object]:
    """Describe which evidence sources were readable, so a gap is never mistaken for a fact."""
    found = bool(persisted.get("found"))
    running_live = bool(live_snapshot and live_snapshot.get("status") == "running")
    if running_live:
        run_source: dict[str, object] = {"available": True, "origin": "live"}
    elif found:
        run_source = {"available": True, "origin": "persisted"}
    elif live_snapshot is not None:
        run_source = {"available": True, "origin": "live"}
    else:
        run_source = {
            "available": False,
            "origin": "wire-only",
            "reason": _text(persisted.get("reason")) or "run metadata was not found",
        }

    if found:
        negotiation_available = bool(persisted.get("negotiationEventsAvailable"))
        negotiation_source: dict[str, object] = {
            "available": negotiation_available,
            "count": len(_list_of_mappings(persisted.get("negotiationEvents"))),
        }
        if not negotiation_available:
            negotiation_source["reason"] = _text(persisted.get("negotiationEventsReason"))
        decision_available = bool(persisted.get("decisionEventsAvailable"))
        decision_events = _list_of_mappings(persisted.get("decisionEvents"))
        decision_source: dict[str, object] = {
            "available": decision_available,
            "count": len(decision_events),
            "sessions": len({_text(event.get("sessionId")) for event in decision_events}),
        }
        if not decision_available:
            decision_source["reason"] = _text(persisted.get("decisionEventsReason"))
    elif live_snapshot is not None:
        negotiation_source = {
            "available": False,
            "reason": "the run is live and its negotiation rows are not persisted yet",
        }
        decision_source = {
            "available": False,
            "reason": "the run is live and its decision sessions are not persisted yet",
        }
    else:
        negotiation_source = {
            "available": False,
            "reason": _text(persisted.get("reason")) or "the client database was not readable",
        }
        decision_source = dict(negotiation_source)

    files = [
        name
        for name in ("wire.jsonl", "wire-oss.jsonl", "wire-error.jsonl")
        if (runs_dir / run_id / name).is_file()
    ]
    wire_source: dict[str, object] = {
        "available": wire_present,
        "records": len(wire_records),
        "files": files,
    }
    if not wire_present:
        wire_source["reason"] = "no wire log exists for this run"

    if transcript is None:
        transcript_source: dict[str, object] = {
            "available": False,
            "origin": transcript_origin or "none",
            "reason": "the transcript file is missing and no live transcript was available",
        }
    else:
        transcript_source = {
            "available": True,
            "origin": transcript_origin or "unknown",
            "events": len(_list_of_mappings(transcript.get("events"))),
        }

    return {
        "run": run_source,
        "wire": wire_source,
        "negotiationEvents": negotiation_source,
        "clientModelEvents": decision_source,
        "transcript": transcript_source,
    }


def _build_timeline(
    wire_records: Sequence[Mapping[str, object]],
    negotiation_events: Sequence[Mapping[str, object]],
    transcript: Mapping[str, object] | None,
) -> list[dict[str, object]]:
    """Build the wire-first timeline and supplement only what the wire cannot prove.

    A real vendor push is written to the wire by the current client, but a run recorded by an older
    instance can lack it. The negotiation table and the transcript are used only for inbound
    questions that are absent from the wire; a duplicate text is never emitted twice.
    """
    timeline: list[dict[str, object]] = []
    for record in wire_records:
        timeline.append(_timeline_entry(record))
    _supplement_from_negotiation(timeline, negotiation_events)
    _supplement_from_transcript(timeline, transcript)
    timeline.sort(key=lambda entry: (_text(entry.get("at")), _text(entry.get("direction"))))
    return timeline


def _timeline_entry(record: Mapping[str, object]) -> dict[str, object]:
    """Convert one wire record to a timeline entry, including wire-error diagnostics."""
    at = _text(record.get("ts"))
    if "dir" not in record and "type" in record:
        return {
            "at": at,
            "direction": "internal",
            "state": _text(record.get("type")),
            "source": "wire-error",
            "text": _text(record.get("message")),
            "excerpted": False,
            "inWire": False,
        }
    outbound = _text(record.get("dir")).lower() in {"out", "request"}
    body = record.get("body")
    if outbound:
        text = _parts_text(_message_of(body))
        state = ""
    else:
        state, message = _status_of(body)
        text = _parts_text(message)
    entry: dict[str, object] = {
        "at": at,
        "direction": "client->server" if outbound else "server->client",
        "state": state,
        "source": _text(record.get("source")) or "wire",
        "text": text,
        "excerpted": False,
        "inWire": True,
    }
    headers = record.get("headers")
    if isinstance(headers, Mapping):
        # Headers are second-scrubbed by the document-level redactor. Keeping them in JSON (not
        # the text rendering) preserves traceparent/status evidence without burying the timeline.
        entry["headers"] = dict(headers)
    return entry


def _supplement_from_negotiation(
    timeline: list[dict[str, object]],
    negotiation_events: Sequence[Mapping[str, object]],
) -> None:
    """Add inbound negotiation questions the wire did not record."""
    for event in negotiation_events:
        if _text(event.get("direction")) != "inbound":
            continue
        content = _mapping(event.get("content"))
        text = _text(content.get("content")) or _text(content.get("question")) or _text(
            content.get("text")
        )
        if not text:
            continue
        if _has_text(timeline, text):
            continue
        timeline.append(
            {
                "at": _text(event.get("createdAt")),
                "direction": "server->client",
                "state": "TASK_STATE_INPUT_REQUIRED",
                "source": "negotiation_events",
                "text": text,
                "excerpted": False,
                "inWire": False,
            }
        )


def _supplement_from_transcript(
    timeline: list[dict[str, object]],
    transcript: Mapping[str, object] | None,
) -> None:
    """Add inbound status text from the transcript when neither wire nor events had it."""
    if transcript is None:
        return
    for event in _list_of_mappings(transcript.get("events")):
        if _text(event.get("kind")) != "status":
            continue
        if _text(event.get("direction")) not in {"server->client", ""}:
            continue
        text = _text(event.get("summary")) or _text(event.get("text"))
        state = _text(event.get("state"))
        if not text or text == state or text.startswith("TASK_STATE_"):
            # A status row whose summary is only the state name is not a question. Adding it
            # would invent a second inbound line for a push the wire already shows.
            continue
        if _has_text(timeline, text):
            continue
        timeline.append(
            {
                "at": _text(event.get("ts")),
                "direction": "server->client",
                "state": _text(event.get("state")),
                "source": "transcript",
                "text": text,
                "excerpted": False,
                "inWire": False,
            }
        )


def _has_text(timeline: Sequence[Mapping[str, object]], text: str) -> bool:
    """Return whether the timeline already carries the same normalized body."""
    target = _normalize_text(text)
    return any(_normalize_text(_text(entry.get("text"))) == target for entry in timeline)


def _normalize_text(text: str) -> str:
    """Collapse whitespace so a wire line and an event body compare honestly."""
    return " ".join(text.split())


def _build_model_calls(
    persisted: Mapping[str, object],
    transcript: Mapping[str, object] | None,
) -> list[dict[str, object]]:
    """Build the client-model calls, preferring the durable ADK event audit."""
    events = _list_of_mappings(persisted.get("decisionEvents")) if persisted.get("found") else []
    if events:
        return _calls_from_adk(events, transcript)
    return _calls_from_transcript(transcript)


def _calls_from_adk(
    events: Sequence[Mapping[str, object]],
    transcript: Mapping[str, object] | None,
) -> list[dict[str, object]]:
    """Pair ADK user and model events by invocation and annotate retries."""
    prompts: dict[str, str] = {}
    last_prompt = ""
    calls: list[dict[str, object]] = []
    for event in events:
        author = _text(event.get("author"))
        invocation = _text(event.get("invocationId"))
        parts = _list_of_mappings(event.get("parts"))
        texts = [_text(part.get("text")) for part in parts if "text" in part and not part.get("thought")]
        if author == "user":
            prompt = "\n".join(text for text in texts if text).strip()
            if prompt:
                prompts[invocation] = prompt
                last_prompt = prompt
            continue
        answers = [text for text in texts if text]
        thoughts = [
            _text(part.get("text"))
            for part in parts
            if part.get("thought") and _text(part.get("text"))
        ]
        if not answers and not thoughts:
            continue
        prompt = prompts.get(invocation) or last_prompt
        calls.append(
            _model_call(
                index=len(calls) + 1,
                prompt=prompt,
                answer="\n".join(answers).strip(),
                thoughts=thoughts,
                usage=_normalize_usage(event.get("usage")),
                model_version=_text(event.get("modelVersion")),
                at=_timestamp_iso(event.get("timestamp")),
                session_id=_text(event.get("sessionId")),
                invocation_id=invocation,
                source="adk",
            )
        )
    return _annotate_calls(calls, transcript)


def _calls_from_transcript(transcript: Mapping[str, object] | None) -> list[dict[str, object]]:
    """Fallback: one call per transcript ``llm`` trace event (no ADK database needed)."""
    if transcript is None:
        return []
    calls: list[dict[str, object]] = []
    for event in _list_of_mappings(transcript.get("events")):
        if _text(event.get("kind")) != "llm":
            continue
        detail = _mapping(event.get("detail"))
        request = _mapping(detail.get("request"))
        response = _mapping(detail.get("response"))
        prompt = _request_user_text(request)
        content = _mapping(response.get("content"))
        parts = _list_of_mappings(content.get("parts"))
        # ``response.text`` can concatenate the thought and the final answer. The answer is the
        # non-thought part(s); only fall back to ``text`` when the parts do not separate them.
        answer = "\n".join(
            _text(part.get("text"))
            for part in parts
            if not part.get("thought") and _text(part.get("text"))
        ).strip() or _text(response.get("text"))
        thoughts = [
            _text(part.get("text"))
            for part in parts
            if part.get("thought") and _text(part.get("text"))
        ]
        calls.append(
            _model_call(
                index=len(calls) + 1,
                prompt=prompt,
                answer=answer.strip(),
                thoughts=thoughts,
                usage=_normalize_usage(response.get("usage")),
                model_version=_text(response.get("modelVersion")),
                at=_text(event.get("ts")),
                session_id="",
                invocation_id="",
                source="transcript",
            )
        )
    return _annotate_calls(calls, transcript)


def _model_call(
    *,
    index: int,
    prompt: str,
    answer: str,
    thoughts: Sequence[str],
    usage: Mapping[str, int],
    model_version: str,
    at: str,
    session_id: str,
    invocation_id: str,
    source: str,
) -> dict[str, object]:
    """Build one normalized model-call record."""
    return {
        "index": index,
        "round": _round_of(prompt),
        "callIndexInRound": 0,
        "sessionId": session_id,
        "invocationId": invocation_id,
        "at": at,
        "prompt": prompt,
        "answer": answer,
        "thoughts": list(thoughts),
        "usage": dict(usage),
        "modelVersion": model_version,
        "reason": "",
        "source": source,
    }


def _annotate_calls(
    calls: list[dict[str, object]],
    transcript: Mapping[str, object] | None,
) -> list[dict[str, object]]:
    """Number calls within a round and name the diagnostic that caused a repeat."""
    round_counts: dict[int | None, int] = {}
    for call in calls:
        round_number = call.get("round") if isinstance(call.get("round"), int) else None
        round_counts[round_number] = round_counts.get(round_number, 0) + 1
        call["callIndexInRound"] = round_counts[round_number]
    diagnostics = _diagnostics(transcript)
    for call in calls:
        call_round = call.get("round") if isinstance(call.get("round"), int) else None
        call_index = int(call.get("callIndexInRound") or 1)
        total_in_round = round_counts.get(call_round, 1)
        terminal_kinds = {
            "answer_repeated",
            "answer_unavailable",
            "ems_bug_empty_question",
            "round_budget_exhausted",
        }
        for kind in _REASON_KINDS:
            if kind in {"decision_reask", "decision_ungrounded"} and call_index == 1:
                continue
            if kind in terminal_kinds and call_index != total_in_round:
                continue
            for diagnostic in diagnostics:
                if diagnostic.get("round") != call_round:
                    continue
                if _text(diagnostic.get("kind")) != kind:
                    continue
                detail = _mapping(diagnostic.get("detail"))
                reason = _text(detail.get("reason")) or _text(diagnostic.get("title"))
                call["reason"] = f"{kind}: {reason}" if reason else kind
                break
            if call["reason"]:
                break
    return calls


def _diagnostics(transcript: Mapping[str, object] | None) -> list[dict[str, object]]:
    """Return the transcript events that can explain a model call."""
    if transcript is None:
        return []
    return [
        {
            "kind": _text(event.get("kind")),
            "round": event.get("round") if isinstance(event.get("round"), int) else None,
            "title": _text(event.get("summary")) or _text(event.get("title")),
            "detail": _mapping(event.get("detail")),
        }
        for event in _list_of_mappings(transcript.get("events"))
        if _text(event.get("kind")) in _REASON_KINDS
    ]


def _key_transcript_events(transcript: Mapping[str, object] | None) -> list[dict[str, object]]:
    """Return the diagnostic transcript events with their detail untouched."""
    if transcript is None:
        return []
    result: list[dict[str, object]] = []
    for event in _list_of_mappings(transcript.get("events")):
        kind = _text(event.get("kind"))
        if kind not in _KEY_EVENT_KINDS:
            continue
        result.append(
            {
                "seq": event.get("seq"),
                "kind": kind,
                "title": _text(event.get("summary")) or _text(event.get("title")),
                "round": event.get("round") if isinstance(event.get("round"), int) else None,
                "detail": event.get("detail") if isinstance(event.get("detail"), Mapping) else None,
            }
        )
    return result


def _build_observations(
    *,
    meta: Mapping[str, object],
    timeline: Sequence[Mapping[str, object]],
    negotiation_events: Sequence[Mapping[str, object]],
    calls: Sequence[Mapping[str, object]],
    key_events: Sequence[Mapping[str, object]],
    sources: Mapping[str, object],
) -> list[dict[str, object]]:
    """Report deterministic facts that a reader can verify in the same package."""
    facts: list[dict[str, object]] = []

    def add(code: str, fact: str) -> None:
        if not any(item["code"] == code and item["fact"] == fact for item in facts):
            facts.append({"code": code, "fact": fact})

    for entry in timeline:
        if _text(entry.get("direction")) != "client->server":
            continue
        text = _text(entry.get("text")).strip()
        if text in {"None", "null", "NULL"}:
            add(
                "outbound_literal_none",
                f'The client sent the literal text "{text}" at {_text(entry.get("at"))}.',
            )
        if text.startswith("Reject: "):
            add(
                "reject_prefixed_text",
                f'An outbound reply at {_text(entry.get("at"))} starts with "Reject: ".',
            )
    for entry in timeline:
        state = _text(entry.get("state")).upper()
        if "INPUT_REQUIRED" not in state:
            continue
        if _text(entry.get("text")).strip():
            continue
        add(
            "inbound_input_required_empty_parts",
            f'An inbound INPUT_REQUIRED at {_text(entry.get("at"))} has no text parts.',
        )

    for event in key_events:
        kind = _text(event.get("kind"))
        if kind in {
            "answer_unavailable",
            "answer_repeated",
            "ems_bug_empty_question",
            "decision_ungrounded",
            "decision_reask",
            "round_budget_exhausted",
        }:
            detail = _mapping(event.get("detail"))
            reason = _text(detail.get("reason")) or _text(event.get("title"))
            add(kind, reason or kind)
        if kind == "decision_annotated":
            detail = _mapping(event.get("detail"))
            notes = detail.get("notes")
            if not isinstance(notes, list):
                continue
            for note in notes:
                fact = _text(note)
                if fact.startswith("planned-step retry:"):
                    if "model corrected after the retry" in fact:
                        add("planned_step_retry_succeeded", fact)
                    elif "sent the deterministic step" in fact:
                        add("planned_step_enforced", fact)
                elif fact.startswith("planned-step guard disabled"):
                    add("reject_with_step_available", fact)
                elif fact.startswith("placeholder retry:"):
                    if "model corrected after the retry" in fact:
                        add("placeholder_retry_succeeded", fact)
                    elif "sent the deterministic step" in fact:
                        add("placeholder_enforced", fact)
                elif fact.startswith("concession progress guard:"):
                    if "retry corrected the answer" in fact:
                        add("repeated_answer_retry_succeeded", fact)
                    elif "sent the deterministic step" in fact:
                        add("repeated_answer_enforced", fact)
                elif fact.startswith("target-correction retry:"):
                    if "model corrected after the retry" in fact:
                        add("target_correction_retry_succeeded", fact)
                    elif "sent the deterministic correction" in fact:
                        add("target_correction_enforced", fact)

    for event in negotiation_events:
        if _text(event.get("decisionAction")) != "counter":
            continue
        content = _mapping(event.get("content"))
        if any(content.get(key) for key in ("counterProposal", "counterParams", "filledParams")):
            continue
        add(
            "counter_without_sendable_content",
            f"A counter decision in round {event.get('round')} carried no counter proposal, "
            "counter params or filled params.",
        )

    by_round: dict[int, int] = {}
    for call in calls:
        round_number = call.get("round")
        if isinstance(round_number, int):
            by_round[round_number] = by_round.get(round_number, 0) + 1
    for round_number, count in sorted(by_round.items()):
        if count > 1:
            add(
                "multiple_model_calls_in_round",
                f"Round {round_number} has {count} client-model calls; "
                "see section 4 for the per-call reason.",
            )

    basis = next(
        (event for event in key_events if _text(event.get("kind")) == "decision_basis_recorded"),
        None,
    )
    if basis is not None:
        conditions = _text(_mapping(basis.get("detail")).get("clientConditions"))
        if conditions:
            add(
                "decision_basis_client_conditions_present",
                "decision_basis_recorded carries "
                f"{len(conditions)} character(s) of case-specific client conditions.",
            )
        else:
            add(
                "decision_basis_client_conditions_empty",
                "decision_basis_recorded reports clientConditions as empty.",
            )

    supplemented = sum(
        1
        for entry in timeline
        if not entry.get("inWire") and _text(entry.get("direction")) == "server->client"
    )
    if supplemented:
        add(
            "webhook_push_supplemented",
            f"{supplemented} inbound server message(s) were taken from negotiation events or the "
            "transcript because wire.jsonl did not contain them.",
        )

    if meta.get("handedOver"):
        successor = _text(meta.get("successorRunId"))
        add(
            "handed_over",
            "The run stopped because the same Task was handed over to another run"
            + (f": {successor}." if successor else "; the successor run id was not recorded."),
        )

    negotiation_source = _mapping(sources.get("negotiationEvents"))
    if negotiation_source.get("available") and negotiation_source.get("count") == 0:
        add(
            "no_negotiation_events",
            "The negotiation-event query succeeded and returned 0 rows: this run did not negotiate.",
        )
    return facts


def _build_prompt_appendix(
    transcript: Mapping[str, object] | None,
    meta: Mapping[str, object],
    options: EvidenceOptions,
) -> dict[str, object]:
    """Describe the full system instruction and include one deduplicated copy on request."""
    prompts: list[str] = []
    if transcript is not None:
        for event in _list_of_mappings(transcript.get("events")):
            if _text(event.get("kind")) != "llm":
                continue
            request = _mapping(_mapping(event.get("detail")).get("request"))
            instruction = request.get("systemInstruction")
            if isinstance(instruction, Mapping):
                instruction = json.dumps(instruction, ensure_ascii=False)
            if isinstance(instruction, str) and instruction.strip():
                prompts.append(instruction)
    appendix: dict[str, object] = {
        "included": False,
        "available": bool(prompts),
        "version": _text(meta.get("principlesVersion")),
        "sha256": None,
        "length": 0,
        "copies": len(prompts),
        "distinct": 0,
        "text": None,
        "hint": "Call with includeFullPrompt=true to include the full system instruction.",
    }
    if not prompts:
        appendix["reason"] = "no transcript llm call recorded the system instruction"
        appendix["hint"] = ""
        return appendix
    hashes: dict[str, str] = {}
    for prompt in prompts:
        hashes.setdefault(hashlib.sha256(prompt.encode("utf-8")).hexdigest(), prompt)
    first = next(iter(hashes.values()))
    appendix["sha256"] = next(iter(hashes))
    appendix["length"] = len(first)
    appendix["distinct"] = len(hashes)
    if len(hashes) > 1:
        appendix["note"] = (
            f"{len(hashes)} distinct system instructions were recorded; the first is included."
        )
    if options.include_full_prompt:
        appendix["included"] = True
        appendix["text"] = first
    return appendix


def _is_secret_key(name: str) -> bool:
    """Return whether a field name is a credential.

    The suffix rule catches ``accessToken``/``refresh-token`` while leaving usage counters
    (``prompt_token_count``, ``totalTokens``) untouched: they are evidence, not secrets.
    """
    lower = name.strip().lower()
    if lower in _SECRET_KEYS:
        return True
    return lower.endswith("token") and not lower.endswith("tokens")


def redact_evidence(value: object) -> object:
    """Recursively mask credentials without touching usage counters.

    A key match is exact (case-insensitive) plus a ``…token`` suffix: ``Authorization``,
    ``api_key`` and ``accessToken`` are credentials; ``prompt_token_count`` is evidence and stays.
    String values are also scanned for a bearer token or a ``?token=`` query value, because a
    token can be embedded in a URL or message.
    """
    if isinstance(value, Mapping):
        redacted: dict[object, object] = {}
        for key, item in value.items():
            name = str(key)
            if _is_secret_key(name):
                redacted[key] = "***"
            else:
                redacted[key] = redact_evidence(item)
        return redacted
    if isinstance(value, list):
        return [redact_evidence(item) for item in value]
    if isinstance(value, str):
        return _INLINE_QUERY_TOKEN.sub(r"\1***", _INLINE_BEARER.sub(r"\1***", value))
    return value


def _fit_document(document: dict[str, object], options: EvidenceOptions) -> dict[str, object]:
    """Trim optional evidence until the rendered package fits ``maxChars``."""
    truncation = _mapping(document.get("truncation"))
    if _rendered_length(document, options) <= options.max_chars:
        truncation["utf8Bytes"] = len(
            _render_output(document, options).encode("utf-8")
        )
        return document

    truncation["applied"] = True
    steps = (
        _drop_prompt_text,
        _drop_thoughts,
        _excerpt_timeline_bodies,
        _drop_appendix_a,
        _drop_oldest_round,
        _shrink_longest_strings,
        _drop_optional_sections,
    )
    for step in steps:
        while _rendered_length(document, options) > options.max_chars:
            if not step(document, truncation):
                break
    if _rendered_length(document, options) > options.max_chars:
        _minimal_document(document)
        truncation["notes"].append("the package was reduced to metadata and this truncation block")
    if _rendered_length(document, options) > options.max_chars:
        if options.output_format == "text":
            # Text is a reading surface: a hard cut with a note is honest and still bounded.
            truncation["hardCutChars"] = options.max_chars
            truncation["notes"].append("the text was cut at maxChars")
        else:
            _ultra_minimal_document(document)
            truncation = _mapping(document.get("truncation"))
            truncation["maxChars"] = options.max_chars
            truncation["notes"] = ["the JSON was reduced to the run id and this block"]
    truncation["utf8Bytes"] = len(_render_output(document, options).encode("utf-8"))
    return document


def _rendered_length(document: Mapping[str, object], options: EvidenceOptions) -> int:
    """Return the length of the requested rendering in Unicode characters."""
    return len(_render_output(document, options))


def _render_output(document: Mapping[str, object], options: EvidenceOptions) -> str:
    """Render the document in the caller's format."""
    if options.output_format == "json":
        return render_evidence_json(document)
    return render_evidence_text(document)


def _drop_prompt_text(document: dict[str, object], truncation: dict[str, object]) -> bool:
    """Drop the optional full system instruction first."""
    appendix = _mapping(document.get("promptAppendix"))
    if not appendix.get("text"):
        return False
    length = appendix.get("length", 0)
    appendix["text"] = None
    appendix["included"] = False
    appendix["droppedReason"] = "omitted to fit maxChars"
    _note_drop(truncation, f"full system instruction ({length} chars)")
    return True


def _drop_thoughts(document: dict[str, object], truncation: dict[str, object]) -> bool:
    """Drop model thoughts before cutting long bodies (D6: kept only when they fit)."""
    dropped = False
    for call in _list_of_mappings(document.get("clientModelCalls")):
        if call.get("thoughts"):
            call["thoughts"] = []
            dropped = True
    if dropped:
        _note_drop(truncation, "model thoughts")
    return dropped


def _excerpt_timeline_bodies(document: dict[str, object], truncation: dict[str, object]) -> bool:
    """Excerpt long timeline bodies and park the full text in Appendix A."""
    appendix = document.get("appendixA")
    if not isinstance(appendix, list):
        appendix = []
        document["appendixA"] = appendix
    changed = False
    for entry in _list_of_mappings(document.get("timeline")):
        if entry.get("excerpted"):
            # The excerpt plus its marker is still longer than the limit; without this guard the
            # same body would be appended to Appendix A on every pass.
            continue
        text = _text(entry.get("text"))
        if len(text) <= _TIMELINE_EXCERPT_CHARS:
            continue
        appendix.append(
            {
                "at": _text(entry.get("at")),
                "direction": _text(entry.get("direction")),
                "state": _text(entry.get("state")),
                "text": text,
            }
        )
        entry["text"] = text[:_TIMELINE_EXCERPT_CHARS] + " …"
        entry["excerpted"] = True
        entry["fullTextDropped"] = False
        changed = True
    if changed:
        _note_drop(truncation, "full message bodies moved to Appendix A")
    return changed


def _drop_appendix_a(document: dict[str, object], truncation: dict[str, object]) -> bool:
    """Drop the full bodies, keeping the 400-character timeline excerpt."""
    appendix = document.get("appendixA")
    if not isinstance(appendix, list) or not appendix:
        return False
    appendix.clear()
    for entry in _list_of_mappings(document.get("timeline")):
        if entry.get("excerpted"):
            entry["fullTextDropped"] = True
    _note_drop(truncation, "full message bodies (only the 400-character excerpts remain)")
    return True


def _drop_oldest_round(document: dict[str, object], truncation: dict[str, object]) -> bool:
    """Drop one entire early negotiation round, preserving the first request and the latest round."""
    calls = _list_of_mappings(document.get("clientModelCalls"))
    events = _list_of_mappings(document.get("negotiationEvents"))
    rounds = sorted(
        {
            int(item["round"])
            for item in (*calls, *events)
            if isinstance(item.get("round"), int)
        }
    )
    if not rounds:
        return False
    oldest = rounds[0]
    if len(rounds) == 1 and not calls and not events:
        return False
    document["clientModelCalls"] = [
        call for call in calls if not (isinstance(call.get("round"), int) and call["round"] == oldest)
    ]
    document["negotiationEvents"] = [
        event
        for event in events
        if not (isinstance(event.get("round"), int) and event["round"] == oldest)
    ]
    _note_drop(truncation, f"negotiation round R{oldest}")
    return True


def _shrink_longest_strings(document: dict[str, object], truncation: dict[str, object]) -> bool:
    """Shorten the longest remaining text fields while keeping the structure valid."""
    targets = _string_targets(document)
    if not targets:
        return False
    container, key, value = max(targets, key=lambda item: len(item[2]))
    if len(value) <= _MIN_SHRINK_CHARS:
        return False
    limit = max(_MIN_SHRINK_CHARS, len(value) // 2)
    if limit + 2 >= len(value):
        # The ellipsis would make the "shorter" value the same length and loop forever.
        container[key] = value[:_MIN_SHRINK_CHARS]
    else:
        container[key] = value[:limit] + " …"
    if "shortened long text fields to fit maxChars" not in _list_of_texts(truncation.get("notes")):
        truncation["notes"].append("shortened long text fields to fit maxChars")
    return True


def _string_targets(document: Mapping[str, object]) -> list[tuple[object, object, str]]:
    """Return mutable string slots, longest first, in a deterministic order."""
    targets: list[tuple[object, object, str]] = []
    run = _mapping(document.get("run"))
    for key in ("userRequest", "error"):
        value = run.get(key)
        if isinstance(value, str):
            targets.append((run, key, value))
    for entry in _list_of_mappings(document.get("timeline")):
        value = entry.get("text")
        if isinstance(value, str):
            targets.append((entry, "text", value))
    for call in _list_of_mappings(document.get("clientModelCalls")):
        for key in ("prompt", "answer"):
            value = call.get(key)
            if isinstance(value, str):
                targets.append((call, key, value))
        thoughts = call.get("thoughts")
        if isinstance(thoughts, list):
            for index, value in enumerate(thoughts):
                if isinstance(value, str):
                    targets.append((thoughts, index, value))
    for event in _list_of_mappings(document.get("negotiationEvents")):
        value = event.get("rationale")
        if isinstance(value, str):
            targets.append((event, "rationale", value))
        content = event.get("content")
        if isinstance(content, Mapping):
            targets.extend(_mapping_string_targets(content))
    for event in _list_of_mappings(document.get("transcriptEvents")):
        detail = event.get("detail")
        if isinstance(detail, Mapping):
            targets.extend(_mapping_string_targets(detail))
    appendix = _mapping(document.get("promptAppendix"))
    value = appendix.get("text")
    if isinstance(value, str):
        targets.append((appendix, "text", value))
    return targets


def _mapping_string_targets(mapping: Mapping[object, object]) -> list[tuple[object, object, str]]:
    """Return mutable string slots of one nested mapping."""
    targets: list[tuple[object, object, str]] = []
    for key, value in mapping.items():
        if isinstance(value, str):
            targets.append((mapping, key, value))  # type: ignore[arg-type]
        elif isinstance(value, Mapping):
            targets.extend(_mapping_string_targets(value))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                if isinstance(item, str):
                    targets.append((value, index, item))
                elif isinstance(item, Mapping):
                    targets.extend(_mapping_string_targets(item))
    return targets


def _drop_optional_sections(document: dict[str, object], truncation: dict[str, object]) -> bool:
    """Drop whole optional sections as the last structural step."""
    for key, label in (
        ("transcriptEvents", "key transcript events"),
        ("negotiationEvents", "negotiation events"),
        ("clientModelCalls", "client model calls"),
        ("timeline", "core interaction timeline"),
        ("appendixA", "full message bodies"),
        ("observations", "observations"),
    ):
        value = document.get(key)
        if isinstance(value, list) and value:
            value.clear()
            _note_drop(truncation, label)
            return True
    return False


def _minimal_document(document: dict[str, object]) -> None:
    """Reduce the document to metadata and the truncation block, keeping valid JSON."""
    for key in (
        "timeline",
        "negotiationEvents",
        "clientModelCalls",
        "transcriptEvents",
        "observations",
        "appendixA",
    ):
        document[key] = []
    appendix = _mapping(document.get("promptAppendix"))
    appendix["text"] = None
    appendix["included"] = False
    run = _mapping(document.get("run"))
    for key, value in list(run.items()):
        if isinstance(value, str) and len(value) > 80:
            run[key] = value[:80] + " …"


def _ultra_minimal_document(document: dict[str, object]) -> None:
    """Reduce a JSON package to the identity of the run and a short truncation block."""
    run = _mapping(document.get("run"))
    document.clear()
    document["schema"] = EVIDENCE_SCHEMA
    document["run"] = {
        "runId": run.get("runId"),
        "status": run.get("status"),
        "gitCommit": run.get("gitCommit"),
    }
    document["truncation"] = {
        "maxChars": 0,
        "applied": True,
        "dropped": [],
        "notes": ["reduced to fit maxChars"],
        "utf8Bytes": 0,
    }


def _note_drop(truncation: dict[str, object], label: str) -> None:
    """Record one dropped item once."""
    dropped = truncation["dropped"]
    assert isinstance(dropped, list)
    if label not in dropped:
        dropped.append(label)


def _truncation_banner(truncation: Mapping[str, object]) -> str:
    """Return the one-line notice at the top of a truncated package."""
    dropped = _list_of_texts(truncation.get("dropped"))
    shown = ", ".join(dropped[:3])
    if len(dropped) > 3:
        shown += ", …"
    return (
        f"[evidence truncated: maxChars={truncation.get('maxChars')}; "
        f"dropped: {shown or 'nothing'}; see the Truncation section]"
    )


def _metadata_rows(run: Mapping[str, object]) -> list[tuple[str, str]]:
    """Return the metadata labels in the order a reviewer reads them."""
    case_id = run.get("caseId")
    case_name = _text(run.get("caseName"))
    if case_id in (0, "0") and case_name:
        # A scratch run has no corpus case; its item name is the whole identity.
        case = case_name
    elif case_id is not None and case_name:
        case = f"{case_id} · {case_name}"
    elif case_id is not None:
        case = str(case_id)
    else:
        case = case_name or "not recorded"
    principles = _text(run.get("principlesVersion")) or "not recorded"
    sha = _text(run.get("principlesSha256"))
    if sha:
        principles += f" (sha256 {sha})"
    status = _text(run.get("status")) or "not recorded"
    final_state = _text(run.get("finalState"))
    if final_state:
        status += f" / {final_state}"
    rows = [
        ("runId", _text(run.get("runId")) or "not recorded"),
        ("batch", _text(run.get("batchId")) or "not recorded"),
        ("case", case),
        ("protocol", _text(run.get("protocol")) or "not recorded"),
        ("runRole", _text(run.get("runRole")) or "not recorded"),
        ("runMode", _text(run.get("runMode")) or "not recorded"),
        ("decisionMode", _text(run.get("decisionMode")) or "not recorded"),
        ("scenario", _text(run.get("scenario")) or "not recorded"),
        ("startedAt", _text(run.get("startedAt")) or "not recorded"),
        ("finishedAt", _text(run.get("finishedAt")) or "not recorded"),
        ("status", status),
        ("error", _text(run.get("error")) or "none"),
        ("transport", _text(run.get("transport")) or "not recorded"),
        ("discovery", _text(run.get("discovery")) or "not recorded"),
        ("principles", principles),
        ("model", _text(run.get("model")) or "not recorded"),
        ("gitCommit", _text(run.get("gitCommit")) or "unknown"),
        ("sdkVersion", _text(run.get("sdkVersion")) or "unknown"),
        ("live", "yes" if run.get("live") else "no"),
    ]
    if run.get("handedOver"):
        successor = _text(run.get("successorRunId")) or "not found"
        rows.append(("handedOver", f"yes (successor: {successor})"))
    user_request = _text(run.get("userRequest"))
    if user_request:
        rows.append(("userRequest", user_request))
    return rows


def _timeline_line(entry: Mapping[str, object]) -> str:
    """Render one timeline row on one line."""
    at = _text(entry.get("at")) or "-"
    direction = _text(entry.get("direction"))
    if direction == "internal":
        state = _text(entry.get("state")) or "internal"
        text = _text(entry.get("text")) or "(no message)"
        suffix = " [wire-error]"
        return f"[{at}] ! {state} | {text}{suffix}"
    arrow = _arrow(direction)
    state = _text(entry.get("state"))
    text = _text(entry.get("text")) or "(no text parts)"
    suffix = ""
    if not entry.get("inWire"):
        suffix = f" [source={_text(entry.get('source')) or 'supplement'}, not in wire.jsonl]"
    if entry.get("excerpted"):
        if entry.get("fullTextDropped"):
            suffix += " (excerpt; full text dropped to fit maxChars)"
        else:
            suffix += " (excerpt; full text in Appendix A)"
    if state:
        return f"[{at}] {arrow} {state} | {text}{suffix}"
    return f"[{at}] {arrow} {text}{suffix}"


def _arrow(direction: str) -> str:
    """Return the direction arrow of the package (the requirement's own notation)."""
    if direction == "client->server":
        return "C→N"
    if direction == "server->client":
        return "N→C"
    return direction or "?"


def _negotiation_lines(event: Mapping[str, object]) -> list[str]:
    """Render one negotiation event."""
    round_number = event.get("round")
    prefix = f"R{round_number}" if isinstance(round_number, int) else "R?"
    performative = _text(event.get("performative")) or _text(event.get("kind")) or "-"
    action = _text(event.get("decisionAction")) or "-"
    lines = [
        f"{prefix} {_text(event.get('direction'))} {performative} | action={action} "
        f"| {_text(event.get('createdAt'))}"
    ]
    content = event.get("content")
    if content:
        lines.append(f"content: {json.dumps(content, ensure_ascii=False, sort_keys=True)}")
    rationale = _text(event.get("rationale"))
    if rationale:
        lines.append(f"rationale: {rationale}")
    lines.append("")
    return lines


def _model_call_lines(call: Mapping[str, object]) -> list[str]:
    """Render one client-model call with its exact prompt and answer."""
    round_number = call.get("round")
    round_text = f"round {round_number}" if isinstance(round_number, int) else "round not recorded"
    lines = [
        f"### Call {call.get('index')} · {round_text} · call {call.get('callIndexInRound')} "
        f"in this round · {_text(call.get('at')) or '-'}",
        f"session: {_text(call.get('sessionId')) or 'not recorded'} · "
        f"invocation: {_text(call.get('invocationId')) or 'not recorded'}",
    ]
    if call.get("reason"):
        lines.append(f"reason: {_text(call.get('reason'))}")
    lines.extend(["prompt:", _text(call.get("prompt")) or "(not recorded)", "answer:"])
    lines.append(_text(call.get("answer")) or "(empty)")
    thoughts = _list_of_texts(call.get("thoughts"))
    if thoughts:
        lines.append("thoughts:")
        for index, thought in enumerate(thoughts, start=1):
            lines.append(f"  [{index}] {thought}")
    usage = _mapping(call.get("usage"))
    if usage:
        lines.append(
            "usage: "
            + ", ".join(f"{key}={value}" for key, value in usage.items())
        )
    model_version = _text(call.get("modelVersion"))
    if model_version:
        lines.append(f"model: {model_version}")
    lines.append("")
    return lines


def _key_event_lines(event: Mapping[str, object]) -> list[str]:
    """Render one key transcript event without paraphrasing its detail."""
    round_number = event.get("round")
    round_text = f"round {round_number}" if isinstance(round_number, int) else "round -"
    lines = [
        f"[seq {event.get('seq')}] {_text(event.get('kind'))} · {round_text} · "
        f"{_text(event.get('title')) or '-'}"
    ]
    detail = event.get("detail")
    if detail is not None:
        lines.append(f"detail: {json.dumps(detail, ensure_ascii=False, sort_keys=True)}")
    lines.append("")
    return lines


def _model_label(transcript: Mapping[str, object]) -> str:
    """Return the model label recorded when the run started."""
    for kind in ("run_started", "runtime_ready"):
        detail = _trace_detail(transcript, kind)
        label = _text(detail.get("modelLabel"))
        if label:
            return label
    return ""


def _trace_detail(transcript: Mapping[str, object], kind: str) -> Mapping[str, object]:
    """Return the detail of the first transcript event of ``kind``."""
    for event in _list_of_mappings(transcript.get("events")):
        if _text(event.get("kind")) == kind:
            return _mapping(event.get("detail"))
    return {}


def _normalize_usage(raw: object) -> dict[str, int]:
    """Normalize ADK and transcript usage keys into one vocabulary."""
    usage = _mapping(raw)
    mapping = (
        ("promptTokens", ("prompt_token_count", "prompt")),
        ("completionTokens", ("candidates_token_count", "completion")),
        ("thoughtTokens", ("thoughts_token_count", "reasoning")),
        ("totalTokens", ("total_token_count", "total")),
        ("cachedTokens", ("cached_content_token_count", "cached")),
    )
    result: dict[str, int] = {}
    for target, sources in mapping:
        for source in sources:
            value = usage.get(source)
            if isinstance(value, bool):
                continue
            if isinstance(value, (int, float)):
                result[target] = int(value)
                break
    return result


def _round_of(prompt: str) -> int | None:
    """Return the negotiation round named in the model prompt, when present."""
    match = _ROUND_PATTERN.search(prompt)
    return int(match.group(1)) if match else None


def _timestamp_iso(value: object) -> str:
    """Render an epoch timestamp as UTC ISO text; an unknown value stays empty."""
    if not isinstance(value, (int, float)):
        return ""
    return datetime.fromtimestamp(float(value), tz=UTC).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


def _request_user_text(request: Mapping[str, object]) -> str:
    """Return the user text of a transcript LLM request."""
    contents = request.get("contents")
    if not isinstance(contents, list):
        return ""
    for content in contents:
        if not isinstance(content, Mapping) or _text(content.get("role")) != "user":
            continue
        return _parts_text(content)
    return ""


def _message_of(body: object) -> Mapping[str, object]:
    """Return the message object of an outbound wire body."""
    if not isinstance(body, Mapping):
        return {}
    message = body.get("message")
    if isinstance(message, Mapping):
        return message
    if "parts" in body:
        return body
    for key in ("params", "result", "body", "data"):
        nested = body.get(key)
        if isinstance(nested, Mapping):
            found = _message_of(nested)
            if found:
                return found
    return {}


def _status_of(value: object, depth: int = 0) -> tuple[str, Mapping[str, object]]:
    """Find the Task status and its message in any supported inbound envelope."""
    if depth > 8:
        return "", {}
    if isinstance(value, Mapping):
        for key in ("task", "statusUpdate"):
            node = value.get(key)
            if isinstance(node, Mapping):
                status = node.get("status")
                if isinstance(status, Mapping):
                    return _text(status.get("state")), _mapping(status.get("message"))
        status = value.get("status")
        if isinstance(status, Mapping) and ("state" in status or "message" in status):
            return _text(status.get("state")), _mapping(status.get("message"))
        for key in ("params", "result", "body", "data"):
            state, message = _status_of(value.get(key), depth + 1)
            if state or message:
                return state, message
    if isinstance(value, list):
        for item in value:
            state, message = _status_of(item, depth + 1)
            if state or message:
                return state, message
    return "", {}


def _parts_text(message: object) -> str:
    """Join the text parts of one A2A message."""
    if not isinstance(message, Mapping):
        return ""
    parts = message.get("parts")
    if not isinstance(parts, list):
        return ""
    return "\n".join(
        _text(part.get("text"))
        for part in parts
        if isinstance(part, Mapping) and isinstance(part.get("text"), str)
    ).strip()


def _read_transcript(
    persisted: Mapping[str, object],
    live_snapshot: Mapping[str, object] | None,
    runs_dir: Path,
) -> tuple[dict[str, object] | None, str | None]:
    """Read the transcript file, or the live in-memory transcript, in repeatability order."""
    live_doc = (
        live_snapshot.get("transcript")
        if live_snapshot is not None and isinstance(live_snapshot.get("transcript"), Mapping)
        else None
    )
    running = bool(live_snapshot and live_snapshot.get("status") == "running")
    if running and isinstance(live_doc, Mapping):
        return dict(live_doc), "live"
    path = ""
    if persisted.get("found"):
        path = _text(_mapping(persisted.get("run")).get("transcriptJson"))
    file_doc = _read_transcript_file(path, runs_dir)
    if file_doc is not None:
        return file_doc, "file"
    if isinstance(live_doc, Mapping):
        return dict(live_doc), "live"
    return None, None


def _read_transcript_file(path: str, runs_dir: Path) -> dict[str, object] | None:
    """Read one transcript JSON, falling back to its basename inside the current runs dir."""
    if not path:
        return None
    candidate = Path(path)
    if not candidate.is_file():
        candidate = runs_dir / candidate.name
    if not candidate.is_file():
        return None
    try:
        document = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return dict(document) if isinstance(document, Mapping) else None


def _live_snapshot(live: Mapping[str, object] | None) -> Mapping[str, object] | None:
    """Return the snapshot carried by the route's live payload."""
    if live is None:
        return None
    snapshot = live.get("snapshot")
    return snapshot if isinstance(snapshot, Mapping) else None


def _wire_present(runs_dir: Path, run_id: str) -> bool:
    """Return whether any wire file exists for the run."""
    directory = runs_dir / run_id
    return directory.is_dir() and any(
        (directory / name).is_file()
        for name in ("wire.jsonl", "wire-oss.jsonl", "wire-error.jsonl")
    )


def _mapping(value: object) -> Mapping[str, object]:
    """Return ``value`` when it is a string-keyed mapping, ``{}`` otherwise."""
    return value if isinstance(value, Mapping) else {}


def _list_of_mappings(value: object) -> list[Mapping[str, object]]:
    """Return the mapping items of a list, ignoring other values."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, Mapping)]


def _list_of_texts(value: object) -> list[str]:
    """Return the string items of a list."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _text(value: object) -> str:
    """Return one field as stripped text, ``""`` when absent."""
    return value.strip() if isinstance(value, str) else ""


__all__ = [
    "EVIDENCE_DEFAULT_MAX_CHARS",
    "EVIDENCE_MAX_CHARS_LIMIT",
    "EVIDENCE_MIN_MAX_CHARS",
    "EVIDENCE_SCHEMA",
    "EvidenceOptions",
    "build_evidence_document",
    "parse_evidence_options",
    "redact_evidence",
    "render_evidence_json",
    "render_evidence_text",
]
