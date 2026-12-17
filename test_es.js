// Spanish sheet: place-type detection (esSections) and time phase (esPhase).
// Runs the pure block of app/static/app.js between the ES LOGIC markers:  node test_es.js
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(__dirname + "/app/static/app.js", "utf8");
const m = /ES LOGIC BEGIN[^\n]*\n([\s\S]*?)\/\* ===== ES LOGIC END/.exec(src);
assert(m, "ES LOGIC block not found");
const ctx = {};
vm.createContext(ctx);
vm.runInContext(m[1] + "\nthis.esSections = esSections; this.esPhase = esPhase;", ctx);
const { esSections, esPhase } = ctx;
const sec = (category, title, location) => Array.from(esSections({ category, title, location: location || "" }));

const cases = [
  ["museum",      sec("sight", "普拉多博物館", "Museo del Prado, Calle de Ruiz de Alarcón 23"), ["museum"]],
  ["church",      sec("sight", "托雷多大教堂", "Catedral Primada, Toledo"), ["church"]],
  ["show",        sec("sight", "佛朗明哥表演", "Tablao Flamenco"), ["show"]],
  ["meal+market", sec("meal", "午餐", "Mercado de San Miguel, Plaza de San Miguel"), ["meal", "market"]],
  ["supermarket", sec("sight", "超市大採買", "Mercadona"), ["supermarket", "shop"]],
  ["airport",     sec("transport", "班機起飛", "Aeropuerto Madrid-Barajas T4"), ["airport"]],
  ["train",       sec("transport", "Avant 08292", "Estación de Atocha"), ["train"]],
  ["hotel",       sec("hotel", "飯店入住", "Hotel Gran Vía"), ["hotel", "taxi"]],
  ["meal",        sec("meal", "晚餐", "Casa Lucio"), ["meal", "wc"]],
  ["plain sight", sec("sight", "散步", "Plaza Mayor"), ["sight", "wc"]],
  ["prep",        sec("prep", "整理行李", ""), ["basic"]],
  ["shop",        sec("sight", "購物", "La Roca Village"), ["shop"]],
];
cases.forEach(([name, got, want]) => assert.deepStrictEqual(got, want, name));

// phase: 60 min event, start 1000000, end start+3600 (leave margin = max(15min, 25%) = 15 min)
const S = 1000000, ev = { start_ts: S, end_ts: S + 3600 };
const ph = [
  ["start-10min", S - 600, "arrive"],
  ["start+5min",  S + 300, "arrive"],
  ["middle",      S + 1800, "during"],
  ["end-5min",    S + 3600 - 300, "leave"],
  ["end-30min",   S + 3600 - 1800, "during"],
];
ph.forEach(([name, now, want]) => assert.strictEqual(esPhase(ev, now), want, name));
// long event: margin is 25% of 4h = 60min
const long = { start_ts: S, end_ts: S + 14400 };
assert.strictEqual(esPhase(long, S + 14400 - 3000), "leave", "long, 50 min before end");
assert.strictEqual(esPhase(long, S + 14400 - 4000), "during", "long, 67 min before end");
// no end time: arrive for 15 min, then during
assert.strictEqual(esPhase({ start_ts: S, end_ts: null }, S + 600), "arrive");
assert.strictEqual(esPhase({ start_ts: S, end_ts: null }, S + 1000), "during");
console.log("test_es.js ok: " + cases.length + " place types, " + (ph.length + 4) + " phases");
