/* Tester console: catalog-driven case selection, staged execution and diffs. */

import { matchesCaseQuery } from "./catalog_query.js";
import {
  applyDataI18n,
  compareLabels,
  copyFor,
  localizeValidateLabel,
  stageLabels,
  statusLabels,
  t,
} from "./copy.js";

const STAGE_ORDER = ["intent", "task_t", "validate", "send", "negotiate", "accepted", "working", "final"];
const language = document.querySelector('meta[name="a2at-language"]')?.content || "zh-CN";
const copy = copyFor(language);
// The standalone run-detail page serves this same shell with the run id in a meta tag; it then
// renders that one run instead of the console.
const detailRunId = document.querySelector('meta[name="a2at-detail-run"]')?.content || "";
// The validate stage asks whether the Task-T is intercepted before sending, not whether the
// task succeeded: the acceptance column it judges is the interception verdict.
const STAGE_LABELS = stageLabels(copy);
const SDK_STAGES = new Set(["intent", "task_t", "validate"]);
const STATUS_LABELS = statusLabels(copy);

const state = {
  meta: null,
  catalog: [],
  selected: new Set(),
  filters: { query: "", dimension: "", operation: "", validate: "", tag: "" },
  batch: null,
  batchSignature: "",
  // Rerun/retry requests outlive a poll re-render, so the pending state belongs to the batch
  // state, not to the button nodes a re-render replaces.
  pendingRerun: new Set(),
  pendingRetry: false,
  history: [],
  polling: null,
  roundFilter: "",
  exporting: false,
  tab: "catalog",
  drawer: { item: null, tab: "result", caseDoc: null, loading: false },
  detailPersisted: false,
};

const $ = (id) => document.getElementById(id);

function clear(node) {
  node.replaceChildren();
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function statusLabel(status) {
  return STATUS_LABELS[status] || status || "—";
}

function badge(status, text) {
  const mapped = {
    blocked: "failed",
    accepted: "passed",
    pass: "passed",
    pass_with_terminology: "passed",
    unfilled: "skipped",
    recorded: "skipped",
    warning: "waiting",
  }[status] || status;
  return el("span", `badge ${mapped || "pending"}`, text || statusLabel(status));
}

function showToast(message, kind = "", timeout = 5000) {
  const node = $("toast");
  node.textContent = message;
  node.className = `toast ${kind}`.trim();
  node.hidden = false;
  window.clearTimeout(showToast.timer);
  // ``timeout <= 0`` keeps the toast up until the next showToast call hides it.
  if (timeout > 0) {
    showToast.timer = window.setTimeout(() => {
      node.hidden = true;
    }, timeout);
  }
}

async function getJson(url) {
  const response = await fetch(url);
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(payload.error || response.statusText);
  return payload;
}

async function postJson(url, body) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body ?? {}),
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(payload.error || response.statusText);
  return payload;
}

/* ------------------------------------------------------------------ catalog */

async function loadMeta() {
  try {
    state.meta = await getJson("/api/tester/meta");
  } catch {
    state.meta = null;
  }
  const meta = state.meta;
  $("ems-warning").hidden = meta?.emsEnabled !== true;
  $("catalog-count").textContent = meta ? t(copy, "meta.catalogCount", { count: meta.catalogCount }) : "";
  const stopAfter = $("config-stop-after");
  clear(stopAfter);
  for (const stage of meta?.stopAfter || STAGE_ORDER) {
    const option = el("option", "", t(copy, "meta.stageOption", { label: STAGE_LABELS[stage] || stage, key: stage }));
    option.value = stage;
    stopAfter.append(option);
  }
  stopAfter.value = meta?.defaults?.stopAfter || "accepted";
  // An ad-hoc request has no case document, so the SDK-only stages cannot be observed; offering
  // them would look like a stop point that never exists. Its default is the tester's own default.
  const scratchStopAfter = $("scratch-stop-after");
  clear(scratchStopAfter);
  for (const stage of meta?.stopAfter || STAGE_ORDER) {
    if (SDK_STAGES.has(stage)) continue;
    const option = el("option", "", t(copy, "meta.stageOption", { label: STAGE_LABELS[stage] || stage, key: stage }));
    option.value = stage;
    scratchStopAfter.append(option);
  }
  const scratchDefault = meta?.defaults?.stopAfter || "accepted";
  scratchStopAfter.value = SDK_STAGES.has(scratchDefault) ? "accepted" : scratchDefault;
  $("config-timeout").value = meta?.defaults?.timeoutSeconds ?? "";
  $("config-working-timeout").value = meta?.defaults?.workingTimeoutSeconds ?? "";
  const concurrency = $("config-concurrency");
  concurrency.max = String(meta?.maxConcurrency || 1);
  concurrency.value = String(meta?.defaults?.concurrency || 1);
  const rounds = $("config-rounds");
  rounds.max = String(meta?.maxRounds || 1);
  rounds.value = String(meta?.defaults?.rounds || 1);
  syncRoundsKeepTasks();
}

function syncRoundsKeepTasks() {
  const multi = Number($("config-rounds").value || 1) > 1;
  const keep = $("config-keep-tasks");
  keep.disabled = multi;
  if (multi) keep.checked = false;
  keep.title = multi ? t(copy, "config.multiRoundKeepTitle") : "";
}

async function loadCatalog() {
  try {
    const payload = await getJson("/api/tester/catalog");
    state.catalog = Array.isArray(payload.cases) ? payload.cases : [];
  } catch (error) {
    state.catalog = [];
    showToast(t(copy, "toast.catalogLoadFailed", { error: error.message || error }), "error");
  }
  populateFilters();
  renderCatalog();
  populateScratchCases();
}

//: The two case fields an ad-hoc request may adopt; every other field stays the operator's own.
function scratchPrefill(caseDoc) {
  return {
    userInput:
      caseDoc && typeof caseDoc.user_input === "string" ? caseDoc.user_input : "",
    clientConditions:
      caseDoc && typeof caseDoc.client_conditions === "string"
        ? caseDoc.client_conditions
        : "",
  };
}

function populateScratchCases() {
  const select = $("scratch-case");
  if (!select) return;
  clear(select);
  const none = el("option", "", t(copy, "scratch.caseNone"));
  none.value = "";
  select.append(none);
  for (const item of state.catalog) {
    const option = el("option", "", `${String(item.id).padStart(2, "0")} · ${item.name}`);
    option.value = String(item.id);
    select.append(option);
  }
}

async function loadScratchCase() {
  const caseId = $("scratch-case").value;
  const status = $("scratch-case-status");
  if (!caseId) {
    status.textContent = "";
    return;
  }
  try {
    const payload = await getJson(`/api/tester/catalog/${encodeURIComponent(caseId)}`);
    const prefill = scratchPrefill(payload.case);
    $("scratch-input").value = prefill.userInput;
    $("scratch-conditions").value = prefill.clientConditions;
    status.textContent = t(copy, "scratch.caseLoaded", { id: caseId });
  } catch (error) {
    status.textContent = t(copy, "scratch.caseLoadFailed", { error: error.message || error });
  }
}

function populateFilters() {
  const dimensions = new Set();
  const tags = new Set();
  for (const item of state.catalog) {
    if (item.dimension) dimensions.add(item.dimension);
    for (const tag of item.tags || []) tags.add(tag);
  }
  const dimensionSelect = $("filter-dimension");
  for (const value of [...dimensions].sort()) {
    const option = el("option", "", value);
    option.value = value;
    dimensionSelect.append(option);
  }
  const tagSelect = $("filter-tag");
  for (const value of [...tags].sort()) {
    const option = el("option", "", value);
    option.value = value;
    tagSelect.append(option);
  }
}

function filteredCatalog() {
  const filters = state.filters;
  return state.catalog.filter((item) => {
    if (!matchesCaseQuery(filters.query, item.id, item.name)) return false;
    if (filters.dimension && item.dimension !== filters.dimension) return false;
    if (filters.operation && item.operation !== filters.operation) return false;
    if (filters.validate) {
      const marker = item.validate || "unfilled";
      if (marker !== filters.validate) return false;
    }
    if (filters.tag && !(item.tags || []).includes(filters.tag)) return false;
    return true;
  });
}

function renderCatalog() {
  const rows = filteredCatalog();
  $("filter-count").textContent = `${rows.length}/${state.catalog.length}`;
  const list = $("catalog-list");
  clear(list);
  if (!rows.length) {
    list.append(el("p", "status-line", t(copy, "catalog.empty")));
    updateSelectionSummary();
    return;
  }
  for (const item of rows) {
    const row = el("label", `catalog-item${state.selected.has(item.id) ? " selected" : ""}`);
    const check = document.createElement("input");
    check.type = "checkbox";
    check.checked = state.selected.has(item.id);
    check.addEventListener("change", () => {
      if (check.checked) state.selected.add(item.id);
      else state.selected.delete(item.id);
      renderCatalog();
    });
    const body = el("span", "catalog-body");
    body.append(
      el("span", "catalog-title", `${String(item.id).padStart(2, "0")} ${item.name}`),
      el(
        "span",
        "catalog-meta",
        `${item.operation} · ${localizeValidateLabel(copy, item.validateLabel || "") || t(copy, "validate.unfilled")}`,
      ),
    );
    const tags = el("span", "catalog-tags");
    for (const tag of item.tags || []) tags.append(el("span", "pill", tag));
    body.append(tags);
    const detail = el("button", "catalog-detail", t(copy, "action.detail"));
    detail.type = "button";
    detail.title = t(copy, "catalog.detailTitle");
    detail.addEventListener("click", (event) => {
      // The row is a <label>; prevent the click from toggling the selection checkbox.
      event.preventDefault();
      event.stopPropagation();
      openCasePreview(item);
    });
    row.append(check, body, detail);
    list.append(row);
  }
  updateSelectionSummary();
}

function updateSelectionSummary() {
  const count = state.selected.size;
  $("selection-summary").textContent = count
    ? t(copy, "toast.selected", { count })
    : t(copy, "summary.notSelected");
}

/* ------------------------------------------------------------------- batch */

