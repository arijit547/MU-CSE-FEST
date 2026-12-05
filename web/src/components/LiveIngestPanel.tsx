import { useEffect, useRef, useState } from "react";
import { CloseIcon, MetricIcon, PlayIcon, TraceIcon } from "./Icons";

export function buildSampleOtlpOutage(service: string, peer: string): { otlp: Record<string, unknown>; change: Record<string, unknown> } {
  const nowSec = Math.floor(Date.now() / 1000);
  const baseSec = nowSec - 180;
  const t0Ns = BigInt(baseSec) * 1_000_000_000n;
  const spans = [];
  for (let i = 0; i < 20; i++) {
    const isErr = i >= 16;
    const startNs = t0Ns + BigInt(i * 8) * 1_000_000_000n;
    const durNs = BigInt(isErr ? 560 : 38) * 1_000_000n;
    spans.push({
      traceId: (nowSec + i).toString(16).padStart(32, "0"),
      spanId: (nowSec + i).toString(16).padStart(16, "0"),
      name: "POST /v1/payments/charge",
      kind: 2,
      startTimeUnixNano: startNs.toString(),
      endTimeUnixNano: (startNs + durNs).toString(),
      status: { code: isErr ? 2 : 1 },
      attributes: [
        { key: "http.response.status_code", value: { intValue: isErr ? "503" : "200" } },
        { key: "http.route", value: { stringValue: "/v1/payments/charge" } },
        { key: "http.request.method", value: { stringValue: "POST" } },
        { key: "peer.service", value: { stringValue: peer } },
      ],
    });
  }
  const errTraceId = (nowSec + 16).toString(16).padStart(32, "0");
  spans.push({
    traceId: errTraceId,
    spanId: (nowSec + 999).toString(16).padStart(16, "0"),
    name: `POST ${peer}/debit`,
    kind: 3,
    startTimeUnixNano: (t0Ns + 128_000_000_000n).toString(),
    endTimeUnixNano: (t0Ns + 128_024_000_000n).toString(),
    status: { code: 2 },
    attributes: [
      { key: "http.response.status_code", value: { intValue: "503" } },
      { key: "peer.service", value: { stringValue: peer } },
    ],
  });

  const resource = { attributes: [
    { key: "service.name", value: { stringValue: service } },
    { key: "cha_bagan.synthetic", value: { boolValue: true } },
  ] };
  const otlp = {
    resourceSpans: [
      {
        resource,
        scopeSpans: [{ spans }],
      },
    ],
    resourceMetrics: [
      {
        resource,
        scopeMetrics: [
          {
            metrics: [
              {
                name: "upstream_cx_overflow",
                sum: {
                  dataPoints: [
                    {
                      timeUnixNano: (t0Ns + 135_000_000_000n).toString(),
                      asInt: "64",
                      attributes: [
                        { key: "reporter", value: { stringValue: "source" } },
                        { key: "caller", value: { stringValue: service } },
                        { key: "callee", value: { stringValue: peer } },
                      ],
                    },
                  ],
                },
              },
              {
                name: "upstream_rq_pending_overflow",
                sum: {
                  dataPoints: [
                    {
                      timeUnixNano: (t0Ns + 135_000_000_000n).toString(),
                      asInt: "4",
                      attributes: [
                        { key: "reporter", value: { stringValue: "source" } },
                        { key: "caller", value: { stringValue: service } },
                        { key: "callee", value: { stringValue: peer } },
                      ],
                    },
                  ],
                },
              },
            ],
          },
        ],
      },
    ],
    resourceLogs: [
      {
        resource,
        scopeLogs: [
          {
            logRecords: [
              {
                timeUnixNano: (t0Ns + 128_000_000_000n).toString(),
                traceId: errTraceId,
                body: { stringValue: `upstream overflow 503 UO calling ${peer}` },
                attributes: [
                  { key: "reporter", value: { stringValue: "source" } },
                  { key: "peer.service", value: { stringValue: peer } },
                  { key: "http.response.status_code", value: { intValue: "503" } },
                  { key: "response_flags", value: { stringValue: "UO" } },
                  { key: "http.route", value: { stringValue: "/v1/payments/charge" } },
                ],
              },
            ],
          },
        ],
      },
    ],
  };

  const onsetMs = baseSec * 1000;
  const change = {
    object_kind: "DestinationRule",
    object_name: peer,
    host: peer,
    namespace: "payments",
    file: `mesh/${peer}.yaml`,
    commit_sha: `live${nowSec.toString(16)}`.slice(0, 12),
    author: "mesh-operator",
    committed_at: new Date(onsetMs - 7 * 60_000).toISOString(),
    merged_at: new Date(onsetMs - 4 * 60_000).toISOString(),
    synced_at: new Date(onsetMs - 1 * 60_000).toISOString(),
    fields: [
      { field: "spec.trafficPolicy.connectionPool.tcp.maxConnections", previous_value: 200, current_value: 20 },
      { field: "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests", previous_value: 100, current_value: 10 },
    ],
  };

  return { otlp, change };
}

