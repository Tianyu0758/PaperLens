// 删除、恢复和彻底清理都先显示具体对象。选择只在当前账号的窗口内有效，延迟响应不能写回新窗口。
const $ = id => document.getElementById(id);
const kinds = {paper:"论文", session:"对话", plan:"演示源稿", outline:"汇报大纲", html:"HTML 演示",
  report:"检查报告", screenshot:"页面截图", chart:"计算图表", csv:"数据表", data:"计算数据", text:"文本结果"};
const type = r => kinds[r.kind || r.resource_type] || "文件";
const time = iso => new Date(iso).toLocaleString("zh-CN", {hour12:false});
const title = r => type(r) + (r.revision ? " · v" + r.revision : "") + "　" + r.name;
const key = r => r.resource_type + "/" + r.resource_id;
const node = (tag, text = "", cls = "") => {
  const el = document.createElement(tag);
  el.className = cls;
  el.textContent = text;
  return el;
};
function button(text, handler, cls = "secondary", id = "") {
  const el = node("button", text, cls);
  el.type = "button";
  if (id) el.id = "trash-" + id;
  el.onclick = handler;
  return el;
}
function counts(items) {
  const groups = [["paper", "篇论文"], ["session", "段对话"], ["artifact", "个文件"]];
  return groups.map(([t, label]) => [items.filter(r => r.resource_type === t).length, label])
    .filter(([n]) => n).map(([n, label]) => n + " " + label).join("、") || "无";
}
function item(r) {
  const box = node("div", "", "bin-name");
  box.append(node("strong", title(r)));
  const details = [r.session_title, r.turns !== undefined ? r.turns + " 轮问答" : "",
    r.created_at && time(r.created_at), r.size_bytes && Math.ceil(r.size_bytes/1024) + " KB"].filter(Boolean);
  if (details.length) box.append(node("p", details.join(" · "), "muted"));
  if (r.dependents?.length) box.append(node("p", "可能缺图的源稿：" + r.dependents.join("、"), "bin-warning"));
  return box;
}
function group(name, rows, expanded = true) {
  const el = node("details", "", "bin-group");
  el.open = expanded;
  el.append(node("summary", name + "（" + rows.length + "）"));
  for (const r of rows) el.append(item(r));
  return el;
}