async function startBatch() {
  const caseIds = [...state.selected];
  if (!caseIds.length) {
    showToast(t(copy, "toast.selectFirst"), "error");
    return;
  }
  const protocols = [];
  if ($("protocol-a2at").checked) protocols.push("a2a-t");
  if ($("protocol-a2a").checked) protocols.push("a2a");
  if (!protocols.length) {
    showToast(t(copy, "toast.selectProtocol"), "error");
    return;
  }
  const rounds = Number($("config-rounds").value || 1);
  const runs = caseIds.length * protocols.length * rounds;
  const runLabel =
    rounds > 1
      ? t(copy, "confirm.runItemsRounds", { runs, rounds })
      : t(copy, "confirm.runItems", { runs });
  if (state.meta?.emsEnabled && !window.confirm(t(copy, "confirm.emsBatch", { runLabel }))) {
    return;
  }
  $("start-button").disabled = true;
  try {
    const created = await postJson("/api/tester/batches", {
      caseIds,
      protocols,
      stopAfter: $("config-stop-after").value,
      timeoutSeconds: $("config-timeout").value === "" ? null : Number($("config-timeout").value),
      workingTimeoutSeconds:
        $("config-working-timeout").value === "" ? null : Number($("config-working-timeout").value),
      keepTasks: $("config-keep-tasks").checked,
      concurrency: Number($("config-concurrency").value || 1),
      rounds,
    });
    adoptBatch(
      await postJson(`/api/tester/batches/${encodeURIComponent(created.batchId)}/start`, {}),
    );
    renderResults();
    startPolling();
  } catch (error) {
    showToast(t(copy, "toast.startFailed", { error: error.message || error }), "error");
  } finally {
    $("start-button").disabled = false;
  }
}

async function startScratch() {
  const userInput = $("scratch-input").value.trim();
  if (!userInput) {
    $("scratch-status").textContent = t(copy, "scratch.needInput");
    return;
  }
  if (state.meta?.emsEnabled && !window.confirm(t(copy, "confirm.emsScratch"))) {
    return;
  }
  $("scratch-status").textContent = t(copy, "scratch.starting");
  try {
    const created = await postJson("/api/tester/scratch", {
      userInput,
      clientConditions: $("scratch-conditions").value.trim(),
      protocol: $("scratch-protocol").value,
      stopAfter: $("scratch-stop-after").value,
      timeoutSeconds: Number($("scratch-timeout").value) || 300,
      keepTasks: $("config-keep-tasks").checked,
    });
    adoptBatch(
      await postJson(`/api/tester/batches/${encodeURIComponent(created.batchId)}/start`, {}),
    );
    $("scratch-status").textContent = t(copy, "scratch.started");
    switchTab("catalog");
    renderResults();
    startPolling();
  } catch (error) {
    $("scratch-status").textContent = t(copy, "toast.startFailed", { error: error.message || error });
  }
}

// The poll is a read of the whole batch snapshot; comparing it with the last paint keeps the
// one-second cadence without rebuilding the table while nothing changed. A rebuild between the
// operator's mousedown and mouseup replaces the button node and silently drops the click.
function batchRenderSignature(batch) {
  return batch ? JSON.stringify(batch) : "";
}

// A background tab has nothing to repaint; polling it only burns requests and access log lines.
function batchPollSkipped(doc = document) {
  return doc.hidden === true;
}

// A rerun/retry releases the previous run before it answers (up to the release timeouts), so the
// clicked button acknowledges the request immediately instead of looking dead.
function markButtonBusy(button, label) {
  if (!button) return;
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  if (label !== undefined) button.textContent = label;
}

// Whether one row's rerun button is disabled. The pending flag must come from the batch state:
// a poll re-render replaces the button while the request is still in flight.
function rerunDisabled(item, { queued = false, pending = false, batchRunning = false } = {}) {
  return (
    pending ||
    queued ||
    item.status === "running" ||
    (item.status === "pending" && batchRunning)
  );
}

function adoptBatch(payload) {
  state.batch = payload;
  state.batchSignature = batchRenderSignature(payload);
  return payload;
}

function startPolling() {
  if (state.polling !== null) return;
  state.polling = window.setInterval(refreshBatch, 1000);
}

function stopPolling() {
  if (state.polling === null) return;
  window.clearInterval(state.polling);
  state.polling = null;
}

async function refreshBatch() {
  if (!state.batch?.batchId || batchPollSkipped()) return;
  try {
    const payload = await getJson(`/api/tester/batches/${encodeURIComponent(state.batch.batchId)}`);
    const changed = batchRenderSignature(payload) !== state.batchSignature;
    adoptBatch(payload);
    if (changed) renderResults();
    refreshOpenDrawer();
    if (payload.status !== "running") {
      stopPolling();
      void loadHistory();
    }
  } catch (error) {
    stopPolling();
    showToast(t(copy, "toast.refreshFailed", { error: error.message || error }), "error");
  }
}

async function openBatch(batchId) {
  if (!batchId) return;
  stopPolling();
  try {
    adoptBatch(await getJson(`/api/tester/batches/${encodeURIComponent(batchId)}`));
    renderResults();
    if (state.batch.status === "running") startPolling();
  } catch (error) {
    showToast(t(copy, "toast.loadBatchFailed", { error: error.message || error }), "error");
  }
}

async function cancelBatch() {
  if (!state.batch?.batchId) return;
  try {
    await postJson(`/api/tester/batches/${encodeURIComponent(state.batch.batchId)}/cancel`, {});
    await refreshBatch();
  } catch (error) {
    showToast(t(copy, "toast.cancelFailed", { error: error.message || error }), "error");
  }
}

async function retryBatch(button) {
  if (!state.batch?.batchId || state.pendingRetry) return;
  state.pendingRetry = true;
  markButtonBusy(button, t(copy, "action.retryQueueing"));
  // The server releases every failed item before it answers; keep the busy state on screen even
  // if a poll re-renders the toolbar.
  renderResults();
  try {
    const created = await postJson(`/api/tester/batches/${encodeURIComponent(state.batch.batchId)}/retry`, {});
    adoptBatch(
      await postJson(`/api/tester/batches/${encodeURIComponent(created.batchId)}/start`, {}),
    );
    renderResults();
    startPolling();
  } catch (error) {
    showToast(t(copy, "toast.retryFailed", { error: error.message || error }), "error");
  } finally {
    state.pendingRetry = false;
    if (button) button.removeAttribute("aria-busy");
    renderResults();
  }
}

async function cancelItem(index) {
  if (!state.batch?.batchId) return;
  try {
    await postJson(
      `/api/tester/batches/${encodeURIComponent(state.batch.batchId)}/items/${index}/cancel`,
      {},
    );
    await refreshBatch();
  } catch (error) {
    showToast(t(copy, "toast.cancelFailed", { error: error.message || error }), "error");
  }
}

async function rerunItem(index, button) {
  if (!state.batch?.batchId || state.pendingRerun.has(index)) return;
  state.pendingRerun.add(index);
  markButtonBusy(button, t(copy, "action.rerunQueueing"));
  renderResults();
  try {
    adoptBatch(
      await postJson(
        `/api/tester/batches/${encodeURIComponent(state.batch.batchId)}/items/${index}/rerun`,
        {},
      ),
    );
    renderResults();
    startPolling();
  } catch (error) {
    showToast(t(copy, "toast.retryFailed", { error: error.message || error }), "error");
  } finally {
    state.pendingRerun.delete(index);
    renderResults();
  }
}

function elapsedSeconds(startedAt) {
  return Math.max(1, Math.round((Date.now() - startedAt) / 1000));
}

async function exportBatch(format) {
  if (!state.batch?.batchId || state.exporting) return;
  const batchId = state.batch.batchId;
  const button = $(`export-${format}`);
  const originalLabel = button.textContent;
  const startedAt = Date.now();
  // The XLSX report fetches Langfuse metrics per run, so a click can stay silent for seconds.
  // Keep both buttons disabled and a live toast on screen until the download is handed over.
  state.exporting = true;
  $("export-json").disabled = true;
  $("export-xlsx").disabled = true;
  button.textContent = t(copy, "export.running");
  button.setAttribute("aria-busy", "true");
  const describe = () =>
    t(copy, "export.generating", {
      format: format.toUpperCase(),
      seconds: elapsedSeconds(startedAt),
    });
  showToast(describe(), "waiting", 0);
  const ticker = window.setInterval(() => showToast(describe(), "waiting", 0), 1000);
  try {
    const response = await fetch(`/api/tester/batches/${encodeURIComponent(batchId)}/export.${format}`);
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      throw new Error(payload.error || response.statusText);
    }
    const blob = await response.blob();
    downloadBlob(blob, response.headers.get("content-disposition"), `tester-report-${batchId}.${format}`);
    showToast(t(copy, "export.done", { seconds: elapsedSeconds(startedAt) }), "success", 2000);
  } catch (error) {
    showToast(t(copy, "export.failed", { error: error.message || error }), "error", 8000);
  } finally {
    window.clearInterval(ticker);
    state.exporting = false;
    button.textContent = originalLabel;
    button.removeAttribute("aria-busy");
    const enabled = Boolean(state.batch);
    $("export-json").disabled = !enabled;
    $("export-xlsx").disabled = !enabled;
  }
}

function downloadBlob(blob, disposition, fallbackName) {
  const match = /filename="?([^";]+)"?/i.exec(disposition || "");
  const objectUrl = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = objectUrl;
  anchor.download = match ? match[1] : fallbackName;
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
}

async function loadHistory() {
  try {
    const payload = await getJson("/api/tester/batches?limit=20");
    state.history = Array.isArray(payload.batches) ? payload.batches : [];
  } catch {
    state.history = [];
  }
  const wrap = $("history-wrap");
  const select = $("history-select");
  clear(select);
  wrap.hidden = state.history.length === 0;
  for (const batch of state.history) {
    const transport = batch.transport ? ` · ${batch.transport}` : "";
    const keep = batch.keepTasks ? t(copy, "history.keepTasks") : "";
    const concurrency = batch.concurrency > 1 ? t(copy, "history.concurrency", { count: batch.concurrency }) : "";
    const rounds = batch.rounds > 1 ? t(copy, "history.rounds", { count: batch.rounds }) : "";
    const option = el("option", "", `${batch.stopAfter || "final"}${transport}${keep}${concurrency}${rounds} · ${statusLabel(batch.status)} · ${batch.createdAt || ""}`);
    option.value = batch.batchId;
    select.append(option);
  }
  if (state.batch?.batchId) select.value = state.batch.batchId;
}

/* ----------------------------------------------------------------- results */

