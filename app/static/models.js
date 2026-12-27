// 模型设置页只持有自己的公开配置。表单 Key 仅随本次请求发送，旧值不回填。
const $ = id => document.getElementById(id);
const root = "/me/model-configs";
const labels = { chat: "基础对话", tools: "工具调用", json: "JSON 输出" };
const states = { passed: "通过", failed: "未通过", unknown: "暂时无法判断", not_tested: "未测试" };
const reasons = {
  unauthorized: "服务商认证失败，请检查 Key 及其权限。",
  insufficient_balance: "模型账户余额不足，请充值或选择其他配置。",
  insufficient_quota: "服务商可用额度不足，请检查配额及计费设置。",
  rate_limited: "服务商限流，请稍后再试。",
  timeout: "服务商响应超时。",
  network_error: "无法安全连接，请检查域名、证书和网络。",
  blocked_address: "接口解析到非公网地址，已停止请求。",
  redirect: "服务商要求跳转，已停止请求，请检查基础地址。",
  not_found: "找不到接口或模型，请检查基础地址及模型名。",
  request_rejected: "服务商不接受该请求，请核对模型支持的参数。",
  invalid_response: "服务商未返回有效的对话响应。",
  invalid_output: "返回内容不符合检查要求。",
  provider_error: "服务商暂不可用。"
};
const version = row => ({ revision: row.revision, updated_at: row.updated_at });

function element(tag, text, css = "") {
  const node = document.createElement(tag);
  node.className = css;
  node.textContent = text;
  return node;
}

function displayReport(report, title) {
  const region = element("div", "", "report");
  region.append(element("p", title, "when"));
  const metrics = element("div", "", "check-results");
  const notes = new Set();
  for (const [name, label] of Object.entries(labels)) {
    const item = report?.[name] || { status: "not_tested" };
    const cell = element("div", label);
    cell.append(element("strong", states[item.status], item.status));
    metrics.append(cell);
    if (item.reason) notes.add(reasons[item.reason] || "请核对模型配置。");
  }
  region.append(metrics);
  if (report?.tools.status === "failed") notes.add("论文检索和演示规划的工具调用可能失败。");
  if (report?.json.status === "failed") notes.add("演示大纲和源稿生成可能失败。");
  for (const note of notes) region.append(element("p", note, "explain"));
  return region;
}

