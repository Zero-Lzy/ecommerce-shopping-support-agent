"use strict";
const byId = id => document.getElementById(id);
const fieldIds = ["budget", "width", "ring", "inventory", "limit"];
const actions = {recommend:"推荐现货", clarify:"等待补充条件", no_match:"没有可购型号", unavailable:"已停止推荐", invalid_input:"条件无效"};
const messages = {search_products:"筛选商品", get_stock:"核验库存"};
const base = "https://cdn.jsdelivr.net/pyodide/v0.27.7/full/";
let pythonReady;
let revision = 0;
let activeResult;

function element(tag, value, cls) {
  const node = document.createElement(tag);
  if (value !== undefined) node.textContent = value;
  if (cls) node.className = cls;
  return node;
}
function readSettings() {
  return {budget:byId("budget").valueAsNumber, width:byId("width").value === "" ? null : byId("width").valueAsNumber,
    ring:({no:false, yes:true, unknown:null})[byId("ring").value], inventory:byId("inventory").value,
    limit:byId("limit").valueAsNumber};
}
function setSettings(s) {
  byId("budget").value = s.budget;
  byId("width").value = s.width ?? "";
  byId("ring").value = s.ring === null ? "unknown" : s.ring ? "yes" : "no";
  byId("inventory").value = s.inventory;
  byId("limit").value = s.limit;
}
function render(result) {
  activeResult = result;
  byId("state").textContent = result.state;
  byId("verdict").textContent = actions[result.action];
  byId("reply").textContent = result.reply;
  byId("count").textContent = String(result.calls.length);
  byId("eligible").textContent = result.eligible.join("、") || "无";
  byId("reason").textContent = result.stop_reason;
  byId("fill").hidden = result.action !== "clarify";
  const steps = result.calls.map(call => {
    const details = element("details", undefined, "step");
    const summary = element("summary");
    summary.append(element("strong", messages[call.tool]), " · ", element("code", call.tool),
                   element("span", call.status, "status"));
    details.append(summary, element("pre", JSON.stringify({call_id:call.call_id, arguments:call.raw_arguments,
      evidence_id:call.evidence_id, result:call.result}, null, 2)));
    return details;
  });
  byId("steps").replaceChildren(...(steps.length ? steps : [element("p", "本轮未执行工具。")]));
}
function loadScript(url) {
  return new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = url;
    script.onload = resolve;
    script.onerror = () => {script.remove(); reject(new Error("runtime unavailable"));};
    document.head.append(script);
  });
}
async function loadPython() {
  if (!window.loadPyodide) await loadScript(base + "pyodide.js");
  const py = await window.loadPyodide({indexURL:base});
  py.FS.mkdirTree("/retail/cases");
  for (const [name, source] of Object.entries(DEMO.files)) py.FS.writeFile("/retail/" + name, source);
  py.runPython("import sys, json\nsys.path.insert(0, '/retail')\nfrom demo_runtime import run_demo");
  return py;
}
async function run() {
  const current = ++revision;
  const settings = readSettings();
  const sample = DEMO.presets.find(p => fieldIds.every(k => p.settings[k] === settings[k]));
  if (sample) {
    render(sample.result);
    byId("run").disabled = false;
    byId("runtime").textContent = "显示项目 Python 已执行的示例记录，可离线回放。";
    return;
  }
  byId("fill").hidden = true;
  byId("run").disabled = true;
  byId("runtime").textContent = "正在加载浏览器 Python 并运行自定义条件，右侧保留上次结果。";
  try {
    if (!pythonReady) pythonReady = loadPython().catch(error => {pythonReady = null; throw error;});
    const py = await pythonReady;
    if (current !== revision) return;
    py.globals.set("settings_json", JSON.stringify(settings));
    render(JSON.parse(py.runPython("json.dumps(run_demo(json.loads(settings_json)), ensure_ascii=False)")));
    byId("runtime").textContent = "本次结果由浏览器内的项目 Python 实时计算。";
  } catch {
    if (current === revision) byId("runtime").textContent = "自定义运行未完成，右侧保留上次结果。请重试或从上方选择离线示例。";
  } finally {
    if (current === revision) byId("run").disabled = false;
  }
}
function loadPreset(i) {
  if (i === "") return;
  setSettings(DEMO.presets[Number(i)].settings);
  run();
}
function dirty() {
  revision++;
  byId("preset").value = "";
  byId("fill").hidden = true;
  byId("run").disabled = false;
  byId("runtime").textContent = "条件已修改。运行后更新右侧结果。";
}
const preset = byId("preset");
preset.add(new Option("自定义条件", ""));
DEMO.presets.forEach((p, i) => preset.add(new Option(p.name, String(i))));
preset.value = "0";
preset.addEventListener("change", () => loadPreset(preset.value));
for (const id of fieldIds) byId(id).addEventListener("input", dirty);
byId("controls").addEventListener("submit", e => {e.preventDefault(); run();});
byId("fill").addEventListener("click", () => {
  const settings = readSettings();
  if (activeResult.facts.width_mm === undefined) settings.width = 82;
  if (activeResult.facts.case_ring === undefined) settings.ring = false;
  setSettings(settings); dirty(); run();
});
function showEval(on) {
  byId("lab").hidden = on; byId("eval").hidden = !on;
  byId("labTab").setAttribute("aria-pressed", String(!on));
  byId("evalTab").setAttribute("aria-pressed", String(on));
}
byId("labTab").onclick = () => showEval(false);
byId("evalTab").onclick = () => showEval(true);
byId("rate").textContent = DEMO.summary.passed + " / " + DEMO.summary.total + " 次通过";
for (const row of DEMO.cases) {
  const details = element("details", undefined, "case");
  const summary = element("summary");
  summary.append(element("strong",row.category), " · ", element("code",row.id),
                 element("span",row.passed + " / " + row.total,"status"));
  details.append(summary);
  for (const trial of row.runs) {
    details.append(element("h3","第 " + trial.trial + " 次 · " + row.statuses[trial.trial - 1]));
    if (trial.failure) details.append(element("p",trial.failure));
    const steps = element("ol");
    for (const step of trial.steps) {
      const li = element("li", step.id);
      li.append(element("small", step.checks.map(([label, ok]) => (ok ? "✓ " : "× ") + label).join("　")));
      steps.append(li);
    }
    details.append(steps);
  }
  byId("cases").append(details);
}
loadPreset("0");