function stageChips(item, stopAfter) {
  const wrap = el("span", "stage-chips");
  const limit = STAGE_ORDER.indexOf(stopAfter || "final");
  const pure = item.protocol === "a2a";
  const baseline = item.baseline && typeof item.baseline === "object" ? item.baseline : null;
  if (baseline) {
    const status =
      baseline.status === "accepted"
        ? "passed"
        : baseline.status === "running"
          ? "waiting"
          : baseline.status === "failed"
            ? "failed"
            : baseline.status === "cancelled"
              ? "skipped"
              : "pending";
    const chip = el("span", `stage-chip ${status}`, t(copy, "stageChip.baseline"));
    chip.title = t(copy, "stageChip.baselineTitle", {
      status: baseline.status || "",
      state: baseline.state ? ` · ${baseline.state}` : "",
      error: baseline.error ? ` · ${baseline.error}` : "",
    });
    wrap.append(chip);
  }
  const interception = item.interception;
  if (interception?.stages) {
    const validate = interception.stages.validate;
    const status = validate?.status || "recorded";
    // The interception pre-check is the blocked original request, which is separate from the
    // interception stage of the request the run dispatches.
    const chip = el("span", `stage-chip ${status}`, t(copy, "stageChip.interception"));
    const slotText = slotErrorText(slotErrorsOf(validate));
    chip.title = t(copy, "stageChip.interceptionTitle", {
      status: statusLabel(status),
      message: validate?.message ? ` · ${validate.message}` : "",
      slots: slotText ? ` · ${slotText}` : "",
    });
    wrap.append(chip);
  }
  const settled = !["pending", "running", "draft"].includes(String(item.status || ""));
  for (const stage of STAGE_ORDER) {
    if (pure && SDK_STAGES.has(stage)) continue;
    if (limit >= 0 && STAGE_ORDER.indexOf(stage) > limit) continue;
    const result = item.stages?.[stage];
    // Every A2A-T item generates a Task-T and records the local gate evidence (a slot.* block
    // or a passing read-back), so the chip is visible from the start and filled when the evidence
    // exists. A finished item without a stage really skipped it.
    const status = result?.status || (settled ? "skipped" : "pending");
    const chip = el("span", `stage-chip ${status}`, `${STAGE_LABELS[stage] || stage}`);
    chip.title = t(copy, "stageChip.stageTitle", {
      stage,
      status: statusLabel(status),
      message: result?.message ? ` · ${result.message}` : "",
    });
    wrap.append(chip);
  }
  return wrap;
}

