"use strict";

const S = { state: null, editing: false, busy: false, timer: null };

const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("on");
  clearTimeout(t._h);
  t._h = setTimeout(() => t.classList.remove("on"), 1800);
}

async function api(path, opts = {}) {
  const res = await fetch(path, opts);
  let data;
  try { data = await res.json(); } catch { data = { ok: false, error: "服务没返回 JSON" }; }
  if (!data.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

// ---------------------------------------------------------------- 渲染：左
function renderResume(r) {
  if (!r || !r.filename) { $("#resumeBox").innerHTML = ""; return; }
  const when = (r.uploaded_at || "").slice(0, 16).replace("T", " ");
  const builtin = r.source === "builtin";
  const name = builtin ? "仓库自带的简历" : r.filename;
  $("#resumeBox").innerHTML = `
    <div class="resume">
      <div class="fn">${esc(name)}</div>
      <div class="meta">${r.chars || 0} 字${when ? " · " + esc(when) : " · 传一份新的会覆盖它"}</div>
    </div>`;
}

function renderRoles(roles) {
  const box = $("#roles");
  if (!roles || !roles.length) {
    box.innerHTML = `<div style="color:#b6bcc5;font-size:12px;line-height:1.7">
      还没有识别结果。上传简历后会自动分析，也可以
      <button class="btn sm" id="derive" style="margin-left:2px">现在就识别</button>
    </div>`;
    const b = $("#derive");
    if (b) b.onclick = derive;
    return;
  }
  box.innerHTML = roles.slice(0, 6).map((r) => {
    const w = Math.max(0, Math.min(1, Number(r.weight) || 0));
    return `<div class="role">
      <div class="top"><div class="n">${esc(r.name)}</div>
        <div class="p">${Math.round(w * 100)}%</div></div>
      <div class="track"><i style="width:${Math.round(w * 100)}%"></i></div>
    </div>`;
  }).join("");
}

function renderMemory(mem) {
  const box = $("#memory");
  const prefs = (mem && mem.preferences) || [];
  const decs = (mem && mem.decisions) || [];
  if (!prefs.length && !decs.length) {
    box.innerHTML = `<div style="color:#b6bcc5;font-size:12px">还没有记住任何东西。
      聊出结论后会自动记在这里，你随时可以删。</div>`;
    return;
  }
  let h = "";
  prefs.forEach((p, i) => {
    h += `<div class="mem"><div class="t">${esc(p)}</div>
      <button data-kind="pref" data-i="${i}" title="删掉">×</button></div>`;
  });
  decs.slice().reverse().forEach((d, i) => {
    const idx = decs.length - 1 - i;
    h += `<div class="mem"><div class="t" style="color:#6b7280">${esc(d.text)}</div>
      <button data-kind="dec" data-i="${idx}" title="删掉">×</button></div>`;
  });
  box.innerHTML = h;
  box.querySelectorAll("button").forEach((b) => {
    b.onclick = () => dropMemory(b.dataset.kind, Number(b.dataset.i));
  });
}

async function dropMemory(kind, i) {
  const mem = (S.state.goal.memory) || {};
  if (kind === "pref") mem.preferences.splice(i, 1);
  else mem.decisions.splice(i, 1);
  try {
    const d = await api("/api/memory", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ preferences: mem.preferences, decisions: mem.decisions }),
    });
    S.state.goal = d.goal;
    renderMemory(d.goal.memory);
  } catch (e) { toast("删不掉：" + e.message); }
}

// ---------------------------------------------------------------- 渲染：中
function floorText(g) {
  const f = g.city_floors || {};
  const ks = Object.keys(f);
  if (ks.length) {
    return "分城市：" + ks.map((k) => `${k} ${f[k]}K`).join(" · ") + " 起";
  }
  if (g.salary_min) return `不分城市：${g.salary_min}K 起`;
  return "";
}

// 值是真的、但不是用户说的 —— 补一句来源，别让出厂默认看着像用户意愿。
// 这是踩过的坑：卡片上写「薪资 20-45K」，用户反问"我没说过 45K 啊"。
function fromCfg(said, key) {
  return said && said.length && !said.includes(key)
    ? ` <span class="fromcfg">配置默认</span>` : "";
}

// 岗位卡（SPEC 15）：每个方向自己带城市和薪资下限，所以不再有一行「岗位」。
// 标记来源是要紧的：AI 建议的卡和用户亲手定的卡长一样，他会分不清哪些是自己说过的。
const SRC_LABEL = { profile: "预设", ai: "AI 建议", user: "你定的" };

function positionCards(g) {
  const pos = g.positions || [];
  if (!pos.length) {
    return `<div class="posbox"><div class="posempty">
      还没有方向：在右边说想投什么，或者点「AI 配满」。</div></div>`;
  }
  return `<div class="posbox">` + pos.map((p) => `
    <div class="poscard ${p.source === "ai" ? "ai" : ""}">
      <div class="postop"><b>${esc(p.name)}</b>
        <span class="possrc ${esc(p.source || "")}">${SRC_LABEL[p.source] || ""}</span>
        <div class="grow"></div>
        <span class="posmeta">${esc((p.cities || []).join("/") || "城市未定")} · ${
          p.salary_min ? esc(String(p.salary_min)) + "K 起" : "薪资未设"}</span>
      </div>
      ${p.why ? `<div class="poswhy">${esc(p.why)}</div>` : ""}
    </div>`).join("") + `</div>`;
}

