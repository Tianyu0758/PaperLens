// 工作台外壳。侧栏与搜索复用当前账号的对话目录，折叠状态不写入个人资料。
const $ = id => document.getElementById(id);

export function setupWorkspace() {
  const main = document.querySelector("main");
  const side = $("side-nav"), trigger = $("nav-show"), mask = $("nav-mask");
  const search = $("history-search"), query = $("find-text");
  const small = matchMedia("(max-width: 800px)");
  let collapsed = false, drawer = false, signedIn = false;

  function navigation() {
    const visible = signedIn && (small.matches ? drawer : !collapsed);
    side.hidden = !visible;
    trigger.hidden = !signedIn || visible;
    trigger.setAttribute("aria-expanded", String(visible));
    mask.hidden = !small.matches || !visible;
    main.classList.toggle("nav-hidden", !visible);
    main.querySelector(".panel").inert = !mask.hidden;
  }

  function toggle(open) {
    if (small.matches) drawer = open;
    else collapsed = !open;
    navigation();
    (open ? $("nav-hide") : trigger).focus();
  }

  trigger.onclick = () => toggle(true);
  $("nav-hide").onclick = mask.onclick = () => toggle(false);
  small.onchange = () => { drawer = false; navigation(); };
  side.addEventListener("click", event => {
    if (small.matches && event.target.closest("button:not(#chat-more, #nav-hide)")) {
      drawer = false;
      navigation();
    }
  }, true);

  function filter() {
    const key = query.value.trim().toLocaleLowerCase();
    const results = $("find-results");
    results.replaceChildren();
    for (const entry of $("chat-history").querySelectorAll(".history-item")) {
      if (!entry.textContent.toLocaleLowerCase().includes(key)) continue;
      const hit = document.createElement("button");
      hit.type = "button";
      hit.textContent = entry.textContent;
      hit.onclick = () => { search.close(); entry.click(); };
      results.append(hit);
    }
    $("find-more").hidden = $("chat-more").hidden;
    if (!results.childElementCount) results.textContent = key ? "未找到匹配的对话" : "暂无历史对话";
  }

  $("find-chat").onclick = () => {
    query.value = "";
    filter();
    search.showModal();
    query.focus();
  };
  $("find-close").onclick = () => search.close();
  $("find-more").onclick = () => $("chat-more").click();
  const observer = new MutationObserver(() => { if (search.open) filter(); });
  observer.observe($("chat-history"), {childList: true});
  observer.observe($("chat-more"), {attributes:true, attributeFilter:["hidden"]});
  query.oninput = filter;
  query.onkeydown = event => {
    if (event.key === "Enter" && !event.isComposing) $("find-results").querySelector("button")?.click();
  };
  document.addEventListener("keydown", event => {
    if (!signedIn || document.querySelector("dialog[open]")) return;
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
      event.preventDefault();
      $("find-chat").click();
    } else if (event.key === "Escape" && drawer) toggle(false);
  });
  return (view, user) => {
    main.dataset.view = view;
    signedIn = Boolean(user);
    main.classList.toggle("workspace", signedIn);
    drawer = false;
    navigation();
    search.close();
    query.value = "";
    $("find-results").replaceChildren();
    const name = user?.display_name || user?.username || "";
    $("account-name").textContent = name;
    $("avatar").textContent = $("profile-avatar").textContent = [...name][0]?.toUpperCase() || "";
    for (const [id, target] of [["open-library","library"], ["open-models","models"], ["chat-profile","account"]]) {
      $(id).setAttribute("aria-current", view === target ? "page" : "false");
    }
    main.querySelector(".panel").scrollTop = 0;
  };
}