function durationText(ms) {
  if (typeof ms !== "number" || !Number.isFinite(ms)) return "—";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${(ms / 1000).toFixed(1)} s`;
}

function tokenText(tokens) {
  if (!tokens || tokens.available !== true) return "—";
  const total = typeof tokens.total === "number" ? tokens.total.toLocaleString() : "—";
  return `${total}`;
}

function acceptedNote(item) {
  const accepted = item.stages?.accepted;
  if (!accepted || accepted.status !== "passed") return "";
  const actual = accepted.actual && typeof accepted.actual === "object" ? accepted.actual : {};
  const state = typeof actual.state === "string" && actual.state ? actual.state : "TASK_STATE_SUBMITTED";
  const recorded =
    item.serverIntent && typeof item.serverIntent === "object"
      ? t(copy, "result.serverIntentRecorded")
      : "";
  return t(copy, "result.received", { state, recorded });
}

//: Badge text of the structural comparison of the final structured intent.
const INTENT_STRUCTURE_LABELS = {
  same: "result.intentStructureSame",
  semanticOnly: "result.intentStructureSemanticOnly",
  different: "result.intentStructureDifferent",
};

function intentStructureBadge(structure) {
  if (!structure || structure.semantic === "unavailable") return null;
  if (structure.semantic !== "same") {
    return badge("failed", t(copy, INTENT_STRUCTURE_LABELS.different));
  }
  if (structure.structure === "same") {
    return badge("passed", t(copy, INTENT_STRUCTURE_LABELS.same));
  }
  return badge("waiting", t(copy, INTENT_STRUCTURE_LABELS.semanticOnly));
}

function intentStructureCell(item) {
  const node = intentStructureBadge(item.intentStructure);
  if (!node) return el("td", "metric", "—");
  node.title = t(copy, "result.intentStructureHint");
  const cell = el("td", "");
  cell.append(node);
  return cell;
}

function appendIntentStructureBlock(body, item) {
  const structure = item.intentStructure;
  const node = intentStructureBadge(structure);
  if (!node) return;
  const block = el("section", "diff-block");
  const head = el("div", "diff-head");
  head.append(el("strong", "", t(copy, "result.intentStructure")), node);
  block.append(head);
  const diffs = Array.isArray(structure.diffs) ? structure.diffs : [];
  if (!diffs.length) {
    block.append(el("p", "summary", t(copy, "result.intentStructureSameSummary")));
    body.append(block);
    return;
  }
  const table = el("table", "grid diff-table");
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  for (const title of [
    t(copy, "table.field"),
    t(copy, "table.kind"),
    t(copy, "table.expected"),
    t(copy, "table.actual"),
  ]) {
    headRow.append(el("th", "", title));
  }
  thead.append(headRow);
  const tbody = document.createElement("tbody");
  for (const diff of diffs) {
    const row = document.createElement("tr");
    row.append(
      el("td", "mono", diff.path || ""),
      el("td", "", diff.kind || ""),
      el("td", "mono", String(diff.expected ?? "")),
      el("td", "mono", String(diff.actual ?? "")),
    );
    tbody.append(row);
  }
  table.append(thead, tbody);
  block.append(table);
  body.append(block);
}

function resultText(item) {
  if (item.error) return item.error;
  const blocked = Object.entries(item.interception?.stages || {}).map(([stage, value]) => [
    t(copy, "result.interceptionPrefix", { stage: STAGE_LABELS[stage] || stage }),
    value,
  ]);
  const all = [...Object.entries(item.stages || {}), ...blocked];
  const failed = all.filter(([, stage]) => stage.status === "failed");
  const separator = t(copy, "listSeparator");
  if (failed.length) {
    const text = failed
      .map(([stage, value]) =>
        t(copy, "result.stageMessage", {
          stage,
          message: value.message || t(copy, "result.mismatch"),
        }),
      )
      .join(separator);
    // A red row often still received the submission payload; show that next to the failure so the
    // row is not read as "nothing came back".
    const note = acceptedNote(item);
    return note ? `${text}${separator}${note}` : text;
  }
  const waiting = Object.entries(item.stages || {}).filter(([, stage]) => stage.status === "waiting");
  if (waiting.length) {
    return waiting
      .map(([stage, value]) =>
        t(copy, "result.stageMessage", {
          stage,
          message: value.message || t(copy, "status.waiting"),
        }),
      )
      .join(separator);
  }
  const recorded = Object.entries(item.stages || {}).filter(([, stage]) => stage.status === "recorded");
  if (recorded.length) return t(copy, "result.stagesRecorded", { count: recorded.length });
  return item.status === "passed" ? t(copy, "result.allPassed") : "";
}

function populateRoundFilter(rounds) {
  const select = $("round-filter");
  const signature = `${state.batch?.batchId || ""}:${rounds}`;
  if (select.dataset.signature === signature) {
    select.value = state.roundFilter;
    return;
  }
  select.dataset.signature = signature;
  // A different batch starts on "all rounds"; the previous selection would hide rows.
  state.roundFilter = "";
  clear(select);
  const all = el("option", "", t(copy, "round.all"));
  all.value = "";
  select.append(all);
  for (let index = 1; index <= rounds; index += 1) {
    const option = el("option", "", t(copy, "round.label", { round: index }));
    option.value = String(index);
    select.append(option);
  }
  select.value = state.roundFilter;
}

function roundSummaryNote(batch) {
  const parts = [];
  for (const entry of batch.roundSummaries || []) {
    const summary = entry.summary || {};
    parts.push(
      t(copy, "round.summary", {
        round: entry.round,
        passed: summary.passed || 0,
        total: summary.total || 0,
      }),
    );
  }
  const cross = batch.crossRound || {};
  if (cross.total) {
    parts.push(t(copy, "round.stable", { stable: cross.stable || 0, total: cross.total }));
  }
  return parts.length ? ` · ${parts.join(" · ")}` : "";
}

function renderResults() {
  const batch = state.batch;
  const body = $("results-body");
  clear(body);
  if (!batch) {
    $("empty-state").hidden = false;
    $("empty-state").textContent = t(copy, "empty.noBatch");
    $("result-summary").textContent = "";
    $("language-note").hidden = true;
    $("round-head").hidden = true;
    $("round-filter-wrap").hidden = true;
    state.roundFilter = "";
    $("start-button").hidden = false;
    $("cancel-button").hidden = true;
    $("retry-button").hidden = true;
    $("export-json").disabled = true;
    $("export-xlsx").disabled = true;
    $("progress").hidden = true;
    return;
  }
  const items = Array.isArray(batch.items) ? batch.items : [];
  const rounds = Number(batch.rounds || 1);
  const multi = rounds > 1;
  const batchLanguage = batch.language || "zh-CN";
  const languageNote = $("language-note");
  if (batchLanguage !== language) {
    languageNote.hidden = false;
    languageNote.textContent = t(copy, "batch.languageNote", {
      language: t(copy, batchLanguage === "zh-CN" ? "language.zh" : "language.en"),
    });
  } else {
    languageNote.hidden = true;
  }
  $("round-head").hidden = !multi;
  $("round-filter-wrap").hidden = !multi;
  if (multi) populateRoundFilter(rounds);
  else state.roundFilter = "";
  const visible = multi && state.roundFilter
    ? items
        .map((item, index) => [item, index])
        .filter(([item]) => String(item.round || 1) === state.roundFilter)
    : items.map((item, index) => [item, index]);
  // Reruns queued while the batch still runs; each row stays clickable unless it is in this list.
  const rerunQueue = Array.isArray(batch.rerunQueue) ? batch.rerunQueue : [];
  $("empty-state").hidden = visible.length > 0;
  if (!items.length) $("empty-state").textContent = t(copy, "empty.noItems");
  else if (!visible.length) $("empty-state").textContent = t(copy, "empty.noRoundItems");

  visible.forEach(([item, index]) => {
    const row = document.createElement("tr");
    const queued = rerunQueue.includes(index);
    if (item.status === "running") row.className = "running";
    const number = el("td", "num", index + 1);
    const id = el("td", "", item.caseId === 0 ? "scratch" : String(item.caseId).padStart(2, "0"));
    const name = el("td", "", item.name || "—");
    const protocol = el("td", "", item.protocol === "a2a-t" ? "A2A-T" : "A2A");
    const round = multi ? el("td", "metric", String(item.round || 1)) : null;
    const stages = document.createElement("td");
    stages.append(stageChips(item, batch.stopAfter));
    const status = document.createElement("td");
    status.append(badge(item.status));
    if (queued) status.append(document.createTextNode(" "), badge("waiting", t(copy, "status.queued")));
    const structure = intentStructureCell(item);
    const duration = el("td", "metric", durationText(item.durationMs));
    const tokens = el("td", "metric", tokenText(item.tokens));
    const runs = document.createElement("td");
    runs.className = "run-cell";
    const baseline = item.baseline && typeof item.baseline === "object" ? item.baseline : null;
    if (baseline?.runId) runs.append(runLine(t(copy, "runTag.baseline"), baseline.runId));
    if (item.runId) {
      runs.append(runLine(baseline?.runId ? t(copy, "runTag.modify") : "", item.runId));
    }
    if (!runs.childNodes.length) runs.append(document.createTextNode("—"));
    const result = el("td", "result", resultText(item));
    if (item.langfuseWarning) {
      const warning = el("div", "context-line error", t(copy, "langfuse.exportFailed"));
      warning.title = String(item.langfuseWarning);
      result.append(warning);
    }
    const context = itemContext(item);
    if (context.taskId) {
      const line = el("div", "context-line", `task ${shortId(context.taskId)}`);
      line.title = [
        ["runId", context.runId],
        ["traceId", context.traceId],
        ["taskId", context.taskId],
        ["contextId", context.contextId],
      ]
        .filter(([, value]) => value)
        .map(([key, value]) => `${key}: ${value}`)
        .join("\n");
      result.append(line);
    }
    const actions = document.createElement("td");
    if (item.runId) {
      const wire = el("a", "run-link", "wire");
      wire.href = `/api/runs/${encodeURIComponent(item.runId)}/wire`;
      wire.target = "_blank";
      const trace = el("a", "run-link", "trace");
      trace.href = `/api/runs/${encodeURIComponent(item.runId)}/trace.json`;
      trace.target = "_blank";
      actions.append(wire, document.createTextNode(" · "), trace);
    }
    const detail = el("button", "link-button", t(copy, "action.detail"));
    detail.type = "button";
    detail.addEventListener("click", () => openDrawer(item, index));
    actions.append(document.createTextNode(" · "), detail);
    if (queued) {
      const drop = el("button", "link-button", t(copy, "action.dequeue"));
      drop.type = "button";
      drop.title = t(copy, "action.dequeueTitle");
      drop.addEventListener("click", () => cancelItem(index));
      actions.append(document.createTextNode(" · "), drop);
    } else if (
      batch.status === "running"
      && (item.status === "running" || item.status === "pending")
    ) {
      // One item at a time: the rest of the batch keeps running.
      const cancel = el("button", "link-button", t(copy, "action.cancelItem"));
      cancel.type = "button";
      cancel.title = t(copy, "action.cancelItemTitle");
      cancel.addEventListener("click", () => cancelItem(index));
      actions.append(document.createTextNode(" · "), cancel);
    }
    // A finished row may be rerun while the rest of the batch still runs; a pending or running
    // row would be executed twice, and a queued row is already waiting.
    const rerunPending = state.pendingRerun.has(index);
    const rerun = el(
      "button",
      "link-button",
      t(copy, rerunPending ? "action.rerunQueueing" : "action.rerun"),
    );
    rerun.type = "button";
    rerun.disabled = rerunDisabled(item, {
      queued,
      pending: rerunPending,
      batchRunning: batch.status === "running",
    });
    rerun.addEventListener("click", () => rerunItem(index, rerun));
    actions.append(document.createTextNode(" · "), rerun);
    row.append(
      number, id, name, protocol, ...(round ? [round] : []),
      stages, status, structure, duration, tokens, runs, result, actions,
    );
    body.append(row);
  });

  const summary = batch.summary || {};
  const concurrencyNote =
    batch.concurrency > 1 ? t(copy, "history.concurrency", { count: batch.concurrency }) : "";
  const queuedNote = rerunQueue.length
    ? t(copy, "summary.queuedRerun", { count: rerunQueue.length })
    : "";
  const roundNote = multi ? roundSummaryNote(batch) : "";
  $("result-summary").textContent = t(copy, "summary.results", {
    total: summary.total || 0,
    passed: summary.passed || 0,
    partial: summary.partial || 0,
    failed: summary.failed || 0,
    error: summary.error || 0,
    stageRecorded: summary.stageRecorded || 0,
    concurrency: concurrencyNote,
    queued: queuedNote,
    round: roundNote,
  });
  const running = batch.status === "running";
  const retryable = (summary.failed || 0) + (summary.error || 0) + (summary.cancelled || 0) > 0;
  $("start-button").hidden = running;
  $("start-button").disabled = running;
  $("cancel-button").hidden = !running;
  $("retry-button").hidden = running || !retryable;
  $("retry-button").disabled = state.pendingRetry;
  $("retry-button").textContent = t(
    copy,
    state.pendingRetry ? "action.retryQueueing" : "action.retryFailed",
  );
  $("export-json").disabled = state.exporting;
  $("export-xlsx").disabled = state.exporting;
  $("progress").hidden = !running && batch.status !== "finished" && batch.status !== "cancelled";
  const total = summary.total || 0;
  const done =
    (summary.passed || 0) + (summary.partial || 0) + (summary.failed || 0) + (summary.error || 0) + (summary.cancelled || 0);
  $("progress-bar").style.width = `${total ? Math.min(100, Math.round((done / total) * 100)) : 0}%`;
  const roundPrefix = multi
    ? t(copy, "progress.roundPrefix", { round: batch.currentRound || 1, rounds })
    : "";
  $("progress-text").textContent = running
    ? t(copy, "progress.running", {
        prefix: roundPrefix,
        done,
        total,
        running: summary.running || 0,
      })
    : t(copy, "progress.done", { prefix: roundPrefix, done, total });
  if (running) startPolling();
}

/* ------------------------------------------------------------------ drawer */

function textBlock(value) {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "string") return value;
  return JSON.stringify(value, null, 2);
}

function itemContext(item) {
  const stages = item.stages || {};
  const observations = [stages.working?.actual, stages.accepted?.actual, stages.send?.actual].filter(
    (value) => value && typeof value === "object",
  );
  const observation = observations.find((value) => value.taskId) || observations[0] || {};
  return {
    runId: item.runId || "",
    traceId: item.traceId || "",
    taskId: observation.taskId || "",
    contextId: observation.contextId || "",
    baseline: item.baseline && typeof item.baseline === "object" ? item.baseline : null,
  };
}

function shortId(value) {
  const text = String(value || "");
  return text.length > 12 ? `${text.slice(0, 12)}…` : text;
}

function runLink(runId, label) {
  const link = el("a", "run-link", label);
  link.href = `/api/runs/${encodeURIComponent(runId)}/wire`;
  link.target = "_blank";
  link.title = `wire ${runId}`;
  return link;
}

function runLine(tag, runId) {
  const line = el("div", "run-line");
  if (tag) line.append(el("span", "run-tag", tag));
  line.append(runLink(runId, shortId(runId)));
  const page = el("a", "run-link", t(copy, "drawer.openPageShort"));
  page.href = `/runs/${encodeURIComponent(runId)}`;
  page.target = "_blank";
  page.rel = "noopener noreferrer";
  line.append(document.createTextNode(" · "), page);
  return line;
}

function contextTable(rows) {
  const table = el("table", "grid kv-table");
  const tbody = document.createElement("tbody");
  for (const row of rows) {
    const cell = el("td", "mono pre", textBlock(row.value === undefined ? "" : row.value));
    if (row.runId) {
      const wire = el("a", "run-link", "wire");
      wire.href = `/api/runs/${encodeURIComponent(row.runId)}/wire`;
      wire.target = "_blank";
      const trace = el("a", "run-link", "trace");
      trace.href = `/api/runs/${encodeURIComponent(row.runId)}/trace.json`;
      trace.target = "_blank";
      cell.append(document.createTextNode(" "), wire, document.createTextNode(" · "), trace);
    }
    const tr = document.createElement("tr");
    tr.append(el("td", "mono", row.label), cell);
    tbody.append(tr);
  }
  table.append(tbody);
  return table;
}

function appendContextBlock(body, item) {
  const context = itemContext(item);
  const block = el("section", "diff-block");
  block.append(el("strong", "", t(copy, "drawer.runContext")));
  block.append(
    contextTable([
      { label: "runId", value: context.runId, runId: context.runId },
      { label: "traceId", value: context.traceId },
      // What this run actually dispatched: for an intercepted case that is the follow-up text,
      // not the original request the interception recorded.
      { label: "userRequest", value: item.refs?.userInput || "" },
      {
        label: item.protocol === "a2a" ? t(copy, "drawer.taskIdOuter") : "taskId",
        value: context.taskId,
      },
      { label: "contextId", value: context.contextId },
    ]),
  );
  body.append(block);
}

function appendServerReplyBlock(body, item) {
  const accepted = item.stages?.accepted;
  const actual = accepted?.actual && typeof accepted.actual === "object" ? accepted.actual : {};
  const serverIntent = item.serverIntent && typeof item.serverIntent === "object" ? item.serverIntent : null;
  const rows = [];
  if (actual.state) rows.push({ label: "state", value: actual.state });
  if (serverIntent) {
    for (const key of ["Operation type", "Energy saving region"]) {
      if (serverIntent[key] !== undefined && serverIntent[key] !== "") {
        rows.push({ label: key, value: serverIntent[key] });
      }
    }
  }
  if (actual.taskId) rows.push({ label: "taskId", value: actual.taskId });
  if (actual.contextId) rows.push({ label: "contextId", value: actual.contextId });
  if (!rows.length) return;
  const block = el("section", "diff-block");
  const head = el("div", "diff-head");
  head.append(el("strong", "", t(copy, "drawer.serverReply")));
  if (Array.isArray(item.answer?.exchanges) && item.answer.exchanges.length) {
    head.append(el("span", "summary", t(copy, "drawer.fullRecordInExchanges")));
  }
  block.append(head, contextTable(rows));
  body.append(block);
}

function appendBaselineBlock(body, item) {
  const baseline = item.baseline;
  if (!baseline || typeof baseline !== "object") return;
  const status = String(baseline.status || "");
  const label =
    status === "running"
      ? t(copy, "baseline.creating")
      : status === "accepted"
        ? t(copy, "baseline.accepted")
        : status === "failed"
          ? t(copy, "baseline.failed")
          : t(copy, "baseline.recorded");
  const block = el("section", "diff-block");
  const head = el("div", "diff-head");
  head.append(
    el("strong", "", t(copy, "baseline.title")),
    badge(status, label),
    el("span", "summary", baseline.state || (status === "running" ? t(copy, "baseline.waitingAccepted") : "")),
  );
  block.append(head);
  if (baseline.error) block.append(el("p", "summary error", String(baseline.error)));
  block.append(
    contextTable([
      { label: "runId", value: baseline.runId, runId: baseline.runId },
      { label: "taskId", value: baseline.taskId },
      { label: "contextId", value: baseline.contextId },
    ]),
  );
  if (baseline.request) block.append(el("pre", "mono case-pre", textBlock(baseline.request)));
  body.append(block);
}

//: Per-slot validation errors the SDK returned for a blocked Task-T. They are evidence, not a
//: comparison: the case only asks whether the request was blocked.
function slotErrorsOf(result) {
  const detail = result && typeof result.detail === "object" ? result.detail : null;
  return detail && Array.isArray(detail.slotErrors) ? detail.slotErrors : [];
}

function slotErrorText(errors) {
  return errors
    .map((error) => `${error.slotName || "?"}: ${error.code || ""}`.trim())
    .join(" · ");
}

function appendSlotErrorTable(block, errors) {
  const head = el("div", "diff-head");
  head.append(
    el("strong", "", "slot_error"),
    el("span", "summary", t(copy, "slotError.count", { count: errors.length })),
  );
  block.append(head);
  const table = el("table", "grid diff-table intent-diff-table");
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  for (const title of [
    t(copy, "slotError.slot"),
    t(copy, "slotError.code"),
    t(copy, "slotError.description"),
  ]) {
    headRow.append(el("th", "", title));
  }
  thead.append(headRow);
  const tbody = document.createElement("tbody");
  for (const error of errors) {
    const row = document.createElement("tr");
    row.append(
      el("td", "mono", error.slotName || ""),
      el("td", "mono", error.code || ""),
      el("td", "", error.message || ""),
    );
    tbody.append(row);
  }
  table.append(thead, tbody);
  block.append(table);
}

function appendStageBlock(body, label, result, skipDetails = false) {
  const block = el("section", "diff-block");
  const head = el("div", "diff-head");
  head.append(el("strong", "", label), badge(result.status), el("span", "summary", result.message || ""));
  block.append(head);
  if (!skipDetails && (result.expected !== undefined || result.actual !== undefined)) {
    const summary = el("div", "diff-summary");
    summary.append(
      el("div", "", t(copy, "stage.expected", { value: textBlock(result.expected) })),
      el("div", "", t(copy, "stage.actual", { value: textBlock(result.actual) })),
    );
    block.append(summary);
  }
  const diffs = Array.isArray(result.diffs) ? result.diffs : [];
  if (!skipDetails && diffs.length) {
    const table = el("table", "grid diff-table");
    const thead = document.createElement("thead");
    const headRow = document.createElement("tr");
    for (const title of [
      t(copy, "table.field"),
      t(copy, "table.expected"),
      t(copy, "table.actual"),
      t(copy, "table.description"),
    ]) {
      headRow.append(el("th", "", title));
    }
    thead.append(headRow);
    const tbody = document.createElement("tbody");
    for (const diff of diffs) {
      const row = document.createElement("tr");
      row.append(
        el("td", "mono", diff.path || ""),
        el("td", "mono pre", textBlock(diff.expected)),
        el("td", "mono pre", textBlock(diff.actual)),
        el("td", "", diff.reason || ""),
      );
      tbody.append(row);
    }
    table.append(thead, tbody);
    block.append(table);
  }
  const slotErrors = slotErrorsOf(result);
  if (slotErrors.length) {
    appendSlotErrorTable(block, slotErrors);
  } else if (result.detail?.verdict === "blocked") {
    // No per-slot detail came back; the verdict still has to read as an intentional block.
    const rawCode = result.detail.code;
    const code = rawCode ? `${copy.lang === "en-US" ? " (" : "（"}${rawCode}${copy.lang === "en-US" ? ")" : "）"}` : "";
    block.append(el("p", "summary", t(copy, "stage.blockedNoDetail", { code })));
  }
  body.append(block);
}

const INTENT_ROW_LABELS = compareLabels(copy);

//: Statuses that count as a difference in a comparison summary. ``recorded`` rows are fixed
//: template prose (or evidence only), so they are shown but never counted.
const COMPARE_ROW_DIFFERENCES = new Set(["changed", "missing", "added"]);

function appendCompareTable(body, title, unit, rows) {
  // Rows carrying a verdict are compared twice: the status is the verbatim reading (whitespace and
  // line breaks ignored) and the verdict is the semantic one the pass/fail decision uses. They get
  // their own columns so a normalized-away difference is still visible.
  const hasVerdict = rows.some((row) => row.verdict);
  const differs = (value) => COMPARE_ROW_DIFFERENCES.has(String(value || "same"));
  const literalDiff = rows.filter((row) => differs(row.status)).length;
  const semanticDiff = rows.filter((row) => differs(hasVerdict ? row.verdict : row.status)).length;
  const summary = hasVerdict
    ? t(copy, "compare.verdictSummary", { literal: literalDiff, semantic: semanticDiff })
    : literalDiff
      ? t(copy, "compare.diffCount", { count: literalDiff, unit })
      : t(copy, "compare.allSame", { unit });
  const block = el("section", "diff-block");
  const head = el("div", "diff-head");
  head.append(el("strong", "", title), el("span", "summary", summary));
  block.append(head);
  const table = el("table", "grid diff-table intent-diff-table");
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  const columns = [
    unit,
    t(copy, "table.expected"),
    t(copy, "table.actual"),
    hasVerdict ? t(copy, "compare.literal") : t(copy, "table.status"),
  ];
  if (hasVerdict) columns.push(t(copy, "compare.semantic"));
  columns.push(t(copy, "table.description"));
  for (const column of columns) headRow.append(el("th", "", column));
  thead.append(headRow);
  const tbody = document.createElement("tbody");
  for (const row of rows) {
    const status = String(row.status || "same");
    const tr = el("tr", `intent-${status}`);
    tr.append(
      el("td", "mono", row.path || ""),
      el("td", "mono pre", textBlock(row.expected)),
      el("td", "mono pre", textBlock(row.actual)),
      el("td", "", INTENT_ROW_LABELS[status] || status),
    );
    if (hasVerdict) {
      const verdict = String(row.verdict || status);
      tr.append(el("td", "", INTENT_ROW_LABELS[verdict] || verdict));
    }
    tr.append(el("td", "", row.reason || ""));
    tbody.append(tr);
  }
  table.append(thead, tbody);
  block.append(table);
  body.append(block);
}

//: Sections of a ``task_t`` stage, empty for any other stage: the server payload only carries
//: them when both the expected and the generated Task-T are present.
function stageSections(stage, result) {
  return stage === "task_t" && Array.isArray(result?.sections) ? result.sections : [];
}

//: Append one stage, replacing the whole-prompt expect/actual blobs with the per-section table
//: when the stage carries sections.
function appendStageWithComparison(body, label, stage, result, intentRows) {
  const hasIntentTable = stage === "intent" && Array.isArray(intentRows) && intentRows.length > 0;
  const sections = stageSections(stage, result);
  appendStageBlock(body, label, result, hasIntentTable || sections.length > 0);
  if (hasIntentTable) {
    appendCompareTable(body, t(copy, "compare.intentTitle"), t(copy, "unit.field"), intentRows);
  }
  if (sections.length) {
    appendCompareTable(body, t(copy, "compare.taskTTitle"), t(copy, "unit.section"), sections);
  }
  return hasIntentTable;
}

function renderResultTab(item, body) {
  if (item.langfuseWarning) {
    const block = el("section", "diff-block");
    block.append(el("strong", "", t(copy, "langfuse.exportFailed")));
    block.append(el("p", "status-line error", String(item.langfuseWarning)));
    body.append(block);
  }
  appendBaselineBlock(body, item);
  appendContextBlock(body, item);
  appendServerReplyBlock(body, item);
  appendIntentStructureBlock(body, item);
  const stages = item.stages || {};
  if (!Object.keys(stages).length) {
    body.append(el("p", "status-line", t(copy, "result.noStages")));
  }
  const interception = item.interception;
  if (interception?.stages) {
    const block = el("section", "diff-block");
    block.append(el("strong", "", t(copy, "result.interceptionTitle")));
    block.append(
      el("p", "summary", t(copy, "result.followup", { value: interception.followupInput || "—" })),
    );
    block.append(el("pre", "mono pre", interception.input || "—"));
    body.append(block);
    for (const stage of STAGE_ORDER) {
      // An intercepted request is judged only on whether the block happened: the raw intent of a
      // request that must never be sent is not meaningful, so its block is not rendered.
      if (stage === "intent") continue;
      const result = interception.stages[stage];
      if (!result) continue;
      const label = stage === "validate"
        ? t(copy, "result.interceptionVerdict")
        : t(copy, "result.interceptionPrefix", { stage: STAGE_LABELS[stage] || stage });
      appendStageWithComparison(body, label, stage, result, []);
    }
  }
  const intentRows = Array.isArray(item.intentCompare) ? item.intentCompare : [];
  let intentTableRendered = false;
  for (const stage of STAGE_ORDER) {
    const result = stages[stage];
    if (!result) continue;
    if (appendStageWithComparison(body, STAGE_LABELS[stage] || stage, stage, result, intentRows)) {
      intentTableRendered = true;
    }
  }
  if (!intentTableRendered && intentRows.length) {
    appendCompareTable(body, t(copy, "compare.intentTitle"), t(copy, "unit.field"), intentRows);
  }
  if (!intentRows.length) {
    // No comparable server payload (proxy hop, simulator, or a run that stopped early): keep the
    // raw evidence instead of inventing a comparison.
    if (item.serverIntent && typeof item.serverIntent === "object") {
      body.append(caseSection(t(copy, "result.serverIntent"), item.serverIntent));
    }
    const expectedIntent = item.refs?.expectedIntent;
    if (expectedIntent && typeof expectedIntent === "object") {
      body.append(caseSection(t(copy, "result.expectedIntent"), expectedIntent));
    }
  }
  if (item.intent && typeof item.intent === "object") {
    body.append(caseSection(t(copy, "result.sdkIntent"), item.intent));
  }
  const attempts = Array.isArray(item.attempts) ? item.attempts : [];
  if (attempts.length) {
    const block = el("section", "diff-block");
    block.append(el("strong", "", t(copy, "result.attempts")));
    for (const attempt of attempts) {
      const line = el("div", "attempt-line");
      line.append(el("span", "summary", `${statusLabel(attempt.status)} · ${attempt.finishedAt || ""}`));
      if (attempt.runId) {
        const wire = el("a", "run-link", `wire ${attempt.runId}`);
        wire.href = `/api/runs/${encodeURIComponent(attempt.runId)}/wire`;
        wire.target = "_blank";
        const page = el("a", "run-link", t(copy, "drawer.openPageShort"));
        page.href = `/runs/${encodeURIComponent(attempt.runId)}`;
        page.target = "_blank";
        page.rel = "noopener noreferrer";
        line.append(document.createTextNode(" "), wire, document.createTextNode(" · "), page);
      }
      block.append(line);
    }
    body.append(block);
  }
}

function caseSection(title, value) {
  const block = el("section", "diff-block");
  block.append(el("strong", "", title));
  block.append(el("pre", "mono case-pre", textBlock(value)));
  return block;
}

function renderCaseTab(item, body) {
  if (item.caseId === 0) {
    body.append(caseSection(t(copy, "scratch.title"), item.scratch || ""));
    if (item.clientConditions) {
      body.append(caseSection(t(copy, "scratch.conditionsLabel"), item.clientConditions));
    }
    return;
  }
  const drawer = state.drawer;
  const protocol = drawer.protocol || item.protocol;
  const protocolSwitch = el("div", "protocol-switch");
  for (const value of ["a2a-t", "a2a"]) {
    const button = el(
      "button",
      `tab small${value === protocol ? " active" : ""}`,
      value === "a2a-t" ? "A2A-T" : "A2A",
    );
    button.type = "button";
    button.addEventListener("click", () => {
      state.drawer.protocol = value;
      renderDrawer();
    });
    protocolSwitch.append(button);
  }
  body.append(protocolSwitch);
  if (drawer.loading) {
    body.append(el("p", "status-line", t(copy, "case.loading")));
    return;
  }
  if (drawer.error) {
    body.append(el("p", "status-line error", t(copy, "case.loadFailed", { error: drawer.error })));
    return;
  }
  const doc = drawer.caseDoc;
  if (!doc) {
    body.append(el("p", "status-line", t(copy, "case.empty")));
    return;
  }
  const summary = doc.summary || {};
  const baselineRequest = doc.case?.baseline?.request;
  const followup = doc.case?.blocked_followup;
  const meta = el("div", "case-meta");
  meta.append(
    el("span", "pill", summary.dimension || t(copy, "case.ungrouped")),
    el("span", "pill", summary.operation || ""),
    el("span", "pill", localizeValidateLabel(copy, summary.validateLabel || "")),
    ...(summary.tags || []).map((tag) => el("span", "pill", tag)),
  );
  if (baselineRequest) meta.append(el("span", "pill", t(copy, "case.baselineCreate")));
  if (followup?.input) meta.append(el("span", "pill", t(copy, "case.interceptionFollowup")));
  body.append(meta);
  if (doc.case?.known_issue) {
    body.append(caseSection(t(copy, "case.knownIssue"), doc.case.known_issue));
  }
  if (baselineRequest) {
    const block = el("section", "diff-block");
    block.append(el("strong", "", t(copy, "case.baselineTitle")));
    block.append(el("p", "summary", t(copy, "case.baselineHint")));
    block.append(el("pre", "mono case-pre", textBlock(baselineRequest)));
    const actual = drawer.item?.baseline;
    if (actual?.runId) {
      const line = el("div", "attempt-line");
      line.append(
        el(
          "span",
          "summary",
          t(copy, "case.actualBaseline", {
            state: actual.state || "—",
            error: actual.error ? ` · ${actual.error}` : "",
          }),
        ),
      );
      const wire = el("a", "run-link", `wire ${actual.runId}`);
      wire.href = `/api/runs/${encodeURIComponent(actual.runId)}/wire`;
      wire.target = "_blank";
      line.append(document.createTextNode(" "), wire);
      block.append(line);
    }
    body.append(block);
  }
  body.append(
    caseSection(
      followup?.input ? t(copy, "case.requestWithInterception") : t(copy, "case.request"),
      doc.case?.user_input || "",
    ),
  );
  if (followup?.input) {
    const block = el("section", "diff-block");
    block.append(el("strong", "", t(copy, "case.followupTitle")));
    block.append(el("p", "summary", t(copy, "case.followupHint")));
    block.append(el("pre", "mono case-pre", textBlock(followup.input)));
    body.append(block);
    if (followup.expect) {
      body.append(caseSection(t(copy, "case.followupExpect"), followup.expect));
    }
    if (followup.assert) {
      body.append(caseSection(t(copy, "case.followupAssert"), followup.assert));
    }
  }
  const intent = doc.case?.expect?.intent;
  const expectationScope = followup?.input ? t(copy, "case.followupScope") : "";
  if (intent && typeof intent === "object") {
    const table = el("table", "grid kv-table");
    const tbody = document.createElement("tbody");
    for (const [key, value] of Object.entries(intent)) {
      const row = document.createElement("tr");
      row.append(el("td", "mono", key), el("td", "mono pre", textBlock(value)));
      tbody.append(row);
    }
    table.append(tbody);
    const block = el("section", "diff-block");
    block.append(el("strong", "", t(copy, "case.expectedIntentTitle", { scope: expectationScope })), table);
    body.append(block);
  }
  const protocolBlock = doc.case?.expect?.protocols?.[protocol] || {};
  body.append(
    caseSection(
      t(copy, "case.expectedTaskT", {
        protocol: protocol === "a2a-t" ? "A2A-T" : "A2A",
        scope: expectationScope,
      }),
      protocolBlock.task_t || t(copy, "case.noTaskT"),
    ),
  );
  const negotiation = protocolBlock.negotiation;
  if (negotiation) {
    const block = el("section", "diff-block");
    block.append(el("strong", "", t(copy, "case.negotiationExpected")));
    block.append(
      el(
        "p",
        "summary",
        `expected=${negotiation.expected} · rounds=${negotiation.expected_rounds} · kinds=${(negotiation.kinds || []).join(", ") || "—"}`,
      ),
    );
    (negotiation.rounds || []).forEach((round, index) => {
      block.append(el("div", "summary", t(copy, "round.label", { round: index + 1 })));
      block.append(el("pre", "mono case-pre", textBlock(round)));
    });
    body.append(block);
  }
  body.append(caseSection(t(copy, "case.assertions"), doc.case?.assert || {}));
  body.append(caseSection(t(copy, "case.runner"), doc.case?.runner || {}));
  body.append(caseSection(t(copy, "case.source"), doc.case?.source || {}));
}

async function ensureCaseDoc(item) {
  if (item.caseId === 0 || state.drawer.caseDoc || state.drawer.loading) return;
  state.drawer.loading = true;
  renderDrawer();
  try {
    state.drawer.caseDoc = await getJson(`/api/tester/catalog/${item.caseId}`);
  } catch (error) {
    state.drawer.error = error.message || String(error);
  } finally {
    state.drawer.loading = false;
    renderDrawer();
  }
}

function drawerRuns(item) {
  const runs = [];
  const baseline = item?.baseline && typeof item.baseline === "object" ? item.baseline : null;
  if (baseline?.runId) {
    runs.push({ key: "baseline", label: t(copy, "runTag.baseline"), runId: String(baseline.runId) });
  }
  if (item?.runId) {
    runs.push({
      key: "modify",
      label: runs.length ? t(copy, "runTag.modify") : t(copy, "runTag.run"),
      runId: String(item.runId),
    });
  }
  // A shared detail link may name a run the item no longer carries (a rerun replaces item.runId
  // and moves the old attempt into attempts[]). Pin it so the page never shows another run's
  // trace or exchanges.
  if (state.drawer?.runId && !runs.some((run) => run.runId === state.drawer.runId)) {
    runs.push({ key: "run", label: t(copy, "runTag.run"), runId: state.drawer.runId });
  }
  return runs;
}

function activeDrawerRun(item) {
  const runs = drawerRuns(item);
  if (!runs.length) return null;
  if (state.drawer?.runId) {
    return runs.find((run) => run.runId === state.drawer.runId) || runs[runs.length - 1];
  }
  return runs.find((run) => run.key === state.drawer.run) || runs[runs.length - 1];
}

function traceEvents(doc) {
  const transcript =
    doc && typeof doc.transcript === "object" && doc.transcript ? doc.transcript : {};
  if (Array.isArray(transcript.timeline) && transcript.timeline.length) return transcript.timeline;
  if (Array.isArray(transcript.events)) return transcript.events;
  return Array.isArray(doc?.spans) ? doc.spans : [];
}

async function ensureTraceDoc(item) {
  const run = activeDrawerRun(item);
  if (!run) return;
  const drawer = state.drawer;
  if (drawer.traceDoc && drawer.traceRunId === run.runId) return;
  if (drawer.traceLoading) return;
  drawer.traceLoading = true;
  drawer.traceRunId = run.runId;
  drawer.traceError = "";
  renderDrawer();
  try {
    const doc = await getJson(`/api/runs/${encodeURIComponent(run.runId)}/trace.json`);
    drawer.traceDoc = doc;
    drawer.traceStatus = doc.status || "";
  } catch (error) {
    drawer.traceDoc = null;
    drawer.traceError = error.message || String(error);
  } finally {
    drawer.traceLoading = false;
    renderDrawer();
  }
}

async function refreshTraceDoc(item) {
  const drawer = state.drawer;
  if (drawer.traceLoading) return;
  const run = activeDrawerRun(item);
  if (!run) return;
  try {
    const doc = await getJson(`/api/runs/${encodeURIComponent(run.runId)}/trace.json`);
    const grew = traceEvents(doc).length !== traceEvents(drawer.traceDoc).length;
    const statusChanged = (doc.status || "") !== drawer.traceStatus;
    drawer.traceDoc = doc;
    drawer.traceRunId = run.runId;
    drawer.traceStatus = doc.status || "";
    drawer.traceError = "";
    if (grew || statusChanged) renderDrawer();
  } catch (error) {
    drawer.traceError = error.message || String(error);
    renderDrawer();
  }
}

function drawerSignature(item) {
  if (!item) return "";
  const stages = item.stages && typeof item.stages === "object" ? item.stages : {};
  const baseline =
    item.baseline && typeof item.baseline === "object"
      ? `${item.baseline.status || ""}:${item.baseline.state || ""}`
      : "";
  return [
    item.status || "",
    item.runId || "",
    baseline,
    item.error || "",
    `${Array.isArray(item.answer?.exchanges) ? item.answer.exchanges.length : 0}`,
    Object.entries(stages)
      .map(([name, value]) => `${name}:${value?.status || ""}:${value?.message || ""}`)
      .join("|"),
  ].join("§");
}

function refreshOpenDrawer() {
  const drawer = state.drawer;
  if (!drawer.item || drawer.preview === true || drawer.index === null) return;
  const items = Array.isArray(state.batch?.items) ? state.batch.items : [];
  const fresh = items[drawer.index];
  if (!fresh) return;
  const signature = drawerSignature(fresh);
  const changed = signature !== drawer.signature;
  drawer.item = fresh;
  drawer.signature = signature;
  if (drawer.tab === "trace") {
    void refreshTraceDoc(fresh);
    if (changed) renderDrawer();
    return;
  }
  if (changed) renderDrawer();
}

function traceEventNode(event, index) {
  const details = document.createElement("details");
  details.className = "trace-event";
  const summary = document.createElement("summary");
  const seq = event.seq !== undefined ? `#${event.seq}` : `#${index + 1}`;
  summary.append(
    el("span", "trace-seq", seq),
    el("span", "trace-kind", String(event.kind || event.performative || "event")),
    el("span", "trace-title", String(event.title || event.summary || event.content || "")),
  );
  if (event.status) summary.append(badge(String(event.status)));
  if (typeof event.durationMs === "number") {
    summary.append(el("span", "muted", durationText(event.durationMs)));
  }
  details.append(summary);
  const text = textBlock(event);
  details.append(el("pre", "mono case-pre", text.length > 6000 ? `${text.slice(0, 6000)}…` : text));
  return details;
}

