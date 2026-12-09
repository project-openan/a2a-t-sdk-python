"""Read-only query helpers used by the Web UI."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Mapping
from pathlib import Path

from infra.sqlite import readonly_connection

from infra.store_support import _load_json

_LOGGER = logging.getLogger("ran_energy_saving.client_store")


def _readonly_connection(path: str | Path) -> sqlite3.Connection | None:
    """Open one read-only connection, ``None`` when the database is missing."""
    return readonly_connection(path)


def read_client_run_detail(path: str | Path, run_id: str) -> dict[str, object] | None:
    """Return one run with its turns and negotiation events."""
    connection = _readonly_connection(path)
    if connection is None:
        return None
    try:
        connection.row_factory = sqlite3.Row
        run = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if run is None:
            return None
        turns = connection.execute(
            "SELECT * FROM turns WHERE conversation_id=? ORDER BY seq ASC",
            (run["conversation_id"],),
        ).fetchall()
        events = connection.execute(
            "SELECT * FROM negotiation_events WHERE run_id=? ORDER BY seq ASC",
            (run_id,),
        ).fetchall()
        return {
            "runId": str(run["run_id"]),
            "conversationId": run["conversation_id"],
            "turnId": run["turn_id"],
            "traceId": str(run["trace_id"] or ""),
            "chainId": str(run["chain_id"] or ""),
            "parentRunId": str(run["parent_run_id"] or ""),
            "scenario": str(run["scenario"]),
            "mode": str(run["mode"]),
            "transport": str(run["transport"]),
            "discovery": str(run["discovery"]),
            "protocol": str(run["protocol"]),
            "userRequest": str(run["user_request"]),
            "status": str(run["status"]),
            "finalState": run["final_state"],
            "serverContextId": run["server_context_id"],
            "serverTaskId": run["server_task_id"],
            "downstreamTaskId": run["downstream_task_id"],
            "downstreamContextId": run["downstream_context_id"],
            "downstreamHop": str(run["downstream_hop"] or ""),
            "error": run["error"],
            "idempotencyKey": str(run["idempotency_key"]),
            "sourceKind": str(run["source_kind"] or ""),
            "source": _load_json(run["source_json"]),
            "transcriptJson": run["transcript_json"],
            "createdAt": str(run["created_at"]),
            "updatedAt": str(run["updated_at"]),
            "finishedAt": run["finished_at"],
            "turns": [
                {
                    "turnId": str(row["turn_id"]),
                    "seq": int(row["seq"]),
                    "role": str(row["role"]),
                    "content": str(row["content"]),
                    "runId": row["run_id"],
                    "createdAt": str(row["created_at"]),
                }
                for row in turns
            ],
            "negotiationEvents": [
                {
                    "eventId": str(row["event_id"]),
                    "seq": int(row["seq"]),
                    "negotiationId": row["negotiation_id"],
                    "kind": row["kind"],
                    "round": int(row["round"]) if row["round"] is not None else None,
                    "performative": row["performative"],
                    "direction": str(row["direction"]),
                    "actor": str(row["actor"]),
                    "content": _load_json(row["content_json"]),
                    "decisionAction": row["decision_action"],
                    "rationale": row["rationale"],
                    # ``protocol`` exists on every row of the current single-version schema.
                    "protocol": row["protocol"],
                    "createdAt": str(row["created_at"]),
                }
                for row in events
            ],
        }
    except sqlite3.Error as exc:
        _LOGGER.warning("client run detail read failed: %s", exc)
        return None
    finally:
        connection.close()


def read_run_evidence(path: str | Path, run_id: str) -> dict[str, object]:
    """Return the persisted audit rows a single-run evidence package needs.

    The reader never creates the database and never writes it: a forensic call must not change the
    run it inspects. A missing database, a missing run and a missing decision-session table are
    reported as data, not raised, because the evidence package distinguishes "there is no
    negotiation" from "this source could not be read".
    """
    connection = _readonly_connection(path)
    if connection is None:
        return {"found": False, "reason": "the client database does not exist"}
    try:
        connection.row_factory = sqlite3.Row
        run = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if run is None:
            return {"found": False, "reason": "the run is not present in the client database"}
        negotiation_events, negotiation_reason = _read_negotiation_events(connection, run_id)
        decision_events, decision_reason = _read_decision_events(connection, run_id)
        successor = _read_successor_run(connection, run)
        return {
            "found": True,
            "run": _run_row(run),
            "negotiationEvents": negotiation_events,
            "negotiationEventsAvailable": negotiation_reason is None,
            "negotiationEventsReason": negotiation_reason,
            "decisionEvents": decision_events,
            "decisionEventsAvailable": decision_reason is None,
            "decisionEventsReason": decision_reason,
            "successorRunId": successor,
        }
    except sqlite3.Error as exc:
        _LOGGER.warning("client evidence read failed: %s", exc)
        return {"found": False, "reason": f"the client database could not be read: {exc}"}
    finally:
        connection.close()


def _run_row(row: sqlite3.Row) -> dict[str, object]:
    """Normalize one persisted run row for the evidence builder."""
    return {
        "runId": str(row["run_id"]),
        "conversationId": row["conversation_id"],
        "turnId": row["turn_id"],
        "traceId": str(row["trace_id"] or ""),
        "chainId": str(row["chain_id"] or ""),
        "parentRunId": str(row["parent_run_id"] or ""),
        "scenario": str(row["scenario"]),
        "mode": str(row["mode"]),
        "transport": str(row["transport"]),
        "discovery": str(row["discovery"]),
        "protocol": str(row["protocol"]),
        "userRequest": str(row["user_request"]),
        "status": str(row["status"]),
        "finalState": row["final_state"],
        "serverContextId": row["server_context_id"],
        "serverTaskId": row["server_task_id"],
        "downstreamTaskId": row["downstream_task_id"],
        "downstreamContextId": row["downstream_context_id"],
        "downstreamHop": str(row["downstream_hop"] or ""),
        "error": row["error"],
        "sourceKind": str(row["source_kind"] or ""),
        "source": _load_json(row["source_json"]),
        "transcriptJson": row["transcript_json"],
        "createdAt": str(row["created_at"]),
        "updatedAt": str(row["updated_at"]),
        "finishedAt": row["finished_at"],
    }


def _read_negotiation_events(
    connection: sqlite3.Connection, run_id: str
) -> tuple[list[dict[str, object]], str | None]:
    """Return one run's negotiation events in sequence order, or why they are unavailable."""
    present = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='negotiation_events'"
    ).fetchone()
    if present is None:
        return [], "the negotiation-event table is not present"
    try:
        rows = connection.execute(
            "SELECT * FROM negotiation_events WHERE run_id=? ORDER BY seq ASC", (run_id,)
        ).fetchall()
    except sqlite3.Error as exc:
        return [], f"the negotiation-event table could not be read: {exc}"
    return [
        {
            "eventId": str(row["event_id"]),
            "seq": int(row["seq"]),
            "negotiationId": row["negotiation_id"],
            "kind": row["kind"],
            "round": int(row["round"]) if row["round"] is not None else None,
            "performative": row["performative"],
            "direction": str(row["direction"]),
            "actor": str(row["actor"]),
            "content": _load_json(row["content_json"]),
            "decisionAction": row["decision_action"],
            "rationale": row["rationale"],
            "protocol": row["protocol"],
            "createdAt": str(row["created_at"]),
        }
        for row in rows
    ], None


