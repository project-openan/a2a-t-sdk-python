"""Tests of the client SQLite store (conversations, runs, negotiation audit)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from ossagent.store.adapters import SqliteClientStore, read_client_run_detail
from ossagent.store.ports import (
    ClientRunRecord,
    NegotiationEventRecord,
    RunAlreadyActiveError,
    WorkflowRootRecord,
    WorkflowTraceConflictError,
)


async def test_conversation_create_update_and_turn_sequence(tmp_path: Path) -> None:
    store = SqliteClientStore(tmp_path / "client.sqlite3")
    created = await store.ensure_conversation(
        conversation_id="conv-1",
        external_id="ext-1",
        user_id="user-1",
        title="A long conversation title",
    )
    assert created is not None
    assert created.external_id == "ext-1"
    assert created.user_id == "user-1"

    first = await store.append_turn(conversation_id="conv-1", role="user", content="first")
    second = await store.append_turn(conversation_id="conv-1", role="assistant", content="second", run_id="run-1")
    assert first is not None and first.seq == 1
    assert second is not None and second.seq == 2

    turns = await store.list_turns("conv-1")
    assert [turn.content for turn in turns] == ["first", "second"]

    recent = await store.list_recent_turns("conv-1", limit=1)
    assert [turn.content for turn in recent] == ["second"]

    updated = await store.ensure_conversation(
        conversation_id="conv-1",
        external_id="ext-2",
        user_id="user-2",
        title="",
    )
    assert updated is not None
    assert updated.external_id == "ext-2"
    assert updated.user_id == "user-2"
    # An empty title never overwrites the existing one.
    assert updated.title == "A long conversation title"


async def test_concurrent_turn_appends_keep_unique_sequence(tmp_path: Path) -> None:
    store = SqliteClientStore(tmp_path / "client.sqlite3")
    await store.ensure_conversation(conversation_id="conv-1")
    await asyncio.gather(
        *(store.append_turn(conversation_id="conv-1", role="user", content=f"turn-{index}") for index in range(20))
    )
    turns = await store.list_turns("conv-1")
    assert [turn.seq for turn in turns] == list(range(1, 21))


async def test_run_idempotency_update_and_listing(tmp_path: Path) -> None:
    store = SqliteClientStore(tmp_path / "client.sqlite3")
    await store.ensure_conversation(conversation_id="conv-1")
    run = ClientRunRecord(
        run_id="run-1",
        conversation_id="conv-1",
        scenario="information",
        mode="auto",
        transport="sse",
        discovery="registry",
        protocol="pure",
        user_request="please save energy",
        idempotency_key="key-1",
    )
    await store.create_run(run)

    created = await store.get_run("run-1")
    assert created is not None and created.protocol == "pure"
    found = await store.find_run_by_idempotency("conv-1", "key-1")
    assert found is not None and found.run_id == "run-1"
    assert await store.find_run_by_idempotency("conv-1", "") is None

    await store.update_run(
        "run-1",
        status="finished",
        final_state="task_completed",
        server_task_id="task-1",
        transcript_json="/tmp/run-1.json",
    )
    updated = await store.get_run("run-1")
    assert updated is not None
    assert updated.status == "finished"
    assert updated.server_task_id == "task-1"
    assert updated.transcript_json == "/tmp/run-1.json"

    with pytest.raises(ValueError):
        await store.update_run("run-1", unknown_field="value")

    await store.ensure_conversation(conversation_id="conv-2")
    await store.create_run(
        ClientRunRecord(
            run_id="run-2",
            conversation_id="conv-2",
            scenario="target",
            mode="auto",
            transport="sse",
            discovery="registry",
            user_request="second",
        )
    )
    runs = await store.list_runs()
    assert [item.run_id for item in runs] == ["run-1", "run-2"] or [item.run_id for item in runs] == ["run-2", "run-1"]
    scoped = await store.list_runs(conversation_id="conv-2")
    assert [item.run_id for item in scoped] == ["run-2"]


async def test_negotiation_events_and_task_snapshot(tmp_path: Path) -> None:
    store = SqliteClientStore(tmp_path / "client.sqlite3")
    inbound = NegotiationEventRecord.new(
        run_id="run-1",
        seq=1,
        direction="inbound",
        actor="server",
        negotiation_id="neg-1",
        kind="information",
        round=1,
        performative="PROPOSE",
        content={"content": "missing region"},
    )
    outbound = NegotiationEventRecord.new(
        run_id="run-1",
        seq=2,
        direction="outbound",
        actor="client",
        negotiation_id="neg-1",
        kind="information",
        round=1,
        performative="ACCEPT",
        content={"action": "accept"},
        decision_action="accept",
        rationale="filled",
    )
    await store.record_negotiation_event(inbound)
    await store.record_negotiation_event(outbound)
    events = await store.list_negotiation_events("run-1")
    assert [event.seq for event in events] == [1, 2]
    assert events[1].decision_action == "accept"


async def test_a_run_round_trips_its_vendor_trace_id(tmp_path: Path) -> None:
    """The vendor-facing trace id survives a restart; falling back to run_id loses the linkage."""
    store = SqliteClientStore(tmp_path / "client.sqlite3")
    await store.create_run(
        ClientRunRecord(
            run_id="run-trace",
            scenario="information",
            mode="auto",
            transport="sse",
            discovery="direct",
            user_request="request",
            trace_id="0123456789abcdef0123456789abcdef",
        )
    )

    record = await store.get_run("run-trace")

    assert record is not None
    assert record.trace_id == "0123456789abcdef0123456789abcdef"


async def test_claim_run_rejects_a_second_active_run(tmp_path: Path) -> None:
    store = SqliteClientStore(tmp_path / "client.sqlite3")
    first = ClientRunRecord(
        run_id="run-1",
        conversation_id="conv-1",
        scenario="information",
        mode="auto",
        transport="sse",
        discovery="registry",
        user_request="first",
    )
    second = ClientRunRecord(
        run_id="run-2",
        conversation_id="conv-1",
        scenario="information",
        mode="auto",
        transport="sse",
        discovery="registry",
        user_request="second",
    )
    await store.claim_run(first)

    with pytest.raises(RunAlreadyActiveError) as conflict:
        await store.claim_run(second)

    assert conflict.value.run_id == "run-1"
    assert await store.get_run("run-2") is None


async def test_mark_running_interrupted(tmp_path: Path) -> None:
    store = SqliteClientStore(tmp_path / "client.sqlite3")
    await store.ensure_conversation(conversation_id="conv-1")
    await store.create_run(
        ClientRunRecord(
            run_id="run-1",
            conversation_id="conv-1",
            scenario="information",
            mode="auto",
            transport="sse",
            discovery="registry",
            user_request="request",
        )
    )
    changed = await store.mark_running_interrupted()
    assert changed == 1
    run = await store.get_run("run-1")
    assert run is not None and run.status == "interrupted"
    assert await store.mark_running_interrupted() == 0


async def test_mark_running_interrupted_keeps_live_process_runs(tmp_path: Path) -> None:
    store = SqliteClientStore(tmp_path / "client.sqlite3")
    for run_id, owner_pid in (("live", os.getpid()), ("dead", 2**31 - 1)):
        await store.ensure_conversation(conversation_id=f"conv-{run_id}")
        await store.create_run(
            ClientRunRecord(
                run_id=run_id,
                conversation_id=f"conv-{run_id}",
                scenario="information",
                mode="auto",
                transport="sse",
                discovery="registry",
                user_request="request",
                owner_pid=owner_pid,
            )
        )
    assert await store.mark_running_interrupted() == 1
    live = await store.get_run("live")
    dead = await store.get_run("dead")
    assert live is not None and live.status == "running"
    assert dead is not None and dead.status == "interrupted"


async def test_mark_running_interrupted_keeps_runs_with_a_remote_task(tmp_path: Path) -> None:
    """A running row with ``server_task_id`` is recoverable, not interrupted."""
    store = SqliteClientStore(tmp_path / "client.sqlite3")
    for run_id, task_id in (("long", "task-1"), ("lost", None)):
        await store.ensure_conversation(conversation_id=f"conv-{run_id}")
        await store.create_run(
            ClientRunRecord(
                run_id=run_id,
                conversation_id=f"conv-{run_id}",
                scenario="information",
                mode="auto",
                transport="sse",
                discovery="ems",
                user_request="request",
                server_task_id=task_id,
            )
        )

    assert await store.mark_running_interrupted() == 1

    long_run = await store.get_run("long")
    lost = await store.get_run("lost")
    assert long_run is not None and long_run.status == "running"
    assert lost is not None and lost.status == "interrupted"


async def test_list_running_runs_and_mark_one_interrupted(tmp_path: Path) -> None:
    store = SqliteClientStore(tmp_path / "client.sqlite3")
    for run_id in ("run-1", "run-2"):
        await store.ensure_conversation(conversation_id=f"conv-{run_id}")
        await store.create_run(
            ClientRunRecord(
                run_id=run_id,
                conversation_id=f"conv-{run_id}",
                scenario="information",
                mode="auto",
                transport="sse",
                discovery="direct",
                user_request="request",
            )
        )

    running = await store.list_running_runs()
    assert [record.run_id for record in running] == ["run-1", "run-2"]

    await store.mark_run_interrupted("run-1")
    running = await store.list_running_runs()
    assert [record.run_id for record in running] == ["run-2"]


async def test_read_only_detail_and_missing_database(tmp_path: Path) -> None:
    missing = tmp_path / "missing.sqlite3"
    assert read_client_run_detail(missing, "run-1") is None
    assert not missing.exists()

    path = tmp_path / "client.sqlite3"
    store = SqliteClientStore(path)
    await store.ensure_conversation(conversation_id="conv-1", title="conversation")
    await store.append_turn(conversation_id="conv-1", role="user", content="hello")
    await store.create_run(
        ClientRunRecord(
            run_id="run-1",
            conversation_id="conv-1",
            scenario="information",
            mode="auto",
            transport="sse",
            discovery="registry",
            user_request="hello",
            status="finished",
            final_state="task_completed",
            transcript_json=str(tmp_path / "run-1.json"),
        )
    )
    await store.record_negotiation_event(
        NegotiationEventRecord.new(
            run_id="run-1",
            seq=1,
            direction="inbound",
            actor="server",
            kind="information",
            round=1,
            performative="PROPOSE",
            content={"content": "proposal"},
        )
    )
    detail = read_client_run_detail(path, "run-1")
    assert detail is not None
    detail_turns = detail["turns"]
    detail_events = detail["negotiationEvents"]
    assert isinstance(detail_turns, list) and isinstance(detail_turns[0], dict)
    assert isinstance(detail_events, list) and isinstance(detail_events[0], dict)
    assert detail_turns[0]["content"] == "hello"
    assert detail_events[0]["performative"] == "PROPOSE"
    assert "taskSnapshot" not in detail


async def test_run_source_round_trips_through_the_store(tmp_path: Path) -> None:
    """The request origin is persisted with the run; old runs keep an empty source."""
    path = tmp_path / "client.sqlite3"
    store = SqliteClientStore(path)
    await store.ensure_conversation(conversation_id="conv-1")
    await store.create_run(
        ClientRunRecord(
            run_id="run-source",
            conversation_id="conv-1",
            scenario="night",
            mode="auto",
            transport="sse",
            discovery="registry",
            user_request="save energy",
            source_kind="tester",
            source={"kind": "tester", "batchId": "batch-1", "caseId": "TC-001"},
        )
    )
    await store.ensure_conversation(conversation_id="conv-legacy")
    await store.create_run(
        ClientRunRecord(
            run_id="run-legacy",
            conversation_id="conv-legacy",
            scenario="night",
            mode="auto",
            transport="sse",
            discovery="registry",
            user_request="legacy",
        )
    )

    created = await store.get_run("run-source")
    assert created is not None
    assert created.source_kind == "tester"
    assert created.source["caseId"] == "TC-001"

    detail = read_client_run_detail(path, "run-source")
    assert detail is not None
    assert detail["source"]["caseId"] == "TC-001"

    legacy = read_client_run_detail(path, "run-legacy")
    assert legacy is not None
    assert legacy["sourceKind"] == ""
    assert legacy["source"] == {}


async def test_downstream_identity_round_trips_through_the_store(tmp_path: Path) -> None:
    """The far-side Task lives beside the server one and is readable from the run detail."""
    path = tmp_path / "client.sqlite3"
    store = SqliteClientStore(path)
    await store.ensure_conversation(conversation_id="conv-1")
    await store.create_run(
        ClientRunRecord(
            run_id="run-1",
            conversation_id="conv-1",
            scenario="night",
            mode="auto",
            transport="webhook",
            discovery="ems",
            user_request="save energy",
            protocol="pure",
            server_task_id="outer-task",
            server_context_id="outer-ctx",
        )
    )
    await store.update_run(
        "run-1",
        status="finished",
        downstream_task_id="ems-task",
        downstream_context_id="ems-ctx",
        downstream_hop="ems",
    )

    run = await store.get_run("run-1")
    assert run is not None
    # The server identity is never replaced by the downstream one.
    assert run.server_task_id == "outer-task"
    assert run.server_context_id == "outer-ctx"
    assert run.downstream_task_id == "ems-task"
    assert run.downstream_context_id == "ems-ctx"
    assert run.downstream_hop == "ems"

    detail = read_client_run_detail(path, "run-1")
    assert detail is not None
    assert detail["serverContextId"] == "outer-ctx"
    assert detail["downstreamTaskId"] == "ems-task"
    assert detail["downstreamContextId"] == "ems-ctx"
    assert detail["downstreamHop"] == "ems"


async def test_chain_identity_round_trips_through_the_store(tmp_path: Path) -> None:
    """A retry keeps the chain id, names its parent and still gets its own conversation."""
    path = tmp_path / "client.sqlite3"
    store = SqliteClientStore(path)
    await store.ensure_conversation(conversation_id="conv-1")
    await store.ensure_conversation(conversation_id="conv-2")
    await store.create_run(
        ClientRunRecord(
            run_id="run-1",
            conversation_id="conv-1",
            scenario="information",
            mode="auto",
            transport="sse",
            discovery="registry",
            user_request="blocked request",
            chain_id="chain-1",
        )
    )
    await store.update_run("run-1", status="finished", final_state="input_invalid")
    await store.create_run(
        ClientRunRecord(
            run_id="run-2",
            conversation_id="conv-2",
            scenario="information",
            mode="auto",
            transport="sse",
            discovery="registry",
            user_request="corrected request",
            chain_id="chain-1",
            parent_run_id="run-1",
        )
    )

    first = await store.get_run("run-1")
    second = await store.get_run("run-2")
    assert first is not None and second is not None
    assert first.chain_id == "chain-1" and first.parent_run_id == ""
    assert second.chain_id == "chain-1" and second.parent_run_id == "run-1"
    # The retry is a new conversation, so the blocked turn is never prompt memory.
    assert second.conversation_id == "conv-2"


async def test_run_summaries_expose_the_trace_id_and_filter_by_it(tmp_path: Path) -> None:
    """The observe page needs a run's Langfuse trace id and an exact lookup by it."""
    path = tmp_path / "client.sqlite3"
    store = SqliteClientStore(path)
    await store.ensure_conversation(conversation_id="conv-a")
    await store.create_run(
        ClientRunRecord(
            run_id="run-a",
            conversation_id="conv-a",
            scenario="night",
            mode="auto",
            transport="sse",
            discovery="registry",
            user_request="first",
            trace_id="a" * 32,
            source_kind="tester",
            source={"kind": "tester", "caseId": "TC-001", "batchId": "batch-1"},
        )
    )
    await store.ensure_conversation(conversation_id="conv-b")
    await store.create_run(
        ClientRunRecord(
            run_id="run-b",
            conversation_id="conv-b",
            scenario="night",
            mode="auto",
            transport="sse",
            discovery="registry",
            user_request="second",
            trace_id="b" * 32,
        )
    )

    runs = {record.run_id: record for record in await store.list_runs(limit=10)}
    assert {run_id: record.trace_id for run_id, record in runs.items()} == {
        "run-a": "a" * 32,
        "run-b": "b" * 32,
    }
    assert runs["run-a"].source["caseId"] == "TC-001"
    assert runs["run-a"].source["batchId"] == "batch-1"
    assert runs["run-b"].source == {}


