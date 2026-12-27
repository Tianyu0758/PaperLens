// 详情接口决定阶段状态，SSE 提示刷新并提供工具时间线。所有节点只写入纯文本。
const $ = id => document.getElementById(id);
const states = {passed:"已完成", running:"进行中", failed:"失败", pending:"待执行", blocked:"未完成"};
const labels = {answer:"回答", html:"HTML 演示", outline:"大纲和源稿", inherit:"沿用原稿"};
function el(tag, text, css = "") {
  const element = document.createElement(tag);
  element.className = css;
  element.textContent = text;
  return element;
}

export function resetPanel() {
  $("chat-plan").replaceChildren();
  $("chat-plan").hidden = true;
  $("chat-tools").hidden = true;
  $("chat-tools").querySelector("ol").replaceChildren();
  $("chat-tools").open = $("chat-log").open = false;
}

function draw(plan, revisions) {
  const root = $("chat-plan");
  root.hidden = !plan;
  if (!plan) return;
  const total = plan.stages.length;
  const done = plan.stages.filter(step => step.status === "passed").length;
  const header = el("div", "", "plan-heading");
  header.append(el("strong", labels[plan.delivery] || "执行计划"),
                el("span", "v" + plan.version + " · 完成 " + done + "/" + total));
  const list = el("ol", "", "plan-stages");
  for (const step of plan.stages) {
    const row = el("li", "", "step-" + step.status);
    const goal = el("span", step.goal);
    if (step.gap) goal.append(el("small", step.gap));
    row.append(goal, el("small", states[step.status] || step.status));
    if (step.status === "running") row.setAttribute("aria-current", "step");
    list.append(row);
  }
  root.replaceChildren(header, list);
  if (plan.version > 1 && plan.reason) revisions.set(plan.version, plan.reason);
  for (const [version, reason] of [...revisions].sort(([a],[b]) => a-b)) {
    root.append(el("p", "计划调整 v" + version + " · " + reason, "plan-change"));
  }
}

export function runPanel(api, rid, valid) {
  const revisions = new Map(), pending = new Map();
  const tools = $("chat-tools"), rows = tools.querySelector("ol");
  let timer, request = 0, lastPlan, failures = 0;
  async function refresh() {
    clearTimeout(timer);
    const token = ++request;
    try {
      const info = await api("/runs/" + rid);
      if (!valid() || token !== request) return;
      lastPlan = info.plan;
      draw(lastPlan, revisions);
    } catch {
      if (!valid() || token !== request) return;
      const root = $("chat-plan");
      root.hidden = false;
      const retry = el("button", "计划读取失败，点击重试", "quiet");
      retry.type = "button";
      retry.onclick = refresh;
      root.replaceChildren(retry);
    }
  }
  function counts() {
    const count = rows.childElementCount;
    tools.hidden = !count;
    tools.querySelector("summary").textContent = "工具调用 · " + count + " 次" +
      (pending.size ? " · " + pending.size + " 进行中" : "") + (failures ? " · " + failures + " 失败" : "");
  }
  function event({event:name, data}, live) {
    if (name === "plan.updated") {
      if (data.reason && data.version > 1) {
        revisions.set(data.version, data.reason);
        if (lastPlan) draw(lastPlan, revisions);
      }
      if (live) {
        clearTimeout(timer);
        timer = setTimeout(refresh, 90);
      }
      return;
    }
    if (name === "run.recovering") return stopTools();
    if (!name.startsWith("tool.")) return;
    const key = JSON.stringify([data.scope, data.parent_call_id, data.call_id, data.tool]);
    let result = pending.get(key);
    if (!result || name === "tool.started") {
      const row = el("li", "", data.scope === "planner" ? "sub-tool" : "");
      result = el("small", "进行中");
      row.append(el("span", data.stage), result);
      rows.append(row);
      pending.set(key, result);
    }
    if (name !== "tool.started") {
      const failed = name === "tool.failed";
      const ms = data.duration_ms;
      result.textContent = (failed ? "失败" : data.cache_hit ? "命中缓存" : "完成") +
        (Number.isFinite(ms) ? " · " + (ms < 1000 ? ms + "ms" : (ms/1000).toFixed(1) + "s") : "");
      if (failed) {
        result.className = "chat-error";
        failures++;
      }
      pending.delete(key);
    }
    counts();
  }
  function stopTools() {
    for (const result of pending.values()) result.textContent = "未记录结果";
    pending.clear();
    counts();
  }
  return {refresh, event, finish() { stopTools(); refresh(); }, dispose() { clearTimeout(timer); request++; }};
}
