import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";

const require = createRequire(import.meta.url);
const { chromium } = require("playwright");
const origin = "http://127.0.0.1:8080";
const project = process.env.CHA_BAGAN_HA_TEST_PROJECT || "cha-bagan-sse-test";
assert.match(project, /^cha-bagan-sse-[a-z0-9-]+$/);

function resolveDockerBin() {
  const configured = process.env.CHA_BAGAN_DOCKER_BIN;
  if (configured) {
    assert.ok(path.isAbsolute(configured), "CHA_BAGAN_DOCKER_BIN must be an absolute path");
    return configured;
  }
  const candidates = process.platform === "win32"
    ? ["C:\\Program Files\\Docker\\Docker\\resources\\bin\\docker.exe"]
    : ["/usr/bin/docker", "/usr/local/bin/docker", "/opt/homebrew/bin/docker"];
  const found = candidates.find((candidate) => existsSync(candidate));
  assert.ok(found, `Docker binary not found in fixed system paths: ${candidates.join(", ")}`);
  return found;
}

const DOCKER_BIN = resolveDockerBin();

function compose(...args) {
  return execFileSync(DOCKER_BIN, ["compose", "-p", project, "-f", "infra/docker-compose.ha.yml", ...args], {
    encoding: "utf8", stdio: ["ignore", "pipe", "pipe"], timeout: 45000,
  });
}

async function eventually(check, label, timeout = 20000) {
  const until = Date.now() + timeout;
  while (Date.now() < until) {
    try { if (await check()) return; } catch { /* During restart, allow transport errors. */ }
    await delay(250);
  }
  throw new Error(`Timed out waiting for ${label}`);
}

async function api(path, payload, expected = 200) {
  const response = await fetch(`${origin}${path}`, payload === undefined ? undefined : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
  });
  const result = await response.json();
  assert.equal(response.status, expected, JSON.stringify(result));
  return result;
}

function postToSecondReplica(path, payload) {
  const python = `import json, sys, urllib.request
response = urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:8765' + sys.argv[1], data=sys.argv[2].encode(), headers={'Content-Type': 'application/json'}), timeout=15)
print(response.read().decode())`;
  return JSON.parse(compose("exec", "-T", "api-2", "python", "-c", python, path, JSON.stringify(payload)));
}

function watchFrames(path, lastId, names) {
  return (async () => {
    const response = await fetch(`${origin}${path}`, {
      headers: { "Last-Event-ID": lastId }, signal: AbortSignal.timeout(15000),
    });
    assert.equal(response.status, 200);
    assert.match(response.headers.get("content-type"), /^text\/event-stream/);
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    const wanted = new Set(names);
    let latest = BigInt(lastId);
    let buffered = "";
    try {
      while (wanted.size) {
        const { value, done } = await reader.read();
        assert.equal(done, false, "Connection ended before replay was complete");
        buffered += value;
        const frames = buffered.split("\n\n");
        buffered = frames.pop();
        for (const frame of frames) {
          const id = frame.match(/^id: (\d+)$/m)?.[1];
          const event = frame.match(/^event: (\w+)$/m)?.[1];
          if (!id) continue;
          assert.ok(BigInt(id) > latest, "Event sequences must strictly increase");
          latest = BigInt(id);
          wanted.delete(event);
        }
      }
    } finally {
      await reader.cancel().catch(() => {});
    }
  })();
}

const browser = await chromium.launch(process.env.CHA_BAGAN_BROWSER_CHANNEL
  ? { channel: process.env.CHA_BAGAN_BROWSER_CHANNEL } : {});
