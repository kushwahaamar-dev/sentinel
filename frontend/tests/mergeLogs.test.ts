// Run with: node --test tests/mergeLogs.test.ts
import test from "node:test";
import assert from "node:assert/strict";
import { mergeLogs, EMPTY_CURSOR } from "../src/utils/mergeLogs.ts";

const row = (id: number, text = `log ${id}`) => ({ id, text });

test("adds only rows with ids above the last one seen", () => {
  const a = mergeLogs([], [row(1), row(2)], EMPTY_CURSOR);
  const b = mergeLogs(a.logs, [row(1), row(2), row(3)], a.cursor);
  assert.deepEqual(b.logs.map((l) => l.text), ["log 1", "log 2", "log 3"]);
});

test("replaces the feed when ids go backwards (database recreated)", () => {
  const a = mergeLogs([], [row(499), row(500)], EMPTY_CURSOR);
  const b = mergeLogs(a.logs, [row(1, "fresh 1"), row(2, "fresh 2")], a.cursor);
  assert.deepEqual(b.logs.map((l) => l.text), ["fresh 1", "fresh 2"]);
  const c = mergeLogs(b.logs, [row(1, "fresh 1"), row(2, "fresh 2"), row(3, "fresh 3")], b.cursor);
  assert.deepEqual(c.logs.map((l) => l.text), ["fresh 1", "fresh 2", "fresh 3"]);
});

test("falls back to count-based rendering when the backend sends no ids", () => {
  const a = mergeLogs([], [{ text: "a" }, { text: "b" }], EMPTY_CURSOR);
  assert.deepEqual(a.logs.map((l) => l.text), ["a", "b"]);
  const b = mergeLogs(a.logs, [{ text: "a" }, { text: "b" }, { text: "c" }], a.cursor);
  assert.deepEqual(b.logs.map((l) => l.text), ["a", "b", "c"]);
});

test("keeps rows with new ids even when the text repeats", () => {
  const a = mergeLogs([], [row(1, "STEP 1")], EMPTY_CURSOR);
  const b = mergeLogs(a.logs, [row(1, "STEP 1"), row(2, "STEP 1")], a.cursor);
  assert.deepEqual(b.logs.map((l) => l.text), ["STEP 1", "STEP 1"]);
});

test("does not re-add rows already seen", () => {
  const a = mergeLogs([], [row(1), row(2)], EMPTY_CURSOR);
  const b = mergeLogs(a.logs, [row(1), row(2)], a.cursor);
  assert.equal(b.logs.length, 2);
});
