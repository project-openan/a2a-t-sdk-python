"""Contract tests of the audience-facing presentation page.

The page is the demo default. These tests pin what it must expose (scenario presets, the stage,
the negotiation rail, the evidence panels and the human decision card) and what must never leak into
the business view (transport, model or webhook wording).
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Mount
from infra.config import SampleConfig
from console.app import create_app
from console.chat.routes import (
    CHAT_DIR,
    _ChatStaticFiles,
    chat_assets_present,
    ensure_chat_assets,
)

#: Modules the page loads directly or transitively.
PRESENTATION_MODULES = (
    "copy.js",
    "js/main.js",
    "js/state.js",
    "js/scenes.js",
    "js/player.js",
    "js/stage.js",
    "js/rail.js",
    "js/trace.js",
    "js/intent.js",
    "js/decisions.js",
    "js/wire.js",
    "js/dom.js",
)


@pytest.fixture
async def client(
    offline_config: SampleConfig,
    tmp_path: Path,
) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP client bound to the default (presentation) app."""
    app = create_app(offline_config, runs_dir=tmp_path, finished_grace_seconds=0.0)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http_client:
        yield http_client


async def test_root_serves_the_presentation_shell(client: httpx.AsyncClient) -> None:
    response = await client.get("/")

    assert response.status_code == 200
    page = response.text
    assert "/static/app.css" in page
    assert "/static/js/main.js" in page
    assert 'href="/tester"' in page
    assert 'id="nav-tester"' in page
    for marker in (
        'id="scenario-select"',
        'id="theme-toggle"',
        'id="start-quick"',
        'id="request-text"',
        'id="drawer"',
        'id="start"',
        'id="steps"',
        'id="stage"',
        'id="a-eng"',
        'id="a-oss"',
        'id="a-ems"',
        'id="a-approval"',
        'id="a-cells"',
        'id="say"',
        'id="choices"',
        'id="p-intent"',
        'id="p-nego"',
        'id="p-trace"',
        'id="protocol-switch"',
        'id="tab-run"',
        'id="tab-wire"',
        'id="run-info"',
        'id="identity-langfuse"',
        'id="wire"',
        'id="wire-t"',
        'id="wire-x"',
        'id="wire-a"',
        'id="trace-calls"',
        'id="trace-calls-label"',
        'id="booth-title"',
        'id="footer"',
        'id="trace-rows"',
        'id="intent-splitter"',
        'id="trace-splitter"',
        'id="continuity"',
        'id="continuity-badge"',
        'id="continuity-change"',
        'aria-live="polite"',
    ):
        assert marker in page, marker
    # One agent serves both request forms, so the page carries the in-page switch.
    assert 'id="protocol-switch"' in page
    assert 'data-protocol="a2a-t"' in page
    assert 'data-protocol="pure"' in page
    # The module entry plus the tiny inline brand bootstrap (no payload rendering).
    assert page.count("<script") == 2
    assert "a2at-default-brand" in page
    assert "innerHTML" not in page


async def test_the_page_never_mentions_transport_or_webhook_details(
    client: httpx.AsyncClient,
) -> None:
    page = (await client.get("/")).text.lower()

    for word in ("transport", "model mode", "webhook", "实时", "inspector"):
        assert word not in page, word


async def test_presentation_assets_are_served(client: httpx.AsyncClient) -> None:
    css = await client.get("/static/app.css")
    assert css.status_code == 200
    assert "text/css" in css.headers["content-type"]
    assert "--accent:" in css.text
    assert "--orange:" in css.text
    assert '[data-brand="huawei"]' in css.text

    for name in PRESENTATION_MODULES:
        response = await client.get(f"/static/{name}")
        assert response.status_code == 200, name
        assert "javascript" in response.headers["content-type"]


