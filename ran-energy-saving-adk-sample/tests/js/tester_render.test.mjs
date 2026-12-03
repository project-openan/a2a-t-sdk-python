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

import * as catalogQueryModule from "../../testing/tester/catalog_query.js";
import * as copyModule from "../../testing/tester/copy.js";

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
const mainPath = resolve(here, "../../testing/tester/main.js");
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

console.log("tester render harness: ok");
