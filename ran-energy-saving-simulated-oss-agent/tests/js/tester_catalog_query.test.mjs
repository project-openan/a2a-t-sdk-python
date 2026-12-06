// Case-catalog id expression checks (no DOM, no network).
//
// Run with: node tests/js/tester_catalog_query.test.mjs
// The Python suite shells out to this file and skips cleanly when Node is absent.

import assert from "node:assert/strict";

import {
  caseIdMatches,
  matchesCaseQuery,
  parseCaseIdQuery,
} from "../../console/tester/static/catalog_query.js";

const ids = (text) => {
  const ranges = parseCaseIdQuery(text);
  assert.ok(ranges, `"${text}" parses as an id expression`);
  return [...Array(100).keys()]
    .map((index) => index + 1)
    .filter((id) => caseIdMatches(ranges, id));
};

// Single ids match exactly, including zero-padded ones.
assert.deepEqual(ids("28"), [28]);
assert.deepEqual(ids("05"), [5]);
assert.deepEqual(ids(" 28 "), [28]);

// Inclusive ranges, list members and nested ranges.
assert.deepEqual(ids("28-30"), [28, 29, 30]);
assert.deepEqual(ids("28,31,88"), [28, 31, 88]);
assert.deepEqual(ids("1-3,8,10-12"), [1, 2, 3, 8, 10, 11, 12]);
assert.deepEqual(ids("28 - 30"), [28, 29, 30]);
assert.deepEqual(ids(" 28 , 31 , 88 "), [28, 31, 88]);

// Duplicates and reversed single-point ranges collapse to one id.
assert.deepEqual(ids("28,28,28-28"), [28]);

// Out-of-catalog ids simply do not match; ranges are not expanded.
assert.deepEqual(ids("998-1000"), []);

// Malformed expressions fall back to the text search (null), never to an empty expression.
for (const text of ["30-28", "5-", "-5", "1,,2", "28 31", ",", "-", "28,"]) {
  assert.equal(parseCaseIdQuery(text), null, `"${text}" is not an id expression`);
}

// Non-numeric queries are text searches.
assert.equal(parseCaseIdQuery(""), null);
assert.equal(parseCaseIdQuery("   "), null);
assert.equal(parseCaseIdQuery("bitrate"), null);
assert.equal(parseCaseIdQuery("28 无功"), null);

// The catalog row matcher combines both modes.
assert.equal(matchesCaseQuery("28", 28, "anything"), true);
assert.equal(matchesCaseQuery("28", 128, "anything"), false, "id expressions match exactly");
assert.equal(matchesCaseQuery("28-30", 29, "anything"), true);
assert.equal(matchesCaseQuery("28-30", 31, "anything"), false);
assert.equal(matchesCaseQuery("bitrate", 7, "Rate · bitrate floor"), true);
assert.equal(matchesCaseQuery("rate", 7, "Bitrate floor"), true, "text search stays case-insensitive");
assert.equal(
  matchesCaseQuery("28", 7, "Case 28 wording"),
  false,
  "a numeric query is an id expression, not a text search",
);
assert.equal(matchesCaseQuery("case 28", 7, "Case 28 wording"), true);
assert.equal(matchesCaseQuery("", 7, "anything"), true);

console.log("tester catalog query harness: ok");
