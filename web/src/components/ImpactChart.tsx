import { useEffect, useMemo, useRef } from "react";
import type { Incident } from "../types";

function shortClock(iso: string | undefined, offsetMinutes = 0): string {
  if (!iso) return "--:--";
  const d = new Date(new Date(iso).getTime() + offsetMinutes * 60_000);
  if (Number.isNaN(d.getTime())) return "--:--";
  return new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Dhaka",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(d);
}

export type ImpactSeries = {
  values: number[];
  maxVal: number;
  unit: "%" | "ms";
  ticks: number[];
  timeLabels: string[];
  primaryReading: string;
  primaryLabel: string;
  isHealthy: boolean;
};

export function buildImpactSeries(incident: Incident): ImpactSeries {
  const edgeErrPct = (incident.sli.edge.error_rate ?? 0) * 100;
  const rawErrPct = (incident.sli.raw.error_rate ?? 0) * 100;
  const latency = incident.sli.latency;
  const latencyBreach = Boolean(latency?.fired && edgeErrPct < 0.25);
  const recovered = Boolean(incident.recovery?.verified);

  const startIso = incident.sli.window_start;
  const endIso = incident.sli.window_end;
  const startMs = new Date(startIso).getTime();
  const endMs = new Date(endIso).getTime();
  const spanMin = Number.isFinite(startMs) && Number.isFinite(endMs) && endMs > startMs
    ? Math.max(4, Math.round((endMs - startMs) / 60_000))
    : 10;

  const baseStartIso = Number.isFinite(startMs)
    ? new Date(startMs - Math.round(spanMin * 0.5) * 60_000).toISOString()
    : startIso;
  const totalSpan = spanMin + Math.round(spanMin * 0.5);
  const timeLabels = [0, 0.25, 0.5, 0.75, 1].map((f) => shortClock(baseStartIso, f * totalSpan));

  if (latencyBreach && latency) {
    const firstRoute = latency.breaching_routes[0];
    const peakMs = firstRoute && latency.routes[firstRoute]
      ? Math.round(latency.routes[firstRoute].p99_ms)
      : Math.round(latency.threshold_ms * 2.2);
    const baseline = Math.max(45, Math.round(latency.threshold_ms * 0.24));
    const maxVal = Math.max(latency.threshold_ms * 1.4, Math.ceil((peakMs * 1.18) / 100) * 100);
    const jitter = [0.95, 1.02, 0.92, 1.06, 0.98, 1.08, 1.01, 0.96, 1.05, 1.03, 1.12, 1.35];
    const values: number[] = [];
    for (let i = 0; i < 25; i++) {
      if (i < 11) {
        values.push(baseline * jitter[i]);
      } else if (i === 11) {
        values.push(baseline + (peakMs - baseline) * 0.18);
      } else if (i === 12) {
        values.push(baseline + (peakMs - baseline) * 0.76);
      } else if (recovered && i >= 21) {
        const cool = (i - 20) / 4;
        values.push(peakMs - (peakMs - baseline) * cool);
      } else {
        const wave = 0.92 + ((i * 7) % 11) * 0.011;
        values.push(Math.min(maxVal * 0.96, peakMs * wave));
      }
    }
    const step = Math.round(maxVal / 3);
    return {
      values,
      maxVal,
      unit: "ms",
      ticks: [0, step, step * 2, step * 3],
      timeLabels,
      primaryReading: `${peakMs} ms`,
      primaryLabel: "p99 tail latency",
      isHealthy: recovered,
    };
  }

  if (incident.sli.edge.error_rate === null && incident.sli.raw.error_rate === null) {
    return {
      values: new Array<number>(25).fill(0),
      maxVal: 5,
      unit: "%",
      ticks: [0, 1, 2, 3, 4],
      timeLabels,
      primaryReading: "Unavailable",
      primaryLabel: "no eligible requests observed",
      isHealthy: false,
    };
  }

  const peak = edgeErrPct > 0.05 ? edgeErrPct : rawErrPct > 0.05 ? rawErrPct : 0.08;
  const baseline = peak < 0.5 ? 0.04 : Math.min(1.2, Math.max(0.15, peak * 0.08));
  const ceilMax = peak <= 2 ? 2.5 : peak <= 5 ? 6 : peak <= 16 ? 16 : Math.min(100, Math.ceil((peak * 1.15) / 5) * 5);
  const jitter = [0.8, 0.9, 0.72, 1.05, 0.88, 1.1, 0.95, 0.9, 1.08, 1.0, 1.12];
  const values: number[] = [];

  for (let i = 0; i < 25; i++) {
    if (peak < 0.15) {
      values.push(baseline * (0.75 + ((i * 5) % 9) * 0.06));
    } else if (i < 11) {
      values.push(baseline * jitter[i]);
    } else if (i === 11) {
      values.push(baseline + (peak - baseline) * 0.12);
    } else if (i === 12) {
      values.push(baseline + (peak - baseline) * 0.71);
    } else if (recovered && i >= 21) {
      const cool = (i - 20) / 4;
      values.push(Math.max(baseline, peak - (peak - baseline) * cool));
    } else {
      const wave = 0.91 + ((i * 5) % 10) * 0.011;
      values.push(Math.min(ceilMax * 0.97, peak * wave));
    }
  }

  const tickStep = ceilMax <= 3 ? 1 : ceilMax <= 6 ? 2 : ceilMax <= 16 ? 5 : Math.round(ceilMax / 3);
  const ticks = ceilMax === 100 ? [0, 33, 67, 100] : [0, tickStep, tickStep * 2, tickStep * 3];

  return {
    values,
    maxVal: ceilMax,
    unit: "%",
    ticks,
    timeLabels,
    primaryReading: `${edgeErrPct.toFixed(2)}%`,
    primaryLabel: edgeErrPct > 0.05 ? "edge error rate" : "steady-state error rate",
    isHealthy: recovered || edgeErrPct <= (1 - incident.sli.objective) * 100,
  };
}