function renderTraceTab(item, body) {
  const drawer = state.drawer;
  const runs = drawerRuns(item);
  if (!runs.length) {
    body.append(el("p", "status-line", t(copy, "trace.noRuns")));
    return;
  }
  const active = activeDrawerRun(item);
  if (runs.length > 1) {
    const switcher = el("div", "protocol-switch");
    for (const run of runs) {
      const button = el("button", `tab small${run.key === active.key ? " active" : ""}`, run.label);
      button.type = "button";
      button.addEventListener("click", () => {
        state.drawer.run = run.key;
        // On the detail page the URL pins one run; an explicit switch moves the pin so the trace
        // and the head link follow the run the operator is looking at.
        state.drawer.runId = run.runId;
        state.drawer.traceDoc = null;
        state.drawer.traceRunId = "";
        state.drawer.traceStatus = "";
        renderDrawer();
        void ensureTraceDoc(state.drawer.item);
      });
      switcher.append(button);
    }
    body.append(switcher);
  }
  if (drawer.traceLoading && drawer.traceRunId === active.runId) {
    body.append(
      el("p", "status-line", t(copy, "trace.loadingRun", { run: shortId(active.runId) })),
    );
    return;
  }
  if (drawer.traceError) {
    body.append(
      el("p", "status-line error", t(copy, "trace.loadFailed", { error: drawer.traceError })),
    );
    return;
  }
  if (!drawer.traceDoc || drawer.traceRunId !== active.runId) {
    body.append(el("p", "status-line", t(copy, "trace.loading")));
    return;
  }
  const doc = drawer.traceDoc;
  const transcript =
    doc && typeof doc.transcript === "object" && doc.transcript ? doc.transcript : {};
  const meta = el("div", "case-meta");
  meta.append(
    el("span", "pill", `${active.label} ${shortId(active.runId)}`),
    el("span", "pill", String(doc.status || transcript.finalState || t(copy, "trace.running"))),
  );
  if (transcript.traceId) meta.append(el("span", "pill", `trace ${shortId(transcript.traceId)}`));
  if (transcript.taskId) meta.append(el("span", "pill", `task ${shortId(transcript.taskId)}`));
  body.append(meta);
  const events = traceEvents(doc);
  if (!events.length) {
    body.append(el("p", "status-line", t(copy, "trace.empty")));
    return;
  }
  const list = el("div", "trace-list");
  events.forEach((event, index) => {
    if (event && typeof event === "object") list.append(traceEventNode(event, index));
  });
  body.append(list);
}