function posRowHtml(p) {
  const q = p || {};
  return `<div class="posrow">
    <input class="pname" value="${esc(q.name || "")}" placeholder="岗位名，如 AI产品经理">
    <input class="pcity" value="${esc((q.cities || []).join("、"))}" placeholder="城市">
    <input class="pmins" type="number" min="1" max="500"
           value="${q.salary_min || ""}" placeholder="K">
    <button class="btn sm ghost pdel" title="删掉这个方向">✕</button>
  </div>`;
}

function goalRows(g, said) {
  const rows = [
    ["城市", (g.cities || []).join("、"), "不限", "cities"],
    ["薪资", g.salary_min ? `${g.salary_min}-${g.salary_max}K` : "", "未设", "salary_min"],
    ["底线", floorText(g), "未设（不按城市卡）", "city_floors"],
    ["排除", (g.exclude_directions || []).join("、"), "无", "exclude_directions"],
  ];
  return rows.map(([k, v, empty, key]) => `
    <div class="goalrow"><div class="k">${k}</div>
      <div class="v ${v ? "" : "nil"}">${esc(v || empty)}${v ? fromCfg(said, key) : ""}</div></div>`).join("");
}

// 本轮搜索计划：它到底去 BOSS 搜什么词、按什么顺序切城市、点了哪些筛选。
// 放在目标卡里是因为这两件事必须对得上——目标说「北京天津、AI产品经理」，
// 搜索就得真按这个去搜；不然目标卡只是张纸。其余不设的项也能悬停看原因，
// 免得用户以为漏配了。
function searchRow(state) {
  const sp = state.search || {};
  const groups = state.search_groups || [];
  if (groups.length > 1) {
    // 5 组都列出来，并明说这一刀执行层只跑第 1 组——不写清楚，用户会以为
    // 5 个方向都投过了。
    const list = groups.map((g, i) => `<div>${i === 0 ? "先搜" : "再搜"}
      <em>${esc(g.keyword)}</em> · ${esc((g.cities || []).join("→"))} · ${
      g.salary_min ? g.salary_min + "K 起" : "薪资未设"}</div>`).join("");
    return `<div class="searchrow"><div class="k">本轮搜索</div>
      <div class="v">${list}
      <span class="dim">共 ${groups.length} 组；执行层这一版只跑第 1 组</span></div></div>`;
  }
  // 草稿配了 5 个、生效的只有 1 个时，最要紧的是说清"现在只按 1 个搜"。
  // 不写这句，用户看着 5 张卡会以为 5 个方向都在投。
  const preview = state.search_preview || [];
  if (groups.length <= 1 && preview.length > 1) {
    const kw = (sp.keyword || "").trim();
    const extra = (sp.filters || []).map((f) => f.item).filter(Boolean).join(" · ");
    return `<div class="searchrow"><div class="k">本轮搜索</div>
      <div class="v"><em>${esc(kw || "（未定）")}</em> · ${
      esc((sp.cities || []).join("→") || "当前页")}${extra ? " · " + esc(extra) : ""}
      <div class="dim">草稿里另外 ${preview.length - 1} 个方向还没生效，确认后按 ${
      preview.length} 组搜：${esc(preview.slice(1).map((g) => g.keyword).join("、"))}</div></div></div>`;
  }
  if (sp.enabled === false) {
    return `<div class="searchrow"><div class="k">本轮搜索</div>
      <div class="v dim">已关闭搜索，按页面当前列表投递（会混入外地岗位）</div></div>`;
  }
  const kw = (sp.keyword || "").trim();
  if (!kw) {
    return `<div class="searchrow"><div class="k">本轮搜索</div>
      <div class="v dim">还没有关键词：先在上面谈定岗位</div></div>`;
  }
  const cities = (sp.cities || []).join(" → ") || "当前页";
  const extra = (sp.filters || []).map((f) => f.item).filter(Boolean).join(" · ");
  const skipped = (sp.skipped || []).map((s) => `${s.group}：${s.why}`).join("\n");
  return `<div class="searchrow" ${skipped ? `title="${esc(skipped)}"` : ""}>
    <div class="k">本轮搜索</div>
    <div class="v"><em>${esc(kw)}</em> · ${esc(cities)}${extra ? " · " + esc(extra) : ""}${
      skipped ? ` <span class="dim">其余筛选项不设（悬停看原因）</span>` : ""}</div></div>`;
}

function floorsToInput(g) {
  const f = g.city_floors || {};
  return Object.keys(f).map((k) => `${k}:${f[k]}`).join("、");
}

