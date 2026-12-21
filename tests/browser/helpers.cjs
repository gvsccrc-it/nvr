const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const fs = require("node:fs");
const { test: plain, expect } = require("playwright/test");
const { installBridge } = require("./native_bridge.cjs");
const { loadFixtureEnvironment } = require("./fixture_environment.cjs");

// NVR_APP_MODE=1 runs every journey as the native app does: its user agent (see playwright.config.cjs) and a stand-in for Capacitor's bridge.
const base = process.env.NVR_APP_MODE ? plain.extend({ context: async ({ context }, use) => { await context.addInitScript(installBridge); await use(context); } }) : plain;

const FIXTURE_ENVIRONMENT = loadFixtureEnvironment();
const FIXTURE_PASSWORD = fs.readFileSync(FIXTURE_ENVIRONMENT.NVR_BROWSER_FIXTURE_PASSWORD_PATH, "utf8").trim();
const MANIFEST_PATH = FIXTURE_ENVIRONMENT.NVR_BROWSER_FIXTURE_MANIFEST;

function seedFixtures(count, options = {}) {
  const args = ["-m", "tests.browser.seed_fixtures", "--count", String(count)];
  if (options.bulkTrigger) args.push("--bulk-trigger");
  if (options.failNameSave) args.push("--fail-name-save");
  if (options.extraGroup) args.push("--extra-group");
  if (options.freshInstall) args.push("--fresh-install");
  if (options.footage) args.push("--footage");
  if (options.longNames) args.push("--long-names");
  if (options.detections) args.push("--detections");
  if (options.alarm) args.push("--alarm");
  for (const [index, url] of Object.entries(options.streams ?? {})) args.push("--stream", `${index}=${url}`);
  for (const [index, url] of Object.entries(options.substreams ?? {})) args.push("--substream", `${index}=${url}`);
  for (const index of options.audio ?? []) args.push("--audio", String(index));
  for (const [index, url] of Object.entries(options.devices ?? {})) args.push("--device", `${index}=${url}`);
  const result = spawnSync("python", args, {
    cwd: process.cwd(),
    env: { PATH: process.env.PATH, ...FIXTURE_ENVIRONMENT },
    encoding: "utf8",
    timeout: 30_000,
  });
  assert.equal(result.status, 0, `fixture seed failed: ${result.stderr || result.stdout}`);
  return JSON.parse(fs.readFileSync(MANIFEST_PATH, "utf8"));
}

/** Feed `count` tamper-detection frames of a made-up view (normal, covered or moved) to fixture camera `camera`, as the recorder's sampler would. */
function feedTamper(camera, pattern, count = 1) {
  const args = ["-m", "tests.browser.feed_tamper", "--camera", String(camera), "--pattern", pattern, "--count", String(count)];
  const result = spawnSync("python", args, { cwd: process.cwd(), env: { PATH: process.env.PATH, ...FIXTURE_ENVIRONMENT }, encoding: "utf8", timeout: 30_000 });
  assert.equal(result.status, 0, `feeding tamper frames failed: ${result.stderr || result.stdout}`);
  return JSON.parse(result.stdout);
}

/** Give fixture camera `camera` a 48-hour history of writing `tbPerDay` terabytes a day, for the retention forecast. */
function writeHistory(camera, tbPerDay) {
  const result = spawnSync("python", ["-m", "tests.browser.seed_disks", "history", "--camera", String(camera), "--tb-per-day", String(tbPerDay)],
    { cwd: process.cwd(), env: { PATH: process.env.PATH, ...FIXTURE_ENVIRONMENT }, encoding: "utf8", timeout: 30_000 });
  assert.equal(result.status, 0, `writing history failed: ${result.stderr || result.stdout}`);
  return JSON.parse(result.stdout);
}

/** Store a fixture SMART reading ("failing" or "healthy") for the default volume's disk. */
function smartReading(state) {
  const result = spawnSync("python", ["-m", "tests.browser.seed_disks", "smart", "--state", state],
    { cwd: process.cwd(), env: { PATH: process.env.PATH, ...FIXTURE_ENVIRONMENT }, encoding: "utf8", timeout: 30_000 });
  assert.equal(result.status, 0, `storing a SMART reading failed: ${result.stderr || result.stdout}`);
  return JSON.parse(result.stdout);
}

/** Give fixture cameras 1-3 tracks with known attributes and pictures, and analysis coverage with a failed hour on camera 1 and none on camera 3. */
function seedSearchTracks() {
  const result = spawnSync("python", ["-m", "tests.browser.seed_search"], { cwd: process.cwd(), env: { PATH: process.env.PATH, ...FIXTURE_ENVIRONMENT }, encoding: "utf8", timeout: 60_000 });
  assert.equal(result.status, 0, `seeding search tracks failed: ${result.stderr || result.stdout}`);
  return JSON.parse(result.stdout);
}