function exchangeText(payload) {
  const message =
    payload && typeof payload === "object" && payload.message && typeof payload.message === "object"
      ? payload.message
      : payload;
  const parts = message && typeof message === "object" && Array.isArray(message.parts) ? message.parts : [];
  const text = parts
    .map((part) => (part && typeof part.text === "string" ? part.text : textBlock(part)))
    .join("\n");
  return text || textBlock(payload);
}

/** Return the A2A message of one exchange payload (the reconstructor wraps it in ``message``). */
function exchangeMessage(payload) {
  return payload && typeof payload === "object" && payload.message && typeof payload.message === "object"
    ? payload.message
    : payload;
}

/**
 * Return the metadata entries of one exchange that the visible text does not already show.
 *
 * An A2A-T message keeps its Task-T and Negotiation-T bodies under the extension URI while the
 * text part is only a short label. The extension bodies and the negotiation context are listed
 * separately; a body the message text already repeats (an inbound propose) is not shown twice.
 */
function exchangeMetadataEntries(payload, renderedText) {
  const message = exchangeMessage(payload);
  const metadata =
    message && typeof message === "object" && message.metadata && typeof message.metadata === "object"
      ? message.metadata
      : null;
  if (!metadata || Array.isArray(metadata)) return [];
  const rendered = String(renderedText || "");
  const entries = [];
  for (const [key, value] of Object.entries(metadata)) {
    if (key === "templateUri") continue;
    if (key !== "negotiationContext" && !String(key).includes("-T")) continue;
    if (typeof value === "string" && rendered.includes(value.trim())) continue;
    entries.push([key, value]);
  }
  return entries;
}