def _read_decision_events(
    connection: sqlite3.Connection, run_id: str
) -> tuple[list[dict[str, object]], str | None]:
    """Return the ADK decision-session events of one run, or why they are unavailable."""
    present = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'"
    ).fetchone()
    if present is None:
        return [], "the decision-session event table is not present"
    try:
        rows = connection.execute(
            "SELECT id, session_id, invocation_id, timestamp, event_data "
            "FROM events WHERE session_id LIKE ? ESCAPE '\\' ORDER BY timestamp ASC, rowid ASC",
            (f"ran-client-{_like_literal(run_id)}-%",),
        ).fetchall()
    except sqlite3.Error as exc:
        return [], f"the decision-session event table could not be read: {exc}"
    return [_decision_event(row) for row in rows], None


def _like_literal(value: str) -> str:
    """Escape ``value`` for use inside a LIKE pattern with ``ESCAPE '\\'``."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _decision_event(row: sqlite3.Row) -> dict[str, object]:
    """Normalize one ADK event row without its bulky session state and actions."""
    data = _load_json(row["event_data"])
    content = data.get("content") if isinstance(data, Mapping) else None
    parts = content.get("parts") if isinstance(content, Mapping) else None
    normalized_parts: list[dict[str, object]] = []
    if isinstance(parts, list):
        for part in parts:
            if not isinstance(part, Mapping):
                continue
            text = part.get("text")
            if isinstance(text, str):
                normalized_parts.append({"text": text, "thought": bool(part.get("thought"))})
                continue
            call = part.get("functionCall")
            if isinstance(call, Mapping):
                normalized_parts.append({"functionCall": str(call.get("name") or "")})
                continue
            response = part.get("functionResponse")
            if isinstance(response, Mapping):
                normalized_parts.append({"functionResponse": str(response.get("name") or "")})
    usage = data.get("usage_metadata")
    return {
        "eventId": str(row["id"]),
        "sessionId": str(row["session_id"]),
        "invocationId": str(row["invocation_id"]),
        # ADK stores the author inside event_data; the table itself has no author column.
        "author": str(data.get("author") or ""),
        "timestamp": float(row["timestamp"]),
        "parts": normalized_parts,
        "usage": dict(usage) if isinstance(usage, Mapping) else None,
        "modelVersion": data.get("model_version"),
    }


def _read_successor_run(connection: sqlite3.Connection, run: sqlite3.Row) -> str | None:
    """Return the later run that continued the same Task after a handover, when recorded.

    A handover has no persisted pointer, so this only matches the exact Task identity the stopped
    run observed. A run that merely shares the conversation is never returned.
    """
    error = run["error"]
    if not isinstance(error, str) or "handed over" not in error.lower():
        return None
    task_id = run["server_task_id"] or run["downstream_task_id"]
    if not task_id:
        return None
    try:
        row = connection.execute(
            "SELECT run_id FROM runs "
            "WHERE run_id<>? AND (server_task_id=? OR downstream_task_id=?) AND created_at>=? "
            "ORDER BY created_at ASC LIMIT 1",
            (run["run_id"], task_id, task_id, run["created_at"]),
        ).fetchone()
    except sqlite3.Error:
        return None
    return str(row["run_id"]) if row is not None else None


__all__ = ["read_client_run_detail", "read_run_evidence"]
