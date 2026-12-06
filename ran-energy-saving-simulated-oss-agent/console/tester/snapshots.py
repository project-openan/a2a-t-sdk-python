"""Snapshot, status and round rendering of the tester batches."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime

from ossagent.run import RunState

from console.tester.corpus.catalog import PROTOCOL_A2A, PROTOCOL_A2A_T
from console.tester.corpus.runner import STAGE_ERROR, STAGE_FAILED, STAGE_PASSED, STAGE_RECORDED
from console.tester.constants import (
    BATCH_DRAFT,
    BATCH_RUNNING,
    CASE_PASSED,
    CASE_PENDING,
    CASE_RUNNING,
    DEFAULT_ROUNDS,
    STAGE_WAITING,
    STAGE_WARNING,
)
from console.tester.messages import TesterMessages
from console.tester.models import CaseItem, _Batch

def _round_groups(batch: _Batch, selected: Sequence[int]) -> list[list[int]]:
    """Split the selected items into their rounds, preserving round and catalog order.

    A single-round batch returns one group holding every selected index, which is exactly the
    list the executor used before rounds existed.
    """
    if batch.rounds <= DEFAULT_ROUNDS:
        return [list(selected)]
    groups: dict[int, list[int]] = {}
    for index in selected:
        groups.setdefault(batch.items[index].round_index, []).append(index)
    return [group for _, group in sorted(groups.items())]


#: Trace kinds the client runtime emits for a decision (the decision's action is the kind).


def _pairs(items: Sequence[CaseItem]) -> list[dict[str, object]]:
    """Join the per-protocol items of the same ``(case, round)`` into one comparable row."""
    by_key: dict[tuple[int, int], dict[str, CaseItem]] = {}
    for item in items:
        by_key.setdefault((item.case_id, item.round_index), {})[item.protocol] = item
    rows: list[dict[str, object]] = []
    for (case_id, round_index), runs in sorted(by_key.items()):
        if len(runs) < 2:
            continue
        entries = {
            protocol: _pair_entry(item) for protocol, item in sorted(runs.items())
        }
        a2at = entries.get(PROTOCOL_A2A_T)
        pure = entries.get(PROTOCOL_A2A)
        if a2at is None or pure is None:
            continue
        # Every delta is (A2A-T - A2A): negative rounds/tokens mean A2A-T was cheaper.
        rows.append(
            {
                "caseId": case_id,
                "round": round_index,
                "name": next(iter(runs.values())).name,
                "protocols": entries,
                "roundsDelta": _delta(a2at["rounds"], pure["rounds"]),
                "durationDeltaMs": _delta(a2at["durationMs"], pure["durationMs"]),
                "tokensDelta": _delta(a2at["tokensTotal"], pure["tokensTotal"]),
                "sameStatus": a2at["status"] == pure["status"],
                # A blocked case sends the follow-up text on the A2A-T side and the original text
                # on the A2A side, so the two rows are not the same request.
                "comparable": not any(
                    entry["blocked"] for entry in entries.values()
                ),
            }
        )
    return rows


def _terminal_state_unconfirmed(
    item: CaseItem, messages: TesterMessages | None = None
) -> bool:
    """Return whether the case expected a terminal state the run never observed.

    ``_wait_for_stage`` records ``final`` when the corpus names no terminal state (pure A2A) or
    when the case turns the assertion off. Both are deliberate record-only decisions; only a
    named expectation that was not observed leaves the row unproven.
    """
    if messages is None:
        messages = TesterMessages()
    final = item.stages.get("final")
    if final is None or final.status != STAGE_RECORDED:
        return False
    if final.expected is None or final.message == messages.get("assertion_off"):
        return False
    return True


def _pair_entry(item: CaseItem) -> dict[str, object]:
    """Return the comparable fields of one item in a paired row."""
    return {
        "status": item.status,
        "rounds": _item_rounds(item),
        "durationMs": item.duration_ms,
        "tokensTotal": _item_tokens_total(item),
        "runId": item.run_id,
        "error": item.error,
        "blocked": bool(item.interception),
    }


def _item_rounds(item: CaseItem) -> int | None:
    """Return the observed negotiation rounds recorded by the ``negotiate`` stage."""
    stage = item.stages.get("negotiate")
    actual = getattr(stage, "actual", None)
    if not isinstance(actual, Mapping):
        return None
    rounds = actual.get("rounds")
    return rounds if isinstance(rounds, int) and not isinstance(rounds, bool) else None


def _item_tokens_total(item: CaseItem) -> float | None:
    """Return the item's reported total token count, when the run reported one."""
    total = item.tokens.get("total")
    return float(total) if isinstance(total, (int, float)) and not isinstance(total, bool) else None