function parseFloors(v) {
  const out = {};
  String(v || "").split(/[,，;；、\s]+/).filter(Boolean).forEach((seg) => {
    const m = seg.match(/^(.+?)[:：=]?\s*(\d+(?:\.\d+)?)\s*[Kk千]?$/);
    if (m) out[m[1].trim()] = Math.round(Number(m[2]));
  });
  return out;
}

function renderGoal(state) {
  const box = $("#goalbox");
  const g = state.goal;
  const draft = g.draft || {};
  const confirmed = g.confirmed;
  const dirty = g.dirty;

  if (S.editing) {
    box.className = "goalbox";
    box.innerHTML = `
      <div class="goalhead"><div class="t">编辑投递目标</div><div class="grow"></div></div>
      <div class="posbox" id="posrows">
        ${(draft.positions || []).map(posRowHtml).join("")}
      </div>
      <button class="btn sm ghost" id="g_addpos" style="margin-top:7px">+ 加一个方向（最多 5 个）</button>
      <div class="gedit">
        <label><span>城市</span><input id="g_cities" value="${esc((draft.cities || []).join("、"))}" placeholder="北京、天津"></label>
        <label><span>薪资</span>
          <input id="g_min" type="number" style="max-width:70px" value="${draft.salary_min || ""}">
          <span style="width:auto;color:#b6bcc5">—</span>
          <input id="g_max" type="number" style="max-width:70px" value="${draft.salary_max || ""}">
        </label>
        <label><span>底线</span><input id="g_floors" value="${esc(floorsToInput(draft))}" placeholder="北京:20、天津:15（留空=不分城市）"></label>
        <label><span>排除</span><input id="g_ex" value="${esc((draft.exclude_directions || []).join("、"))}" placeholder="增长、广告营销"></label>
        <label><span>搜索词</span><input id="g_kw" value="${esc((draft.search_keywords || []).join("、"))}" placeholder="留空则用方向名"></label>
      </div>
      <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:9px">
        <button class="btn sm" id="g_cancel">取消</button>
        <button class="btn primary sm" id="g_save">保存</button>
      </div>`;
    const bindDel = () => {
      box.querySelectorAll(".pdel").forEach((b) => {
        b.onclick = () => { b.closest(".posrow").remove(); };
      });
    };
    bindDel();
    $("#g_addpos").onclick = () => {
      if (box.querySelectorAll(".posrow").length >= 5) return toast("最多 5 个方向");
      $("#posrows").insertAdjacentHTML("beforeend", posRowHtml({}));
      bindDel();
    };
    $("#g_cancel").onclick = () => { S.editing = false; renderGoal(S.state); };
    $("#g_save").onclick = saveGoal;
    return;
  }

  box.className = "goalbox" + (dirty ? " dirty" : "");
  const badge = confirmed
    ? (dirty ? `<span class="badge warn">草稿改过了</span>` : `<span class="badge">已确认</span>`)
    : `<span class="badge gray">未确认</span>`;

  const show = dirty ? draft : (confirmed || draft);
  box.innerHTML = `
    <div class="goalhead">
      <div class="t">投递目标</div>${badge}<div class="grow"></div>
      <button class="btn sm" id="g_ai" title="按简历推几个相邻方向">AI 配满</button>
      ${dirty ? `<button class="btn primary sm" id="g_ok">确认</button>` : ""}
      <button class="btn sm" id="g_edit">${dirty ? "改草稿" : "编辑"}</button>
    </div>
    ${positionCards(show)}
    ${goalRows(show, (state.goal || {}).said)}
    ${searchRow(state)}
    ${confirmed && dirty ? `<div style="margin-top:8px;font-size:11.5px;color:#92400e">
      对话改了目标，确认后才按新目标投。当前生效的仍是：
      ${esc(((confirmed.positions || []).map((p) => p.name)).join("、") || "（空）")}</div>` : ""}`;

  const ok = $("#g_ok");
  if (ok) ok.onclick = confirmGoal;
  const ai = $("#g_ai");
  if (ai) ai.onclick = suggestPositions;
  $("#g_edit").onclick = () => { S.editing = true; renderGoal(S.state); };
}

async function suggestPositions() {
  const btn = $("#g_ai");
  if (btn) { btn.disabled = true; btn.textContent = "在想…"; }
  try {
    const d = await api("/api/goal/suggest", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ n: 3 }),
    });
    if (d.goal) S.state.goal = d.goal;
    renderGoal(S.state);
    renderRun(S.state);
    toast(d.note || "已补方向");
  } catch (e) {
    toast("配方向失败：" + e.message);
    const b = $("#g_ai");
    if (b) { b.disabled = false; b.textContent = "AI 配满"; }
  }
}

function splitList(v) {
  return String(v || "").split(/[、,，\s/]+/).map((x) => x.trim()).filter(Boolean);
}