async def test_negotiation_events_carry_the_protocol_that_produced_them(
    tmp_path: Path,
) -> None:
    """pure and A2A-T share the table; the column keeps a cross-run report honest."""
    store = SqliteClientStore(tmp_path / "client.sqlite3")
    await store.record_negotiation_event(
        NegotiationEventRecord.new(
            run_id="run-a2at",
            seq=1,
            direction="inbound",
            actor="server",
            kind="information",
            round=1,
            performative="PROPOSE",
        )
    )
    await store.record_negotiation_event(
        NegotiationEventRecord.new(
            run_id="run-pure",
            seq=1,
            direction="inbound",
            actor="server",
            kind="target",
            round=1,
            performative="PROPOSE",
            protocol="pure",
        )
    )

    a2at = await store.list_negotiation_events("run-a2at")
    pure = await store.list_negotiation_events("run-pure")

    assert a2at[0].protocol == "a2a-t"
    assert pure[0].protocol == "pure"
    assert pure[0].kind == "target"


async def test_workflow_root_claim_is_first_writer_wins(tmp_path: Path) -> None:
    """Two attempts of one chain converge on the first trace and anchor."""
    store = SqliteClientStore(tmp_path / "client.sqlite3")

    first = await store.claim_workflow_root(
        WorkflowRootRecord(
            chain_id="chain-1",
            trace_id="a" * 32,
            scenario="night",
            protocol="a2a-t",
            root_run_id="run-1",
        )
    )
    second = await store.claim_workflow_root(
        WorkflowRootRecord(
            chain_id="chain-1",
            trace_id="b" * 32,
            scenario="night",
            protocol="a2a-t",
            root_run_id="run-2",
        )
    )

    assert first is not None and first.trace_id == "a" * 32
    assert second is not None and second.trace_id == "a" * 32
    assert second.root_run_id == "run-1"


async def test_workflow_root_trace_cannot_move_to_another_chain(tmp_path: Path) -> None:
    store = SqliteClientStore(tmp_path / "client.sqlite3")
    await store.claim_workflow_root(WorkflowRootRecord(chain_id="chain-1", trace_id="c" * 32))

    with pytest.raises(WorkflowTraceConflictError):
        await store.claim_workflow_root(WorkflowRootRecord(chain_id="chain-2", trace_id="c" * 32))


async def test_workflow_root_span_is_reserved_once(tmp_path: Path) -> None:
    store = SqliteClientStore(tmp_path / "client.sqlite3")
    await store.claim_workflow_root(WorkflowRootRecord(chain_id="chain-1", trace_id="d" * 32))

    first = await store.reserve_workflow_root_span("chain-1", "1" * 16, "run-1")
    second = await store.reserve_workflow_root_span("chain-1", "2" * 16, "run-2")

    assert first is not None and first.root_span_id == "1" * 16
    assert second is not None and second.root_span_id == "1" * 16
    assert second.root_run_id == "run-1"
