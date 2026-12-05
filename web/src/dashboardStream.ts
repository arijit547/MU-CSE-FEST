import { useEffect, useRef, useState } from "react";
import { operatorHeaders } from "./api";

type StreamUpdate = { event: string; incidentId?: string };
type Updates = (events: StreamUpdate[]) => Promise<unknown>;
type ConnectionStatus = "Connected" | "Reconnecting" | "Disconnected" | "Polling Fallback";
type StreamStatus = { status: ConnectionStatus; authRequired: boolean };
const POLL_MS = 5000;
const SNAPSHOT = { event: "snapshot" };

async function readEvents(response: Response, touch: () => void, onEvent: (lines: string[]) => void) {
  const reader = response.body!.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) return;
      touch();
      buffer += value;
      const frames = buffer.split(/\r?\n\r?\n/);
      buffer = frames.pop() ?? "";
      if (buffer.length > 65536) throw new Error("Dashboard stream frame is too large");
      for (const frame of frames) onEvent(frame.split(/\r?\n/));
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

function useStream(path: string | null, tokenRevision: number, onUpdates: Updates): StreamStatus {
  const [status, setStatus] = useState<ConnectionStatus>("Reconnecting");
  const [authRequired, setAuthRequired] = useState(false);
  const update = useRef(onUpdates);
  useEffect(() => { update.current = onUpdates; }, [onUpdates]);

  useEffect(() => {
    if (!path) return;
    let disposed = false;
    let cursor: string | undefined;
    let connection: AbortController | undefined;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let flush: ReturnType<typeof setTimeout> | undefined;
    let watchdog: ReturnType<typeof setTimeout> | undefined;
    let fallback: ReturnType<typeof setInterval> | undefined;
    let pending: StreamUpdate[] = [];
    let refreshing = false;
    let failures = 0;

    function schedule() {
      if (disposed || refreshing || flush !== undefined || !pending.length) return;
      flush = setTimeout(async () => {
        flush = undefined;
        if (disposed) return;
        const batch = pending;
        pending = [];
        refreshing = true;
        try {
          await update.current(batch);
        } catch {
          if (!disposed) pending = [SNAPSHOT];
        } finally {
          refreshing = false;
          if (disposed) return;
          if (pending.some((event) => event.event === "snapshot")) {
            // Retry an unavailable REST snapshot without spinning on a failed server.
            flush = setTimeout(() => { flush = undefined; schedule(); }, 1500);
          } else {
            schedule();
          }
        }
      }, 150);
    }

    function queue(event: StreamUpdate) {
      if (disposed) return;
      if (pending.length >= 200) pending = [SNAPSHOT];
      else if (!pending.some((item) => item.event === "snapshot")) pending.push(event);
      schedule();
    }

    function poll() {
      if (fallback !== undefined) return;
      setStatus(navigator.onLine ? "Polling Fallback" : "Disconnected");
      queue(SNAPSHOT);
      fallback = setInterval(() => queue(SNAPSHOT), POLL_MS);
    }

    async function connect() {
      if (disposed) return;
      if (!navigator.onLine) { poll(); return; }
      const current = new AbortController();
      connection = current;
      const touch = () => {
        clearTimeout(watchdog);
        watchdog = setTimeout(() => current.abort(), 30000);
      };
      touch();
      const headers = operatorHeaders({ Accept: "text/event-stream" });
      if (cursor) headers.set("Last-Event-ID", cursor);
      try {
        const response = await fetch(path!, { headers, signal: current.signal, cache: "no-store", redirect: "error" });
        if (disposed) { await response.body?.cancel(); return; }
        if (response.status === 401 || response.status === 403) {
          clearInterval(fallback);
          fallback = undefined;
          setAuthRequired(true);
          setStatus("Disconnected");
          await response.body?.cancel();
          return;
        }
        if (response.status === 422) cursor = undefined;
        if (!response.ok || !response.body || !response.headers.get("content-type")?.startsWith("text/event-stream")) {
          await response.body?.cancel();
          throw new Error("SSE unavailable");
        }
        let received = false;
        await readEvents(response, () => {
          touch();
          if (received || disposed) return;
          received = true;
          failures = 0;
          clearInterval(fallback);
          fallback = undefined;
          setStatus("Connected");
          setAuthRequired(false);
          queue(SNAPSHOT);
        }, (lines) => {
          const fields = new Map(lines.filter((line) => line.includes(": ")).map((line) => {
            const separator = line.indexOf(": ");
            return [line.slice(0, separator), line.slice(separator + 2)];
          }));
          const id = fields.get("id");
          const event = fields.get("event");
          if (!id || !event || !/^\d{1,19}$/.test(id)) return;
          if (event !== "snapshot" && cursor !== undefined && BigInt(id) <= BigInt(cursor)) return;
          const data = JSON.parse(fields.get("data") ?? "{}");
          cursor = id;
          queue({ event, incidentId: data.incident_id });
        });
        if (!disposed) throw new Error("SSE closed");
      } catch {
        if (disposed) return;
        failures++;
        if (failures >= 2 || !navigator.onLine) poll();
        else setStatus("Reconnecting");
        retry = setTimeout(connect, Math.min(10000, 750 * 2 ** (failures - 1)));
      } finally {
        clearTimeout(watchdog);
        if (connection === current) connection = undefined;
      }
    }

    function online() {
      if (connection) return;
      clearTimeout(retry);
      setStatus("Reconnecting");
      void connect();
    }

    function offline() {
      connection?.abort();
      setStatus("Disconnected");
    }

    setStatus(navigator.onLine ? "Reconnecting" : "Disconnected");
    setAuthRequired(false);
    window.addEventListener("online", online);
    window.addEventListener("offline", offline);
    void connect();
    return () => {
      disposed = true;
      connection?.abort();
      clearTimeout(watchdog);
      clearTimeout(retry);
      clearTimeout(flush);
      clearInterval(fallback);
      window.removeEventListener("online", online);
      window.removeEventListener("offline", offline);
    };
  }, [path, tokenRevision]);

  return { status: path ? status : "Connected", authRequired: Boolean(path && authRequired) };
}

export function usePlatformStream(tokenRevision: number, onUpdates: Updates) {
  return useStream("/platform/stream", tokenRevision, onUpdates);
}

export function useIncidentStream(incidentId: string | null, tokenRevision: number, onUpdates: Updates) {
  return useStream(incidentId ? `/incidents/${encodeURIComponent(incidentId)}/stream` : null, tokenRevision, onUpdates);
}

export function useConnectionStatus(platform: StreamStatus, incident: StreamStatus): StreamStatus {
  const priority: ConnectionStatus[] = ["Disconnected", "Polling Fallback", "Reconnecting", "Connected"];
  return {
    status: priority.find((item) => item === platform.status || item === incident.status) ?? "Disconnected",
    authRequired: platform.authRequired || incident.authRequired,
  };
}