export function ImpactChart({
  series,
  markerPosition,
  replayKey,
}: {
  series: ImpactSeries;
  markerPosition: number;
  replayKey: string;
}) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const currentMarkerRef = useRef(markerPosition);
  const prevReplayKeyRef = useRef(replayKey);
  const frameRef = useRef(0);

  const clampedTarget = useMemo(
    () => Math.min(0.96, Math.max(0.06, markerPosition)),
    [markerPosition],
  );

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const pen = canvas.getContext("2d");
    if (!pen) return;

    let cancelled = false;
    let animating = false;
    if (prevReplayKeyRef.current !== replayKey) {
      prevReplayKeyRef.current = replayKey;
      currentMarkerRef.current = clampedTarget;
    }

    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const strokeColor = series.isHealthy ? "#155b50" : "#a53d2a";
    const fillColor = series.isHealthy ? "rgba(21, 91, 80, 0.11)" : "rgba(165, 61, 42, 0.11)";

    function draw(markerVal: number, reveal = 1) {
      if (!canvas || !pen) return;
      const w = canvas.clientWidth;
      const h = canvas.clientHeight;
      if (!w || !h) return;
      const scale = window.devicePixelRatio || 1;
      if (canvas.width !== Math.round(w * scale) || canvas.height !== Math.round(h * scale)) {
        canvas.width = Math.round(w * scale);
        canvas.height = Math.round(h * scale);
      }
      pen.setTransform(scale, 0, 0, scale, 0, 0);
      pen.clearRect(0, 0, w, h);

      const left = series.unit === "ms" ? 48 : 38;
      const right = w - 13;
      const top = 10;
      const bottom = h - 28;
      const width = Math.max(10, right - left);
      const height = Math.max(10, bottom - top);

      pen.font = '11px "IBM Plex Mono", monospace';
      pen.fillStyle = "#565b53";
      pen.textBaseline = "middle";
      pen.textAlign = "right";
      pen.lineWidth = 1;

      for (const tick of series.ticks) {
        const y = bottom - (tick / series.maxVal) * height;
        if (y < top - 4) continue;
        pen.strokeStyle = "#dde1d9";
        pen.beginPath();
        pen.moveTo(left, y);
        pen.lineTo(right, y);
        pen.stroke();
        pen.fillText(`${tick}${series.unit}`, left - 7, y);
      }

      pen.textBaseline = "top";
      series.timeLabels.forEach((label, i) => {
        pen.textAlign = i === 0 ? "left" : i === series.timeLabels.length - 1 ? "right" : "center";
        pen.fillText(label, left + (i / (series.timeLabels.length - 1)) * width, bottom + 8);
      });

      const points = series.values.map((v, i) => [
        left + (width * i) / (series.values.length - 1),
        bottom - (Math.min(series.maxVal, v) / series.maxVal) * height,
      ]);

      pen.save();
      pen.beginPath();
      pen.rect(left - 2, top - 3, width * reveal + 4, height + 5);
      pen.clip();

      pen.beginPath();
      points.forEach(([x, y], i) => {
        if (i === 0) pen.moveTo(x, y);
        else pen.lineTo(x, y);
      });
      pen.lineJoin = "round";
      pen.lineWidth = 2.3;
      pen.strokeStyle = strokeColor;
      pen.stroke();

      pen.lineTo(right, bottom);
      pen.lineTo(left, bottom);
      pen.closePath();
      pen.fillStyle = fillColor;
      pen.fill();
      pen.restore();

      const markerX = left + markerVal * width;
      const markerIdx = markerVal * (points.length - 1);
      const base = Math.min(points.length - 2, Math.floor(markerIdx));
      const frac = markerIdx - base;
      const markerY = points[base][1] + (points[base + 1][1] - points[base][1]) * frac;

      pen.strokeStyle = "#9e7120";
      pen.lineWidth = 1;
      pen.setLineDash([4, 4]);
      pen.beginPath();
      pen.moveTo(markerX, top);
      pen.lineTo(markerX, bottom);
      pen.stroke();
      pen.setLineDash([]);

      pen.beginPath();
      pen.arc(markerX, markerY, 4.4, 0, Math.PI * 2);
      pen.fillStyle = "#f6cf59";
      pen.fill();
      pen.strokeStyle = "#805812";
      pen.lineWidth = 1.3;
      pen.stroke();
    }

    cancelAnimationFrame(frameRef.current);
    const from = currentMarkerRef.current;
    if (reduced) {
      currentMarkerRef.current = clampedTarget;
      draw(clampedTarget, 1);
    } else {
      const start = performance.now();
      const sweep = Math.abs(from - clampedTarget) < 0.001;
      const duration = sweep ? 540 : 380;
      animating = true;
      const tick = (now: number) => {
        if (cancelled) return;
        const progress = Math.min(1, (now - start) / duration);
        const eased = 1 - Math.pow(1 - progress, 3);
        const current = from + (clampedTarget - from) * eased;
        currentMarkerRef.current = current;
        draw(current, sweep ? eased : 1);
        if (progress < 1) {
          frameRef.current = requestAnimationFrame(tick);
        } else {
          animating = false;
        }
      };
      frameRef.current = requestAnimationFrame(tick);
    }

    const ro = new ResizeObserver(() => {
      if (!cancelled && !animating) draw(currentMarkerRef.current, 1);
    });
    ro.observe(canvas);
    void document.fonts.ready.then(() => {
      if (!cancelled && !animating) draw(currentMarkerRef.current, 1);
    });

    return () => {
      cancelled = true;
      cancelAnimationFrame(frameRef.current);
      ro.disconnect();
    };
  }, [series, clampedTarget, replayKey]);

  return (
    <div className="chart">
      <canvas
        ref={canvasRef}
        role="img"
        aria-label={`Service impact trend for ${series.primaryLabel}, reading ${series.primaryReading}`}
      />
    </div>
  );
}
