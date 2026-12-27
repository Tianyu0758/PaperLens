// 成果列表每次都由后端确认访问范围。切换对话或账号时关闭预览，旧请求不能再填充当前页面。
const $ = id => document.getElementById(id);
const types = {plan:"演示源稿", outline:"汇报大纲", html:"HTML 演示", report:"检查报告",
  screenshot:"页面截图", chart:"计算图表", csv:"数据表", data:"计算数据", text:"文本结果"};

function element(tag, text = "", cls = "") {
  const node = document.createElement(tag);
  node.className = cls;
  node.textContent = text;
  return node;
}

export function setupArtifacts({ api, perform, trash }) {
  const dialog = $("artifact-list");
  const deck = $("deck-preview");
  const frame = $("deck-frame");
  const box = $("chat-files");
  let ticket = 0, generation = 0, offset = 0, route;

  function clearRun() {
    ticket++;
    box.replaceChildren();
  }

  function reset() {
    generation++;
    clearRun();
    deck.close();
    frame.removeAttribute("src");
    $("deck-caption").textContent = "";
    dialog.close();
    $("artifact-rows").replaceChildren();
    route = null;
  }

  function preview(item) {
    $("deck-caption").textContent = "HTML 演示 · v" + item.revision;
    frame.src = "/artifacts/" + (item.artifact_id || item.resource_id) + "/preview";
    deck.showModal();
  }

  function fileRow(item, compact) {
    const root = "/artifacts/" + item.artifact_id;
    const row = element("div", "", "file-row");
    const label = element("div");
    const name = (types[item.kind] || "文件") + (item.deck_id ? " · v" + item.revision : "");
    label.append(element("strong", name));
    if (!compact) {
      label.append(element("p", item.filename + " · " + Math.ceil(item.size_bytes / 1024) + " KB"));
      label.append(element("p", new Date(item.created_at).toLocaleString("zh-CN")));
    }
    if (item.run_status && item.run_status !== "completed") {
      label.append(element("p", ["running", "queued", "retry_wait", "recovering"].includes(item.run_status) ? "生成中" :
        ({ cancel_requested: "正在取消", cancelled: "已取消", needs_confirmation: "费用待确认" }[item.run_status] || "来源任务未完成")));
    }
    row.append(label);
    const controls = element("div", "", "file-actions");
    if (item.expires_at) {
      label.append(element("p","截图缓存 · "+new Date(item.expires_at).toLocaleString("zh-CN")+" 过期"));
      const save = element("button","另存为图片","quiet");
      save.type = "button";
      save.onclick = () => perform(async () => {
        try {
          await api(root+"/pin","POST",{});
          save.textContent = "已存到我的成果";
          save.disabled = true;
          save.onclick = null;
        } catch (e) {
          if (e.status === 401) throw e;
          label.append(element("p",e.message,"chat-error"));
        }
      });
      controls.append(save);
    }
    if (item.kind === "html") {
      const openDeck = element("button", "预览", "quiet");
      openDeck.type = "button";
      openDeck.onclick = () => preview(item);
      controls.append(openDeck);
    }
    const link = element("a", "下载");
    link.href = root;
    link.download = item.filename;
    link.setAttribute("aria-label", "下载" + name);
    controls.append(link);
    if (!compact) {
      const remove = element("button", "删除", "quiet trash-link");
      remove.type = "button";
      remove.onclick = () => trash.remove(root);
      controls.append(remove);
    }
    row.append(controls);
    return row;
  }

  async function forRun(sid, rid) {
    const current = ++ticket;
    try {
      const response = await api("/sessions/" + sid + "/artifacts?limit=200&run_id=" + rid);
      if (current !== ticket) return;
      const rows = response.artifacts.filter(row => row.kind !== "screenshot");
      box.replaceChildren();
      if (rows.length) {
        box.append(element("h2", "本轮成果"));
        const priority = {html:0,outline:1,plan:2,report:3};
        rows.sort((a,b) => b.revision-a.revision || (priority[a.kind] ?? 4)-(priority[b.kind] ?? 4));
        for (const item of rows) box.append(fileRow(item,true));
      }
    } catch {
      if (current === ticket) box.replaceChildren(element("p","请重新打开对话查看成果。","muted"));
    }
  }

  async function more() {
    const current = generation;
    const result = await api(route + "?offset=" + offset + "&limit=40");
    if (current !== generation) return;
    const rows = $("artifact-rows");
    if (!offset) rows.replaceChildren();
    for (const item of result.artifacts) rows.append(fileRow(item,false));
    offset += result.artifacts.length;
    if (!offset) rows.append(element("p","还没有成果。可在对话中生成大纲或 HTML 演示。","muted"));
    $("artifact-more").hidden = result.artifacts.length !== 40;
  }

  async function open(sid = null) {
    const current = ++generation;
    route = sid ? "/sessions/" + sid + "/artifacts" : "/artifacts";
    offset = 0;
    $("artifact-title").textContent = sid ? "本段对话的成果" : "我的成果";
    await more();
    if (current === generation) dialog.showModal();
  }

  $("artifact-more").onclick = () => perform(more);
  $("artifact-close").onclick = () => dialog.close();
  $("deck-close").onclick = () => deck.close();
  deck.onclose = () => frame.removeAttribute("src");
  return { reset, forRun, clearRun, open, preview };
}
