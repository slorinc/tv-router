import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const html = readFileSync(new URL("../app/static/index.html", import.meta.url), "utf8");
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];

function page() {
  const elements = new Map([...html.matchAll(/id="([^"]+)"/g)].map(([, id]) => [id, {
    textContent: "", className: "", value: "", disabled: false,
    classList: { remove() {}, toggle() {} },
    replaceChildren() {},
  }]));
  const context = vm.createContext({
    document: {
      getElementById(id) {
        assert.ok(elements.has(id), `Unknown element ${id}`);
        return elements.get(id);
      },
    },
    localStorage: { getItem: () => null },
    fetch: () => new Promise(() => {}),
    setInterval: () => 0,
  });
  vm.runInContext(script, context);
  const defaults = {
    phase: "direct", desired_region: null, connection: null, message: "",
    rx: 12_000_000, tx: 3_000_000, traffic_available: true,
    tv_link: true, credentials: true, public_ip: null,
  };
  return {
    elements,
    show(overrides, time) {
      context.nextStatus = { ...defaults, ...overrides };
      context.sampleTime = time;
      vm.runInContext("st = nextStatus; if (sampleTime !== undefined) updateTraffic(st, sampleTime); renderStatus();", context);
      return elements.get("detail").textContent;
    },
  };
}

function render(overrides) {
  const ui = page();
  ui.show(overrides);
  return ui.elements;
}

for (const phase of ["direct", "fallback", "connecting"]) {
  test(`${phase} displays TV download and upload totals`, () => {
    const elements = render({ phase, desired_region: phase === "direct" ? null : "nl" });
    assert.match(elements.get("detail").textContent, /TV link totals/);
    assert.match(elements.get("detail").textContent, /↓12\.0 MB ↑3\.0 MB/);
  });
}

test("connected retains the existing VPN traffic and handshake display", () => {
  const elements = render({
    phase: "connected", handshake_age: 10,
    connection: { country: "NL", region_name: "NL Amsterdam", server_cn: "Server-test" },
  });
  const detail = elements.get("detail").textContent;
  assert.match(detail, /VPN on · Server-test/);
  assert.match(detail, /handshake 10s ago/);
  assert.match(detail, /↓12\.0 MB ↑3\.0 MB/);
  assert.doesNotMatch(detail, /TV link totals/);
});

test("missing counters display unavailable rather than misleading totals", () => {
  const elements = render({ traffic_available: false, rx: 0, tx: 0 });
  assert.match(elements.get("detail").textContent, /Traffic unavailable/);
  assert.doesNotMatch(elements.get("detail").textContent, /[↓↑]/);
});

test("direct throughput uses byte deltas over actual elapsed time", () => {
  const ui = page();
  assert.match(ui.show({}, 1000), /Current · measuring/);
  assert.match(ui.show({ rx: 18_000_000, tx: 3_375_000 }, 4000),
    /Current · ↓16\.0 Mbps ↑1\.0 Mbps/);
  assert.match(ui.show({ rx: 18_000_000, tx: 3_375_000 }, 7000),
    /Current · ↓0 kbps ↑0 kbps/);
});

test("VPN throughput uses tunnel counters and starts fresh on connection change", () => {
  const ui = page();
  const connection = { country: "NL", region_name: "NL Amsterdam", server_cn: "Server-test", since: 1, peer_ip: "10.0.0.1" };
  const vpn = { phase: "connected", connection };
  assert.match(ui.show(vpn, 1000), /Current · measuring/);
  assert.match(ui.show({ ...vpn, rx: 12_300_000, tx: 3_030_000 }, 4000),
    /Current · ↓800 kbps ↑80 kbps/);
  assert.match(ui.show({ ...vpn, connection: { ...connection, since: 2 }, rx: 20_000_000 }, 7000),
    /Current · measuring/);
  assert.match(ui.show({ rx: 30_000_000 }, 10000), /Current · measuring/);
});

test("counter resets, missing samples and long gaps do not produce misleading speeds", () => {
  const ui = page();
  ui.show({}, 1000);
  assert.match(ui.show({ rx: 1, tx: 1 }, 4000), /Current · measuring/);
  assert.match(ui.show({ rx: 4, tx: 4, traffic_available: false }, 7000), /Traffic unavailable/);
  assert.match(ui.show({ rx: 5, tx: 5 }, 10000), /Current · measuring/);
  assert.match(ui.show({ rx: 100, tx: 100 }, 22000), /Current · measuring/);
});

test("connected view shows bypass totals and current rates in parentheses", () => {
  const ui = page();
  const vpn = {
    phase: "connected",
    connection: { country: "NL", region_name: "NL Amsterdam", server_cn: "Server-test", since: 1 },
    bypass: { rx: 2_000_000, tx: 100_000 },
  };
  assert.match(ui.show(vpn, 1000), /\(bypass ↓2\.0 MB ↑100 kB\).*bypass measuring/);
  const detail = ui.show({
    ...vpn, rx: 12_300_000, tx: 3_030_000,
    bypass: { rx: 2_600_000, tx: 160_000 },
  }, 4000);
  assert.match(detail, /↓12\.3 MB ↑3\.0 MB \(bypass ↓2\.6 MB ↑160 kB\)/);
  assert.match(detail, /Current · ↓800 kbps ↑80 kbps \(bypass ↓1\.6 Mbps ↑160 kbps\)/);
});

test("bypass rates restart after missing or reset counters", () => {
  const ui = page();
  const vpn = {
    phase: "connected",
    connection: { country: "NL", region_name: "NL Amsterdam", server_cn: "Server-test", since: 1 },
    bypass: { rx: 100, tx: 50 },
  };
  ui.show(vpn, 1000);
  assert.match(ui.show({ ...vpn, bypass: null }, 4000), /bypass unavailable/);
  assert.match(ui.show(vpn, 7000), /bypass measuring/);
  assert.match(ui.show({ ...vpn, bypass: { rx: 10, tx: 5 } }, 10000), /bypass measuring/);
});