def _delta(later: object, earlier: object) -> float | None:
    """Return ``later - earlier`` when both sides are numeric."""
    if isinstance(later, bool) or isinstance(earlier, bool):
        return None
    if isinstance(later, (int, float)) and isinstance(earlier, (int, float)):
        return float(later) - float(earlier)
    return None


def _summary(items: Sequence[CaseItem]) -> dict[str, int]:
    counts = {
        "total": len(items),
        "pending": 0,
        "running": 0,
        "passed": 0,
        "failed": 0,
        "error": 0,
        "cancelled": 0,
        "partial": 0,
        "durationMs": 0,
        "stagePassed": 0,
        "stageFailed": 0,
        "stageRecorded": 0,
        "stageError": 0,
        "stageWaiting": 0,
        "stageWarning": 0,
    }
    for item in items:
        if item.status in counts:
            counts[item.status] += 1
        if isinstance(item.duration_ms, int):
            counts["durationMs"] += item.duration_ms
        for stage in item.stages.values():
            if stage.status == STAGE_PASSED:
                counts["stagePassed"] += 1
            elif stage.status == STAGE_FAILED:
                counts["stageFailed"] += 1
            elif stage.status == STAGE_RECORDED:
                counts["stageRecorded"] += 1
            elif stage.status == STAGE_ERROR:
                counts["stageError"] += 1
            elif stage.status == STAGE_WAITING:
                counts["stageWaiting"] += 1
            elif stage.status == STAGE_WARNING:
                counts["stageWarning"] += 1
    return counts


def _locate_run_in_batch(batch: _Batch, run_id: str) -> tuple[int, str] | None:
    """Return ``(index, role)`` of the item owning ``run_id``, ``None`` when absent.

    A paired item owns two runs: the Modify attempt (``item.run_id``) and, when the interception
    short-circuited it, the baseline attempt recorded under ``item.baseline``.
    """
    for index, item in enumerate(batch.items):
        if item.run_id == run_id:
            return index, "modify"
        for attempt in item.attempts or ():
            if isinstance(attempt, Mapping) and attempt.get("runId") == run_id:
                return index, "attempt"
        baseline = item.baseline if isinstance(item.baseline, Mapping) else None
        if baseline is not None and baseline.get("runId") == run_id:
            return index, "baseline"
    return None


def _located_run_summary(run: RunState | None, run_id: str) -> dict[str, object]:
    """Return the live run header of a detail page, or a minimal persisted marker."""
    if run is None:
        return {"live": False}
    return {
        "live": True,
        "runId": run_id,
        "status": run.status,
        "protocol": run.protocol,
        "detached": run.detached,
        "remoteTaskId": run.remote_task_id or "",
        "latestTaskState": run.latest_task_state or "",
    }


def _status_batch(batch: _Batch) -> dict[str, object]:
    """Render one running batch for the status page, including its running items."""
    items = batch.items
    finished = sum(
        1 for item in items if item.status not in {CASE_PENDING, CASE_RUNNING}
    )
    active = [
        {
            "caseId": item.case_id,
            "name": item.name,
            "protocol": item.protocol,
            "round": item.round_index,
            "status": item.status,
            "runId": item.run_id or "",
        }
        for item in (
            items[index] for index in batch.active_indices if 0 <= index < len(items)
        )
    ]
    started_at = batch.started_at or batch.created_at
    return {
        "batchId": batch.batch_id,
        "ownerId": batch.owner_id,
        "ownerSource": dict(batch.owner_source),
        "protocols": list(batch.protocols),
        "status": batch.status,
        "round": batch.current_round,
        "rounds": batch.rounds,
        "done": finished,
        "total": len(items),
        "active": active,
        "queued": len(batch.rerun_queue),
        "concurrency": batch.active_concurrency,
        "keepTasks": batch.keep_tasks,
        "stopAfter": batch.stop_after,
        "transport": batch.transport,
        "discovery": batch.discovery,
        "startedAt": started_at,
        "elapsedSeconds": _elapsed_seconds(started_at),
    }


