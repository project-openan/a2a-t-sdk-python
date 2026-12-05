/** Case-catalog id expressions: `28`, `28-30`, `28,31,88`, `1-3,8,10-12`.
 *
 * A trimmed query is treated as an id expression only when it contains nothing but digits,
 * commas, hyphens and spaces. Whitespace may surround numbers and hyphens; a space between two
 * bare numbers (`28 31`) is not a separator, so that query stays a text search. A malformed
 * expression (`30-28`, `5-`, `1,,2`) also falls back to the text search instead of emptying the
 * list. Ranges are inclusive; `05` and `5` are the same case id.
 */

/**
 * Parse a query into inclusive id ranges.
 *
 * @param {string} text Raw search box value.
 * @returns {Array<[number, number]> | null} Ranges, or null when the query is not a valid
 *   id expression and the caller should use the text search.
 */
export function parseCaseIdQuery(text) {
  const query = String(text ?? "").trim();
  if (!query || !/^[\d,\-\s]+$/.test(query)) return null;
  const ranges = [];
  for (const part of query.split(",")) {
    const match = /^(\d+)(?:\s*-\s*(\d+))?$/.exec(part.trim());
    if (!match) return null;
    const start = Number(match[1]);
    const end = match[2] === undefined ? start : Number(match[2]);
    if (start > end) return null;
    ranges.push([start, end]);
  }
  return ranges;
}

/**
 * Whether a catalog case id falls into any parsed range.
 *
 * @param {Array<[number, number]>} ranges Output of {@link parseCaseIdQuery}.
 * @param {number | string} caseId Catalog case id.
 * @returns {boolean}
 */
export function caseIdMatches(ranges, caseId) {
  const value = Number(caseId);
  if (!Number.isFinite(value)) return false;
  return ranges.some(([start, end]) => value >= start && value <= end);
}

/**
 * Match one catalog row against the search box.
 *
 * @param {string} text Raw search box value.
 * @param {number | string} caseId Catalog case id.
 * @param {string} name Case name.
 * @returns {boolean}
 */
export function matchesCaseQuery(text, caseId, name) {
  const query = String(text ?? "").trim();
  if (!query) return true;
  const ranges = parseCaseIdQuery(query);
  if (ranges) return caseIdMatches(ranges, caseId);
  const lowered = query.toLowerCase();
  return String(caseId).includes(lowered) || String(name ?? "").toLowerCase().includes(lowered);
}