export function LiveIngestPanel({
  busy,
  onClose,
  onIngestOtlp,
  onQueryLive,
}: {
  busy: boolean;
  onClose: () => void;
  onIngestOtlp: (payload: {
    service: string;
    title: string;
    otlp: Record<string, unknown>;
    changes?: Record<string, unknown>[];
    source?: "synthetic";
  }) => void;
  onQueryLive: (payload: { service: string; start: number; end: number; title?: string }) => void;
}) {
  const [tab, setTab] = useState<"direct" | "live">("direct");
  const [service, setService] = useState("payments-api");
  const [peer, setPeer] = useState("ledger-service");
  const [title, setTitle] = useState("Live OTLP · Payment gateway anomaly");
  const [lookbackMin, setLookbackMin] = useState(15);
  const [includeChange, setIncludeChange] = useState(false);
  const [otlpText, setOtlpText] = useState("");
  const [uploadedFile, setUploadedFile] = useState<{ name: string; size: number; payload: Record<string, unknown> } | null>(null);
  const [sample, setSample] = useState<{ text: string; service: string; change: Record<string, unknown> } | null>(null);
  const [parseError, setParseError] = useState("");
  const fileRef = useRef<HTMLInputElement | null>(null);
  const readerRef = useRef<FileReader | null>(null);
  const directTabRef = useRef<HTMLButtonElement | null>(null);
  const liveTabRef = useRef<HTMLButtonElement | null>(null);
  const isSample = sample !== null && sample.text === otlpText && sample.service === (service.trim() || "payments-api");

  useEffect(() => {
    return () => {
      readerRef.current?.abort();
      readerRef.current = null;
    };
  }, []);

  function loadSample() {
    setParseError("");
    setUploadedFile(null);
    const sampleService = service.trim() || "payments-api";
    const generated = buildSampleOtlpOutage(sampleService, peer.trim() || "ledger-service");
    const text = JSON.stringify(generated.otlp, null, 2);
    setOtlpText(text);
    setSample({ text, service: sampleService, change: generated.change });
    setIncludeChange(false);
  }

  function handleFileUpload(file: File | undefined) {
    if (!file) return;
    setParseError("");
    if (file.size > 8 * 1024 * 1024) {
      setParseError("File exceeds 8 MiB telemetry ingest limit.");
      return;
    }
    readerRef.current?.abort();
    const reader = new FileReader();
    readerRef.current = reader;
    reader.onload = () => {
      if (readerRef.current !== reader) return;
      readerRef.current = null;
      const text = String(reader.result ?? "");
      try {
        const parsed = JSON.parse(text);
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
          setParseError("Uploaded JSON file must contain a JSON object.");
          return;
        }
        const obj = parsed as Record<string, unknown>;
        const hasOtlp = "resourceSpans" in obj || "resourceMetrics" in obj || "resourceLogs" in obj;
        const hasCompact = "request_observations" in obj && "window" in obj;
        if (!hasOtlp && !hasCompact) {
          setParseError(
            "Unsupported JSON format. Upload standard OTLP JSON (resourceSpans/resourceMetrics/resourceLogs) or CHA-BAGAN compact dataset JSON (window + request_observations).",
          );
          return;
        }
        setSample(null);
        setIncludeChange(false);
        if (text.length > 200_000) {
          setUploadedFile({ name: file.name, size: file.size, payload: obj });
          setOtlpText("");
        } else {
          setUploadedFile(null);
          setOtlpText(text);
        }
      } catch {
        setParseError("Selected file is not valid JSON.");
      }
    };
    reader.onerror = () => {
      if (readerRef.current !== reader) return;
      readerRef.current = null;
      setParseError("Could not read selected file.");
    };
    reader.onabort = () => {
      if (readerRef.current === reader) readerRef.current = null;
    };
    reader.readAsText(file);
  }

  function handleTabKeyDown(event: React.KeyboardEvent<HTMLButtonElement>) {
    if (event.key === "ArrowRight" || event.key === "ArrowLeft" || event.key === "Home" || event.key === "End") {
      event.preventDefault();
      const next: "direct" | "live" =
        event.key === "Home" ? "direct"
        : event.key === "End" ? "live"
        : tab === "direct" ? "live" : "direct";
      setTab(next);
      setParseError("");
      (next === "direct" ? directTabRef.current : liveTabRef.current)?.focus();
    }
  }

  function submitDirect(event: React.FormEvent) {
    event.preventDefault();
    setParseError("");
    let obj: Record<string, unknown>;
    if (uploadedFile) {
      obj = uploadedFile.payload;
    } else {
      let parsed: unknown;
      try {
        parsed = JSON.parse(otlpText);
      } catch {
        setParseError("Paste valid OTLP/HTTP JSON (`resourceSpans`, `resourceMetrics`, or `resourceLogs`) or upload a `.compact.json` dataset.");
        return;
      }
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        setParseError("Telemetry payload must be a JSON object.");
        return;
      }
      obj = parsed as Record<string, unknown>;
    }
    const cleanService = service.trim() || "payments-api";
    onIngestOtlp({
      service: cleanService,
      title: title.trim() || (uploadedFile ? `Uploaded · ${uploadedFile.name}` : `OTLP Ingest · ${cleanService}`),
      otlp: obj,
      ...(isSample ? { source: "synthetic" as const, ...(includeChange ? { changes: [sample.change] } : {}) } : {}),
    });
  }

  function submitLive(event: React.FormEvent) {
    event.preventDefault();
    setParseError("");
    const now = Math.floor(Date.now() / 1000);
    const cleanService = service.trim() || "payments-api";
    onQueryLive({
      service: cleanService,
      start: now - lookbackMin * 60,
      end: now,
      title: title.trim() || `Live OTel · ${cleanService}`,
    });
  }

  return <section id="live-ingest" className="panel live-ingest-panel" aria-labelledby="live-ingest-heading">
    <div className="panel-head">
      <div>
        <h2 id="live-ingest-heading">Live OpenTelemetry ingestion</h2>
        <p className="muted" style={{ marginTop: 4, fontSize: 13 }}>
          Feed real OTLP/HTTP telemetry directly or query your live Prometheus, Loki, and Tempo stack into the incident pipeline.
        </p>
      </div>
      <button type="button" className="control icon-only" aria-label="Close Live OTel panel" onClick={onClose}>
        <CloseIcon size={16} />
      </button>
    </div>

    <div className="ingest-tabs" role="tablist" aria-label="Ingestion mode">
      <button
        ref={directTabRef}
        id="ingest-tab-direct"
        type="button"
        role="tab"
        aria-selected={tab === "direct"}
        aria-controls="ingest-panel-direct"
        tabIndex={tab === "direct" ? 0 : -1}
        className={tab === "direct" ? "ingest-tab active" : "ingest-tab"}
        onKeyDown={handleTabKeyDown}
        onClick={() => { setTab("direct"); setParseError(""); }}
      >
        <TraceIcon size={15} />
        <span>Direct OTLP JSON push</span>
      </button>
      <button
        ref={liveTabRef}
        id="ingest-tab-live"
        type="button"
        role="tab"
        aria-selected={tab === "live"}
        aria-controls="ingest-panel-live"
        tabIndex={tab === "live" ? 0 : -1}
        className={tab === "live" ? "ingest-tab active" : "ingest-tab"}
        onKeyDown={handleTabKeyDown}
        onClick={() => { setTab("live"); setParseError(""); }}
      >
        <MetricIcon size={15} />
        <span>Query live OTel stack</span>
      </button>
    </div>

    {tab === "direct" ? (
      <div role="tabpanel" id="ingest-panel-direct" aria-labelledby="ingest-tab-direct">
      <form onSubmit={submitDirect} className="ingest-form">
        <div className="ingest-fields">
          <label>
            <span>Service name</span>
            <input value={service} onChange={(e) => setService(e.target.value)} maxLength={64} required />
          </label>
          <label>
            <span>Upstream peer (optional change)</span>
            <input value={peer} onChange={(e) => { setPeer(e.target.value); setIncludeChange(false); }} maxLength={64} />
          </label>
          <label>
            <span>Incident title</span>
            <input value={title} onChange={(e) => setTitle(e.target.value)} maxLength={128} />
          </label>
        </div>

        <div className="ingest-toolbar">
          <button type="button" className="control compact" disabled={busy} onClick={loadSample}>
            Load sample OTLP outage
          </button>
          <button type="button" className="control compact" disabled={busy} onClick={() => fileRef.current?.click()}>
            Upload .json file
          </button>
          <input
            ref={fileRef}
            type="file"
            accept=".json,application/json"
            hidden
            onChange={(e) => {
              const file = e.currentTarget.files?.[0];
              e.currentTarget.value = "";
              handleFileUpload(file);
            }}
          />
          {isSample && <label className="checkbox-inline">
            <input type="checkbox" checked={includeChange} onChange={(e) => setIncludeChange(e.target.checked)} />
            <span>Attach synthetic <code>DestinationRule</code> diff to this sample</span>
          </label>}
        </div>

        {uploadedFile ? (
          <div className="readout mono" style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12 }}>
            <span>
              Loaded file: <strong>{uploadedFile.name}</strong> ({(uploadedFile.size / (1024 * 1024)).toFixed(2)} MB) · ready to analyze
            </span>
            <button type="button" className="control compact" onClick={() => setUploadedFile(null)}>Clear file</button>
          </div>
        ) : (
          <label className="ingest-textarea-label">
            <span>OTLP/HTTP JSON or CHA-BAGAN compact dataset JSON (<code>resourceSpans</code> / <code>request_observations</code>)</span>
            <textarea
              rows={8}
              value={otlpText}
              onChange={(e) => { setOtlpText(e.target.value); setIncludeChange(false); }}
              placeholder='{"resourceSpans":[...],"resourceMetrics":[...],"resourceLogs":[...]}'
              spellCheck={false}
            />
          </label>
        )}

        {parseError && <p className="guard-alert severe" role="alert">{parseError}</p>}

        <div className="decision-actions">
          <button type="submit" className="control primary" disabled={busy || (!uploadedFile && !otlpText.trim())}>
            <PlayIcon size={13} />
            <span>{busy ? "Analyzing…" : isSample ? "Analyze synthetic OTLP sample" : "Ingest telemetry & analyze"}</span>
          </button>
          <span className="muted mono" style={{ alignSelf: "center" }}>POST /incidents/ingest/otlp · OTLP or compact JSON · max 8 MiB</span>
        </div>
      </form>
      </div>
    ) : (
      <div role="tabpanel" id="ingest-panel-live" aria-labelledby="ingest-tab-live">
      <form onSubmit={submitLive} className="ingest-form">
        <div className="ingest-fields">
          <label>
            <span>Service name</span>
            <input value={service} onChange={(e) => setService(e.target.value)} maxLength={64} required />
          </label>
          <label>
            <span>Lookback window</span>
            <select className="control" value={lookbackMin} onChange={(e) => setLookbackMin(Number(e.target.value))}>
              <option value={5}>Last 5 minutes</option>
              <option value={15}>Last 15 minutes</option>
              <option value={30}>Last 30 minutes</option>
              <option value={60}>Last 60 minutes</option>
            </select>
          </label>
          <label>
            <span>Incident title</span>
            <input value={title} onChange={(e) => setTitle(e.target.value)} maxLength={128} />
          </label>
        </div>

        <div className="readout mono" style={{ marginTop: 4 }}>
          OTLP Collector HTTP: http://127.0.0.1:4318/v1/&#123;traces,metrics,logs&#125; · CLI: uv run python scripts/send_otlp_demo.py --mode collector
        </div>

        <div className="decision-actions">
          <button type="submit" className="control primary" disabled={busy}>
            <PlayIcon size={13} />
            <span>{busy ? "Querying stack…" : "Query live OTel & open incident"}</span>
          </button>
          <span className="muted mono" style={{ alignSelf: "center" }}>Requires CHA_BAGAN_TELEMETRY_MODE=live</span>
        </div>
      </form>
      </div>
    )}
  </section>;
}