def _status_run(run: RunState) -> dict[str, object]:
    """Render one live run for the status page: enough to place it, not its whole state."""
    source = run.source if isinstance(run.source, Mapping) else {}
    started_at = source.get("receivedAt")
    return {
        "runId": run.run_id,
        "sourceKind": str(source.get("kind") or ""),
        "remoteAddress": str(source.get("remoteAddress") or ""),
        "forwardedFor": str(source.get("forwardedFor") or ""),
        "userAgent": str(source.get("userAgent") or ""),
        "protocol": run.protocol,
        "transport": run.transport,
        "status": run.status,
        "detached": run.detached,
        "remoteTaskId": run.remote_task_id or "",
        "latestTaskState": run.latest_task_state or "",
        "startedAt": str(started_at or ""),
        "elapsedSeconds": _elapsed_seconds(started_at),
    }


def _status_recent(batches: Iterable[_Batch]) -> list[dict[str, object]]:
    """Return the ten most recently finished batches this process still remembers."""
    finished = [
        batch
        for batch in batches
        if batch.status not in {BATCH_RUNNING, BATCH_DRAFT}
    ]
    finished.sort(
        key=lambda batch: batch.finished_at or batch.started_at or batch.created_at,
        reverse=True,
    )
    rows: list[dict[str, object]] = []
    for batch in finished[:10]:
        items = batch.items
        rows.append(
            {
                "batchId": batch.batch_id,
                "ownerId": batch.owner_id,
                "ownerSource": dict(batch.owner_source),
                "status": batch.status,
                "protocols": list(batch.protocols),
                "done": sum(
                    1 for item in items if item.status not in {CASE_PENDING, CASE_RUNNING}
                ),
                "total": len(items),
                "startedAt": batch.started_at or "",
                "finishedAt": batch.finished_at or "",
                "error": batch.error or "",
            }
        )
    return rows


def _elapsed_seconds(value: object) -> int:
    """Return whole seconds since one ISO timestamp, ``0`` when it cannot be parsed."""
    if not isinstance(value, str) or not value:
        return 0
    try:
        started = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return 0
    return max(0, int((datetime.now(UTC) - started).total_seconds()))


def _round_summaries(items: Sequence[CaseItem], rounds: int) -> list[dict[str, object]]:
    """Return one summary per round, keeping the rounds with no items visible as zeroes."""
    return [
        {
            "round": round_index,
            "summary": _summary(
                [item for item in items if item.round_index == round_index]
            ),
        }
        for round_index in range(1, rounds + 1)
    ]


def _cross_round(items: Sequence[CaseItem]) -> dict[str, int]:
    """Count the ``(case, protocol)`` pairs that passed every round they ran.

    Scratch items are excluded: they have no case identity, so they cannot be compared across
    rounds. A single-round batch reports ``total=0`` and lets the console hide the figure.
    """
    groups: dict[tuple[int, str], list[CaseItem]] = {}
    for item in items:
        if item.scratch is not None:
            continue
        groups.setdefault((item.case_id, item.protocol), []).append(item)
    repeated = [group for group in groups.values() if len(group) > 1]
    return {
        "stable": sum(
            1 for group in repeated if all(item.status == CASE_PASSED for item in group)
        ),
        "total": len(repeated),
    }


__all__ = [
    "_cross_round",
    "_delta",
    "_elapsed_seconds",
    "_item_rounds",
    "_item_tokens_total",
    "_locate_run_in_batch",
    "_located_run_summary",
    "_pair_entry",
    "_pairs",
    "_round_groups",
    "_round_summaries",
    "_status_batch",
    "_status_recent",
    "_status_run",
    "_summary",
    "_terminal_state_unconfirmed",
]
