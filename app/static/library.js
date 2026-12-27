// 论文库只保留本次登录的页面状态。切换账号或离开时，关闭阅读窗口并让未完成响应失效。
const $ = id => document.getElementById(id);
const pageSize = 8;

function el(tag, text, css = "") {
  const node = document.createElement(tag);
  node.textContent = text;
  node.className = css;
  return node;
}

function button(text, action, css = "quiet") {
  const node = el("button", text, css);
  node.type = "button";
  node.onclick = action;
  return node;
}

export function setupLibrary({ api, notice, perform, trash, onUpload, isBusy, expired }) {
  const reader = $("paper-text");
  const input = $("pdf-file");
  const query = $("paper-query");
  let generation = 0;
  let listRequest = 0;
  let timer;
  let offset = 0;
  let selected = null;
  let active = null;
  let nextRead = null;
  let sectionNames = new Map();

  function clearReading() {
    reader.close();
    nextRead = null;
    sectionNames.clear();
    for (const id of ["paper-results", "section-list", "source-body", "source-title"]) {
      $(id).replaceChildren();
    }
    $("paper-structure").open = false;
    query.reset();
  }

  function reset() {
    generation++;
    listRequest++;
    clearTimeout(timer);
    offset = 0;
    input.value = "";
    selected = active = null;
    clearReading();
    $("paper-count").textContent = "我的论文";
    for (const id of ["paper-list", "paper-nav", "paper-title", "paper-details"]) $(id).replaceChildren();
    $("paper-empty").hidden = false;
    $("paper-current").hidden = true;
  }

  async function read(params, offset = 0) {
    const ticket = generation;
    const args = new URLSearchParams({ ...params, ingestion_id: active, offset, limit: 8000 });
    const result = await api("/papers/" + selected + "/read?" + args);
    if (ticket !== generation) return;
    const hit = result.results[0];
    if (!offset) {
      $("source-title").textContent = hit.section_path + (params.chunk_id ? " · 证据切片" : "");
      $("source-body").textContent = "";
      reader.showModal();
      reader.scrollTop = 0;
    }
    $("source-body").textContent += hit.text;
    nextRead = result.next_offset === null ? null : () => read(params, result.next_offset);
    $("source-more").hidden = !nextRead;
  }

  function tracking(paper) {
    return paper.ingestion_status === "processing" || !!paper.switch_mode ||
      ["pending", "processing"].includes(paper.embedding_status) || !!paper.embedding_next_retry_at ||
      (paper.pending_ingestion_id && (paper.embedding_status === "ready" || paper.retrieval_mode === "bm25"));
  }

  function batchAction(paper, action) {
    const id = paper.paper_id;
    const batch = paper.latest_ingestion_id;
    const ticket = generation;
    const expected = paper.active_ingestion_id;
    if (action === "activate" &&
        !confirm("切换后将使用新版本的关键词检索。旧回答仍保留，旧引用可能无法打开。确认切换吗？")) return;
    return perform(async () => {
      const args = action === "retry-embedding" ? "" : "?expected=" + expected;
      await api("/papers/" + id + "/batches/" + batch + "/" + action + args, "POST");
      if (ticket === generation) await load(id);
    });
  }

  function showEmbedding(details, paper) {
    const pending = !!paper.pending_ingestion_id;
    if (paper.ingestion_status !== "ready" || (!pending && paper.latest_ingestion_id !== active)) return;
    const status = paper.embedding_status;
    if (pending) details.append(el("p", "当前仍使用原版本。"));
    if (["pending", "processing"].includes(status)) {
      details.append(el("p", pending ? "正在生成新版本的向量。" : "已可用关键词检索，正在生成向量。"));
    }
    if (pending && (paper.switch_mode === "keyword" || status === "ready" || paper.retrieval_mode === "bm25")) {
      details.append(el("p", "新版本已就绪，等待原版本的任务结束后切换。"));
      return;
    }
    if (status === "disabled") details.append(el("p", "未配置嵌入模型，仅支持关键词检索。"));
    if (paper.embedding_error) details.append(el("p", paper.embedding_error, "failed"));
    if (paper.embedding_next_retry_at) {
      const when = new Date(paper.embedding_next_retry_at).toLocaleTimeString();
      details.append(el("p", "预计 " + when + " 进行第 " + (paper.embedding_retry_count + 1) + " 次自动重试。"));
    }
    if (status === "failed" || status === "disabled" && paper.can_embed) {
      details.append(button("重试向量生成", () => batchAction(paper, "retry-embedding")));
    }
    if (pending && ["failed", "disabled"].includes(status) && !paper.embedding_next_retry_at) {
      details.append(button("保留原版本", () => batchAction(paper, "keep")));
      details.append(button("切换到新版本，仅用关键词检索", () => batchAction(paper, "activate")));
    }
  }

  async function showPaper(paper) {
    const changed = selected !== paper.paper_id || active !== paper.active_ingestion_id;
    if (changed) generation++;
    const ticket = generation;
    selected = paper.paper_id;
    active = paper.active_ingestion_id;
    if (changed || !active) clearReading();
    $("paper-empty").hidden = true;
    $("paper-current").hidden = false;
    $("paper-title").textContent = paper.title;
    const details = $("paper-details");
    details.replaceChildren();
    const running = paper.ingestion_status === "processing";
    $("reindex").hidden = running || !!paper.pending_ingestion_id;
    $("paper-ready").hidden = !active;
    if (running) {
      const progress = { registered: "正在保存 PDF", file_saved: "正在解析 PDF", parsed: "正在切分正文",
        chunked: "正在写入正文和关键词索引", indexed: "正在登记切片目录" };
      details.append(el("p", (active ? "重建期间仍使用原版本。" : "") + (progress[paper.stage] || "正在入库") + "…"));
    }
    if (paper.error_message) details.append(el("p", paper.error_message, "failed"));
    if (!active) return;
    const source = paper.parser === "grobid" ? "Grobid 章节解析" : "本地按页解析";
    const mode = paper.retrieval_mode === "hybrid" ? "向量 + BM25" : "BM25 关键词";
    details.append(el("p", source + "　·　" + paper.chunk_count + " 个切片　·　" + mode));
    showEmbedding(details, paper);
    if (!changed && sectionNames.size) return;
    const doc = await api("/papers/" + selected + "/inspect");
    if (ticket !== generation) return;
    if (doc.ingestion_id !== active) return load(selected);
    for (const item of doc.sections) {
      sectionNames.set(item.section_id, item.section_path);
      $("section-list").append(button(item.section_path + "　·　" + item.chars + " 字符",
        () => perform(() => read({ section_id: item.section_id })), "section-link"));
    }
  }

  async function load(prefer = selected) {
    clearTimeout(timer);
    const request = ++listRequest;
    const page = await api("/papers?limit=" + pageSize + "&offset=" + offset, "GET", undefined, true);
    if (request !== listRequest) return;
    const current = page.items.find(item => item.paper_id === prefer) || page.items[0];
    $("paper-count").textContent = "我的论文 · " + page.total;
    const list = $("paper-list");
    list.replaceChildren();
    for (const item of page.items) {
      const entry = button("", () => perform(() => load(item.paper_id)), "paper-row");
      entry.setAttribute("aria-current", String(item === current));
      entry.append(el("span", item.title));
      const progress = item.ingestion_status === "processing" ? "入库中" :
        item.status === "ready" ? item.chunk_count + " 个切片" : "入库失败";
      entry.append(el("small", progress));
      list.append(entry);
    }
    const nav = $("paper-nav");
    nav.replaceChildren();
    const move = delta => perform(() => { offset += delta; return load(null); });
    if (offset > 0) nav.append(button("上一页", () => move(-pageSize)));
    if (offset + pageSize < page.total) nav.append(button("下一页", () => move(pageSize)));
    if (!current) {
      if (offset > 0) { offset = 0; return load(null); }
      reset();
      return;
    }
    await showPaper(current);
    if (request !== listRequest) return;
    if (page.items.some(tracking)) {
      const stamp = generation;
      const watch = async () => {
        if (request !== listRequest || stamp !== generation) return;
        if (isBusy()) {
          timer = setTimeout(watch, 800);
          return;
        }
        try {
          // 只轮询状态，不主动恢复登录。完成后重新读取列表和新批次。
          const pending = page.items.filter(tracking);
          for (const item of pending) {
            const status = await api("/papers/" + item.paper_id + "/status");
            if (request !== listRequest || stamp !== generation) return;
            if (isBusy()) {
              timer = setTimeout(watch, 800);
              return;
            }
            if (["ingestion_status", "stage", "switch_mode", "pending_ingestion_id", "active_ingestion_id", "embedding_status",
                 "embedding_next_retry_at", "retrieval_mode"].some(key => status[key] !== item[key])) return await load();
          }
          timer = setTimeout(watch, 1200);
        } catch (error) {
          if (request !== listRequest || stamp !== generation) return;
          if (error.status === 401) expired();
          else notice("入库进度暂时不可用，请刷新。", true);
        }
      };
      timer = setTimeout(watch, 800);
    }
  }

  $("library-refresh").onclick = () => perform(() => load());
  $("delete-paper").onclick = () => selected && trash.remove("/papers/" + selected);
  $("upload-paper").onclick = () => input.click();
  input.onchange = () => perform(async () => {
    const file = input.files[0];
    input.value = "";
    if (!file) return;
    if (file.size > 50 * 1024 * 1024) throw new Error("单篇论文不能超过 50 MB。");
    const form = new FormData();
    form.append("file", file);
    onUpload();
    notice("正在上传…");
    const ticket = generation;
    let item;
    try { item = await api("/papers/upload", "POST", form); }
    catch (error) {
      if (ticket !== generation) return;
      if (error.detail?.code !== "paper_trashed") throw error;
      notice();
      return trash.open(error.detail.paper_id);
    }
    if (ticket !== generation) return;
    offset = 0;
    if (item.duplicate) {
      // 重复文件可能在后面的分页中。使用服务端给出的本人列表位置。
      offset = Math.floor(item.position / pageSize) * pageSize;
    }
    await load(item.paper_id);
    notice(item.duplicate ? "论文已存在，已打开原记录。" : "上传成功。");
  });
  $("reindex").onclick = () => perform(async () => {
    if (!confirm("用当前解析与检索设置重新入库？新批次成功前仍可查看旧证据。")) return;
    const ticket = generation;
    await api("/papers/" + selected + "/reindex", "POST");
    if (generation === ticket) await load();
  });
  $("source-close").onclick = () => reader.close();
  $("source-more").onclick = () => { if (nextRead) perform(nextRead); };
  query.onsubmit = event => {
    event.preventDefault();
    perform(async () => {
      const value = query.elements.query.value.trim();
      if (!value) throw new Error("请输入检索词。");
      const ticket = generation;
      const region = $("paper-results");
      region.replaceChildren();
      notice("正在查找证据…");
      const data = await api("/papers/" + selected + "/search", "POST",
        { query: value, ingestion_id: active, top_k: 5 });
      if (ticket !== generation) return;
      notice();
      const info = data.results.length ? "相关证据 · " + data.results.length + (data.reranked ? " · 已重排" : "") :
        "没有匹配结果，请试试原文中的关键词。";
      region.append(el("h3", info));
      for (const warning of data.warnings) region.append(el("p", warning));
      for (const row of data.results) {
        const hit = el("div", "", "evidence");
        const heading = el("div", "", "source-bar");
        heading.append(el("strong", row.section_path),
          button("查看所在原文", () => perform(() => read({ section_id: row.section_id }))));
        hit.append(heading, el("p", row.text.replace(/^【[^\n]*】\s*/, "")));
        region.append(hit);
      }
    });
  };
  return { reset, load, selectedPaper: () => selected };
}