async function saveGoal() {
  const box = $("#goalbox");
  const draft = S.state.goal.draft || {};
  const old = {};
  (draft.positions || []).forEach((p) => { old[p.name] = p; });

  // 从每行的输入框收。source/why/locked 按名字从原卡继承：
  // 用户改个城市不该把「这是 AI 建议」改写成「这是你说的」，也不该解锁。
  const positions = [...box.querySelectorAll(".posrow")].map((r) => {
    const name = r.querySelector(".pname").value.trim();
    if (!name) return null;
    const prev = old[name] || {};
    const cities = splitList(r.querySelector(".pcity").value);
    const minv = r.querySelector(".pmins").value;
    return {
      name,
      cities: cities.length ? cities : undefined,
      salary_min: minv ? Number(minv) : undefined,
      keywords: prev.keywords || [name],
      source: prev.source || "user",
      why: prev.why || "",
      locked: prev.locked || false,
    };
  }).filter(Boolean);

  // 删掉的名字要记进 dismissed，否则后端补预设时会把它加回来——
  // 用户眼里的「删了」，在服务端看起来和「还没生成」一模一样。
  const kept = new Set(positions.map((p) => p.name));
  const removed = (draft.positions || []).map((p) => p.name).filter((n) => !kept.has(n));
  const dismissed = [...(draft.dismissed || []), ...removed]
    .filter((n, i, a) => a.indexOf(n) === i).slice(0, 12);

  const payload = {
    positions,
    dismissed,
    cities: splitList($("#g_cities").value),
    salary_min: $("#g_min").value ? Number($("#g_min").value) : undefined,
    salary_max: $("#g_max").value ? Number($("#g_max").value) : undefined,
    // 始终整块送：清空输入框就是"不分城市"，这个意图必须显式传过去，
    // 否则后端分不清"没改"和"清掉"。
    city_floors: parseFloors($("#g_floors").value),
    exclude_directions: splitList($("#g_ex").value),
    search_keywords: splitList($("#g_kw").value),
  };
  try {
    const d = await api("/api/goal", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ goal: payload }),
    });
    S.state.goal = d.goal;
    S.editing = false;
    renderGoal(S.state);
    renderRun(S.state);
    toast("已存为草稿，确认后生效");
  } catch (e) { toast("保存失败：" + e.message); }
}

async function confirmGoal() {
  try {
    const d = await api("/api/goal/confirm", { method: "POST" });
    S.state.goal = d.goal;
    renderGoal(S.state);
    renderRun(S.state);
    toast("目标已生效");
  } catch (e) { toast("确认失败：" + e.message); }
}

function renderChat(chat) {
  const box = $("#chat");
  const rounds = (chat && chat.rounds) || [];
  if (!rounds.length) {
    box.innerHTML = `<div class="empty" style="padding:26px 8px">
      说说你想投什么。说不清也没关系，我会从简历里推几个方向给你挑。</div>`;
    return;
  }
  box.innerHTML = rounds.map((r) => `
    <div class="msg ${r.role === "user" ? "u" : "a"}">
      <div class="bubble">${esc(r.text)}</div>
    </div>${r.note ? `<div class="gnote">${esc(r.note)}</div>` : ""}`).join("");
  box.scrollTop = box.scrollHeight;
}

function renderRun(state) {
  const run = state.run || {};
  const st = run.state || "idle";
  const confirmed = !!(state.goal && state.goal.confirmed);
  const roles = confirmed ? (state.goal.confirmed.roles || []) : [];

  const start = $("#start");
  const pause = $("#pause");
  const hint = $("#runhint");
  const pill = $("#pill");

  const labels = {
    idle: ["未开始", ""], running: ["投递中", "on"], pausing: ["正在停", "warn"],
    paused: ["已暂停", "warn"], finished: ["已跑完", ""], error: ["异常退出", "err"],
    stopped: ["已停止", ""],
  };
  const [txt, cls] = labels[st] || ["未开始", ""];
  pill.className = "runpill " + cls;
  pill.querySelector("span").textContent = txt;

  const running = st === "running" || st === "pausing";

  // 浏览器状态：这是「开始投递没反应」的头号原因，必须显式摆出来
  const chip = $("#browserChip");
  const alive = !!(state.browser && state.browser.alive);
  chip.className = "chip " + (alive ? "ok" : "off");
  chip.textContent = alive ? "BOSS 已连接" : "BOSS 未连接 · 点此启动";

  start.disabled = running || !confirmed || !roles.length;
  start.textContent = st === "paused" ? "继续投递" : "开始投递";
  pause.disabled = st !== "running";
  $("#limit").disabled = running;

  // 停因先说：限额/风控和"跑满"看起来都是「已跑完」，但一个明天照常、
  // 一个要先收手，用户必须一眼分清，否则会去改根本没错的配置。
  const stop = run.stop || {};
  if (!running && stop.reason) {
    hint.textContent = stop.reason === "platform_limit"
      ? `今天的沟通额度用完了（平台提示「${stop.text || "已达上限"}」）· 本轮提前收工，明天照常`
      : `触发风控（${stop.text || "页面被拦"}）· 本轮已停手，先别急着再跑`;
    hint.className = "runhint warn";
  } else if (!confirmed || !roles.length) {
    hint.className = "runhint";
    hint.textContent = "目标还没确认，先在中栏把目标定下来";
  } else if (running) {
    hint.className = "runhint";
    hint.textContent = `本轮已投 ${run.applied_now || 0} / ${run.limit || "?"}` +
      (run.paused_requested ? " · 正在把手上这条走完" : "");
  } else if (st === "paused") {
    hint.className = "runhint";
    hint.textContent = `已停 · 累计投出 ${run.applied_total || 0} 个`;
  } else {
    hint.className = "runhint";
    hint.textContent = `本轮最多 ${$("#limit").value} 个 · 累计投出 ${run.applied_total || 0} 个`;
  }

  const log = $("#log");
  const lines = state.log || [];
  if (running || st === "error") {
    log.hidden = false;
    log.textContent = lines.slice(-14).join("\n") || "（还没有输出）";
    log.scrollTop = log.scrollHeight;
  } else {
    log.hidden = true;
  }
}

