// 所有容量数据和授权结果取自服务器。切换账号或关闭窗口后忽略旧响应。
const $ = id => document.getElementById(id);
const size = n => n >= 2**30 ? +(n/2**30).toFixed(2)+" GiB" :
  n >= 2**20 ? +(n/2**20).toFixed(2)+" MiB" : n.toLocaleString()+" B";
const element = (tag,text="",cls="") => {
  const node = document.createElement(tag);
  node.className = cls;
  node.textContent = text;
  return node;
};

export function setupStorage({api, perform, user}) {
  const dialog = $("storage-dialog"), area = $("storage-content"), note = $("storage-message");
  let gen = 0;
  function reset() {
    gen++;
    dialog.close();
    area.replaceChildren();
    note.textContent = "";
  }
  function act(fn) {
    const id = gen;
    return () => perform(async () => {
      if (id !== gen) return;
      note.textContent = "";
      try { await fn(id); }
      catch(e) {
        if(e.status===401) throw e;
        if(id===gen) note.textContent = e.message;
      }
    });
  }
  function button(name, fn) {
    const btn = element("button",name,"secondary");
    btn.type = "button";
    btn.onclick = act(fn);
    return btn;
  }
  function open(title, load) {
    reset();
    $("storage-title").textContent = title;
    dialog.showModal();
    act(load)();
  }
  async function usage(id) {
    const d = await api("/storage");
    if(id!==gen) return;
    const bar = element("progress");
    bar.max = d.quota_bytes;
    bar.value = Math.min(d.used_bytes,bar.max);
    bar.setAttribute("aria-label","已用存储空间");
    area.replaceChildren(element("p","已用 "+size(d.used_bytes)+" / "+size(d.quota_bytes)+" · 可用 "+size(d.free_bytes)),bar);
    const labels = {papers:"论文与解析结果", artifacts:"正式成果", cache:"截图缓存",temp:"临时文件",trash:"回收站"};
    for(const [key, label] of Object.entries(labels)) {
      const line = element("div","","storage-line");
      line.append(element("span",label), element("strong",size(d.categories[key])));
      area.append(line);
    }
    area.append(element("p","移入回收站仍占空间，彻底删除后释放。跨会话引用同一文件只计一次。截图缓存保留 7 天，可在「我的成果」中另存。"));
    if(d.cache_ids.length) area.append(button("清理截图缓存",async token=>{
      if(!confirm("永久清理 "+d.cache_ids.length+" 张缓存截图，预计释放 "+size(d.categories.cache)+"。已另存的图片不受影响。")) return;
      const result=await api("/storage/clear-cache","POST",{ids:d.cache_ids});
      if(token!==gen) return;
      await usage(token);
      if(token===gen) note.textContent="已释放 "+size(result.released_bytes)+"，失败 "+result.failed+" 项。";
    }));
    if(user()?.role!=="admin") return;
    const form = element("form");
    const name = element("input"), limit = element("input");
    name.placeholder = "登录用户名";
    name.required = true;
    limit.type = "number";
    limit.min = "1";
    limit.placeholder = "额度（MiB），留空恢复 2 GiB";
    const submit = element("button","更新额度","secondary");
    form.append(element("strong","管理员 · 调整账号额度"),name,limit,submit);
    form.onsubmit = e=>{
      e.preventDefault();
      act(async token=>{
        const r=await api("/admin/storage/"+encodeURIComponent(name.value.trim()),"PUT",
          {quota_bytes:limit.value ? Number(limit.value)*2**20 : null});
        if(token!==gen) return;
        await usage(token);
        if(token===gen) note.textContent=r.username+" 的额度已更新为 "+size(r.quota_bytes);
      })();
    };
    area.append(form);
  }
  function select(sid) {
    const path = "/sessions/"+sid+"/imports";
    async function load(token,offset=0) {
      const d = await api(path+"?offset="+offset);
      if(token!==gen) return;
      area.replaceChildren(element("p","选入后，当前模型可按需读取这个版本。不会带入原对话或自动授权配图。移除仅停止之后的读取。"));
      if(!d.items.length) area.append(element("p","没有可从其他对话选取的成果。"));
      for(const file of d.items) {
        const line=element("div","","storage-line"), info=element("div");
        info.append(element("strong",file.filename),element("p","v"+file.revision+" · "+file.papers.join("、")));
        if(file.reason) info.append(element("p",file.reason));
        if(file.missing_pages===null) info.append(element("p","素材依赖未能核实"));
        else if(file.missing_pages.length) info.append(element("p","第 "+file.missing_pages.join("、")+" 页的图片未授权或不可用"));
        const change=button(file.authorized?"移除授权":"选入对话",async id=>{
          await api(path,"PUT",{artifact_id:file.artifact_id,revision:file.revision,
            context_epoch:d.context_epoch,scope_revision:d.scope_revision,allow:!file.authorized});
          if(id===gen) await load(id,offset);
        });
        change.disabled=Boolean(!file.authorized && file.reason);
        line.append(info,change);
        area.append(line);
      }
      if(offset) area.append(button("上一页",x=>load(x,offset-40)));
      if(d.more) area.append(button("下一页",x=>load(x,offset+40)));
    }
    open("从其他对话选取成果",load);
  }
  $("storage-close").onclick=reset;
  dialog.oncancel=reset;
  $("open-storage").onclick=()=>open("存储管理",usage);
  return {reset,select};
}
