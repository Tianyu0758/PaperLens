// 账号页面仅保存当前用户的公开资料。恢复登录最多尝试一次，绝不自动重发写操作。
import { setupModels } from "./models.js";
import { setupLibrary } from "./library.js";
import { setupChat } from "./chat.js";
import { setupArtifacts } from "./artifacts.js";
import { setupStorage } from "./storage.js";
import { setupTrash } from "./trash.js";
import { setupWorkspace } from "./workspace.js";

const workspace = setupWorkspace();
let previousChat = null;
const byId = id => document.getElementById(id);
const credentials = byId("credentials");
const account = byId("account");
const password = byId("password");
const channel = "BroadcastChannel" in window ? new BroadcastChannel("paperlens2-auth") : null;
let mode = "pending";
let current = null;
let busy = false;
let refreshPending = false;
let noticeTimer;

function notice(message = "", error = false) {
  clearTimeout(noticeTimer);
  const banner = byId("notice");
  banner.textContent = message;
  banner.classList.toggle("error", error);
  if (current && message && !message.endsWith("…")) {
    noticeTimer = setTimeout(() => { banner.textContent = ""; }, error ? 9000 : 3600);
  }
}

function show(view, user = null) {
  const same = !!user && user.user_id === current?.user_id;
  if (!same) previousChat = null;
  else if (mode === "chat" && view !== "chat") previousChat = chat.snapshot();
  workspace(view, user);
  storage.reset();
  trash.reset();
  models.reset();
  library.reset();
  chat.reset(same);
  if (view !== "pending") history.replaceState(null, "");
  current = user;
  mode = view;
  notice();
  for (const form of [credentials, account, password]) form.reset();
  const [heading, hint] = {
    pending: ["正在确认登录状态", ""],
    retry: ["暂时无法连接", "请确认本机服务已启动。"],
    login: ["登录 PaperLens", "继续研读论文，准备组会汇报。"],
    register: ["注册账号", "用户名由 3–24 位英文、数字或下划线组成，注册后不可修改。密码为 6–20 个字符。"],
    account: ["个人资料", user?.role === "admin" ? "管理员账号" : "普通用户"],
    models: ["模型设置", "选择新对话使用的默认模型。已有对话沿用各自的配置。"],
    library: ["论文库", "上传论文，搜索证据并查看解析后的原文。"],
    chat: ["论文研读", ""],
    password: ["修改密码", "新密码为 6–20 个字符。保存后，所有设备都需要重新登录。"]
  }[view];
  byId("heading").textContent = heading;
  byId("hint").textContent = hint;
  document.querySelector("main").classList.toggle("models-on", view === "models");
  document.querySelector("main").classList.toggle("library-on", view === "library");
  document.querySelector("main").classList.toggle("chat-on", view === "chat");
  byId("chat").hidden = view !== "chat";
  byId("library").hidden = view !== "library";
  byId("models").hidden = view !== "models";
  byId("retry").hidden = view !== "retry";
  account.hidden = view !== "account";
  password.hidden = view !== "password";
  credentials.hidden = !["login", "register"].includes(view);
  const registering = view === "register";
  byId("repeat").hidden = !registering;
  credentials.elements.confirm.required = registering;
  credentials.elements.password.autocomplete = registering ? "new-password" : "current-password";
  byId("remember").hidden = registering;
  byId("submit").textContent = registering ? "创建账号" : "登录";
  byId("switch").textContent = registering ? "已有账号？去登录" : "没有账号？注册账号";
  if (!account.hidden) {
    account.elements.username.value = user.username;
    account.elements.display_name.value = user.display_name;
  }
}

async function api(path, method = "GET", data, paged = false) {
  const headers = method === "GET" ? {} : { "X-PaperLens-Request": "1" };
  if (data && !(data instanceof FormData)) headers["Content-Type"] = "application/json";
  if (path.startsWith("/") && current) headers["X-PaperLens-Account"] = current.user_id;
  const response = await fetch(path.startsWith("/") ? path : "/auth/" + path, {
    method, headers, credentials: "same-origin", cache: "no-store",
    body: data instanceof FormData ? data : JSON.stringify(data)
  });
  if (response.status === 204) return;
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(result.detail?.message || result.detail || "操作失败");
    error.detail = result.detail;
    error.status = response.status;
    throw error;
  }
  return paged ? { items: result, total: Number(response.headers.get("X-Total-Count")) } : result;
}

async function check(restore) {
  show("pending");
  try {
    let user;
    try {
      user = await api("me");
    } catch (error) {
      if (error.status !== 401 || !restore) throw error;
      try {
        user = await api("restore", "POST");
      } catch (conflict) {
        if (![401, 409].includes(conflict.status)) throw conflict;
        // 另一个标签页可能已完成凭证轮换，只重新读一次。
        user = await api("me");
      }
    }
    const resume = history.state;
    const sid = restore && resume?.owner === user.user_id ? resume.sid : null;
    await enter(user, sid);
  } catch (error) {
    if (error.status === 401) show("login");
    else {
      show("retry");
      if (error.status) notice(error.message, true);
    }
  }
}