// ---------------------------------------------------------------- 渲染：右
function renderApplied(a) {
  $("#appliedCount").textContent = (a && a.count) || 0;
  $("#todayCount").textContent = a && a.today ? `今日 ${a.today}` : "";
  const items = (a && a.items) || [];
  if (!items.length) {
    $("#jobs").innerHTML = `<div class="empty">还没有真投出去的岗位</div>`;
    return;
  }
  $("#jobs").innerHTML = items.map((r) => {
    const d = (r.time || "").slice(5, 10).replace("-", "/");
    const mt = [r.salary, r.loc].filter(Boolean).join(" · ");
    return `<div class="job" data-url="${esc(r.url)}">
      <div class="l1"><div class="co">${esc(r.company || "（未知公司）")}</div>
        <div class="d">${esc(d)}</div></div>
      <div class="ti">${esc(r.title || "")}</div>
      ${mt ? `<div class="mt">${esc(mt)}</div>` : ""}
    </div>`;
  }).join("");
  $("#jobs").querySelectorAll(".job").forEach((el) => {
    el.onclick = () => { if (el.dataset.url) window.open(el.dataset.url, "_blank", "noopener"); };
  });
}

function renderDedupe(d) {
  if (!d) return;
  $("#dedupeNote").innerHTML = `<b>去重口径</b><br>${esc(d.rule)}
    <br><br>${(d.gates || []).map((g) => "· " + esc(g)).join("<br>")}
    <br><br><b>归一化</b><br>${(d.normalize || []).map((g) => "· " + esc(g)).join("<br>")}`;
}

// ---------------------------------------------------------------- 模型配置
function renderLlm(llm) {
  const chip = $("#llmChip");
  if (!llm) return;
  const probs = llm.problems || [];
  let cls = "chip";
  let txt = `模型 ${llm.model || ""} · 未测试`;
  if (probs.length) {
    cls = "chip off";
    txt = "模型未配好 · 点此设置";
  } else if (llm.checked === true) {
    cls = "chip ok";
    txt = `模型 ${llm.model || ""} 就绪`;
  } else if (llm.checked === false) {
    cls = "chip off";
    txt = "模型连不上 · 点此设置";
  }
  chip.className = cls;
  chip.textContent = txt;
  chip.title = probs.length ? probs.join("；") : (llm.model || "");
}

function syncProvider() {
  const p = $("#cfg_provider").value;
  $("#grp_local").hidden = p !== "local";
  $("#grp_cloud").hidden = p !== "cloud";
}

function fillCfg(c) {
  S.cfg = c;
  $("#cfg_provider").value = c.provider || "local";
  $("#cfg_local_url").value = (c.local || {}).base_url || "";
  $("#cfg_local_model").value = (c.local || {}).model || "";
  $("#cfg_cloud_url").value = (c.cloud || {}).base_url || "";
  $("#cfg_cloud_model").value = (c.cloud || {}).model || "";
  const key = $("#cfg_cloud_key");
  key.value = "";
  key.placeholder = (c.cloud || {}).api_key_set
    ? `已保存 ${(c.cloud || {}).api_key_hint}，留空表示不修改`
    : "sk-…";
  $("#cfg_emb_url").value = (c.embedding || {}).base_url || "";
  $("#cfg_emb_model").value = (c.embedding || {}).model || "";
  syncProvider();
}

function readCfg() {
  const provider = $("#cfg_provider").value;
  return {
    provider,
    local: {
      base_url: $("#cfg_local_url").value.trim(),
      model: $("#cfg_local_model").value.trim(),
    },
    cloud: {
      base_url: $("#cfg_cloud_url").value.trim(),
      model: $("#cfg_cloud_model").value.trim(),
      // 空字符串 = 不修改服务端已存的 key
      api_key: $("#cfg_cloud_key").value.trim(),
    },
    embedding: {
      base_url: $("#cfg_emb_url").value.trim(),
      model: $("#cfg_emb_model").value.trim(),
    },
  };
}

function renderCfgTest(t) {
  const box = $("#cfg_test");
  if (!t) { box.innerHTML = ""; return; }
  const probs = t.problems || [];
  const line = (name, r) => {
    if (!r) return `<div class="testline"><span class="why">${name}：未测试</span></div>`;
    return r.ok
      ? `<div class="testline"><span class="ok">✓</span><span>${name}通了</span>
           <span class="why">${r.ms || 0}ms${r.dim ? " · " + r.dim + " 维" : ""}</span></div>`
      : `<div class="testline"><span class="no">✗</span><span>${name}不通</span></div>
         <div class="testline"><span class="why">${esc(r.error || "")}</span></div>`;
  };
  box.innerHTML = line("对话模型", t.chat) + line("向量模型", t.embed) +
    (probs.length ? `<div class="minote">${probs.map(esc).join("<br>")}</div>` : "");
}

