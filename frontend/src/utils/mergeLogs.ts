// id is set only on lines that came from the server; lines the UI logs itself have none
export type LogLine = { id?: number; text: string; status?: "ok" | "warn" | "fail" };
export type ApiLog = { id?: number; text: string; status?: LogLine["status"] };
export type LogCursor = { lastId: number; count: number };

export const EMPTY_CURSOR: LogCursor = { lastId: 0, count: 0 };
const MAX_LINES = 30;

const toLine = (l: ApiLog): LogLine => ({ id: l.id, text: l.text, status: l.status || "ok" });

// Folds one /status response into the feed. Newer backends send a row id and the
// response is a sliding window of the latest rows, so new rows are the ones with
// an id above the last one seen. Older backends send no ids; for those, keep the
// previous behaviour (slice by count, skip lines already shown).
export function mergeLogs(prev: LogLine[], incoming: ApiLog[], cursor: LogCursor) {
  if (incoming.length === 0) return { logs: prev, cursor };

  if (!incoming.every((l) => typeof l.id === "number")) {
    const fresh = incoming.slice(cursor.count);
    const shown = new Set(prev.map((l) => l.text));
    const logs = [...prev, ...fresh.filter((l) => !shown.has(l.text)).map(toLine)].slice(-MAX_LINES);
    return { logs, cursor: { lastId: cursor.lastId, count: incoming.length } };
  }

  const newest = Math.max(...incoming.map((l) => l.id as number));
  const next = { lastId: newest, count: incoming.length };

  // Reset detection. The database was recreated (so the old feed is stale) when either
  //  - the newest id went backwards, or
  //  - a row id we already hold comes back with different text or status. This catches a
  //    new database whose ids land on or past the old cursor (e.g. 19,20 -> 19,20).
  // Rows carry no timestamp, so identical content under the same id cannot be told apart.
  const heldById = new Map(prev.filter((l) => l.id !== undefined).map((l) => [l.id, l]));
  const changed = incoming.some((l) => {
    const held = heldById.get(l.id);
    return held !== undefined && (held.text !== l.text || held.status !== (l.status || "ok"));
  });
  if (newest < cursor.lastId || changed) {
    return { logs: incoming.slice(-MAX_LINES).map(toLine), cursor: next };
  }

  const fresh = incoming.filter((l) => (l.id as number) > cursor.lastId);
  if (fresh.length === 0) return { logs: prev, cursor: next };

  // A line the UI logged itself comes back from /status with an id. Swap the local copy
  // for the server row (each local line is used once) instead of showing both. Server
  // rows that merely repeat an earlier server row's text are still kept.
  const logs = [...prev];
  for (const row of fresh) {
    const local = logs.findIndex((l) => l.id === undefined && l.text === row.text);
    if (local >= 0) logs[local] = toLine(row);
    else logs.push(toLine(row));
  }
  return { logs: logs.slice(-MAX_LINES), cursor: next };
}
