"""Read-only query helpers used by the Web UI."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from shared.sqlite import readonly_connection

from ossagent.runtime.store.store import _load_json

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