/** Two 40-day-old footage segments (real files) on camera 1, for storage tiering. */
function seedTiering() {
  const result = spawnSync("python", ["-m", "tests.browser.seed_tiering"], { cwd: process.cwd(), env: { PATH: process.env.PATH, ...FIXTURE_ENVIRONMENT }, encoding: "utf8", timeout: 60_000 });
  assert.equal(result.status, 0, `seeding tiering footage failed: ${result.stderr || result.stdout}`);
  return JSON.parse(result.stdout);
}

/** A person in view of camera 1 right now, off to the right of the picture: returns the track's id. */
function seedTracking() {
  const result = spawnSync("python", ["-m", "tests.browser.seed_tracking"], { cwd: process.cwd(), env: { PATH: process.env.PATH, ...FIXTURE_ENVIRONMENT }, encoding: "utf8", timeout: 60_000 });
  assert.equal(result.status, 0, `seeding a tracked person failed: ${result.stderr || result.stdout}`);
  return JSON.parse(result.stdout);
}

/** Put the fixture NVR into a failover state: "takeover" makes it a standby that took over two minutes ago. */
function seedFailover(state) {
  const result = spawnSync("python", ["-m", "tests.browser.seed_failover", state], { cwd: process.cwd(), env: { PATH: process.env.PATH, ...FIXTURE_ENVIRONMENT }, encoding: "utf8", timeout: 60_000 });
  assert.equal(result.status, 0, `seeding failover failed: ${result.stderr || result.stdout}`);
}

/** With no arguments, four plate reads (with crops) on cameras 1 and 2, newest first AB12CDE, AB1ZCDE, KT55QRS, ZZ99ZZZ; seedPlates("read", plate, camera) stores one more read now, raising the rules that watch it. */
function seedPlates(...read) {
  const result = spawnSync("python", ["-m", "tests.browser.seed_plates", ...read.map(String)], { cwd: process.cwd(), env: { PATH: process.env.PATH, ...FIXTURE_ENVIRONMENT }, encoding: "utf8", timeout: 60_000 });
  assert.equal(result.status, 0, `seeding plate reads failed: ${result.stderr || result.stdout}`);
  return JSON.parse(result.stdout);
}

/** Cameras 1 and 2 get health values (one model, two firmware versions) and recorder counters; camera 3 reports nothing. */
function seedHealth() {
  const result = spawnSync("python", ["-m", "tests.browser.seed_health"], { cwd: process.cwd(), env: { PATH: process.env.PATH, ...FIXTURE_ENVIRONMENT }, encoding: "utf8", timeout: 60_000 });
  assert.equal(result.status, 0, `seeding camera health failed: ${result.stderr || result.stdout}`);
  return JSON.parse(result.stdout);
}

/** Camera 1 gets three alarms, a recording gap, an incident, and a digest of them. */
function seedDigest() {
  const result = spawnSync("python", ["-m", "tests.browser.seed_digest"], { cwd: process.cwd(), env: { PATH: process.env.PATH, ...FIXTURE_ENVIRONMENT }, encoding: "utf8", timeout: 60_000 });
  assert.equal(result.status, 0, `seeding the digest failed: ${result.stderr || result.stdout}`);
  return JSON.parse(result.stdout);
}

/** Detections on camera 1 that line up with its footage (seconds from the anchor), for the Playback object-track journeys. */
function seedOverlayTracks(anchor) {
  const result = spawnSync("python", ["-m", "tests.browser.seed_overlay", "--anchor", anchor], { cwd: process.cwd(), env: { PATH: process.env.PATH, ...FIXTURE_ENVIRONMENT }, encoding: "utf8", timeout: 60_000 });
  assert.equal(result.status, 0, `seeding overlay detections failed: ${result.stderr || result.stdout}`);
  return JSON.parse(result.stdout);
}

/** Eleven open incidents and eight export jobs, for the status panel journeys. */
function seedStatus() {
  const result = spawnSync("python", ["-m", "tests.browser.seed_status"], { cwd: process.cwd(), env: { PATH: process.env.PATH, ...FIXTURE_ENVIRONMENT }, encoding: "utf8", timeout: 60_000 });
  assert.equal(result.status, 0, `seeding the status panel failed: ${result.stderr || result.stdout}`);
  return JSON.parse(result.stdout);
}

/** A recorded break in fixture camera 1's signed footage chain, with its incident (#507). */
function seedChainBreak() {
  const result = spawnSync("python", ["-m", "tests.browser.seed_status", "--chain-break"], { cwd: process.cwd(), env: { PATH: process.env.PATH, ...FIXTURE_ENVIRONMENT }, encoding: "utf8", timeout: 60_000 });
  assert.equal(result.status, 0, `seeding a chain break failed: ${result.stderr || result.stdout}`);
  return JSON.parse(result.stdout);
}

/** One open incident saying a camera's disk cannot keep its retention policy, and no other (#731). */
function seedStorageShort() {
  const result = spawnSync("python", ["-m", "tests.browser.seed_status", "--storage-short"], { cwd: process.cwd(), env: { PATH: process.env.PATH, ...FIXTURE_ENVIRONMENT }, encoding: "utf8", timeout: 60_000 });
  assert.equal(result.status, 0, `seeding a retention shortfall failed: ${result.stderr || result.stdout}`);
  return JSON.parse(result.stdout);
}