export function setupTrash({ api, expired, preview, changed }) {
  const dialog = $("trash-dialog"), body = $("trash-content"), actions = $("trash-actions");
  const error = $("trash-error");
  let ticket = 0, locked = false;

  function reset() {
    ticket++;
    locked = false;
    dialog.close();
    $("trash-title").textContent = "回收站";
    body.replaceChildren();
    actions.replaceChildren();
    error.textContent = "";
    $("trash-close").disabled = false;
    body.inert = actions.inert = false;
  }

  function page(heading, lead = "") {
    body.replaceChildren();
    if (lead) body.append(node("p", lead, "bin-note"));
    $("trash-title").textContent = heading;
    error.textContent = "";
    actions.replaceChildren();
    if (!dialog.open) dialog.showModal();
    dialog.scrollTop = 0;
  }

  async function run(work) {
    if (locked) return;
    const version = ticket;
    locked = true;
    $("trash-close").disabled = true;
    body.inert = actions.inert = true;
    error.textContent = "";
    try { await work(() => version === ticket && dialog.open); }
    catch (e) {
      if (ticket !== version) return;
      if (e.status === 401) return expired();
      error.textContent = e.status ? e.message : "暂时无法确认结果，请重新打开回收站核对。";
      error.scrollIntoView({block:"nearest"});
    } finally {
      if (ticket === version) {
        locked = false;
        $("trash-close").disabled = false;
        body.inert = actions.inert = false;
      }
    }
  }

  function links() {
    for (const [text, id] of [["论文库","open-library"],["历史对话","open-history"],["我的成果","open-artifacts"]]) {
      actions.append(button(text, () => { reset(); $(id).click(); }, "quiet"));
    }
    actions.append(button("查看回收站", () => open(), "primary", "view"));
  }

  function remove(route) {
    reset();
    page("核对关联内容", "正在读取论文、对话和文件的归属…");
    actions.append(button("重试", () => remove(route)));
    return run(async valid => {
      const view = await api(route + "/deletion-preview");
      if (!valid()) return;
      const selected = new Set();
      const choose = () => {
        page("删除" + type(view.target), "先移入回收站，7 天内可以恢复。到期自动彻底删除。");
        body.append(item(view.target));
        for (const note of view.warnings) body.append(node("p",note,"bin-warning"));
        if (view.blockers.length) {
          body.append(node("p",view.blockers.join(" "),"chat-error"));
          actions.append(button("返回", reset));
          return;
        }
        if (view.already_trashed.length) {
          const earlier = node("details", "", "bin-group");
          earlier.append(node("summary", "已在回收站，期限不变（" + view.already_trashed.length + "）"));
          for (const f of view.already_trashed) earlier.append(node("p", title(f) + " · " + time(f.purge_after)));
          body.append(earlier);
        }
        const picked = () => [view.target, ...view.related.filter(r => selected.has(key(r)))];
        const kept = () => view.related.filter(r => !selected.has(key(r)));
        const summary = node("p", "", "bin-total");
        const update = () => { summary.textContent = "将移入 " + counts(picked()) + "　·　保留 " + counts(kept()); };
        if (view.related.length) {
          const toolbar = node("div", "", "bin-tools");
          toolbar.append(node("strong", "关联内容默认保留"));
          const changes = [];
          const setAll = move => { for (const toggle of changes) toggle(move); update(); };
          toolbar.append(button("保留全部", () => setAll(false), "quiet", "none"),
                         button("全部移入", () => setAll(true), "quiet", "all"));
          body.append(toolbar);
          const byKind = new Map();
          for (const r of view.related) {
            if (!byKind.has(type(r))) byKind.set(type(r), []);
            byKind.get(type(r)).push(r);
          }
          for (const [name, rows] of byKind) {
            const wrap = group(name, [], true);
            wrap.firstChild.textContent = name + "（" + rows.length + "）";
            for (const r of rows) {
              const row = node("div", "", "bin-row");
              row.append(item(r));
              if (r.kind === "html") row.append(button("预览", () => preview(r), "quiet"));
              const choice = node("select");
              choice.setAttribute("aria-label", title(r));
              choice.dataset.kind = r.kind || r.resource_type;
              choice.append(new Option("保留","keep"), new Option("移入回收站","move"));
              function toggle(move) {
                if (move) selected.add(key(r));
                else selected.delete(key(r));
                choice.value = move ? "move" : "keep";
                choice.classList.toggle("bin-remove", move);
              }
              toggle(selected.has(key(r)));
              changes.push(toggle);
              choice.onchange = () => { toggle(choice.value === "move"); update(); };
              row.append(choice);
              wrap.append(row);
            }
            body.append(wrap);
          }
          body.append(summary);
          update();
        } else if (view.target.resource_type !== "artifact") body.append(node("p","没有其他可选的关联对话或文件。"));
        if (view.target.resource_type !== "artifact") body.append(node("p",
          "保留的问答和文件可能包含论文摘录或图片。已下载的副本不受影响。","muted"));
        actions.append(button("取消", reset, "quiet"));
        if (view.related.length) actions.append(button("核对清单", review, "primary", "review"));
        else submitButton();

        function submitButton() {
          const list = picked().slice(1);
          const data = {request_id:crypto.randomUUID(), preview_version:view.preview_version,
            session_ids:list.filter(r => r.resource_type==="session").map(r=>r.resource_id),
            artifact_ids:list.filter(r => r.resource_type==="artifact").map(r=>r.resource_id)};
          const verb = list.length ? "将" + counts(picked()) : "仅将这" + counts(picked());
          actions.append(button(verb + "移入回收站", () => run(async ok => {
            const result = await api(route + "/deletions", "POST", data);
            if (!ok()) return;
            changed();
            page("已移入回收站", "已移入 " + counts(result.items) + "。请在 " + time(result.items[0].purge_after) + " 前恢复。");
            if (kept().length) body.append(group("已保留", kept(), false));
            links();
          }), "bin-danger", "submit"));
        }
        function review() {
          page("核对删除清单", "将移入 " + counts(picked()) + "　·　保留 " + counts(kept()));
          body.append(group("将移入回收站", picked()));
          if (kept().length) body.append(group("将保留", kept(), false));
          if (picked().some(r => r.kind === "plan")) body.append(node("p","移入的源稿无法用于修订，已有 HTML 仍可播放。","bin-warning"));
          body.append(node("p","移入后可在 7 天内恢复，逾期彻底删除。保留内容和本地副本不会一并清除。","muted"));
          actions.append(button("取消",reset,"quiet"),button("返回修改",choose,"secondary","back"));
          submitButton();
        }
      };
      choose();
    });
  }

  function open(paperId = null) {
    reset();
    page("回收站","正在读取回收站…");
    actions.append(button("重试", () => open(paperId)));
    return run(async valid => {
      const rows = [];
      let result;
      do {
        result = await api("/trash?limit=200&offset=" + rows.length);
        if (!valid()) return;
        rows.push(...result.items);
      } while (result.has_more);
      const selected = new Set();
      if (paperId) {
        const paper = rows.find(r => r.resource_type === "paper" && r.resource_id === paperId);
        if (paper?.can_restore) {
          page("这篇论文在回收站", "只恢复原论文。其他对话和文件不会被一并恢复。");
          body.append(item(paper),node("p","请在 " + time(paper.purge_after) + " 前恢复。"));
          actions.append(button("取消",reset,"quiet"));
          commit([paper],false,"恢复原论文");
        } else {
          page("论文暂时不可恢复", paper ? "该论文正在清理，请完成后重新上传。" : "论文状态已变化，请刷新论文库。");
          actions.append(button("关闭",reset));
        }
        return;
      }

      function browse() {
        page("回收站", "保留 7 天，时间按本机时区显示。到期后自动清理。只有选中的项目会被处理。");
        if (!rows.length) body.append(node("p","回收站为空。","bin-total"));
        const groups = new Map();
        for (const r of rows) {
          if (!groups.has(r.deletion_id)) groups.set(r.deletion_id, []);
          groups.get(r.deletion_id).push(r);
        }
        const restore = button("恢复所选", () => review(false), "primary", "restore");
        const purge = button("彻底删除所选", () => review(true), "bin-danger", "purge");
        const total = node("span", "", "bin-count");
        const sync = () => {
          restore.disabled = purge.disabled = !selected.size;
          total.textContent = "已选 " + selected.size + " 项";
        };
        for (const items of groups.values()) {
          const wrap = group("", [], true);
          wrap.firstChild.textContent = time(items[0].trashed_at) + " 移入 · " + counts(items);
          const available = items.filter(r => r.can_restore);
          const inputs = [];
          if (available.length > 1) wrap.append(button("选中本批可恢复项", () => {
            for (const check of inputs) if (!check.checked) check.click();
          }, "quiet"));
          for (const r of items) {
            const row = node("label", "", "bin-row");
            const check = node("input");
            check.type = "checkbox";
            check.dataset.kind = r.kind || r.resource_type;
            check.value = r.trash_id;
            check.disabled = !r.can_restore;
            check.checked = selected.has(r.trash_id);
            if (r.can_restore) inputs.push(check);
            check.onchange = () => {
              if (check.checked) selected.add(r.trash_id);
              else selected.delete(r.trash_id);
              sync();
            };
            const detail = item(r);
            detail.append(node("p", r.can_restore ? "请在 " + time(r.purge_after) + " 前恢复" :
              r.error || "已到期或正在清理，不可恢复。", r.can_restore ? "muted" : "bin-warning"));
            row.append(check, detail);
            wrap.append(row);
          }
          body.append(wrap);
        }
        actions.append(button("刷新", () => open(), "quiet"), total, restore, purge);
        sync();
      }
      function review(purge) {
        const items = rows.filter(r => selected.has(r.trash_id));
        page(purge ? "确认彻底删除" : "确认恢复", "已选 " + counts(items));
        body.append(group(purge ? "将彻底删除" : "将恢复", items));
        if (purge) {
          body.append(node("p","彻底删除后无法恢复。未选中的项目不会一起删除。","bin-warning"));
          if (items.some(r=>r.resource_type==="paper")) body.append(node("p","保留的对话将永久只读，不能再定位这份原文。"));
          if (items.some(r=>r.resource_type==="session")) body.append(node("p","对应问答、摘要和任务记录会一起清除。保留的文件可在「我的成果」中使用。"));
          if (items.some(r=>r.kind==="plan")) body.append(node("p","删除源稿后无法用该版本修改页面，独立 HTML 仍可播放。"));
        } else {
          body.append(node("p","论文回到论文库，对话回到历史记录，文件回到「我的成果」。若原论文不可用，对话只能查看。"));
        }
        actions.append(button("返回修改",browse,"secondary","back"));
        commit(items,purge,purge ? "确认彻底删除" : "确认恢复");
      }
      browse();
    });
  }

  function commit(items, purge, label) {
    const data = {request_id:crypto.randomUUID(), trash_ids:items.map(r => r.trash_id)};
    if (purge) data.confirm = true;
    actions.append(button(label, () => run(async valid => {
      const result = await api(purge ? "/trash/purge" : "/trash/restore","POST",data);
      if (!valid()) return;
      const pending = result.items.filter(r => r.status==="purging").length;
      changed();
      page(purge ? (pending ? "仍有项目正在清理" : "已彻底删除") : "已恢复",
        pending ? "有 " + pending + " 项尚未清理完成，系统会重试，请在回收站查看状态。" :
        counts(result.items) + (purge ? "已清理，未选项目不受影响。" : "已放回原位置，未选项目的恢复期限不变。"));
      links();
    }), purge ? "bin-danger" : "primary", "confirm"));
  }

  $("trash-close").onclick = reset;
  dialog.oncancel = e => { e.preventDefault(); if (!locked) reset(); };
  return { reset, remove, open };
}
