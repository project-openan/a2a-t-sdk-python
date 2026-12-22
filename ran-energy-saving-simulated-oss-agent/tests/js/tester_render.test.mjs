// Tester render checks (fake DOM, no network).
//
// Run with: node tests/js/tester_render.test.mjs
// The Python suite shells out to this file and skips cleanly when Node is absent.
//
// main.js is a browser module, so the harness loads it in a vm context: the copy.js import is
// stripped and its exports are injected as globals, which keeps the module-level function
// declarations reachable from the test.

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

import * as catalogQueryModule from "../../console/tester/static/catalog_query.js";
import * as copyModule from "../../console/tester/static/copy.js";

// ``void init()`` runs at load time; the fake DOM cannot serve it, and nothing here awaits it.
process.on("unhandledRejection", () => {});

class FakeNode {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.childNodes = this.children;
    this.textContent = "";
    this.className = "";
    this.title = "";
    this.hidden = false;
    this.attrs = {};
  }

  append(...kids) {
    for (const kid of kids) this.children.push(kid);
  }

  replaceChildren() {
    this.children.length = 0;
  }

  addEventListener() {}
  removeEventListener() {}

  setAttribute(key, value) {
    this.attrs[key] = value;
  }

  removeAttribute(key) {
    delete this.attrs[key];
  }

  querySelector() {
    return null;
  }

  querySelectorAll() {
    return [];
  }

  closest() {
    return null;
  }

  get dataset() {
    return {};
  }

  get classList() {
    return { add() {}, remove() {}, toggle() {} };
  }
}

const fakeDocument = {
  querySelector: () => null,
  getElementById: () => new FakeNode("div"),
  createElement: (tag) => new FakeNode(tag),
  createTextNode: (text) => ({ nodeType: 3, textContent: String(text) }),
  documentElement: new FakeNode("html"),
  body: new FakeNode("body"),
};

const fakeWindow = {
  addEventListener() {},
  removeEventListener() {},
  setTimeout: () => 0,
  clearTimeout: () => {},
  setInterval: () => 0,
  clearInterval: () => {},
  location: { href: "http://localhost/" },
  fetch: () => Promise.reject(new Error("no network")),
  localStorage: { getItem: () => null, setItem() {} },
};

const here = dirname(fileURLToPath(import.meta.url));
const mainPath = resolve(here, "../../console/tester/static/main.js");
const importMarker = '} from "./copy.js";';
const source = readFileSync(mainPath, "utf8");
const importEnd = source.indexOf(importMarker);
assert.ok(importEnd >= 0, "main.js imports its copy module");

const context = vm.createContext({
  document: fakeDocument,
  window: fakeWindow,
  ...copyModule,
  ...catalogQueryModule,
  console,
  fetch: fakeWindow.fetch,
  setTimeout: fakeWindow.setTimeout,
  clearTimeout: fakeWindow.clearTimeout,
  setInterval: fakeWindow.setInterval,
  clearInterval: fakeWindow.clearInterval,
  URLSearchParams,
  Intl,
  Date,
  Math,
  JSON,
  Promise,
  Number,
  String,
  Object,
  Array,
  Map,
  Set,
  RegExp,
  Error,
});
vm.runInContext(source.slice(importEnd + importMarker.length), context, { filename: mainPath });

const structure = {
  semantic: "different",
  structure: "different",
  diffs: [{ path: "a", kind: "value", expected: 1, actual: 2 }],
};

// The trace link label follows the backend the run exported to; the shell keeps a neutral
// fallback when an older snapshot carries no backend.
assert.equal(
  context.traceLinkLabel({ traceBackend: "langsmith" }),
  "在 LangSmith 中打开",
);
assert.equal(
  context.traceLinkLabel({ traceBackend: "langfuse" }),
  "在 Langfuse 中打开",
);
assert.equal(context.traceLinkLabel({}), "查看轨迹");

// The standalone run-detail page already shows the run: it must not offer a link that opens
// the same page in a new tab. The console drawer keeps the link unless it is a preview.
assert.equal(
  context.drawerPageLinkVisible({ runId: "run-1" }, false, true),
  false,
  "the detail page hides the run-page link",
);
assert.equal(
  context.drawerPageLinkVisible({ runId: "run-1" }, false, false),
  true,
  "the console drawer shows the run-page link",
);
assert.equal(
  context.drawerPageLinkVisible({ runId: "run-1" }, true, false),
  false,
  "a preview row has no run page to open",
);
assert.equal(
  context.drawerPageLinkVisible(null, false, false),
  false,
  "a row without a run has no run page to open",
);

// The cell must show the badge element, not its stringification.
const cell = context.intentStructureCell({ intentStructure: structure });
assert.ok(
  !String(cell.textContent).includes("object HTMLSpanElement"),
  "the intent structure cell renders a node as text",
);
const shown = cell.children[0];
assert.ok(shown, "the intent structure cell holds the badge node");
assert.equal(shown.tagName, "SPAN");
assert.ok(shown.className.includes("badge"), "the badge keeps its status class");

