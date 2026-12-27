// 模型切换分为选择去向、选择旧文件、核对摘要三步。刷新只查询操作状态，不重发摘要请求。
const $ = id => document.getElementById(id);
const types = {plan: "可编辑源稿", outline: "大纲", html: "离线 HTML", report: "检查报告",
  chart: "独立图表", csv: "数据表", data: "计算数据", text: "文本"};
const label = c => [c.config_name, c.model_name, new URL(c.base_url).host].join(" · ");
const fileName = f => (types[f.kind] || "文件") + " · v" + f.revision + " · " + f.filename;
const make = (tag, text = "", cls = "") => {
  const el = document.createElement(tag);
  el.textContent = text;
  el.className = cls;
  return el;
};

export function setupSwitch({ api, perform, notice, expired, state, refresh, block }) {
  const dialog = $("switch-dialog"), body = $("switch-content"), actions = $("switch-actions");
  const error = $("switch-error");
  let generation = 0, timer, root, source, target, current, request, choices, selected, locked;

  function reset() {
    generation++;
    clearTimeout(timer);
    dialog.close();
    body.replaceChildren();
    actions.replaceChildren();
    error.textContent = "";
    source = target = current = request = root = null;
    selected = new Map();
    choices = [];
    locked = false;
    $("switch-close").disabled = false;
  }

  function screen(title, intro) {
    $("switch-title").textContent = title;
    error.textContent = "";
    body.replaceChildren();
    actions.replaceChildren();
    if (intro) body.append(make("p", intro, "switch-note"));
    if (!dialog.open) dialog.showModal();
    dialog.scrollTop = 0;
  }

  async function run(work) {
    if (locked) return;
    const ticket = generation;
    locked = true;
    $("switch-close").disabled = true;
    try {
      await work(() => ticket === generation && dialog.open);
    } catch (e) {
      if (ticket !== generation) return;
      if (e.status === 401) {
        reset();
        expired();
        return;
      }
      error.textContent = e.status ? e.message : "连接中断。可刷新查看进度，已发出的请求可能计费。";
      error.scrollIntoView({block:"nearest"});
    } finally {
      if (ticket === generation) {
        locked = false;
        $("switch-close").disabled = false;
      }
    }
  }

  function button(id, title, fn, style = "secondary") {
    const control = make("button", title, style);
    control.id = "switch-" + id;
    control.type = "button";
    control.onclick = () => run(fn);
    actions.append(control);
    return control;
  }

  function finish(freshModel, message) {
    reset();
    return perform(async () => {
      await refresh(freshModel);
      if (message) notice(message);
    });
  }

  function routes() {
    const info = state();
    screen("更换模型", "建议为新模型单独开一段对话。这样可以保留当前讨论，也不会额外调用旧模型。");
    body.append(make("p", "当前使用 " + label(source), "muted"));
    const title = make("label", "选择目标配置");
    const pick = make("select");
    pick.id = "switch-target";
    const available = info.models.filter(item => item.config_id !== source.config_id);
    for (const item of available) {
      const option = make("option", label(item));
      option.value = item.config_id;
      pick.append(option);
    }
    pick.value = target.config_id;
    pick.onchange = () => {
      target = available.find(item => item.config_id === pick.value);
      selected.clear();
      request = null;
    };
    title.append(pick);
    body.append(title, make("p", "在原对话内切换需要旧模型额外生成一次摘要，可能计费并遗漏细节。新模型可检索本篇论文，旧文件默认不授权。"));
    button("stay", "继续使用当前模型", reset, "quiet");
    button("continue", "仍在原对话切换", loadChoices);
    button("new", "新建对话（推荐）", () => finish(target.config_id, "已预选目标模型，问题尚未发送。"), "primary");
  }

  async function fetchFiles(valid) {
    const rows = [];
    for (;;) {
      const data = await api(root + "/options?limit=100&offset=" + rows.length);
      if (!valid()) return;
      rows.push(...data.artifacts);
      if (data.artifacts.length < 100) break;
    }
    choices = rows;
    for (const [id, f] of selected) {
      if (!choices.some(other => other.artifact_id === id && f.revision === other.revision && !other.unavailable)) {
        selected.delete(id);
      }
    }
  }

  async function loadChoices(valid) {
    await fetchFiles(valid);
    if (valid()) choose();
  }

  function warning() {
    const missing = [];
    for (const row of selected.values()) {
      for (const img of row.images || []) {
        if (selected.has(img.artifact_id)) continue;
        const match = choices.find(f => f.artifact_id === img.artifact_id);
        missing.push(row.filename + " 第 " + img.page + " 页缺少独立图表 " + (match?.filename || "（已不可用）"));
      }
    }
    return missing.length ? missing.join("\n") + "\n可保留当前选择，涉及这些图片的渲染可能失败。" : "";
  }

  function choose() {
    const ready = current?.status === "ready";
    screen("选择旧文件", "仅在新模型需要时读取你勾选的文件版本。关闭或刷新页面后，未确认的文件需要重新勾选。");
    body.append(make("p", (current?.source_label || label(source)) + " → " + (current?.target_label || label(target)), "switch-route"));
    if (!ready) {
      body.append(make("p", "旧模型将用已有摘要和成功问答生成一次摘要，可能计费。摘要可能含论文信息。不会附加文件或未发送的输入。生成后可核对再决定。"));
      if (state().session.binding_status === "key_changed") {
        body.append(make("p", "旧模型的 Key 已更新。生成摘要将使用更新后的 Key。", "switch-caution"));
      }
    }
    const total = make("strong");
    const warnings = make("p", "", "switch-caution");
    const sync = () => {
      total.textContent = "已选 " + selected.size + " 个文件";
      warnings.textContent = warning();
    };
    body.append(total);
    if (!choices.length) body.append(make("p", "没有可授权的历史成果。", "muted"));
    else {
      body.append(make("p", "逐页修改请选择源稿。仅选 HTML 可做页面检查。源稿和 HTML 可能包含讲稿、证据摘录或内嵌图片，独立图表需单独选择。", "muted"));
      const list = make("div", "", "switch-files");
      for (const f of choices) {
        const row = make("label");
        const check = make("input");
        check.type = "checkbox";
        check.value = f.artifact_id;
        check.disabled = !!f.unavailable;
        check.checked = selected.has(f.artifact_id);
        check.onchange = () => {
          if (check.checked && selected.size >= 100) {
            check.checked = false;
            error.textContent = "每次最多授权 100 个文件。";
            return;
          }
          if (check.checked) selected.set(f.artifact_id, f);
          else selected.delete(f.artifact_id);
          sync();
        };
        const details = make("span", fileName(f) + (f.unavailable ? "（不可用）" : ""));
        details.append(make("small", new Date(f.created_at).toLocaleString("zh-CN") + " · " + Math.ceil(f.size_bytes / 1024) + " KB"));
        row.append(check, details);
        list.append(row);
      }
      body.append(list);
    }
    body.append(warnings);
    sync();
    if (ready) {
      button("cancel", "取消切换", cancel, "quiet");
      button("review", "返回核对摘要", review, "primary");
    } else {
      button("back", "上一步", routes);
      button("generate", "用旧模型生成一次摘要", generate, "primary");
    }
  }

  async function generate(valid) {
    const {session} = state();
    request ??= {request_id:crypto.randomUUID(), context_epoch:session.context_epoch, scope_revision:session.scope_revision,
      source_revision:source.revision, target_config_id:target.config_id, target_revision:target.revision,
      confirm_key_change:session.binding_status === "key_changed"};
    const item = await api(root, "POST", request);
    if (valid()) showStatus(item);
  }

  async function cancel(valid) {
    const item = await api(root + "/" + current.switch_id + "/cancel", "POST", {});
    if (valid()) await finish(null, item.status === "cancelled" ? "切换已取消，仍使用原模型。" : "本次切换已结束。");
  }

  function review() {
    screen("确认切换", "以下摘要将作为新模型了解此前讨论的唯一历史记录。确认后，直到下次发送问题才会调用新模型。");
    body.append(make("p", current.source_label + " → " + current.target_label, "switch-route"),
                make("strong", "旧模型生成的摘要"), make("p", current.summary, "switch-summary"),
                make("strong", "允许按需读取 " + selected.size + " 个旧文件"));
    for (const file of selected.values()) body.append(make("div", fileName(file), "muted"));
    if (warning()) body.append(make("p", warning(), "switch-caution"));
    body.append(make("p", "原对话仍可查看。切换后沿用目标模型，账号默认配置不变。请在 " +
      new Date(current.expires_at).toLocaleTimeString("zh-CN") + " 前确认。", "muted"));
    button("cancel", "取消切换", cancel, "quiet");
    button("edit", "调整文件", loadChoices);
    button("confirm", "确认切换", async valid => {
      const grants = [...selected.values()].map(({artifact_id, revision}) => ({artifact_id, revision}));
      await api(root + "/" + current.switch_id + "/confirm", "POST", {authorized_artifacts:grants});
      if (valid()) await finish(null, "模型已更换。问题未自动发送。");
    }, "primary");
  }

  function showStatus(item, history = false) {
    current = item;
    if (item.status === "confirmed") {
      screen("切换摘要", item.source_label + " → " + item.target_label);
      body.append(make("p", item.summary, "switch-summary"), make("p",
        "当时允许按需读取 " + item.authorized_artifacts.length + " 个旧文件。"));
      button("return", "返回对话", history ? reset : () => finish(), "primary");
    } else if (item.status === "generating" || item.status === "ready") {
      block(item);
      if (item.status === "ready") return review();
      screen("旧模型正在生成摘要", "可以关闭窗口，稍后点「继续处理切换」。刷新只查询已有进度。取消无法撤回已经发出的计费请求。");
      button("cancel", "取消切换", cancel);
      button("poll", "查看进度", poll, "primary");
      timer = setTimeout(() => run(poll), 900);
    } else {
      if (!history) block(item);
      const fallback = item.status === "expired" ? "确认已超时，摘要已丢弃。" : "本次切换已取消。";
      screen("本次未切换模型", item.error || fallback);
      if (item.status === "unknown") body.append(make("p", "请求结果未知，可能已计费。系统没有重试。", "switch-caution"));
      if (target && !history) button("fresh", "用目标模型新建对话", () => finish(target.config_id));
      button("return", "返回原对话", history ? reset : () => finish(), "primary");
    }
  }

  async function poll(valid) {
    clearTimeout(timer);
    const item = await api(root + "/" + current.switch_id);
    if (valid()) showStatus(item);
  }

  function open(ident, history = false) {
    reset();
    notice();
    const {session, models, switches, busy} = state();
    if (!session || (!history && busy)) return;
    root = "/sessions/" + session.session_id + "/model-switches";
    source = models.find(c => c.config_id === session.model_config_id);
    if (ident || ["ready","generating"].includes(switches.last?.status)) {
      screen("读取切换记录", "正在获取已有操作，不会调用模型。");
      return run(async valid => {
        const item = await api(root + "/" + (ident || switches.last.switch_id));
        if (!valid()) return;
        target = models.find(c => c.config_id === item.target_config_id);
        showStatus(item, history);
      });
    }
    target = models.find(c => c.config_id !== source?.config_id);
    if (source && target) routes();
  }

  $("chat-switch").onclick = () => open();
  $("switch-close").onclick = reset;
  dialog.oncancel = event => { event.preventDefault(); if (!locked) reset(); };
  return { reset, history: id => open(id, true) };
}