export function setupModels({ api, notice, perform }) {
  const list = $("model-list");
  const editor = $("config-editor");
  const fields = editor.elements;
  const dialog = $("config-confirm");
  const selector = $("replacement");
  let configs = [];
  let editing = null;
  let generation = 0;

  function reset() {
    generation++;
    if (dialog.open) dialog.close("cancel");
    editor.reset();
    editor.hidden = true;
    fields.api_key.value = "";
    $("draft-result").replaceChildren();
    $("confirm-message").textContent = "";
    selector.replaceChildren();
    list.replaceChildren();
    list.hidden = false;
    $("model-toolbar").hidden = false;
    configs = [];
    editing = null;
  }

  function confirmAction(title, message, action, candidates = []) {
    $("confirm-title").textContent = title;
    $("confirm-message").textContent = message;
    $("confirm-action").textContent = action;
    $("confirm-action").classList.toggle("danger", action === "确认删除");
    $("successor").hidden = candidates.length === 0;
    selector.required = candidates.length > 0;
    selector.replaceChildren(new Option("请选择接替项", ""));
    for (const item of candidates) selector.add(new Option(item.config_name, item.config_id));
    dialog.returnValue = "";
    dialog.showModal();
    return new Promise(resolve => {
      dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), { once: true });
    });
  }

  async function test(data, row = null) {
    let url;
    try {
      url = new URL(data.base_url);
      if (url.protocol !== "https:" || url.username || url.password || url.search || url.hash) throw new Error();
    } catch {
      throw new Error("请先填写有效的公网 HTTPS 基础地址。");
    }
    const ok = await confirmAction("确认测试连接", "服务商　" + url.host + "\n模型　" + data.model_name +
      "\n\n最多发送 3 个短请求，可能产生少量费用。测试不包含论文、历史对话或文件。" +
      (row ? "" : " 本次结果仅在编辑页显示。"), "开始测试");
    if (!ok) return;
    const ticket = generation;
    notice("正在检查基础对话、工具调用和 JSON 输出…");
    if (row) {
      const updated = await api(root + "/" + row.config_id + "/test", "POST", version(row));
      if (ticket !== generation) return;
      configs = configs.map(item => item.config_id === updated.config_id ? updated : item);
      render();
      notice("测试已完成，结果仅适用于当前版本。");
    } else {
      const report = await api(root + "/test", "POST", data);
      if (ticket !== generation) return;
      $("draft-result").replaceChildren(displayReport(report, "本次试用 · 不写入已保存的配置"));
      notice("试用已完成。保存后可单独测试已保存的版本。");
    }
  }

  async function impact(row) {
    const counts = await api(root + "/" + row.config_id + "/impact");
    return "当前绑定 " + counts.sessions + " 段对话，" + counts.active_runs +
      " 个任务排队或运行中。变更后，旧任务无法发起新的模型请求。已发出的请求可能计费。\n\n";
  }

  async function remove(row) {
    const ticket = generation;
    const summary = await impact(row);
    if (ticket !== generation) return;
    const candidates = row.is_default ? configs.filter(item => item.config_id !== row.config_id) : [];
    const ok = await confirmAction("删除「" + row.config_name + "」", summary +
      "原对话仍可查看。配置、密钥和测试结果无法从回收站恢复。服务商处的 Key 仍需自行撤销。", "确认删除", candidates);
    if (!ok) return;
    const data = version(row);
    if (candidates.length) data.replacement_config_id = selector.value;
    await api(root + "/" + row.config_id, "DELETE", data);
    await load();
    notice("已删除配置。");
  }

  function render() {
    list.replaceChildren();
    if (!configs.length) {
      const empty = element("div", "", "empty");
      empty.append(element("h2", "添加你的第一套模型配置"),
        element("p", "支持兼容 OpenAI Chat Completions 的服务。首套配置会自动设为默认。"),
        element("p", "保存只做本地校验，点击测试并确认后才会请求服务商。"));
      list.append(empty);
      return;
    }
    for (const row of configs) {
      const card = element("article", "", "config-card");
      const title = element("h2", row.config_name);
      if (row.is_default) title.append(element("span", "默认", "badge"));
      const actions = element("div", "", "tools");
      const button = (text, action, css = "") => {
        const btn = element("button", text, "quiet " + css);
        btn.type = "button";
        btn.addEventListener("click", () => perform(action));
        actions.append(btn);
      };
      if (!row.is_default) button("设为默认", async () => {
        await api(root + "/" + row.config_id + "/default", "POST", version(row));
        await load();
        notice("已设为默认配置。");
      });
      button("测试连接", () => test(row, row));
      button("编辑", () => edit(row));
      button("删除", () => remove(row), "remove");
      const line = element("div", "", "config-line");
      line.append(title, actions);
      const info = element("p", row.model_name, "model-info");
      info.append(element("span", "Key 已配置"));
      card.append(line, info,
        element("p", row.base_url, "address"),
        displayReport(row.last_test_result, row.last_test_at ?
          "最近测试　" + new Date(row.last_test_at).toLocaleString("zh-CN") : "连接测试"));
      list.append(card);
    }
  }

  function edit(row = null) {
    notice();
    editing = row;
    editor.reset();
    editor.hidden = false;
    list.hidden = true;
    $("model-toolbar").hidden = true;
    $("editor-title").textContent = row ? "编辑配置" : "新增配置";
    for (const name of ["config_name", "base_url", "model_name"]) {
      fields[name].value = row?.[name] || "";
    }
    fields.api_key.value = "";
    fields.api_key.required = !row;
    fields.api_key.hidden = Boolean(row);
    $("key-saved").hidden = !row;
    $("draft-result").replaceChildren();
    fields.config_name.focus();
  }

  function readFields() {
    const data = { base_url: fields.base_url.value.trim(), model_name: fields.model_name.value.trim() };
    if (!data.model_name || !data.base_url) throw new Error("请输入接口地址和模型名。");
    if (editing && fields.api_key.hidden) {
      let normalized;
      try { normalized = new URL(data.base_url).href.replace(/\/$/, ""); }
      catch { throw new Error("请检查接口地址。"); }
      if (normalized !== editing.base_url) {
        $("key-saved").hidden = true;
        fields.api_key.hidden = false;
        fields.api_key.required = true;
        fields.api_key.focus();
        throw new Error("接口地址已改变，请重新输入 API Key。");
      }
    }
    if (!fields.api_key.hidden) {
      if (!fields.api_key.value) throw new Error("请输入 API Key。");
      data.api_key = fields.api_key.value;
    }
    return data;
  }

  async function load() {
    const ticket = generation;
    const rows = await api(root);
    if (ticket !== generation) return;
    configs = rows;
    render();
  }

  $("reload-models").onclick = () => perform(load);
  $("add-model").onclick = () => edit();
  $("replace-key").onclick = () => {
    $("key-saved").hidden = true;
    fields.api_key.hidden = false;
    fields.api_key.required = true;
    fields.api_key.focus();
    $("draft-result").replaceChildren();
  };
  $("cancel-edit").onclick = () => {
    editor.reset();
    fields.api_key.value = "";
    editing = null;
    editor.hidden = true;
    list.hidden = false;
    $("model-toolbar").hidden = false;
    $("draft-result").replaceChildren();
    notice();
  };
  editor.addEventListener("input", () => {
    $("draft-result").replaceChildren();
    notice();
  });
  $("draft-test").onclick = () => perform(async () => {
    const data = readFields();
    if (editing) Object.assign(data, version(editing), { source_config_id: editing.config_id });
    for (const input of editor.querySelectorAll("input")) input.readOnly = true;
    try { await test(data); }
    finally { for (const input of editor.querySelectorAll("input")) input.readOnly = false; }
  });
  editor.onsubmit = event => {
    event.preventDefault();
    perform(async () => {
      const data = { ...readFields(), config_name: fields.config_name.value.trim() };
      if (!data.config_name) throw new Error("请输入配置名称。");
      if (editing) {
        const changed = editing.base_url !== data.base_url || editing.model_name !== data.model_name;
        if (changed || data.api_key) {
          const ticket = generation;
          const summary = await impact(editing);
          if (ticket !== generation) return;
          const note = changed ? "原对话将只能查看。若要保留追问能力，请取消并另建配置。" :
            "下次追问前需要确认使用更新后的 Key。";
          if (!await confirmAction(changed ? "更换服务地址或模型" : "替换 API Key", summary + note, "保存修改")) return;
        }
        await api(root + "/" + editing.config_id, "PATCH", { ...data, ...version(editing) });
      } else {
        await api(root, "POST", data);
      }
      reset();
      await load();
      notice("配置已保存。");
    });
  };
  return { reset, load };
}