async function openCfg() {
  $("#cfgModal").hidden = false;
  // 先显示上次的结论，别让人对着空面板猜"到底通没通"
  const llm = (S.state || {}).llm || {};
  renderCfgTest(llm.checked === null ? null
    : { chat: llm.chat, embed: llm.embed, problems: llm.problems || [], ok: llm.ok });
  try {
    const d = await api("/api/config");
    fillCfg(d.config);
  } catch (e) { toast("读不到配置：" + e.message); }
}

function closeCfg() { $("#cfgModal").hidden = true; }

async function saveCfg(test) {
  const btn = test ? $("#cfgTest") : $("#cfgSave");
  const old = btn.textContent;
  btn.disabled = true;
  if (test) btn.textContent = "测试中，模型加载可能要 1-2 分钟…";
  try {
    const payload = readCfg();
    payload.test = !!test;
    const d = await api("/api/config", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    fillCfg(d.config);
    renderCfgTest(d.test);
    if (test) {
      toast(d.test.ok ? "配好了，两项都通" : "保存了，但还有没通的项目");
    } else {
      toast("已保存");
    }
    const st = await api("/api/state");
    S.state = st.state;
    renderLlm(st.state.llm);
  } catch (e) {
    toast("保存失败：" + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = old;
  }
}

// ---------------------------------------------------------------- 主流程
function renderAll(state) {
  S.state = state;
  renderResume(state.resume);
  renderRoles(state.resume.roles);
  renderMemory(state.goal.memory);
  renderGoal(state);
  renderChat(state.chat);
  renderRun(state);
  renderLlm(state.llm);
  renderApplied(state.applied);
  renderDedupe(state.dedupe);
}

async function load() {
  try {
    const d = await api("/api/state");
    renderAll(d.state);
    // 第一次进来没测过模型，直接把设置摆出来。这一步不配好后面全是「没反应」，
    // 与其让人去猜，不如先让他填完再开始。
    const llm = d.state.llm || {};
    if (llm.checked === null && !localStorage.getItem("cfgPrompted")) {
      localStorage.setItem("cfgPrompted", "1");
      openCfg();
    }
    schedule();
  } catch (e) {
    toast("读不到状态：" + e.message);
  }
}

function schedule() {
  clearTimeout(S.timer);
  const run = (S.state && S.state.run) || {};
  const busy = run.state === "running" || run.state === "pausing";
  S.timer = setTimeout(async () => {
    try {
      const d = await api("/api/run");
      const before = (S.state.run || {}).state;
      S.state.run = d.run;
      S.state.log = d.log;
      renderRun(S.state);
      // 跑完/停下时补一次全量：右栏要出现新投的岗位
      if (before !== d.run.state) {
        const full = await api("/api/state");
        renderAll(full.state);
      }
    } catch (e) { /* 轮询失败不打扰用户 */ }
    schedule();
  }, busy ? 2500 : 12000);
}

async function send() {
  const box = $("#msg");
  const text = box.value.trim();
  if (!text || S.busy) return;
  S.busy = true;
  box.value = "";
  box.style.height = "auto";
  $("#send").disabled = true;

  const chat = $("#chat");
  if (chat.querySelector(".empty")) chat.innerHTML = "";
  chat.insertAdjacentHTML("beforeend",
    `<div class="msg u"><div class="bubble">${esc(text)}</div></div>
     <div class="typing" id="typing">正在想…</div>`);
  chat.scrollTop = chat.scrollHeight;

  try {
    const d = await api("/api/chat", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }),
    });
    renderAll(d.state);
    if (d.changed) toast("目标草稿更新了，确认后才生效");
    else if (d.note) toast("和现有目标一致，没有改动");
    if (d.error) toast("模型没接上，消息已记下");
  } catch (e) {
    const t = $("#typing");
    if (t) t.remove();
    chat.insertAdjacentHTML("beforeend",
      `<div class="msg a"><div class="bubble">发不出去：${esc(e.message)}</div></div>`);
    toast("发送失败");
  } finally {
    S.busy = false;
    $("#send").disabled = false;
    box.focus();
  }
}

async function runAction(action) {
  const limit = Number($("#limit").value) || 10;
  const launched = action === "start" && !((S.state || {}).browser || {}).alive;
  try {
    if (launched) toast("正在拉起 BOSS 浏览器，首次约 10 秒…");
    const d = await api("/api/run", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action, limit }),
    });
    S.state.run = d.run;
    S.state.log = d.log;
    if (d.browser) S.state.browser = d.browser;
    renderRun(S.state);
    schedule();
    if (action === "start" || action === "resume") toast("已开始，浏览器会自动操作");
    if (action === "pause") toast("已发暂停，这一条投完就停");
  } catch (e) {
    toast("操作失败：" + e.message);
    load();   // 失败后重新读一次状态，把浏览器是否连上刷对
  }
}