function exchangeMeta(exchange) {
  const bits = [];
  if (typeof exchange.round === "number") bits.push(`Round ${exchange.round}`);
  if (exchange.templateUri) bits.push(String(exchange.templateUri));
  if (typeof exchange.durationMs === "number" && exchange.durationMs > 0) {
    bits.push(durationText(exchange.durationMs));
  }
  if (exchange.timestamp) bits.push(String(exchange.timestamp));
  return bits.join(" · ");
}

function renderExchangesTab(item, body) {
  const exchanges = Array.isArray(item.answer?.exchanges) ? item.answer.exchanges : [];
  if (!exchanges.length) {
    body.append(el("p", "status-line", t(copy, "exchange.empty")));
    return;
  }
  body.append(el("p", "status-line", t(copy, "exchange.note")));
  for (const exchange of exchanges) {
    const block = el("section", "diff-block");
    const head = el("div", "diff-head");
    const direction = String(exchange.direction || "");
    head.append(
      el("strong", "", `${direction || "?"} ${String(exchange.messageType || "")}`),
      el("span", "summary", exchangeMeta(exchange)),
    );
    block.append(head);
    const text = exchangeText(exchange.payload);
    block.append(el("pre", "mono case-pre", text));
    // An A2A-T message carries its real body in metadata under the extension URI; the expanded
    // block keeps it visible instead of forcing the reader into the raw payload JSON.
    for (const [key, value] of exchangeMetadataEntries(exchange.payload, text)) {
      const metadata = document.createElement("details");
      metadata.className = "trace-event";
      metadata.open = true;
      metadata.append(el("summary", "", key));
      metadata.append(el("pre", "mono case-pre", textBlock(value)));
      block.append(metadata);
    }
    const details = document.createElement("details");
    details.className = "trace-event";
    details.append(el("summary", "", t(copy, "exchange.fullPayload")));
    details.append(el("pre", "mono case-pre", textBlock(exchange.payload)));
    block.append(details);
    body.append(block);
  }
}

function drawerPageLinkVisible(pageRun, preview, inDetailMode) {
  // The standalone run-detail page already renders the run; opening the same page in a new tab
  // is redundant. The console drawer keeps the link, except for a preview row with no run.
  return Boolean(pageRun) && preview !== true && !inDetailMode;
}

function traceLinkLabel(item) {
  if (item && item.traceBackend === "langsmith") return t(copy, "drawer.openInLangsmith");
  if (item && item.traceBackend === "langfuse") return t(copy, "drawer.openInLangfuse");
  return t(copy, "drawer.langfuse");
}

function renderDrawer() {
  const drawer = state.drawer;
  const item = drawer.item;
  if (!item) {
    renderRunOnly();
    return;
  }
  const protocol = item.protocol === "a2a-t" ? "A2A-T" : "A2A";
  const roundNote =
    item.round && state.batch?.rounds > 1 ? t(copy, "drawer.roundNote", { round: item.round }) : "";
  $("drawer-title").textContent = `#${String(item.caseId).padStart(2, "0")} ${item.name} · ${protocol}${roundNote}`;
  const langfuseLink = $("drawer-langfuse");
  const langfuseUrl = typeof item.langfuseUrl === "string" ? item.langfuseUrl : "";
  const traceLabel = traceLinkLabel(item);
  langfuseLink.textContent = traceLabel;
  langfuseLink.title = traceLabel;
  if (langfuseUrl) {
    langfuseLink.href = langfuseUrl;
    langfuseLink.hidden = false;
  } else {
    langfuseLink.removeAttribute("href");
    langfuseLink.hidden = true;
  }
  const pageLink = $("drawer-open-page");
  const pageRun = activeDrawerRun(item);
  if (drawerPageLinkVisible(pageRun, drawer.preview, Boolean(detailRunId))) {
    pageLink.href = `/runs/${encodeURIComponent(pageRun.runId)}`;
    pageLink.hidden = false;
  } else {
    pageLink.removeAttribute("href");
    pageLink.hidden = true;
  }
  $("drawer-action-sep").hidden = pageLink.hidden || langfuseLink.hidden;
  $("drawer-tab-result").hidden = drawer.preview === true;
  $("drawer-tab-result").classList.toggle("active", drawer.tab === "result");
  $("drawer-tab-trace").hidden = drawer.preview === true;
  $("drawer-tab-trace").classList.toggle("active", drawer.tab === "trace");
  $("drawer-tab-exchanges").hidden = drawer.preview === true;
  $("drawer-tab-exchanges").classList.toggle("active", drawer.tab === "exchanges");
  $("drawer-tab-case").classList.toggle("active", drawer.tab === "case");
  const body = $("drawer-body");
  const scroll = body.scrollTop;
  clear(body);
  if (drawer.tab === "result") renderResultTab(item, body);
  else if (drawer.tab === "trace") renderTraceTab(item, body);
  else if (drawer.tab === "exchanges") renderExchangesTab(item, body);
  else renderCaseTab(item, body);
  body.scrollTop = scroll;
}

function openDrawer(item, index) {
  state.drawer = {
    item,
    index,
    tab: "result",
    protocol: item.protocol,
    preview: false,
    caseDoc: null,
    loading: false,
    error: "",
    run: null,
    traceDoc: null,
    traceRunId: "",
    traceStatus: "",
    traceLoading: false,
    traceError: "",
    signature: "",
  };
  state.drawer.signature = drawerSignature(item);
  renderDrawer();
  $("drawer").hidden = false;
  $("drawer-backdrop").hidden = false;
}

function openCasePreview(summary) {
  const item = {
    caseId: summary.id,
    name: summary.name,
    protocol: "a2a-t",
    stages: {},
  };
  state.drawer = {
    item,
    index: null,
    tab: "case",
    protocol: "a2a-t",
    preview: true,
    caseDoc: null,
    loading: false,
    error: "",
    run: null,
    traceDoc: null,
    traceRunId: "",
    traceStatus: "",
    traceLoading: false,
    traceError: "",
    signature: drawerSignature(item),
  };
  renderDrawer();
  $("drawer").hidden = false;
  $("drawer-backdrop").hidden = false;
  void ensureCaseDoc(item);
}

function switchDrawerTab(tab) {
  state.drawer.tab = tab;
  renderDrawer();
  if (tab === "case") void ensureCaseDoc(state.drawer.item);
  if (tab === "trace") void ensureTraceDoc(state.drawer.item);
}

function closeDrawer() {
  // On the standalone page the drawer *is* the page; Escape must not blank it.
  if (detailRunId) return;
  $("drawer").hidden = true;
  $("drawer-backdrop").hidden = true;
}

/* ------------------------------------------------------- run detail page */

let detailPolling = null;
// Guards a wire fetch that finishes after the page re-rendered: only the latest render appends.
let runWireToken = 0;

function detailTerminal(payload) {
  if (!payload) return true;
  if (!payload.item) {
    // A run-level page has nothing left to change once the live run ends; a persisted-only run
    // will never change.
    return payload.run?.live !== true || payload.run?.status !== "running";
  }
  return !["pending", "running"].includes(payload.item.status);
}

