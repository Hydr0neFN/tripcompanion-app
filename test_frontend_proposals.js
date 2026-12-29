// Frontend checks for deep links (#ev=), edit proposals, owner review, and MCP setup UI.
// Run:  node test_frontend_proposals.js
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(__dirname + "/app/static/app.js", "utf8");
const html = fs.readFileSync(__dirname + "/app/templates/index.html", "utf8");

// Required strings / endpoints / handlers
const requiredInJs = [
  "function parseDeepLinkId",
  "#ev=",
  "history.replaceState",
  "hashchange",
  "/api/proposals",
  "/approve",
  "/reject",
  "/api/mcp/setup-code",
  "/api/mcp/grants",
  "建議修改",
  "建議刪除這個行程",
  "建議新增行程",
  "待審",
  "核准",
  "退回",
  "Claude 連線",
  "給誰用",
  "產生連線碼",
  "我的建議",
  "已送出，等管理者核准",
  "現在離線，連上網路再送出",
  "pending_proposals",
  "state.owner",
  "state.editing",
  "退回原因：",
  "確定要建議刪除「\" + ev.title + \"」嗎？",
];
requiredInJs.forEach((s) => {
  assert(src.includes(s), "missing in app.js: " + s);
});

// Item 1: expired-session login redirects preserve location.hash inside encodeURIComponent
const loginRedirects = src.match(/location\.replace\("\/_hgn\/login\?next=" \+ encodeURIComponent\([^)]+\)\);/g) || [];
assert.strictEqual(loginRedirects.length, 2, "expected 2 login redirect calls, got " + loginRedirects.length);
loginRedirects.forEach((line) => {
  assert(
    line.includes("encodeURIComponent(location.pathname + location.search + location.hash)"),
    "login redirect missing location.hash: " + line
  );
});

// Item 4: approve and reject handlers both handle HTTP 409 by showing message and calling onReload()
const approveBlock = /api\("\/api\/proposals\/" \+ p\.id \+ "\/approve"[\s\S]*?\}\);/.exec(src);
const rejectBlock = /api\("\/api\/proposals\/" \+ p\.id \+ "\/reject"[\s\S]*?\}\);/.exec(src);
assert(approveBlock, "approve handler block not found");
assert(rejectBlock, "reject handler block not found");
[["approve", approveBlock[0]], ["reject", rejectBlock[0]]].forEach(([name, block]) => {
  assert(block.includes("status === 409"), name + " handler missing 409 check");
  assert(block.includes("toast("), name + " handler missing toast() on 409");
  assert(/if\s*\(onReload\)\s*onReload\(\)|onReload\(\)/.test(block.split("status === 409")[1]), name + " handler missing onReload() on 409");
});

// Item 6: rejection note label changed from "回覆：" to "退回原因："
assert(!src.includes("回覆："), "stale label 回覆： still present in app.js");
assert(src.includes('"prop-note", "退回原因："'), "prop-note should use 退回原因：");

// Item 7: delete-proposal confirm prompt includes 嗎
assert(!src.includes('確定要建議刪除「" + ev.title + "」？'), "stale confirm text without 嗎 still present in app.js");

// Verify #ev=<id> parser behavior directly
const m = /function parseDeepLinkId\(hashStr\) \{[\s\S]*?\n  \}/.exec(src);
assert(m, "parseDeepLinkId block not found");
const ctx = {};
vm.createContext(ctx);
vm.runInContext(m[0] + "\nthis.parseDeepLinkId = parseDeepLinkId;", ctx);
assert.strictEqual(ctx.parseDeepLinkId("#ev=42"), 42);
assert.strictEqual(ctx.parseDeepLinkId("#ev=0"), 0);
assert.strictEqual(ctx.parseDeepLinkId("#ev=abc"), null);
assert.strictEqual(ctx.parseDeepLinkId("#other=42"), null);
assert.strictEqual(ctx.parseDeepLinkId(""), null);
assert.strictEqual(ctx.parseDeepLinkId(null), null);

// Ticket button labels come from the start of the file name
const tl = /function ticketLabel\(name\) \{[\s\S]*?\n  \}/.exec(src);
assert(tl, "ticketLabel block not found");
vm.runInContext(tl[0] + "\nthis.ticketLabel = ticketLabel;", ctx);
[["ALL 12-22 來回車票（4人）.pdf", "ALL"], ["BOB 12-22 去程 2車 156.pdf", "BOB"], ["12-22 museum ticket.pdf", "museum ticket"],
 ["Luggage QR code.png", "Luggage QR code"], ["平面圖 12-23 博物館.pdf", "平面圖"]].forEach(([n, want]) =>
  assert.strictEqual(ctx.ticketLabel(n), want));

// Weather and overnight prep both need the next local calendar date across DST.
const madrid = "Europe/Madrid";
const trip = { tripTz: madrid, nightPrep: [], live: { weather: {} } };
const dates = { state: trip };
vm.createContext(dates);
const dateFns = src.match(/function (?:dateIn|dayKeyIn|nextDayKey|activeWarnings|eveningInfo)\([^\n]*\) \{[\s\S]*?\n  \}/g);
vm.runInContext(dateFns.join("\n"), dates);
const epoch = iso => Date.parse(iso) / 1000;
for (const [instant, tomorrow] of [
  ["2026-03-28T22:30Z", "2026-03-29"], // 23:30, 24 hours later it is already Monday
  ["2026-10-24T22:30Z", "2026-10-26"], // 00:30 Sunday, 24 hours later it is still Sunday
  ["2026-12-31T19:00Z", "2027-01-01"]
]) {
  dates.nowTs = () => epoch(instant);
  trip.live.weather.warnings = { [tomorrow]: [{ title: "Rain", level: "yellow" }] };
  assert.strictEqual(dates.activeWarnings().length, 1, tomorrow);
}

// The event uses summer time, but it's still Saturday night in its timezone.
const events = [
  { id: 1, day_key: "2026-03-28", start_at: "2026-03-28T15:00", tz: madrid,
    start_ts: epoch("2026-03-28T14:00Z"), end_ts: epoch("2026-03-28T15:00Z") },
  { id: 2, day_key: "2026-03-29", start_at: "2026-03-29T08:30", tz: madrid,
    start_ts: epoch("2026-03-29T06:30Z") }
];
const focus = { kind: "next", idx: 1 };
assert.strictEqual(dates.eveningInfo(events, focus, epoch("2026-03-28T22:30Z")).word, "明天");
assert.strictEqual(dates.eveningInfo(events, focus, epoch("2026-03-28T23:30Z")).word, "今天");

// Before the autumn clock change the 08:30 event is already on today's date.
const autumn = { tz: madrid, start_at: "2026-10-25T08:30", start_ts: epoch("2026-10-25T07:30Z") };
assert.strictEqual(dates.dayKeyIn(autumn, epoch("2026-10-24T22:30Z")), "2026-10-25");

// Required topbar controls in index.html
["pendingBtn", "editToggle", "mcpBtn", "myPropBtn"].forEach((id) => {
  assert(html.includes('id="' + id + '"'), "missing in index.html: #" + id);
});

console.log("test_frontend_proposals.js ok: " + requiredInJs.length + " checks, 6 parseDeepLinkId cases");