/** Give fixture camera `camera` a camera address, an ONVIF login and/or an ONVIF device address, for the hardening checks. */
function weakenCamera(camera, { ip, onvifUser, onvifPassword, device } = {}) {
  const args = ["-m", "tests.browser.seed_hardening", "--camera", String(camera)];
  if (ip) args.push("--ip", ip);
  if (onvifUser) args.push("--onvif-user", onvifUser, "--onvif-password", onvifPassword ?? "");
  if (device) args.push("--device", device);
  const result = spawnSync("python", args, { cwd: process.cwd(), env: { PATH: process.env.PATH, ...FIXTURE_ENVIRONMENT }, encoding: "utf8", timeout: 30_000 });
  assert.equal(result.status, 0, `weakening a camera failed: ${result.stderr || result.stdout}`);
  return JSON.parse(result.stdout);
}

/** Raise a new alarm on fixture camera `camera` from a rule that pops into Live, with those neighbours. */
function raiseAlarm(camera, { neighbours = [], rule = "Gate entry" } = {}) {
  const args = ["-m", "tests.browser.raise_alarm", "--camera", String(camera), "--neighbours", neighbours.join(","), "--rule", rule];
  const result = spawnSync("python", args, { cwd: process.cwd(), env: { PATH: process.env.PATH, ...FIXTURE_ENVIRONMENT }, encoding: "utf8", timeout: 30_000 });
  assert.equal(result.status, 0, `raising an alarm failed: ${result.stderr || result.stdout}`);
  return JSON.parse(result.stdout);
}

function median(values) {
  const sorted = [...values].sort((a, b) => a - b);
  const middle = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[middle] : (sorted[middle - 1] + sorted[middle]) / 2;
}

function percentile(values, percent) {
  const sorted = [...values].sort((a, b) => a - b);
  return sorted[Math.ceil((percent / 100) * sorted.length) - 1];
}

function writeAcceptanceMeasurements(record) {
  const output = "test-results/camera-admin-acceptance-measurements.json";
  fs.mkdirSync("test-results", { recursive: true });
  fs.writeFileSync(output, `${JSON.stringify(record, null, 2)}\n`, { mode: 0o600 });
  return output;
}

/** Sign in to the web interface. */
async function signInNext(page, username = "camera-admin") {
  await page.goto("/");
  await page.getByLabel("Username").fill(username);
  await page.getByLabel("Password").fill(FIXTURE_PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("navigation", { name: "Workspaces" })).toBeVisible();
}

/** Record every live WebSocket the page opens, by camera. */
function trackLiveSockets(page) {
  const sockets = [];
  page.on("websocket", socket => {
    const match = /\/api\/cameras\/([^/]+)\/live\/stream/.exec(socket.url());
    if (!match) return;
    const entry = { cameraId: decodeURIComponent(match[1]), url: socket.url(), closed: false };
    socket.on("close", () => { entry.closed = true; });
    sockets.push(entry);
  });
  return {
    opened: cameraId => sockets.filter(entry => !cameraId || entry.cameraId === cameraId).length,
    open: cameraId => sockets.filter(entry => !entry.closed && (!cameraId || entry.cameraId === cameraId)).length,
  };
}

async function signInAs(browser, baseURL, username) {
  const context = await browser.newContext({ baseURL });
  const page = await context.newPage();
  await page.goto("/");
  await page.getByLabel("Username").fill(username);
  await page.getByLabel("Password").fill(FIXTURE_PASSWORD);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page.getByRole("navigation", { name: "Workspaces" })).toBeVisible();
  return { context, page };
}
/** The link for a Settings category, opening its group in the navigation first when it is folded away. */
async function settingsLink(page, label) {
  const nav = page.getByRole("navigation", { name: "Settings categories" });
  const link = nav.getByRole("link", { name: label });
  await nav.waitFor(); // The groups are right from the first render, so look only once it is there
  // A link inside a folded group is not in the accessibility tree, so the group is found by the link's text instead. Ask the group whether it is open,
  // not whether the link is visible yet: a link that has not painted in an open group must not make this click the group shut.
  const group = nav.locator("details").filter({ has: page.locator("a", { hasText: label }) });
  if (await group.count() && !(await group.evaluate(element => element.open))) await group.locator("summary").click();
  await link.waitFor();
  return link;
}

module.exports = { test: base, settingsLink, expect, FIXTURE_PASSWORD, seedFixtures, raiseAlarm, feedTamper, writeHistory, smartReading, weakenCamera, seedSearchTracks, seedPlates, seedFailover, seedTiering, seedTracking, seedDigest, seedHealth, seedStatus, seedChainBreak, seedStorageShort, seedOverlayTracks, signInNext, signInAs, trackLiveSockets, median, percentile, writeAcceptanceMeasurements };