async def test_a_missing_static_root_reports_a_restart_hint(tmp_path: Path) -> None:
    """A process that outlived a source move must say so instead of returning a bare 404.

    The page shell is cached at startup, so ``/`` keeps answering after the asset directory is
    renamed while every asset under it is gone. A plain 404 sends the reader hunting a front-end
    bug; the 503 names the real cause.
    """
    root = tmp_path / "static"
    root.mkdir()
    (root / "app.css").write_text("body{}", encoding="utf-8")
    app = Starlette(routes=[Mount("/static", app=_ChatStaticFiles(directory=root))])
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http_client:
        assert (await http_client.get("/static/app.css")).status_code == 200
        shutil.rmtree(root)
        response = await http_client.get("/static/app.css")

    assert response.status_code == 503
    assert "restart the Web UI" in response.text

    # A fresh process whose root disappears before the first asset request must take the same
    # path: Starlette's config check must not turn it into a 500.
    fresh_root = tmp_path / "fresh-static"
    fresh_root.mkdir()
    (fresh_root / "app.css").write_text("body{}", encoding="utf-8")
    fresh_app = Starlette(
        routes=[Mount("/static", app=_ChatStaticFiles(directory=fresh_root))]
    )
    shutil.rmtree(fresh_root)
    fresh_transport = httpx.ASGITransport(app=fresh_app)
    async with httpx.AsyncClient(
        transport=fresh_transport, base_url="http://test"
    ) as http_client:
        fresh_response = await http_client.get("/static/app.css")

    assert fresh_response.status_code == 503
    assert "restart the Web UI" in fresh_response.text


def test_the_chat_entry_assets_are_complete() -> None:
    """A partial checkout must not start a UI whose page cannot load its bundle."""
    assert chat_assets_present(CHAT_DIR)