try {
  // The named test project has its own database. Reset it so Scenario A can be rerun.
  compose("stop", "api-2", "worker");
  compose("exec", "-T", "api-1", "python", "-c",
    "import os; from pathlib import Path; from cha_bagan.adapters.driven.persistence.sqlite_store import SQLiteAuditStore; SQLiteAuditStore(Path(os.environ['CHA_BAGAN_DB'])).reset()");
  const page = await browser.newPage();
  const errors = [];
  page.on("pageerror", (error) => errors.push(String(error)));
  const initial = page.waitForResponse((response) => response.url() === `${origin}/platform/stream` && response.ok());
  await page.goto(origin);
  assert.equal(await (await initial).headerValue("x-cha-bagan-instance"), "api-1");
  const [, a] = await Promise.all([
    eventually(async () => (await page.getByLabel("Live updates").textContent()) === "Connected", "initial stream"),
    api("/scenarios/A/run", { source: "synthetic" }, 201),
  ]);
  const path = `/incidents/${a.incident_id}`;
  const list = page.getByLabel("Open recent incident");
  await list.locator(`option[value="${a.incident_id}"]`).waitFor({ state: "attached" });
  const scoped = page.waitForResponse((response) => response.url() === origin + path + "/stream" && response.ok());
  await list.selectOption(a.incident_id);
  assert.equal(await (await scoped).headerValue("x-cha-bagan-instance"), "api-1");
  const b = await api("/scenarios/B/run", { source: "synthetic" }, 201);
  await list.locator(`option[value="${b.incident_id}"]`).waitFor({ state: "attached" });
  await list.selectOption(b.incident_id);
  await page.waitForURL(`**?incident=${b.incident_id}`);
  await list.selectOption(a.incident_id);
  await page.waitForURL(`**?incident=${a.incident_id}`);
  await page.getByLabel("Operator name").fill("sse-approved-operator");

  compose("start", "api-2");
  await eventually(() => compose("exec", "-T", "api-2", "python", "-c",
    "import urllib.request; assert urllib.request.urlopen('http://127.0.0.1:8765/ready',timeout=1).status == 200; print('ready')"), "api-2 ready");
  postToSecondReplica(`${path}/approvals`, { actor: "sse-approved-operator", decision: "approve" });
  await page.getByRole("button", { name: "Run approved action" }).waitFor();
  assert.equal(await page.getByLabel("Operator name").inputValue(), "sse-approved-operator");
  postToSecondReplica("/control/kill-switch", { active: true, actor: "sse-remote", rationale: "verify cross-replica SSE" });
  await page.getByText("Kill Switch ON (L0)", { exact: true }).waitFor();
  postToSecondReplica("/control/kill-switch", { active: false, actor: "sse-remote", rationale: "restore safe demo state" });
  await page.getByRole("button", { name: "Run approved action" }).waitFor();
  console.log("Cross-replica incident list, selection, approval and safety control updated with operator context intact.");

  const reconnect = page.waitForResponse((response) => response.url() === origin + path + "/stream" && response.ok()
    && response.headers()["x-cha-bagan-instance"] === "api-2");
  compose("kill", "api-1");
  const newStream = await reconnect;
  const previous = await newStream.request().headerValue("last-event-id");
  assert.match(previous, /^[0-9]+$/);
  await eventually(async () => (await page.getByLabel("Live updates").textContent()) === "Connected", "browser reconnect");
  await page.getByRole("button", { name: "Run approved action" }).click();
  await eventually(async () => (await page.getByLabel("Latest worker job").textContent()).includes("PENDING"), "queued job");
  compose("start", "worker");
  await eventually(async () => (await page.getByLabel("Latest worker job").textContent()).includes("COMPLETED"), "worker completion");
  await page.locator("#overview").getByRole("button", { name: "Verify observed recovery" }).click();
  await page.locator("#overview").getByRole("button", { name: "Close incident" }).click();
  await eventually(async () => (await api(path)).status === "RESOLVED", "resolved incident");
  const duplicate = await api(`${path}/actions`, {
    target: a.plan.target, revision: a.plan.revision, idempotency_key: `rollback-${a.incident_id}`,
  });
  assert.equal(duplicate.replayed, true);
  const history = await api(`/history/${a.incident_id}`);
  assert.equal(history.filter(({ event_type }) => event_type === "action_applied").length, 1);
  await watchFrames(path + "/stream", previous, ["action_queued", "worker_job_claimed", "worker_job_completed",
    "verification_started", "recovery_verified", "incident_resolved"]);
  console.log(`HAProxy reconnected to api-2 with Last-Event-ID=${previous}. Queued job completed, verified and closed.`);

  const other = await browser.newPage();
  await other.route(/\/stream$/, (route) => route.abort());
  await other.goto(`${origin}/?incident=${a.incident_id}`);
  await eventually(async () => (await other.getByLabel("Live updates").textContent()) === "Polling Fallback", "REST fallback");
  await api(`${path}/reopen`, { actor: "sse-reopen", role: "sre-oncall", rationale: "verify fallback polling" });
  await eventually(async () => (await other.getByLabel("Open recent incident")
    .locator(`option[value="${a.incident_id}"]`).textContent()).includes("ATTRIBUTING"), "reopened status from polling");
  assert.equal(errors.length, 0, errors.join("\n"));
  console.log("A second operator received the reopened incident through REST fallback with SSE blocked.");
} finally {
  await browser.close();
  compose("start", "api-1", "api-2", "worker");
}