// The block must build its table with the real document helper (no local shadowing).
const body = new FakeNode("div");
context.appendIntentStructureBlock(body, { intentStructure: structure });
const block = body.children[0];
assert.ok(block, "the intent structure block is appended");
const table = block.children.find((child) => child.tagName === "TABLE");
assert.ok(table, "the diff table is rendered");
const tbody = table.children.find((child) => child.tagName === "TBODY");
assert.ok(tbody, "the diff table has a body");
assert.equal(tbody.children.length, 1, "each diff renders one row");

// The console polls the batch once a second. Repainting an unchanged snapshot would rebuild every
// row (and the button under the pointer), so the table must only re-render when data changed.
const quiet = { batchId: "b1", status: "running", items: [{ status: "running", stages: {} }] };
assert.equal(
  context.batchRenderSignature(quiet),
  context.batchRenderSignature(JSON.parse(JSON.stringify(quiet))),
  "an unchanged snapshot keeps the same render signature",
);
const advanced = JSON.parse(JSON.stringify(quiet));
advanced.items[0].status = "passed";
assert.notEqual(
  context.batchRenderSignature(quiet),
  context.batchRenderSignature(advanced),
  "a finished row changes the render signature",
);

// A background tab has nothing to repaint and must not keep the server busy.
assert.equal(context.batchPollSkipped({ hidden: false }), false);
assert.equal(context.batchPollSkipped({ hidden: true }), true);

// Rerunning releases the previous run before the request answers, so the click has to
// acknowledge itself instead of looking dead.
const busy = new FakeNode("button");
busy.textContent = "Rerun";
context.markButtonBusy(busy, "Queueing…");
assert.equal(busy.disabled, true, "the clicked button is disabled while the request runs");
assert.equal(busy.attrs["aria-busy"], "true", "the busy state is exposed to assistive tech");
assert.equal(busy.textContent, "Queueing…", "the label shows what is happening");

// The pending flag lives on the batch state, so a poll rebuild keeps the row disabled.
assert.equal(
  context.rerunDisabled({ status: "passed" }, { pending: true }),
  true,
  "a pending rerun stays disabled when the table is rebuilt",
);
assert.equal(
  context.rerunDisabled({ status: "passed" }, { queued: true }),
  true,
  "an already queued row cannot be queued twice",
);
assert.equal(
  context.rerunDisabled({ status: "running" }, {}),
  true,
  "a running row cannot be rerun",
);
assert.equal(
  context.rerunDisabled({ status: "pending" }, { batchRunning: true }),
  true,
  "a row the main pass has not reached yet cannot be rerun",
);
assert.equal(
  context.rerunDisabled({ status: "passed" }, {}),
  false,
  "a finished row is rerunnable",
);

// Loading a corpus case into the ad-hoc form copies only the two editable inputs. The case
// document is the source; a missing field fills an empty string instead of undefined.
const scratchPrefill = context.scratchPrefill({
  user_input: "Create an energy saving task for A2ATestRegion.",
  client_conditions: "The maximum guaranteed rate is 10Mbps.",
});
assert.equal(scratchPrefill.userInput, "Create an energy saving task for A2ATestRegion.");
assert.equal(scratchPrefill.clientConditions, "The maximum guaranteed rate is 10Mbps.");
assert.equal(context.scratchPrefill({ user_input: "text" }).clientConditions, "");
assert.equal(context.scratchPrefill(null).userInput, "");

// The Exchange tab shows what an A2A-T message carries in metadata. The text part of an
// outbound negotiation reply is only a label, so the Negotiation-T body and its
// negotiationContext must be surfaced instead of being hidden under the raw payload.
const negotiationUri =
  "https://projects.tmforum.org/a2aproject/telecommunication/extensions/Negotiation-T/v1";
const replyPayload = {
  message: {
    role: "ROLE_USER",
    parts: [{ text: "modify ran energy saving task" }],
    metadata: {
      templateUri: "Negotiation-T/feasibility-negotiation/accept-reject/v1",
      [negotiationUri]: "## Feasibility Negotiation Result\nAccept the alternative.",
      negotiationContext: { round: 1, maxRounds: 3, performative: "ACCEPT" },
    },
  },
};
const replyEntries = context.exchangeMetadataEntries(
  replyPayload,
  context.exchangeText(replyPayload),
);
assert.equal(replyEntries.length, 2, "the reply body and its context are both listed");
assert.equal(replyEntries[0][0], negotiationUri, "the extension body keeps its URI as the key");
assert.ok(
  replyEntries[0][1].includes("Accept the alternative."),
  "the Negotiation-T body is shown",
);
assert.equal(replyEntries[1][0], "negotiationContext");
assert.equal(replyEntries[1][1].performative, "ACCEPT");

// An inbound Task-T body is already the visible text; repeating it in a metadata block would
// show the same prose twice.
const inboundPayload = {
  role: "ROLE_AGENT",
  parts: [{ text: "## Feasibility Negotiation\nServer proposal." }],
  metadata: { [negotiationUri]: "## Feasibility Negotiation\nServer proposal." },
};
assert.equal(
  context.exchangeMetadataEntries(inboundPayload, context.exchangeText(inboundPayload)).length,
  0,
  "a body already shown as the message text is not repeated",
);

console.log("tester render harness: ok");
