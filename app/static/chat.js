// 对话页只在浏览器历史中记录当前账号与对话 ID。可见消息读数据库，进度经 SSE 补发。
import { setupSwitch } from "./switch.js";
import { setupScope } from "./scope.js";
import { runPanel, resetPanel } from "./run-panel.js";

const $ = id => document.getElementById(id);
const endings = new Set(["run.completed", "run.failed", "run.interrupted", "run.cancelled", "run.needs_confirmation"]);
const inFlight = new Set(["queued", "running", "recovering", "retry_wait", "cancel_requested"]);
const stages = ["run.queued", "run.started", "stage.changed", "tool.started", "tool.completed", "tool.failed",
  "plan.updated", "plan.revised", "graph.reconciled", "agent.repetition",
  "run.cancel_requested", "run.retry_wait", "run.recovering", "artifact.created", "presentation.checked", "scope.skipped", ...endings];

function node(tag, text, css = "") {
  const result = document.createElement(tag);
  result.textContent = text;
  result.className = css;
  return result;
}

function action(text, fn, css = "quiet") {
  const button = node("button", text, css);
  button.type = "button";
  button.onclick = fn;
  return button;
}

export function setupChat({ api, perform, notice, files, trash, storage, openSaved, isBusy, expired }) {
  const field = $("chat-input");
  const choice = $("chat-model");
  const form = $("chat-form");
  const reader = $("chat-reader");
  let owner, paperId, session, models, active, next, pending, selectedRun;
  let generation = 0, stream, retryTimer, offset, turnRows, panel;
  let queueOpen = false, versionTimer;
  // 只在当前页面内按对话记住确认。刷新、退出登录或切换账号后重新询问。
  const agentApprovals = new Map();
  const approvalKey = (chat, model) => JSON.stringify([
    owner, model.config_id, model.revision, chat.context_epoch, chat.scope_revision
  ]);
  const path = () => "/sessions/" + session.session_id;
  let switches, unavailable = false;
  const layout = document.querySelector(".chat-layout");
  const narrow = matchMedia("(max-width: 1060px)");
  let detailsPreferred = !narrow.matches;
  function details(visible) {
    $("run-details").hidden = !visible;
    $("show-details").setAttribute("aria-expanded", String(visible));
    layout.classList.toggle("details-open", visible);
  }
  $("show-details").onclick = () => {
    detailsPreferred = $("run-details").hidden;
    details(detailsPreferred);
  };
  $("hide-details").onclick = () => {
    detailsPreferred = false;
    details(false);
    $("show-details").focus();
  };
  narrow.onchange = () => {
    detailsPreferred = !narrow.matches;
    details(detailsPreferred && !!turnRows?.length);
  };
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && narrow.matches && !$("run-details").hidden &&
        !document.querySelector("dialog[open]")) $("hide-details").click();
  });
  const unresolved = () => turnRows?.find(row => row.status === "needs_confirmation");
  const changing = () => ["generating", "ready"].includes(switches?.last?.status);
  const scope = setupScope({ api, perform, current: () => session, refresh: async sid => {
    const draft = field.value, model = choice.value;
    await select(sid);
    if (session?.session_id !== sid) return;
    field.value = draft;
    if (!session.model_config_id) choice.value = model;
    updateForm();
  }});
  const change = setupSwitch({
    api, perform, notice, expired,
    state: () => ({ session, models, switches, busy: !!(active || pending || unresolved()) }),
    async refresh(freshModel) {
      // 只在这次显式跳转时传递尚未发送的草稿。刷新页面和切换账号不会保留它。
      const text = field.value, ownerBefore = owner, sid = session.session_id;
      if (freshModel) await create(paperId);
      else await select(sid);
      if (!session || owner !== ownerBefore || (!freshModel && session.session_id !== sid)) return;
      if (freshModel) choice.value = freshModel;
      field.value = text;
      updateForm();
      if (!form.hidden) field.focus();
    },
    block(item) {
      switches.last = item;
      updateForm();
      render();
    }
  });

  function disconnect() {
    panel?.dispose();
    panel = null;
    resetPanel();
    stream?.close();
    clearTimeout(versionTimer);
    clearTimeout(retryTimer);
    stream = null;
    selectedRun = null;
  }

  function clearTurn() {
    disconnect();
    change.reset();
    scope.reset();
    switches = null;
    $("chat-switch").hidden = true;
    $("delete-chat").hidden = true;
    $("deleted-source").hidden = true;
    $("deleted-source-label").textContent = "";
    files.reset();
    $("chat-all-files").hidden = true;
    $("import-files").hidden = true;
    reader.close();
    $("chat-progress-title").textContent = "执行进度";
    field.value = "";
    session = pending = active = next = null;
    queueOpen = false;
    turnRows = [];
    for (const id of ["chat-progress", "chat-sources", "chat-title", "chat-messages", "chat-model",
                      "chat-source-title", "chat-excerpt", "chat-policy", "chat-status", "chat-paper"]) {
      $(id).replaceChildren();
    }
    for (const id of ["chat-bottom", "chat-refresh", "chat-rename", "chat-earlier", "chat-resend"]) $(id).hidden = true;
    unavailable = false;
    details(false);
    $("show-details").hidden = true;
    $("chat-context").hidden = true;
    $("chat-model").hidden = true;
    $("chat-settings").hidden = true;
    layout.classList.remove("landing");
    form.hidden = true;
  }

  function reset(keepHistory = false) {
    generation++;
    clearTurn();
    owner = paperId = null;
    models = [];
    if (keepHistory) {
      for (const entry of $("chat-history").querySelectorAll("button")) entry.setAttribute("aria-current","false");
      return;
    }
    agentApprovals.clear();
    offset = 0;
    $("chat-history").replaceChildren();
    $("chat-more").hidden = true;
  }

  async function list(append = false) {
    const ticket = generation;
    const response = await api("/sessions?limit=25&offset=" + (append ? offset : 0));
    if (ticket !== generation) return;
    const nav = $("chat-history");
    if (!append) {
      nav.replaceChildren();
      offset = 0;
    }
    for (const chat of response.sessions) {
      const button = action(chat.title, () => perform(() => openSaved(chat.session_id)), "history-item");
      // 打开工作台时列表先于消息返回。与已有按钮一起等本次切换完成，避免首次点击被忽略。
      button.disabled = isBusy();
      button.dataset.sid = chat.session_id;
      button.title = chat.title;
      button.setAttribute("aria-current", String(session?.session_id === chat.session_id));
      nav.append(button);
    }
    offset += response.sessions.length;
    $("chat-more").hidden = response.sessions.length < 25;
    if (!offset) nav.append(node("p", "暂无历史对话", "muted"));
    return response.sessions;
  }

  function snapshot() {
    if (!session) return null;
    return {sid:session.session_id, text:field.value, model:choice.value,
      scope:session.session_id ? null : {scope_mode:session.scope_mode, selected_paper_ids:session.selected_paper_ids}};
  }

  function fillModels(info) {
    choice.replaceChildren();
    for (const config of models) {
      const option = node("option", config.config_name + " · " + config.model_name);
      option.value = config.config_id;
      option.selected = info.model_config_id ? config.config_id === info.model_config_id : config.is_default;
      choice.append(option);
    }
    choice.disabled = !!info.model_config_id;
    choice.hidden = !models.length || info.binding_status === "unavailable";
    $("chat-settings").hidden = !choice.hidden;
  }

  async function open(uid, paper = null, saved = null, options = {}) {
    owner = uid;
    const ticket = generation;
    // 点击已加载的历史记录时保留侧栏页码和滚动位置。
    const recent = saved && Array.from($("chat-history").children).some(item => item.dataset.sid === saved)
      ? [] : await list();
    if (ticket !== generation) return;
    if (paper) {
      const related = await api("/sessions?limit=1&paper_id=" + paper);
      if (ticket !== generation) return;
      if (related.sessions.length) return select(related.sessions[0].session_id);
      return create(paper);
    }
    const sid = saved || (options.recent && recent[0]?.session_id);
    const draft = options.draft;
    if (sid) {
      await select(sid);
      if (session?.session_id !== sid) return;
    } else {
      const configs = await api("/me/model-configs");
      if (ticket !== generation) return;
      models = configs;
      session = {scope_mode:"auto", selected_paper_ids:[], ...draft?.scope};
      switches = {history:[]};
      fillModels(session);
      scope.show(session);
      layout.classList.add("landing");
      $("chat-bottom").hidden = false;
    }
    if (draft) {
      field.value = draft.text;
      if (!session.model_config_id && models.some(m => m.config_id === draft.model)) choice.value = draft.model;
    }
    updateForm();
  }

  async function create(paper) {
    const ticket = generation;
    const item = await api("/sessions", "POST", { scope_mode:"auto", focus_paper_id:paper || null });
    if (ticket !== generation) return;
    await select(item.session_id);
    if (session?.session_id === item.session_id) await list();
  }

  async function select(sid) {
    const ticket = ++generation;
    clearTurn();
    const [info, configs, transitions] = await Promise.all([
      api("/sessions/" + sid), api("/me/model-configs"), api("/sessions/" + sid + "/model-switches")
    ]);
    if (ticket !== generation) return;
    switches = transitions;
    session = info;
    paperId = info.paper_id;
    models = configs;
    history.replaceState({ owner, sid }, "");
    for (const entry of $("chat-history").querySelectorAll("button")) {
      entry.setAttribute("aria-current", String(entry.dataset.sid === sid));
    }
    $("chat-title").textContent = info.title;
    $("chat-rename").hidden = false;
    $("delete-chat").hidden = false;
    $("chat-all-files").hidden = false;
    $("import-files").hidden = false;
    let paper, offline = false;
    if (paperId) {
      try { paper = await api("/papers/" + paperId + "/status"); }
      catch (error) {
        offline = error.detail?.code === "paper_store_unavailable";
        if (!offline && error.status !== 404) throw error;
      }
    }
    if (ticket !== generation) return;
    queueOpen = !!paper?.switch_mode;
    $("chat-paper").textContent = offline ? "检索库未就绪，仍可查看历史对话" :
      paper?.title || (info.source_deleted_at ? "原论文不可用" : scope.label(info));
    scope.show(info);
    if (info.source_deleted_at) {
      $("deleted-source").hidden = false;
      $("restore-source").hidden = !paperId;
      $("deleted-source-label").textContent = paperId ? "原论文在回收站，当前仅可查看历史。" : "原论文已彻底删除，当前仅可查看历史。";
    }
    unavailable = !!info.source_deleted_at || (!!paperId && paper?.status !== "ready");
    $("chat-context").hidden = false;
    fillModels(info);
    await messages(false);
    if (ticket !== generation) return;
    $("chat-bottom").hidden = false;
    const last = turnRows.at(-1);
    if (last) timeline(active || unresolved()?.run_id || last.run_id, !!active);
    else $("chat-status").textContent = "等待提问";
  }

  function syncControls() {
    if (!session) return;
    $("scope-open").disabled = changing() || !!pending || !!unresolved();
    $("chat-send").disabled = isBusy() || form.hidden || !field.value.trim();
    field.rows = Math.min(6, Math.max(2, field.value.split("\n").length));
  }

  function updateForm() {
    const config = models.find(m => m.config_id === choice.value);
    const switching = changing();
    const blocked = !!unresolved();

    $("chat-switch").hidden = !switching && (blocked || !session.model_config_id || models.length < 2 ||
      !!active || !!pending || unavailable || session.binding_status === "unavailable");
    $("chat-switch").textContent = switching ? "继续处理切换" : "更换模型";
    field.placeholder = "提问、比较论文，或描述你的组会汇报需求…";
    let hint = "";
    if (blocked) hint = "上轮费用待确认。请先结束该轮，或确认风险后重试。";
    else if (switching) hint = "模型切换尚未确认。请点「继续处理切换」查看进度、确认或取消。";
    else if (unavailable) hint = "原论文不可用，仍可查看历史问答。";
    else if (session.binding_status === "unavailable") hint = "原配置已删除或模型已更换。请新建对话，旧历史仅供查看。";

    form.hidden = !!hint || (!!active && !queueOpen) || !!pending;
    const focus = session.focus_task;
    const banner = $("chat-focus");
    banner.hidden = form.hidden || !!active || !focus?.can_continue || session.binding_status === "key_changed";
    banner.textContent = banner.hidden ? "" : focus.status === "waiting_input"
      ? "组会大纲已就绪，输入「继续」由研究助手生成 HTML。"
      : "组会汇报已暂停，输入「继续」由研究助手重新尝试。";
    $("chat-resend").hidden = !pending;
    if (!hint && active && !queueOpen) hint = "回答生成中。离开页面后任务会继续执行。";
    if (!hint && pending) hint = "上次提交结果不确定，可用相同标识确认，或刷新查看历史。";
    if (!hint && config) hint = (session.binding_status === "key_changed" ? "该模型的 Key 已更新。 " : "") +
      "发送至 " + new URL(config.base_url).host + "。按需读取论文和授权成果，研究任务可能多次计费。";
    if (queueOpen && !form.hidden) hint = "新追问将排队，待旧任务完成后使用新版论文。" + hint;
    $("chat-policy").textContent = hint;
    syncControls();
  }

  async function excerpt(ref) {
    const ticket = generation;
    const args = new URLSearchParams({ ingestion_id: ref.ingestion_id, offset: ref.offset || 0,
                                      limit: ref.limit || 8000 });
    args.set(ref.chunk_id ? "chunk_id" : "section_id", ref.chunk_id || ref.section_id);
    let result;
    try {
      if (!ref.paper_id) throw new Error("这条历史引用未记录原论文。");
      result = await api("/papers/" + encodeURIComponent(ref.paper_id) + "/read?" + args);
    } catch (error) {
      if (ticket !== generation) return;
      if (error.status === 409) throw new Error("论文已重新入库。原回答仍保留，旧批次的引用无法再打开。");
      throw error;
    }
    if (ticket !== generation) return;
    $("chat-source-title").textContent = citationLabel(ref);
    $("chat-excerpt").textContent = result.results[0].text.replace(/^【[^\n]*】\s*/, "");
    reader.showModal();
  }

  function citationLabel(ref) {
    const where = [ref.paper_title, ref.section_path, ref.page_number && ("第 " + ref.page_number + " 页")];
    return "[" + ref.number + "] " + [...new Set(where.filter(Boolean))].join(" · ");
  }

  function sources(refs = []) {
    const box = $("chat-sources");
    box.replaceChildren();
    if (session?.source_deleted_at) {
      box.append(node("p", "原文不可用，仍可查看回答中的引用编号。", "muted"));
      return;
    }
    for (const ref of refs) {
      box.append(action(citationLabel(ref),
        () => perform(() => excerpt(ref)), "source-item"));
    }
    if (!refs.length) box.append(node("p", "暂无证据", "muted"));
  }

  function answerText(row) {
    // 只把本轮返回的真实切片编号做成按钮，模型文字不能决定请求地址。
    const text = node("p", "");
    for (const part of row.content.split(/(\[\d{1,3}\])/g)) {
      const ref = row.citations?.find(item => "[" + item.number + "]" === part);
      if (ref && !session?.source_deleted_at) text.append(action(part, () => perform(() => excerpt(ref)), "chat-citation"));
      else text.append(document.createTextNode(part));
    }
    return text;
  }

  async function decide(row, operation) {
    const sid = session.session_id;
    if (operation === "cancel" && !confirm("取消本轮任务？已发送的模型请求可能仍会计费。")) return;
    await api("/runs/" + row.run_id + "/" + operation, "POST");
    if (session?.session_id === sid) await select(sid);
  }

  function render() {
    const box = $("chat-messages");
    box.replaceChildren();
    layout.classList.toggle("landing", !turnRows.length && !form.hidden);
    $("show-details").hidden = !turnRows.length;
    details(!!turnRows.length && detailsPreferred);
    const boundaries = switches.history.filter(item => item.last_turn >= (turnRows[0]?.turn_index || 1) - 1);
    const markers = through => {
      while (boundaries.length && boundaries[0].last_turn <= through) {
        const item = boundaries.shift();
        const mark = node("div", "", "switch-marker");
        mark.append(node("span", item.source_label + " → " + item.target_label + " · 授权 " + item.count + " 个旧文件"),
                    action("查看摘要", () => change.history(item.switch_id)));
        box.append(mark);
      }
    };
    for (const row of turnRows) {
      markers(row.turn_index - 1);
      const mine = row.role === "user";
      const bubble = node("article", "", mine ? "turn question" : "turn answer");
      const label = mine ? ("第 " + row.turn_index + " 轮 · " + (row.mode === "agent" ? "研究助手" : "论文问答") +
        (row.retry_of ? " · 重试" : "")) : row.model_name_snapshot;
      const author = node("strong", label);
      if (!mine) author.prepend(document.querySelector(".brand .i-mark").cloneNode(true));
      bubble.append(author, mine ? node("p", row.content) : answerText(row));
      if (mine && row.wait_for_batch) {
        bubble.append(node("p", "等待新版论文或前序回答", "muted"));
        bubble.append(action("取消排队", () => perform(async () => {
          const sid = session.session_id;
          await api("/runs/" + row.run_id + "/cancel-wait", "POST");
          if (session?.session_id === sid) await select(sid);
        })));
      }
      if (mine && !row.wait_for_batch && inFlight.has(row.status)) {
        if (row.status === "cancel_requested") bubble.append(node("p", "正在取消，请等待当前操作结束。", "muted"));
        else bubble.append(action("取消任务", () => perform(() => decide(row, "cancel"))));
      }
      if (mine && row.status === "cancelled") bubble.append(node("p", "任务已取消", "muted"));
      if (mine && row.status === "needs_confirmation") {
        bubble.append(node("p", row.error || "模型服务可能已计费，但没有可核实的结果。系统已暂停后续任务。", "chat-error"),
                      action("结束本轮，继续后续排队", () => perform(() => decide(row, "resolve"))));
        if (turnRows.some(item => item.wait_for_batch)) {
          bubble.append(node("p", "若要重试，请先取消后续排队。", "muted"));
        } else if (session.binding_status !== "unavailable" && !unavailable && choice.value) {
          bubble.append(action("确认费用风险并重试", () => perform(() => submit(row.run_id))));
        }
      }
      if (!mine || ["interrupted", "failed"].includes(row.status)) {
        if (row.error) {
          bubble.append(node("p", row.error, "chat-error"));
          if (!active && row.context_epoch === session.context_epoch && !form.hidden) {
            bubble.append(action("结合当前对话重试", () => perform(() => submit(row.run_id))));
          }
        }
        bubble.append(action("查看本轮过程", () => {
          if (active && active !== row.run_id) return notice("最新一轮完成后可查看历史过程。");
          detailsPreferred = true;
          details(true);
          timeline(row.run_id, false);
        }));
      }
      box.append(bubble);
    }
    markers(Infinity);
    if (["unknown", "failed", "expired"].includes(switches.last?.status) &&
        (turnRows.at(-1)?.created_at || "") <= switches.last.created_at) {
      box.append(action("上次模型切换未完成 · 查看详情", () => change.history(switches.last.switch_id)));
    }
    $("chat-earlier").hidden = !next;
  }

  async function messages(earlier) {
    const ticket = generation;
    const view = $("transcript");
    const page = await api(path() + "/messages?limit=12" + (earlier ? "&before_turn=" + next : ""));
    if (ticket !== generation) return;
    const height = view.scrollHeight;
    turnRows = earlier ? [...page.messages, ...turnRows] : page.messages;
    next = page.next_before_turn;
    if (!earlier) {
      session.focus_task = page.focus_task;
    }
    active = unresolved() ? null : turnRows.find(row => inFlight.has(row.status))?.run_id || null;
    updateForm();
    render();
    view.scrollTop = earlier ? view.scrollHeight - height : view.scrollHeight;
  }

  function timeline(rid, live) {
    disconnect();
    selectedRun = rid;
    const ticket = generation;
    const valid = () => ticket === generation && selectedRun === rid && panel === current;
    const current = panel = runPanel(api, rid, valid);
    current.refresh();
    // 重建可能来自另一个浏览器标签页。只有运行中才轮询，不延长登录时限。
    async function watchVersion() {
      if (!valid() || !active || !paperId) return;
      try {
        const state = await api("/papers/" + paperId + "/status");
        if (!valid() || !active) return;
        queueOpen = !!state.switch_mode;
        updateForm();
      } catch (error) {
        if (valid() && error.status === 401) return expired();
      }
      if (valid() && active) versionTimer = setTimeout(watchVersion, 2000);
    }
    if (live) versionTimer = setTimeout(watchVersion, 2000);
    const progress = $("chat-progress");
    const turn = turnRows.find(item => item.run_id === rid);
    files.clearRun();
    if (turn?.mode === "agent" && !live) files.forRun(session.session_id, rid);
    $("chat-progress-title").textContent = turn ? "第 " + turn.turn_index + " 轮 · 执行进度" : "执行进度";
    const status = $("chat-status");
    progress.replaceChildren();
    $("chat-refresh").hidden = true;
    status.textContent = live ? "正在处理" : "读取过程";
    let cursor = 0, retries = 0;
    const row = turnRows.find(r => r.run_id === rid && r.role === "assistant");
    sources(row?.citations);

    function failed(error) {
      if (!valid()) return;
      if (error.status === 401) return expired();
      status.textContent = "进度连接已断开";
      $("chat-refresh").hidden = false;
    }

    async function finish() {
      if (!valid()) return;
      stream?.close();
      current.finish();
      if (live) {
        await messages(false);
        if (!valid()) return;
        if (active && active !== rid) return timeline(active, true);
        const result = turnRows.find(r => r.run_id === rid && r.role === "assistant");
        sources(result?.citations);
        if (turn?.mode === "agent") files.forRun(session.session_id, rid);
      }
    }

    function connect() {
      if (!valid()) return;
      const channel = new EventSource("/runs/" + rid + "/events?after=" + cursor);
      stream = channel;
      for (const name of stages) channel.addEventListener(name, event => {
        if (!valid() || stream !== channel) return;
        const entry = JSON.parse(event.data);
        if (entry.run_id !== rid || entry.seq <= cursor) return;
        if (entry.seq !== cursor + 1) {
          channel.close();
          if (++retries <= 3) retryTimer = setTimeout(connect, 600);
          else failed({});
          return;
        }
        cursor = entry.seq;
        current.event(entry, live);
        if (name === "plan.updated") return;
        status.textContent = entry.data.stage;
        if (name === "run.cancel_requested" && turn) {
          turn.status = "cancel_requested";
          render();
        }
        if (name === "run.started" && turn?.wait_for_batch) {
          turn.wait_for_batch = 0;
          queueOpen = false;
          updateForm();
          render();
        }
        if (name !== "artifact.created" && !name.startsWith("tool.")) progress.append(node("li", entry.data.stage));
        if (name === "scope.skipped") scope.skipped(entry.data.skipped, progress, valid);
        if (name === "artifact.created" && live && entry.data.kind_name !== "screenshot") {
          files.forRun(session.session_id, rid);
        }
        progress.scrollTop = progress.scrollHeight;
        // 已处理过的待确认项还有一条处置事件，查看历史时要继续读完。
        if (name === "run.needs_confirmation" && turn?.status === "interrupted") return;
        if (endings.has(name)) finish().catch(failed);
      });
      channel.onerror = async () => {
        channel.close();
        if (!valid() || stream !== channel) return;
        try {
          const info = await api("/runs/" + rid);
          if (!valid() || stream !== channel) return;
          if (info.finished_at && cursor === info.last_event_seq) return await finish();
          if (++retries > 3) return failed({});
          status.textContent = "正在恢复进度";
          retryTimer = setTimeout(connect, 800 * retries);
        } catch (error) { failed(error); }
      };
    }
    connect();
  }

  async function submit(retry = null) {
    const confirming = !!retry && retry === unresolved()?.run_id;
    if (!session || (active && !queueOpen) || pending || (form.hidden && !confirming)) return;
    const question = field.value.trim();
    if (!retry && !question) return notice("请输入问题。", true);
    const model = models.find(m => m.config_id === choice.value);
    if (!model) return notice("请先点击「选择模型」添加聊天模型，返回后可继续提问。", true);
    const changed = session.binding_status === "key_changed";
    const continuing = !retry && /^(?:请\s*)?继续[。！! ]*$/.test(question);
    if (continuing && !session.focus_task) return notice("没有可直接继续的汇报，请说明目标或指定稿件。", true);
    // 自动入口可能使用研究工具，首次发送仍按完整能力范围说明费用和访问权限。
    const agent = !retry || turnRows.find(item => item.run_id === retry)?.mode === "agent";
    const needsApproval = agent && agentApprovals.get(session.session_id) !== approvalKey(session, model);
    if ((changed || retry || !session.model_config_id || needsApproval) && !confirm(
      (changed ? "凭证已更新，确认使用新 Key 继续？\n" : "") +
      (retry ? "将结合当前对话重新作答，可能再次计费。\n" : "") +
      "将向 " + new URL(model.base_url).host + " 的 " + model.model_name +
      " 发送问题、必要的对话历史和论文证据，可能产生费用。\n" +
      (agent ? "研究助手可读取本阶段成果和获准的旧文件、调用 Docker 计算并生成文件，可能多次计费。\n" : "") +
      (agent && !retry ? "确认后，本对话的普通追问不再提醒。刷新页面、更换模型或调整论文范围后需重新确认。\n" : "") +
      "确认继续？")) return;
    if (!session.session_id) {
      const draft = session;
      const created = await api("/sessions", "POST", {scope_mode:draft.scope_mode,
        selected_paper_ids:draft.selected_paper_ids, focus_paper_id:null});
      if (draft !== session) return;
      session = created;
      paperId = created.paper_id;
      history.replaceState({owner, sid:session.session_id}, "");
      $("chat-title").textContent = created.title;
      $("chat-rename").hidden = $("delete-chat").hidden = false;
      scope.show(session);
    }
    const body = { request_id: crypto.randomUUID(), model_config_id: model.config_id,
      model_config_revision: model.revision, context_epoch: session.context_epoch,
      scope_revision: session.scope_revision, confirm_key_change: changed };
    if (confirming) body.confirm_charge = true;
    if (!retry) body.question = question;
    if (!retry && session.focus_task) body.focus_run_id = session.focus_task.last_run_id;
    pending = { url: retry ? "/runs/" + retry + "/retry" : path() + "/runs", body,
      approval: agent && !retry ? approvalKey(session, model) : null };
    await transmit();
  }

  async function transmit() {
    const ticket = generation;
    const request = pending;
    try {
      await api(request.url, "POST", request.body);
    } catch (error) {
      if (ticket !== generation) return;
      if (error.status && error.status < 500) pending = null;
      updateForm();
      throw error;
    }
    if (ticket !== generation) return;
    // 仅在服务端接受普通发送后生效。取消、请求失败和重试都不新增授权。
    if (request.approval) agentApprovals.set(session.session_id, request.approval);
    pending = null;
    field.value = "";
    const sid = session.session_id;
    await select(sid);
    if (session?.session_id === sid) await list();
  }

  $("chat-close").onclick = () => reader.close();
  const starters = {
    summary: "请总结论文的研究问题、方法、主要发现和局限，并标明原文出处。",
    explain: "请结合论文原文和一个简单的例子，解释这个概念：",
    compare: "请比较所选论文的研究问题、数据和方法，用表格列出主要结论及证据。",
    report: "请为组会准备一份 8 页的论文汇报，先给出大纲和源稿，等我确认后再生成演示。"
  };
  for (const button of document.querySelectorAll("[data-starter]")) {
    button.onclick = () => {
      const text = starters[button.dataset.starter];
      field.value = text;
      updateForm();
      field.focus();
    };
  }
  field.addEventListener("input", syncControls);
  field.addEventListener("keydown", event => {
    if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    if (!$("chat-send").disabled) form.requestSubmit();
  });
  $("delete-chat").onclick = () => session && trash.remove(path());
  $("restore-source").onclick = () => paperId && trash.open(paperId);
  $("import-files").onclick = () => session && storage.select(session.session_id);
  $("chat-all-files").onclick = () => perform(() => files.open(session.session_id));
  $("chat-more").onclick = () => perform(() => list(true));
  $("chat-earlier").onclick = () => perform(() => messages(true));
  $("chat-refresh").onclick = () => perform(() => select(session.session_id));
  $("chat-resend").onclick = () => perform(transmit);
  $("chat-rename").onclick = () => perform(async () => {
    const title = prompt("输入对话名称", session.title)?.trim();
    if (!title || title === session.title) return;
    const ticket = generation;
    const result = await api(path(), "PATCH", { title });
    if (ticket !== generation) return;
    session.title = result.title;
    $("chat-title").textContent = result.title;
    await list();
  });
  choice.onchange = updateForm;
  form.onsubmit = event => { event.preventDefault(); perform(() => submit()); };
  return { open, reset, list, snapshot, syncControls, selectedPaper: () => paperId,
    hasSession: () => !!session?.session_id, newSession: () => create(unavailable ? null : paperId) };
}
