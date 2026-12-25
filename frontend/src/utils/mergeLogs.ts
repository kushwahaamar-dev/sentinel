export type LogLine = { text: string; status?: "ok" | "warn" | "fail" };
export type ApiLog = { id?: number; text: string; status?: LogLine["status"] };
export type LogCursor = { lastId: number; count: number };

export const EMPTY_CURSOR: LogCursor = { lastId: 0, count: 0 };
const MAX_LINES = 30;

const toLine = (l: ApiLog): LogLine => ({ text: l.text, status: l.status || "ok" });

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

  // ids went backwards: the database was recreated, so the old feed is stale
  if (newest < cursor.lastId) {
    return { logs: incoming.slice(-MAX_LINES).map(toLine), cursor: next };
  }

  const fresh = incoming.filter((l) => (l.id as number) > cursor.lastId);
  if (fresh.length === 0) return { logs: prev, cursor: next };
  return { logs: [...prev, ...fresh.map(toLine)].slice(-MAX_LINES), cursor: next };
}
