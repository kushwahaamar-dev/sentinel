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

test("replaces a locally logged line with the server row that echoes it", () => {
  const local = [{ text: "LIVE FEED: LOCKED ON", status: "ok" as const }];
  const a = mergeLogs(local, [row(1, "LIVE FEED: LOCKED ON")], EMPTY_CURSOR);
  assert.deepEqual(a.logs.map((l) => [l.id, l.text]), [[1, "LIVE FEED: LOCKED ON"]]);
  // the next scan logs it locally again; the server echo replaces it again, no pile-up
  const withLocal = [...a.logs, { text: "LIVE FEED: LOCKED ON", status: "ok" as const }];
  const b = mergeLogs(withLocal, [row(1, "LIVE FEED: LOCKED ON"), row(2, "LIVE FEED: LOCKED ON")], a.cursor);
  assert.deepEqual(b.logs.map((l) => l.id), [1, 2]);
});

test("a local line is consumed by only one server row", () => {
  const local = [{ text: "x", status: "ok" as const }];
  const a = mergeLogs(local, [row(1, "x"), row(2, "x")], EMPTY_CURSOR);
  assert.deepEqual(a.logs.map((l) => l.id), [1, 2]);
});

test("detects a recreated database whose newest id equals the old cursor", () => {
  const a = mergeLogs([], [row(19, "old 19"), row(20, "old 20")], EMPTY_CURSOR);
  const b = mergeLogs(a.logs, [row(19, "new 19"), row(20, "new 20")], a.cursor);
  assert.deepEqual(b.logs.map((l) => l.text), ["new 19", "new 20"]);
});

test("detects a recreated database whose ids overlap and pass the old cursor", () => {
  const a = mergeLogs([], [row(19, "old 19"), row(20, "old 20")], EMPTY_CURSOR);
  const b = mergeLogs(a.logs, [row(18, "new 18"), row(19, "new 19"), row(20, "new 20"), row(21, "new 21")], a.cursor);
  assert.deepEqual(b.logs.map((l) => l.text), ["new 18", "new 19", "new 20", "new 21"]);
});