function showDetailError(message) {
  const body = $("drawer-body");
  clear(body);
  body.append(el("p", "status-line error", message));
  $("drawer").hidden = false;
  $("drawer-backdrop").hidden = true;
}

function renderRunOnlyFacts(body, payload) {
  const run = payload.run || {};
  const block = el("section", "diff-block");
  const head = el("div", "diff-head");
  head.append(el("strong", "", t(copy, "detail.runFacts")));
  block.append(head);
  block.append(
    contextTable([
      { label: "runId", value: payload.runId, runId: payload.runId },
      { label: "status", value: run.status || "" },
      { label: "protocol", value: run.protocol || "" },
      { label: "scenario", value: run.scenario || "" },
      { label: "taskId", value: run.remoteTaskId || "" },
      { label: "userRequest", value: run.userRequest || "" },
    ]),
  );
  body.append(block);
  if (payload.persisted) body.append(el("p", "status-line", t(copy, "detail.persisted")));
}

function renderRunOnly() {
  const payload = state.detailRun;
  if (!payload) return;
  const drawer = state.drawer;
  $("drawer-title").textContent = t(copy, "detail.runTitle", { run: shortId(payload.runId) });
  const pageLink = $("drawer-open-page");
  pageLink.removeAttribute("href");
  pageLink.hidden = true;
  $("drawer-langfuse").removeAttribute("href");
  $("drawer-langfuse").hidden = true;
  $("drawer-action-sep").hidden = true;
  // There is no tester item, so the case-level views do not apply.
  $("drawer-tab-result").hidden = true;
  $("drawer-tab-case").hidden = true;
  $("drawer-tab-trace").hidden = false;
  $("drawer-tab-exchanges").hidden = false;
  $("drawer-tab-result").classList.remove("active");
  $("drawer-tab-trace").classList.toggle("active", drawer.tab !== "exchanges");
  $("drawer-tab-exchanges").classList.toggle("active", drawer.tab === "exchanges");
  const body = $("drawer-body");
  clear(body);
  renderRunOnlyFacts(body, payload);
  if (drawer.tab === "exchanges") void renderRunWireTab(body, payload.runId);
  else renderTraceTab(null, body);
}

async function renderRunWireTab(body, runId) {
  const token = ++runWireToken;
  try {
    const response = await fetch(`/api/runs/${encodeURIComponent(runId)}/wire`);
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const document_ = await response.json();
    const records = Array.isArray(document_.records) ? document_.records : [];
    if (token !== runWireToken || state.drawer?.tab !== "exchanges") return;
    if (!records.length) {
      body.append(el("p", "status-line", t(copy, "exchange.empty")));
      return;
    }
    for (const record of records) {
      const block = el("section", "diff-block");
      const head = el("div", "diff-head");
      head.append(el("strong", "", String(record.direction || record.event || "frame")));
      const at = record.ts || record.timestamp || "";
      if (at) head.append(el("span", "summary", String(at)));
      block.append(head);
      block.append(el("pre", "mono case-pre", textBlock(record.payload ?? record)));
      body.append(block);
    }
  } catch (error) {
    if (token !== runWireToken) return;
    body.append(
      el(
        "p",
        "status-line error",
        t(copy, "detail.wireFailed", { error: error.message || String(error) }),
      ),
    );
  }
}

function applyDetail(payload) {
  const previous = state.drawer || {};
  const item = payload.item;
  state.detailRun = null;
  state.batch = { rounds: payload.batch?.rounds || 1, batchId: payload.batch?.batchId || "" };
  state.detailPersisted = payload.persisted === true;
  state.drawer = {
    item,
    index: null,
    tab: previous.tab || "result",
    protocol: item.protocol,
    preview: false,
    caseDoc: previous.caseDoc || null,
    loading: false,
    error: "",
    // The URL pins the requested run; an explicit in-page switch keeps the operator's choice.
    runId: previous.runId || payload.runId,
    run: previous.run || (payload.role === "baseline" ? "baseline" : "modify"),
    traceDoc: previous.traceDoc || null,
    traceRunId: previous.traceRunId || "",
    traceStatus: previous.traceStatus || "",
    traceLoading: false,
    traceError: "",
    signature: drawerSignature(item),
  };
  document.title = t(copy, "detail.pageTitle", { runId: payload.runId });
  $("detail-run-id").textContent =
    `${payload.runId} · ${payload.batch?.batchId || ""} · #${String(payload.caseId).padStart(2, "0")}`;
  $("detail-status").textContent = payload.persisted
    ? t(copy, "detail.persisted")
    : statusLabel(item.status);
  $("drawer").hidden = false;
  $("drawer-backdrop").hidden = true;
  renderDrawer();
}

function applyRunOnly(payload) {
  const previous = state.drawer || {};
  state.detailRun = payload;
  state.batch = null;
  state.detailPersisted = payload.persisted === true;
  state.drawer = {
    item: null,
    index: null,
    tab: previous.tab === "exchanges" ? "exchanges" : "trace",
    protocol: payload.run?.protocol || "",
    preview: false,
    caseDoc: null,
    loading: false,
    error: "",
    runId: payload.runId,
    run: "run",
    traceDoc: null,
    traceRunId: "",
    traceStatus: "",
    traceLoading: false,
    traceError: "",
    signature: `${payload.run?.live}:${payload.run?.status}`,
  };
  document.title = t(copy, "detail.pageTitle", { runId: payload.runId });
  $("detail-run-id").textContent = payload.runId;
  $("detail-status").textContent = payload.persisted
    ? t(copy, "detail.persisted")
    : statusLabel(payload.run?.status || "");
  $("drawer").hidden = false;
  $("drawer-backdrop").hidden = true;
  renderDrawer();
  void ensureTraceDoc(null);
}

async function refreshDetail(runId) {
  const response = await fetch(`/api/runs/${encodeURIComponent(runId)}/detail`);
  if (response.status === 404) {
    stopDetailPolling();
    showDetailError(t(copy, "detail.missing", { runId }));
    return null;
  }
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(payload.error || response.statusText);
  const signature = payload.item
    ? drawerSignature(payload.item)
    : `${payload.run?.live}:${payload.run?.status}`;
  const changed =
    signature !== state.drawer?.signature ||
    (payload.persisted === true) !== state.detailPersisted;
  if (changed) {
    if (payload.item) applyDetail(payload);
    else applyRunOnly(payload);
  }
  if (state.drawer?.tab === "trace" && state.drawer?.runId) {
    void refreshTraceDoc(state.drawer.item);
  }
  return payload;
}

function stopDetailPolling() {
  if (detailPolling !== null) window.clearInterval(detailPolling);
  detailPolling = null;
}

function startDetailPolling(runId) {
  stopDetailPolling();
  detailPolling = window.setInterval(async () => {
    if (document.hidden) return;
    try {
      const payload = await refreshDetail(runId);
      if (payload && detailTerminal(payload)) stopDetailPolling();
    } catch (error) {
      // A transient read failure must not close the page; keep polling.
      $("detail-status").textContent = error.message || String(error);
    }
  }, 3000);
}

async function copyRunLink(runId) {
  const url = `${location.origin}/runs/${encodeURIComponent(runId)}`;
  try {
    await navigator.clipboard.writeText(url);
    showToast(t(copy, "detail.copied"));
  } catch {
    showToast(url, "", 0);
  }
}

async function initDetail(runId) {
  document.body.classList.add("detail-mode");
  $("detail-nav").hidden = false;
  $("drawer-close").hidden = true;
  $("detail-copy").addEventListener("click", () => void copyRunLink(runId));
  try {
    const payload = await refreshDetail(runId);
    if (payload && !detailTerminal(payload)) startDetailPolling(runId);
  } catch (error) {
    showDetailError(error.message || String(error));
  }
}

/* -------------------------------------------------------------------- tabs */

function switchTab(name) {
  state.tab = name;
  $("catalog-panel").hidden = name !== "catalog";
  $("scratch-panel").hidden = name !== "scratch";
  $("tab-catalog").classList.toggle("active", name === "catalog");
  $("tab-scratch").classList.toggle("active", name === "scratch");
}

/* ------------------------------------------------------------------- init */

function wireEvents() {
  $("tab-catalog").addEventListener("click", () => switchTab("catalog"));
  $("tab-scratch").addEventListener("click", () => switchTab("scratch"));
  $("filter-query").addEventListener("input", () => {
    state.filters.query = $("filter-query").value;
    renderCatalog();
  });
  for (const [id, key] of [
    ["filter-dimension", "dimension"],
    ["filter-operation", "operation"],
    ["filter-validate", "validate"],
    ["filter-tag", "tag"],
  ]) {
    $(id).addEventListener("change", () => {
      state.filters[key] = $(id).value;
      renderCatalog();
    });
  }
  $("select-all").addEventListener("click", () => {
    for (const item of filteredCatalog()) state.selected.add(item.id);
    renderCatalog();
  });
  $("select-none").addEventListener("click", () => {
    state.selected.clear();
    renderCatalog();
  });
  $("start-button").addEventListener("click", startBatch);
  $("cancel-button").addEventListener("click", cancelBatch);
  $("retry-button").addEventListener("click", () => retryBatch($("retry-button")));
  $("export-json").addEventListener("click", () => exportBatch("json"));
  $("export-xlsx").addEventListener("click", () => exportBatch("xlsx"));
  $("scratch-run").addEventListener("click", startScratch);
  $("scratch-case").addEventListener("change", () => void loadScratchCase());
  $("history-select").addEventListener("change", () => openBatch($("history-select").value));
  $("round-filter").addEventListener("change", () => {
    state.roundFilter = $("round-filter").value;
    renderResults();
  });
  $("config-rounds").addEventListener("input", syncRoundsKeepTasks);
  $("drawer-close").addEventListener("click", closeDrawer);
  $("drawer-backdrop").addEventListener("click", closeDrawer);
  $("drawer-tab-result").addEventListener("click", () => switchDrawerTab("result"));
  $("drawer-tab-trace").addEventListener("click", () => switchDrawerTab("trace"));
  $("drawer-tab-exchanges").addEventListener("click", () => switchDrawerTab("exchanges"));
  $("drawer-tab-case").addEventListener("click", () => switchDrawerTab("case"));
  window.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeDrawer();
  });
  // The batch poll pauses while the tab is hidden; coming back refreshes at once instead of
  // waiting for the next tick.
  document.addEventListener("visibilitychange", () => {
    if (!batchPollSkipped()) void refreshBatch();
  });
  window.addEventListener("beforeunload", () => {
    stopPolling();
    stopDetailPolling();
  });
}

async function init() {
  applyDataI18n(document, copy);
  document.documentElement.removeAttribute("data-locale-pending");
  wireEvents();
  if (detailRunId) {
    await initDetail(detailRunId);
    return;
  }
  await loadMeta();
  await loadCatalog();
  await loadHistory();
  if (state.history.length) await openBatch(state.history[0].batchId);
}

void init();