async function perform(action) {
  if (busy) return;
  busy = true;
  notice();
  document.querySelectorAll("button:not(dialog button)").forEach(button => button.disabled = true);
  try {
    await action();
  } catch (error) {
    if (error.status === 401 && current) {
      await check(true);
      notice("登录状态已变化，请确认当前账号后重新操作。", true);
    } else {
      notice(error instanceof TypeError ? "连接失败，请确认服务状态后再试。" : error.message, true);
    }
  } finally {
    busy = false;
    document.querySelectorAll("button:not(dialog button)").forEach(button => button.disabled = false);
    chat.syncControls();
    if (refreshPending) {
      refreshPending = false;
      perform(() => check(false));
    }
  }
}

function submit(form, action) {
  form.addEventListener("submit", event => {
    event.preventDefault();
    const fields = Object.fromEntries(new FormData(form));
    perform(() => action(fields));
  });
}

function validatePassword(value, confirm) {
  if ([...value].length < 6 || [...value].length > 20) throw new Error("密码需包含 6–20 个字符。");
  if (value !== confirm) throw new Error("两次输入的密码不一致。");
}

submit(credentials, async fields => {
  const username = fields.username.trim();
  if (!/^[A-Za-z0-9_]{3,24}$/.test(username)) throw new Error("用户名须为 3–24 位英文、数字或下划线。");
  const payload = { username, password: fields.password };
  if (mode === "register") validatePassword(fields.password, fields.confirm);
  else payload.remember_me = Boolean(fields.remember_me);
  const user = await api(mode, "POST", payload);
  await enter(user);
  channel?.postMessage("changed");
});

submit(account, async ({ display_name }) => {
  if (!display_name.trim() || [...display_name.trim()].length > 32) throw new Error("昵称需包含 1–32 个字符。");
  show("account", await api("me", "PATCH", { display_name }));
  notice("昵称已保存。");
  channel?.postMessage("changed");
});

submit(password, async ({ old_password, new_password, confirm }) => {
  validatePassword(new_password, confirm);
  await api("change-password", "POST", { old_password, new_password });
  show("login");
  notice("密码已更新，请重新登录。");
  channel?.postMessage("changed");
});

const models = setupModels({ api, notice, perform });
const trash = setupTrash({ api, expired: () => show("login"), preview: item => files.preview(item),
  changed() {
    show("account", current);
    previousChat = null;
    chat.list().catch(() => notice("刷新历史对话失败。", true));
    channel?.postMessage("changed");
  }
});
const library = setupLibrary({
  api, notice, perform, trash, isBusy: () => busy, expired: () => show("login"),
  onUpload() { if (mode !== "library") show("library", current); }
});
const files = setupArtifacts({ api, perform, trash });
const storage = setupStorage({ api, perform, user: () => current });
const chat = setupChat({
  api, notice, perform, files, trash, storage, openSaved: sid => openChat(null, sid),
  isBusy: () => busy, expired: () => show("login")
});
byId("open-trash").onclick = () => trash.open();
byId("open-artifacts").onclick = () => perform(() => files.open());
// 登录只读取会话目录。第一次实际发送时才保存首页的新会话。
async function enter(user, sid = null) {
  show("chat", user);
  try { await chat.open(user.user_id, null, sid); }
  catch (error) {
    if (error.status === 401) { show("login"); return; }
    if (sid) {
      show("chat", user);
      await chat.open(user.user_id);
      notice("恢复对话失败，可从左侧历史记录重新打开。", true);
    } else notice("加载工作台失败，请刷新重试。", true);
  }
}

async function openChat(paperId, sid = null, options = {}) {
  show("chat", current);
  await chat.open(current.user_id, paperId, sid, options);
}
function backToChat() {
  const saved = previousChat;
  return perform(() => openChat(null, saved?.sid, {draft:saved}));
}
byId("open-chat").onclick = () => perform(() => openChat(library.selectedPaper()));
byId("open-history").onclick = () => perform(() => openChat(null, null, {recent:true}));
byId("chat-new").onclick = () => perform(() => mode === "chat" && chat.hasSession()
  ? chat.newSession() : openChat(null));
byId("chat-profile").onclick = () => show("account", current);
byId("chat-library").onclick = byId("open-library").onclick = () => perform(async () => {
  const paper = chat.selectedPaper();
  show("library", current);
  await library.load(paper);
});
byId("quick-upload").onclick = byId("attach-pdf").onclick = () => byId("pdf-file").click();
byId("open-models").onclick = byId("chat-settings").onclick = () => perform(async () => {
  show("models", current);
  await models.load();
});
for (const id of ["library-back", "back-profile", "account-back"]) byId(id).onclick = backToChat;
byId("logout").onclick = () => perform(async () => {
  await api("logout", "POST");
  show("login");
  channel?.postMessage("changed");
});
byId("switch").onclick = () => show(mode === "register" ? "login" : "register");
byId("edit").onclick = () => show("password", current);
byId("cancel").onclick = () => show("account", current);
byId("retry").onclick = () => perform(() => check(true));
channel?.addEventListener("message", () => {
  storage.reset();
  trash.reset();
  if (busy) {
    refreshPending = true;
    if (mode === "models") models.reset();
    if (mode === "library") library.reset();
    if (mode === "chat") chat.reset();
  }
  else perform(() => check(false));
});
window.addEventListener("pageshow", event => {
  if (event.persisted) perform(() => check(true));
});
perform(() => check(true));
