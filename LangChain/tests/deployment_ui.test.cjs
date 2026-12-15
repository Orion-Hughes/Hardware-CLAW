// Browser event-handler mechanism tests; no network, hardware or model calls.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const folder = path.join(__dirname, "../hardware_claw/deployment/ui");
const html = fs.readFileSync(path.join(folder, "index.html"), "utf8");
const script = fs.readFileSync(path.join(folder, "app.js"), "utf8");

class Element {
  constructor(tag = "div") {
    this.tag = tag;
    this.events = {};
    this.options = [];
    this.children = [];
    this._value = "";
    this.checked = false;
    this.disabled = false;
    this.textContent = "";
    this.scrollTop = 0;
    this.clientHeight = 100;
    this.scrollHeight = 100;
  }
  get value() {
    return this.tag !== "select" || this.options.some((o) => o.value === this._value)
      ? this._value : "";
  }
  set value(value) { this._value = value; }
  add(option) { this.options.push(option); }
  append(child) { this.children.push(child); }
  replaceChildren(...children) {
    this.children = children;
    if (this.tag === "select") this.options = children;
  }
  addEventListener(name, fn) { this.events[name] = fn; }
}

async function browser({executeStatus = 200} = {}) {
  const nodes = new Map([...html.matchAll(/<([a-z]+)\b[^>]*\bid="([^"]+)"/g)]
    .map(([, tag, id]) => [id, new Element(tag)]));
  const calls = [];
  const context = vm.createContext({
    document: {
      getElementById(id) {
        assert.ok(nodes.has(id), "Missing HTML element: " + id);
        return nodes.get(id);
      },
      createElement: (tag) => new Element(tag),
    },
    Option: class { constructor(label, value) { this.label = label; this.value = value; } },
    sessionStorage: {getItem: () => null, setItem() {}},
    setTimeout: () => 1,
    clearTimeout() {},
    console,
    fetch: async (url, options) => {
      calls.push({path: url.replace("/hardware-claw-flash/api", ""), options});
      let body = {};
      let status = 200;
      if (url.endsWith("/bootstrap")) body = {csrf: "fixture", workspace: "fixture", boards: []};
      else if (url.endsWith("/projects") || url.endsWith("/ports")) body = {items: []};
      else if (url.endsWith("/execute")) {
        status = executeStatus;
        body = status === 200
          ? {id: "job", kind: "execute", status: "running", phase: "uploading"}
          : {detail: "fixture stale plan"};
      } else if (url.endsWith("/prepare")) {
        body = {id: "job", kind: "prepare", status: "running", phase: "checking"};
      } else if (url.includes("/jobs/")) {
        body = {id: "job", kind: "execute", status: "running", phase: "uploading"};
      } else throw new Error("Unexpected fixture request: " + url);
      return {ok: status === 200, json: async () => body};
    },
  });
  await vm.runInContext(script, context);
  return {nodes, calls, context};
}

function ready(context) {
  vm.runInContext(`
    state.info = {id: "fixture-project", version: 3, supported: true};
    showPlan({
      ready: true, plan_id: "fixture-plan", project_id: "fixture-project", version: 3,
      expires_at: Date.now() / 1000 + 60, port: {device: "COM7"},
      profile: {module: "fixture-target", flash_size: "32MB", psram_enabled: true},
      images: [], warnings: [], blockers: [], plan_path: "fixture"
    });
  `, context);
}

test("page has no duplicate review controls or confirmation dialog", async () => {
  const {calls} = await browser();
  for (const id of ["hardware-reviewed", "risk-reviewed", "confirm-dialog", "confirm-text", "execute-button"]) {
    assert.ok(!html.includes(`id="${id}"`));
  }
  assert.ok(!calls.some((c) => c.path === "/execute"));
});

test("one flash click sends only the bound plan; double-click never writes twice", async () => {
  const {nodes, calls, context} = await browser();
  ready(context);
  const click = nodes.get("flash-button").events.click;
  await Promise.all([click(), click()]);
  const execute = calls.filter((c) => c.path === "/execute");
  assert.equal(execute.length, 1);
  assert.deepEqual(JSON.parse(execute[0].options.body), {plan_id: "fixture-plan"});
  assert.equal(nodes.get("flash-button").disabled, true);
});

test("expired preview cannot execute", async () => {
  const {nodes, calls, context} = await browser();
  ready(context);
  vm.runInContext("state.plan.expires_at = 0", context);
  await nodes.get("flash-button").events.click();
  assert.ok(!calls.some((c) => c.path === "/execute"));
  assert.equal(vm.runInContext("state.plan", context), null);
});

test("changing target or port invalidates the preview", async () => {
  for (const id of ["port-select", "board-select", "rebuild"]) {
    const {nodes, calls, context} = await browser();
    ready(context);
    nodes.get(id).events.change();
    await nodes.get("flash-button").events.click();
    assert.ok(!calls.some((c) => c.path === "/execute"));
    assert.equal(nodes.get("flash-button").disabled, true);
  }
});

test("execute rejection drops the plan rather than auto-retrying", async () => {
  const {nodes, calls, context} = await browser({executeStatus: 409});
  ready(context);
  await nodes.get("flash-button").events.click();
  await nodes.get("flash-button").events.click();
  assert.equal(calls.filter((c) => c.path === "/execute").length, 1);
  assert.equal(vm.runInContext("state.plan", context), null);
  assert.match(nodes.get("notice").textContent, /stale plan/);
});

test("preparation sends no review attestations and never auto-executes", async () => {
  const {nodes, calls, context} = await browser();
  vm.runInContext('state.info = {id: "fixture-project", version: 3, supported: true}', context);
  nodes.get("port-select").add({value: "COM7"});
  nodes.get("port-select").value = "COM7";
  nodes.get("board-select").add({value: "fixture-target"});
  nodes.get("board-select").value = "fixture-target";
  nodes.get("rebuild").checked = true;
  await nodes.get("prepare-form").events.submit({preventDefault() {}});
  const prepare = calls.filter((c) => c.path === "/prepare");
  assert.equal(prepare.length, 1);
  assert.deepEqual(JSON.parse(prepare[0].options.body), {
    project_id: "fixture-project", version: 3, port: "COM7", board: "fixture-target", rebuild: true,
  });
  assert.ok(!calls.some((c) => c.path === "/execute"));
});