async function launchBrowser() {
  const chip = $("#browserChip");
  chip.textContent = "启动中…";
  chip.disabled = true;
  try {
    const d = await api("/api/browser/launch", { method: "POST" });
    await load();
    toast("BOSS 浏览器已启动，登录后回来点开始投递");
  } catch (e) {
    toast("启动失败：" + e.message);
    await load();
  } finally {
    chip.disabled = false;
  }
}

async function derive() {
  try {
    toast("正在读简历…");
    const d = await api("/api/resume/derive", { method: "POST" });
    renderResume(d.resume);
    renderRoles(d.resume.roles);
    toast("识别完了");
  } catch (e) { toast("识别失败：" + e.message); }
}

async function upload(file) {
  if (!file) return;
  const ok = /\.(pdf|docx|md|txt)$/i.test(file.name);
  if (!ok) { toast("只支持 PDF / DOCX / MD"); return; }
  $("#drop").innerHTML = `<b>正在解析…</b><span>${esc(file.name)}</span>`;
  try {
    const d = await api("/api/resume", {
      method: "POST",
      headers: { "X-Filename": encodeURIComponent(file.name),
                 "Content-Type": "application/octet-stream" },
      body: file,
    });
    renderAll(d.state);
    toast(`解析完成 · 识别出 ${(d.resume.roles || []).length} 个方向`);
  } catch (e) {
    toast("上传失败：" + e.message);
  } finally {
    $("#drop").innerHTML = `<b>拖入简历</b><span>或点这里选择 · PDF / DOCX / MD</span>`;
  }
}

// ---------------------------------------------------------------- 绑定
$("#drop").onclick = () => $("#file").click();
$("#file").onchange = (e) => upload(e.target.files[0]);
["dragenter", "dragover"].forEach((ev) =>
  $("#drop").addEventListener(ev, (e) => { e.preventDefault(); $("#drop").classList.add("hot"); }));
["dragleave", "drop"].forEach((ev) =>
  $("#drop").addEventListener(ev, (e) => { e.preventDefault(); $("#drop").classList.remove("hot"); }));
$("#drop").addEventListener("drop", (e) => {
  const f = e.dataTransfer.files && e.dataTransfer.files[0];
  upload(f);
});

$("#send").onclick = send;
$("#msg").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); }
});
$("#msg").addEventListener("input", (e) => {
  const t = e.target;
  t.style.height = "auto";
  t.style.height = Math.min(t.scrollHeight, 120) + "px";
});

$("#start").onclick = () => {
  const st = (S.state.run || {}).state;
  const g = (S.state.goal || {}).confirmed || {};
  // 模型没配好就开跑，结果是每条都"保守跳过"，白等十几分钟。
  const llm = (S.state || {}).llm || {};
  if ((llm.problems || []).length) {
    toast("模型 API 没配好，先设置");
    openCfg();
    return;
  }
  if (llm.checked === false) {
    if (!confirm("上次测试模型没通，现在开始大概率一条也投不出去。\n\n点「确定」仍然开始，点「取消」先去检查设置。")) {
      openCfg();
      return;
    }
  }
  if (st !== "paused") {
    const who = (g.roles || []).join("、") || "（未设岗位）";
    const sp = (S.state || {}).search || {};
    // 把「去 BOSS 搜什么」也写进确认框：这是它真实要做的动作，
    // 只写目标不写怎么搜，用户点完还是不知道它要干嘛。
    const searchLine = sp.keyword
      ? `\n在 BOSS 搜索「${sp.keyword}」，依次切到 ${(sp.cities || []).join(" → ") || "当前城市"}`
      : `\n（没有搜索词，会在当前列表里挑）`;
    const ok = confirm(
      `按这个目标真实投递：${who}\n` +
      `城市 ${(g.cities || []).join("、") || "不限"}\n` +
      `${floorText(g) || `期望 ${g.salary_min || "?"}-${g.salary_max || "?"}K`}\n` +
      searchLine + `\n\n会在浏览器里真的点「立即沟通」。继续？` +
      // 第一句话是 BOSS 平台默认语，我们不改它。这件事必须在这里说一次：
      // 投出去的第一句决定回不回，而用户以为"工具会写"，从来没人去设置。
      `\n\n提醒：第一句话用的是 BOSS 平台的默认问候语。想改成自己的，` +
      `先在 BOSS「我的 → 设置 → 打招呼语」里设好，再回来开跑。`);
    if (!ok) return;
  }
  runAction(st === "paused" ? "resume" : "start");
};
$("#pause").onclick = () => runAction("pause");
$("#browserChip").onclick = () => {
  if ((S.state.browser || {}).alive) { toast("BOSS 页面已连上，就是那个 Chrome 窗口"); return; }
  launchBrowser();
};

$("#settings").onclick = openCfg;
$("#llmChip").onclick = openCfg;

