// 检索范围保存在当前对话。弹窗只提交论文 ID，用户、权限和版本由后端复核。
export function setupScope({ api, perform, current, refresh }) {
  const get = id => document.getElementById(id);
  const dialog = get("scope-dialog"), picker = get("scope-mode"), list = get("scope-items");
  const error = get("scope-error"), open = get("scope-open");
  const label = s => s.scope_mode === "selected" ? "已选 " + s.selected_paper_ids.length + " 篇" :
    (s.scope_mode === "library" ? "全部论文" : "自动选择");
  let chat, available = [];
  function reset() {
    dialog.close();
    open.hidden = true;
    chat = null;
    list.replaceChildren();
    available = [];
  }
  function render() {
    error.textContent = "";
    list.hidden = picker.value !== "selected" && available.length > 0;
    get("scope-help").textContent = {
      auto: "根据提问和当前关注的论文选择范围。询问库内相关研究时可搜索全库。",
      library: "允许查找本人全部可用论文。要求逐篇核对时，请在问题中说明。",
      selected: "仅在勾选范围内查证。超出范围的历史和混合源稿不会发给模型。"
    }[picker.value] + " 保存后仅影响后续提问。";
  }
  picker.onchange = render;
  open.onclick = () => perform(async () => {
    const selected = current();
    if (!selected) return;
    const rows = [];
    for (let offset = 0; ; offset += 100) {
      const page = await api("/papers?limit=100&offset=" + offset, "GET", undefined, true);
      if (current() !== selected) return;
      rows.push(...page.items);
      if (rows.length >= page.total || !page.items.length) break;
    }
    chat = selected;
    available = rows.filter(r => r.status === "ready" && r.active_ingestion_id);
    list.replaceChildren();
    for (const row of available) {
      const line = document.createElement("label"), box = document.createElement("input");
      box.type = "checkbox";
      box.value = row.paper_id;
      box.checked = chat.selected_paper_ids.includes(row.paper_id) || chat.focus_paper_id === row.paper_id;
      line.append(box, document.createTextNode(row.title + " · " + row.paper_id.slice(0, 6)));
      list.append(line);
    }
    if (!available.length) list.textContent = "暂无可用论文，请先上传 PDF 并等待入库完成。";
    picker.value = !chat.session_id && chat.scope_mode === "auto" && available.length ? "selected" : chat.scope_mode;
    render();
    dialog.showModal();
  });
  get("scope-close").onclick = () => dialog.close();
  get("scope-save").onclick = () => perform(async () => {
    if (!chat || current() !== chat) return;
    const ids = picker.value === "selected" ? Array.from(list.querySelectorAll(":checked"), n => n.value) : [];
    if (picker.value === "selected" && !ids.length) {
      error.textContent = "请至少选择一篇已就绪的论文。";
      return;
    }
    const selected = chat;
    const focus = chat.focus_paper_id || chat.paper_id;
    const payload = { scope_revision:chat.scope_revision, scope_mode:picker.value, selected_paper_ids:ids,
      focus_paper_id:picker.value === "auto" && available.some(p => p.paper_id === focus) ? focus : null };
    if (!chat.session_id) {
      // 首页仅暂存本次选择，发出首问后由后端按账号重新校验。
      Object.assign(chat, payload);
      dialog.close();
      show(chat);
      return;
    }
    try {
      await api("/sessions/" + chat.session_id + "/scope", "PUT", payload);
    } catch (problem) {
      if (current() === selected) error.textContent = problem.message;
      return;
    }
    if (current() !== selected) return;
    dialog.close();
    await refresh(selected.session_id);
  });
  async function skipped(entries, progress, valid) {
    for (const entry of entries) {
      if (!valid()) return;
      let title = "一篇论文";
      try { title = (await api("/papers/" + entry.paper_id + "/status")).title; } catch {}
      if (!valid()) return;
      const note = document.createElement("li");
      note.textContent = title + (entry.reason === "switching" ? " 正在切换版本" : " 暂不可用") +
        "，本轮已跳过。恢复后可在检索范围内选中该篇补查。";
      progress.append(note);
    }
  }
  function show(s) {
    open.hidden = !!s.source_deleted_at;
    get("scope-label").textContent = !s.session_id && s.scope_mode === "auto" ? "选择论文" : label(s);
    open.title = "检索范围 · " + label(s);
  }
  return {reset, label, skipped, show};
}