def test_ensure_chat_assets_names_the_missing_file(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("x", encoding="utf-8")
    (tmp_path / "app.css").write_text("x", encoding="utf-8")

    with pytest.raises(RuntimeError, match="js/main.js"):
        ensure_chat_assets(tmp_path)


async def test_meta_reports_the_presentation_mode_and_the_seven_scenarios(
    client: httpx.AsyncClient,
) -> None:
    meta = (await client.get("/api/meta")).json()

    assert meta["defaultBrand"] == "orange"
    assert meta["brands"] == ["orange", "huawei"]
    assert meta["scenarios"] == [
        "night",
        "information",
        "unknown_area",
        "target",
        "feasibility",
        "reject",
        "abort",
        "outage",
    ]
    assert set(meta["scenarioRequests"]) == set(meta["scenarios"])
    assert all(meta["scenarioRequests"][name] for name in meta["scenarios"])
    assert meta["decisionMode"] == "confirm"
    assert meta["intentReview"] is True
    assert "confirm" in meta["modes"]


async def test_pure_meta_exposes_its_scenarios(
    offline_config: SampleConfig,
    tmp_path: Path,
) -> None:
    app = create_app(
        offline_config,
        runs_dir=tmp_path,
        protocol="pure",
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http_client:
        meta = (await http_client.get("/api/meta")).json()
        page = (await http_client.get("/")).text

    assert meta["protocol"] == "pure"
    assert meta["protocols"] == ["pure"]
    assert meta["defaultProtocol"] == "pure"
    assert meta["scenarios"] == [
        "night",
        "information",
        "unknown_area",
        "target",
        "feasibility",
        "reject",
        "abort",
        "outage",
    ]
    assert meta["pureScenarios"] == meta["scenarios"]
    assert 'id="protocol-switch"' in page


def test_intent_panel_is_resizable_and_the_normalized_request_collapses() -> None:
    """The wire viewer borrows height from the intent panel, whose long text can fold away."""
    page = (CHAT_DIR / "index.html").read_text(encoding="utf-8")
    css = (CHAT_DIR / "app.css").read_text(encoding="utf-8")
    main = (CHAT_DIR / "js" / "main.js").read_text(encoding="utf-8")
    intent = (CHAT_DIR / "js" / "intent.js").read_text(encoding="utf-8")

    # The splitter sits between the understood-intent and the negotiation panels.
    splitter_at = page.index('id="intent-splitter"')
    assert page.index('id="p-intent"') < splitter_at < page.index('id="p-nego"')
    assert 'aria-orientation="horizontal"' in page[splitter_at : splitter_at + 300]
    assert ".right.has-intent-h #p-intent" in css
    assert "bindIntentSplitter" in main
    assert "a2at-presentation-intent-px" in main

    # The normalized request is a disclosure that survives the per-event re-render.
    assert 'el("details", "business-text business-collapsible")' in intent
    assert 'el("summary", "", copy.intent.normalized)' in intent
    assert "normalizedOpen" in intent
    assert ".business-text > summary" in css


def test_the_run_tab_carries_the_identities_inside_the_negotiation_panel() -> None:
    """The ids are a tab of the negotiation panel; the Langfuse link stays in its header."""
    page = (CHAT_DIR / "index.html").read_text(encoding="utf-8")
    css = (CHAT_DIR / "app.css").read_text(encoding="utf-8")
    main = (CHAT_DIR / "js" / "main.js").read_text(encoding="utf-8")
    state = (CHAT_DIR / "js" / "state.js").read_text(encoding="utf-8")

    # The standalone strip and the business turn list are gone.
    assert 'id="run-identity"' not in page
    assert 'id="tab-business"' not in page
    assert 'id="turns"' not in page
    run_tab = page.index('id="tab-run"')
    run_info = page.index('id="run-info"')
    assert page.index('id="p-nego"') < run_tab < run_info < page.index('id="trace-splitter"')
    # The Langfuse link is pinned in the negotiation header, outside both tab bodies.
    langfuse = page.index('id="identity-langfuse"')
    assert page.index('id="p-nego"') < langfuse < run_tab
    for element_id in ("identity-run", "identity-task", "identity-task2", "identity-trace"):
        assert f'id="{element_id}"' in page

    assert "function renderIdentity()" in main
    assert "function renderNegotiationView()" in main
    assert "renderIdentity();" in main
    assert "renderNegotiationView();" in main
    # The ids and the link moved out of the ending card; only the export warning stays there.
    assert "function runIdentities()" not in main
    assert "identityBlock(" not in main
    assert "result-langfuse" not in main
    assert "result-langfuse" not in css

    # The run's vendor trace id arrives with run_started; the URL arrives in a late langfuse frame.
    assert 'case "langfuse"' in state
    assert 'if (typeof frame.traceId === "string"' in state
    assert ".run-info" in css
    assert ".identity-langfuse" in css


def test_the_raw_frame_and_the_identities_offer_one_click_copy() -> None:
    """A large wire frame is pasted, not retyped; the correlation ids are one click too."""
    page = (CHAT_DIR / "index.html").read_text(encoding="utf-8")
    main = (CHAT_DIR / "js" / "main.js").read_text(encoding="utf-8")
    wire = (CHAT_DIR / "js" / "wire.js").read_text(encoding="utf-8")
    dom = (CHAT_DIR / "js" / "dom.js").read_text(encoding="utf-8")
    css = (CHAT_DIR / "app.css").read_text(encoding="utf-8")

    copy_ids = (
        "wire-copy",
        "identity-run-copy",
        "identity-task-copy",
        "identity-task2-copy",
        "identity-trace-copy",
    )
    for element_id in copy_ids:
        assert f'id="{element_id}"' in page, element_id
    # The copy source is the rendered frame itself, so what is copied is what is shown.
    assert "bindCopy(els.wireCopy, () => els.wireCode.textContent)" in main
    for element_id in ("identityRun", "identityTask", "identityTask2", "identityTrace"):
        assert f"bindCopy(els.{element_id}Copy" in main
    # No capture: there is nothing to copy, and the button says so by staying disabled.
    assert "els.copyButton.disabled" in wire
    # A plain-HTTP origin has no navigator.clipboard; the legacy path must still work there.
    assert "export async function copyText" in dom
    assert "navigator.clipboard" in dom
    assert "execCommand" in dom
    assert ".wire-copy" in css
    assert ".identity-copy" in css


def test_pure_a2a_never_names_the_extension() -> None:
    """Standard A2A has no Task-T: every shared surface must say Task, not the extension.

    The stage, the legend, the step bar and the reference section are shared by both request
    forms; a pure run must not claim a payload it never sends.
    """
    page = (CHAT_DIR / "index.html").read_text(encoding="utf-8")
    main = (CHAT_DIR / "js" / "main.js").read_text(encoding="utf-8")
    stage = (CHAT_DIR / "js" / "stage.js").read_text(encoding="utf-8")
    wire = (CHAT_DIR / "js" / "wire.js").read_text(encoding="utf-8")
    copy = (CHAT_DIR / "copy.js").read_text(encoding="utf-8")

    # The clarified packet on the decision beat is protocol-aware.
    assert (
        'state.protocol === "a2a-t" ? copy.negotiation.clarified : copy.negotiation.clarifiedA2a'
        in stage
    )
    # The waiting fallback distinguishes pure A2A from the A2A-T check.
    assert "copy.states.ossWaitingAccept" in stage
    assert 'state.protocol === "pure"' in stage
    # Step labels are rebuilt when the request form changes (the bar was cached at boot).
    assert "ui.steps = undefined" in main
    # The first paint (before run_started) already knows the selected request form.
    assert "ui.view.protocol = ui.protocol" in main
    assert "ui.shadow.protocol = ui.protocol" in main
    # The narrator kicker ("Step 4 · …") uses the same protocol-aware label.
    assert "function stepLabel(" in main
    assert "ui.copy.steps[stepKey]" not in main
    # The legend, the reference section and the footer follow the selected request form.
    assert "ui.copy.legend.taskA2a" in main
    assert "els.belowSection.hidden = pure" in main
    assert "els.footer.hidden = pure" in main
    assert 'document.querySelector(".below")' in main
    # The A2A-T task note must not describe a pure status payload.
    assert 'state.protocol !== "pure"' in wire
    # Both dictionaries carry the neutral labels.
    for label in (
        "clarifiedA2a",
        "ossWaitingAccept",
        "taskA2a",
    ):
        assert copy.count(label) >= 2, label
    assert 'clarifiedA2a: "Clarified Task"' in copy
    assert 'clarifiedA2a: "澄清后的任务"' in copy
    # The page shell keeps the elements; the protocol switch hides them.
    assert 'class="below"' in page
    assert 'id="footer"' in page


def test_the_whole_business_intent_block_folds_away() -> None:
    """The request text folds by default; a blocking validation forces the block open."""
    intent = (CHAT_DIR / "js" / "intent.js").read_text(encoding="utf-8")
    css = (CHAT_DIR / "app.css").read_text(encoding="utf-8")

    assert 'el("details", "business-intent business-collapsible")' in intent
    assert "let businessOpen = false" in intent
    assert "validation.blocking === true" in intent
    assert ".business-intent > summary" in css
    assert ".business-intent[open] > summary::before" in css


def test_phone_breakpoint_wraps_the_header_meta() -> None:
    """The brand row must not widen the document on a phone (390 px audit)."""
    css = (CHAT_DIR / "app.css").read_text(encoding="utf-8")
    block = re.search(r"@media \(max-width: 720px\) \{(.*?)\n\}", css, re.S)
    assert block is not None
    assert ".top { flex-wrap: wrap" in block.group(1)
    assert ".top-meta { flex: 1 1 100%; flex-wrap: wrap; }" in block.group(1)


def test_confirm_strip_scales_its_type_for_the_orange_ground() -> None:
    """Confirm-mode inputs sit on orange: the dark narrator's 11–12 px grey is unreadable.

    Grey ``#595959`` on ``#ff7900`` is roughly 2.7:1, and the confirm strip is the one place the
    engineer must read and edit free text (request edit, Task-T repair, manual negotiation).
    """
    css = (CHAT_DIR / "app.css").read_text(encoding="utf-8")

    assert re.search(r"\.say\.ask textarea \{[^}]*font-size: 15px", css, re.S)
    assert re.search(r"\.say\.ask \.say-detail \{[^}]*font-size: 15px", css, re.S)
    assert re.search(r"\.say\.ask \.micro-label \{[^}]*color: var\(--black\)", css, re.S)
    assert re.search(r"\.say\.ask \.manual-preview \{[^}]*font-size: 13\.5px", css, re.S)
    assert re.search(r"\.say\.ask \.validation-errors li \{[^}]*font-size: 15px", css, re.S)
    assert re.search(
        r"\.say\.ask \.validation-errors span:not\(\.validation-hint\)[^{]*\{[^}]*font-size: 14px",
        css,
        re.S,
    )
    # The raw SDK code is noise for the audience and used to take a whole line of its own.
    assert re.search(r"\.say\.ask \.validation-errors code \{ display: none", css, re.S)
    assert re.search(r"\.say\.ask \.manual-answer \{[^}]*rgba\(0, 0, 0, \.28\)", css, re.S)


def test_vendor_ems_hides_the_playback_row_and_keeps_server_line_breaks() -> None:
    """A vendor EMS runs on its own clock: no step/pause/replay controls, and its own prompt
    text keeps the line breaks and gets a ground of its own."""
    html = (CHAT_DIR / "index.html").read_text(encoding="utf-8")
    main_js = (CHAT_DIR / "js" / "main.js").read_text(encoding="utf-8")
    css = (CHAT_DIR / "app.css").read_text(encoding="utf-8")

    assert re.search(r'<div class="controls" id="playback-controls">', html)
    assert "els.playbackControls.hidden = Boolean(ui.meta?.emsTasksEnabled)" in main_js
    assert "els.sayDetail.append(askBlock(card));" in main_js
    assert re.search(r"\.say-detail \.raw-text \{[^}]*white-space: pre-wrap", css, re.S)
    assert re.search(r"\.say\.ask \.say-detail \.raw-text \{[^}]*background: none", css, re.S)


def test_confirm_card_makes_the_recommendation_the_primary_answer() -> None:
    """Confirm mode is a review, not an authoring surface: the recommendation gets its own panel
    and the answer editor stays folded away until the engineer asks for it."""
    main_js = (CHAT_DIR / "js" / "main.js").read_text(encoding="utf-8")
    decisions = (CHAT_DIR / "js" / "decisions.js").read_text(encoding="utf-8")
    css = (CHAT_DIR / "app.css").read_text(encoding="utf-8")

    # The card carries the mode and a structured recommendation view, not a one-line summary.
    assert 'const mode = decision.mode || state.mode || (recommendation ? "confirm" : "manual");' in decisions
    assert "recommendationView: buildRecommendationView(recommendation, copy)" in decisions
    assert "askLabel: copy.decision.serverAsk" in decisions
    # Confirm shows one primary button; editing is an explicit detour with its own primary.
    assert "ui.decisionEditing = !hasRecommendation" in main_js
    assert "labels.editAnswerInstead" in main_js
    assert "labels.useRecommendation" in main_js
    assert "labels.sendMyAnswer" in main_js
    # The panel and its action badge carry the visual weight.
    assert re.search(r"\.recommendation-card \{[^}]*background: var\(--white\)", css, re.S)
    assert re.search(r"\.recommendation-badge \{[^}]*text-transform: uppercase", css, re.S)
    assert re.search(r"\.recommendation-badge\.reject,[^{]*\{[^}]*color: var\(--red\)", css, re.S)


def test_huawei_theme_has_no_pointer_hover_effects() -> None:
    """The Huawei skin stays static on pointer hover; only explicit states may change."""
    css = (CHAT_DIR / "app.css").read_text(encoding="utf-8")

    assert re.search(r'\[data-brand="huawei"\][^{]*:hover', css) is None
    unscoped = [line for line in css.splitlines() if ":hover" in line and '[data-brand="orange"]' not in line]
    assert unscoped == []
    # The stage adjacency focus was a pointer-driven dimming effect; it must not come back.
    stage = (CHAT_DIR / "js" / "stage.js").read_text(encoding="utf-8")
    for marker in (".stage.focusing", "bindStageFocus", "pointerover", "pointerout", "pointerleave", "is-adjacent"):
        assert marker not in css
        assert marker not in stage


def test_huawei_brand_css_keeps_the_semantic_and_focus_layers() -> None:
    css = (CHAT_DIR / "app.css").read_text(encoding="utf-8")

    for marker in (
        '[data-brand="huawei"]',
        "--canvas: #faf9f5",
        "--accent-strong: #1f5faf",
        "--role-negotiation: #d97757",
        "--role-success: #558a42",
        "--role-success-strong: #3f6b31",
        "--role-danger: #d92128",
        "#a-oss",
        "#lane-approval",
        "--zone-it: #f7f2e9",
        "--zone-net: #edf4fa",
        '[data-brand="huawei"] .zone-it',
        '[data-brand="huawei"] .zone-net',
        ".continuity",
        ".continuity-badge",
        ".continuity-change",
        ".trace-filter",
        ".tag.task-t",
        ".tag.neg-t",
    ):
        assert marker in css, marker


async def test_unknown_brand_is_rejected(offline_config: SampleConfig, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unsupported presentation brand"):
        create_app(offline_config, runs_dir=tmp_path, default_brand="nokia")


async def test_configured_brand_is_injected_into_the_page_and_meta(
    offline_config: SampleConfig,
    tmp_path: Path,
) -> None:
    app = create_app(
        offline_config,
        runs_dir=tmp_path,
        default_brand="huawei",
        finished_grace_seconds=0.0,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http_client:
        page = (await http_client.get("/")).text
        meta = (await http_client.get("/api/meta")).json()

    assert '<meta name="a2at-default-brand" content="huawei">' in page
    assert meta["defaultBrand"] == "huawei"


async def test_process_language_is_injected_before_the_copy_pass(
    offline_config: SampleConfig,
    tmp_path: Path,
) -> None:
    """The first paint knows the language, so it need not show the Chinese template to others."""
    assert offline_config.language == "en-US"
    app = create_app(
        offline_config,
        runs_dir=tmp_path,
        finished_grace_seconds=0.0,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http_client:
        page = (await http_client.get("/")).text

    assert '<meta name="a2at-language" content="en-US">' in page
    assert "__A2AT_LANGUAGE__" not in page
    # The bootstrap hides the Chinese template until the copy pass reveals it.
    assert 'document.documentElement.setAttribute("data-locale-pending", "")' in page


def _node_binary() -> str:
    """Return the Node executable, skipping the test when Node is absent."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    return node


def test_presentation_modules_pass_node_syntax_check() -> None:
    node = _node_binary()

    for name in PRESENTATION_MODULES:
        result = subprocess.run(
            [node, "--check", str(CHAT_DIR / name)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, f"{name}: {result.stderr}"


def test_presentation_model_harness_runs_in_node() -> None:
    node = _node_binary()
    harness = Path(__file__).resolve().parents[2] / "js" / "presentation.test.mjs"

    result = subprocess.run(
        [node, str(harness)],
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert "presentation model harness: ok" in result.stdout


def test_presentation_sources_never_build_payloads_with_innerhtml() -> None:
    for name in PRESENTATION_MODULES:
        source = (CHAT_DIR / name).read_text(encoding="utf-8")
        assert "innerHTML" not in source, name
        assert "outerHTML" not in source, name
        assert "insertAdjacentHTML" not in source, name


def test_non_loopback_bind_needs_the_insecure_opt_in(
    offline_config: SampleConfig,
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="Refusing to bind"):
        create_app(offline_config, runs_dir=tmp_path, bind_host="0.0.0.0")

    app = create_app(
        offline_config,
        runs_dir=tmp_path,
        bind_host="0.0.0.0",
        allow_insecure_bind=True,
    )
    assert app is not None