// ---------------------------------------------------------------- 回复干跑
// 这一整块只读不写：不发消息、不发简历、不给联系方式。
// 唯一的副作用是点开会话（未读变已读），所以在面板顶部明写。
const VMARK = { answer: "可以回", refuse: "只收尾", defer: "你来回", skip: "不用回" };
const VWHY = {
  answer: "有依据、不越界，草稿可以直接用",
  refuse: "能回一句体面话，但不答实质（薪资/到岗/拒绝）",
  defer: "这句话该你自己说（发简历、约时间、合同、联系方式）",
  skip: "对方只是客套，硬回一句反而像机器人",
};

function replyRow(it) {
  const s = it.session || {};
  const v = it.verdict || "defer";
  const checks = (it.checks || []).join(" · ");
  const ev = (it.evidence || []).length ? `依据 ${(it.evidence || []).join("、")}` : "";
  return `<div class="rrow" data-v="${esc(v)}">
    <div class="rtop">
      <span class="vtag">${esc(VMARK[v] || v)}</span>
      <span class="who">${esc(s.hr || "?")}</span>
      <span style="color:#94a3b8">${esc(s.company || "")}</span>
      <span class="when">${esc(s.time || "")}</span>
    </div>
    ${it.msg ? `<div class="q">${esc(it.msg)}</div>` : ""}
    ${it.draft ? `<div class="a"><b>想回：</b>${esc(it.draft)}</div>` : ""}
    <div class="w">${esc(VWHY[v] || "")}${it.why ? " · " + esc(it.why) : ""}</div>
    ${ev || checks ? `<div class="tags">${esc([ev, checks].filter(Boolean).join("  |  "))}</div>` : ""}
  </div>`;
}

function renderReplies(d) {
  const body = $("#replyBody");
  const items = d.items || [];
  if (!d.ok && !items.length) {
    body.innerHTML = `<div class="minote">没读成：${esc(d.error || "未知原因")}<br>
      多半是浏览器里的「消息」页没打开。点右上角「消息」进去一次，再回来点「重新读一遍」。</div>`;
    $("#replyFoot").textContent = "";
    return;
  }
  const cnt = { answer: 0, refuse: 0, defer: 0, skip: 0 };
  items.forEach((i) => { cnt[i.verdict] = (cnt[i.verdict] || 0) + 1; });
  body.innerHTML = `
    <div class="lead">下面每一条都是<strong>草稿</strong>，一句都没发出去，也不会自动发。
      读的过程会点开会话，所以未读会变成已读；读前会把整个会话列表滚一遍，约 1 分钟。</div>
    <div class="lead">共 <strong>${d.total_sessions || 0}</strong> 个会话，
      <strong>${d.answered || 0}</strong> 个是 HR 最后发言
      （回复率 ${d.rate ?? "?"}%）。这次判断了 ${items.length} 条：
      能回 ${cnt.answer}、只收尾 ${cnt.refuse}、要你来回 ${cnt.defer}、不用回 ${cnt.skip}。</div>
    ${items.map(replyRow).join("") || `<div class="lead">还没有 HR 回你，没有可处理的。</div>`}`;
  $("#replyFoot").textContent = d.at ? `读于 ${d.at.replace("T", " ")}` : "";
}

async function openReplies(refresh) {
  $("#replyModal").hidden = false;
  $("#replyBody").innerHTML = `<div class="lead">${refresh
    ? "正在读会话、跑判断……本地模型每条要几秒到十几秒，别关这个窗口。"
    : "读上次的结果……"}</div>`;
  $("#replyScan").disabled = true;
  try {
    const d = refresh
      ? await api(`/api/reply/scan?limit=${$("#replyLimit").value}`)
      : await api("/api/reply/scan?cached=1");
    renderReplies(d);
    if (!refresh && !(d.items || []).length) {          // 第一次进来直接扫
      $("#replyScan").disabled = false;
      return openReplies(true);
    }
  } catch (e) {
    renderReplies({ ok: false, error: e.message });
  } finally {
    $("#replyScan").disabled = false;
  }
}

function closeReplies() { $("#replyModal").hidden = true; }

$("#replies").onclick = () => openReplies(false);
$("#replyScan").onclick = () => openReplies(true);
$("#replyClose").onclick = closeReplies;
$("#replyModal").addEventListener("click", (e) => {
  if (e.target.id === "replyModal") closeReplies();
});

$("#cfgClose").onclick = closeCfg;
$("#cfg_provider").onchange = syncProvider;
$("#cfgSave").onclick = () => saveCfg(false);
$("#cfgTest").onclick = () => saveCfg(true);
$("#cfgModal").addEventListener("click", (e) => {
  if (e.target.id === "cfgModal") closeCfg();
});
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (!$("#cfgModal").hidden) closeCfg();
  if (!$("#replyModal").hidden) closeReplies();
});

$("#resetChat").onclick = async () => {  if (!confirm("重开对话会清掉会话记忆（长期记忆里的结论保留），确定？")) return;
  try {
    await api("/api/session/reset", { method: "POST" });
    await load();
    toast("对话已清空");
  } catch (e) { toast(e.message); }
};

load();
