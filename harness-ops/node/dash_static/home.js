// HGamey 首页：待你回复、进行中任务（含最新进展）、已交付报告、手机占用、Agent。
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const num = (v, d = 1) => v == null || Number.isNaN(+v) ? "—" : (+v).toFixed(d);
  // A phone's readings, 芯片 · 电池 · 电量: an online phone shows all three so the cards line up, one it does not give
  // as — with why on hover; a phone offline shows none.
  const MISSING = {芯片: "芯片温度", 电池: "电池温度", 电量: "电量"};
  const stat = (v, unit, label, hot) => v == null ? `<div class="pstat none" title="这台手机没有给出${MISSING[label]}"><b>—</b><span>${label}</span></div>`
    : `<div class="pstat${hot ? " hot" : ""}"><b>${v + unit}</b><span>${label}</span></div>`;
  const stats = (p, online) => !online ? "" : stat(p.soc_c == null ? null : num(p.soc_c, 0), "°", "芯片", p.soc_c >= 45)
    + stat(p.battery_c == null ? null : num(p.battery_c, 0), "°", "电池", p.battery_c >= 40) + stat(p.battery_pct, "%", "电量", false);
  const toDate = t => typeof t === "number" ? new Date(t * 1000) : new Date(t);
  const HM = new Intl.DateTimeFormat("zh-CN", {hour: "2-digit", minute: "2-digit", hour12: false});
  const MD = new Intl.DateTimeFormat("zh-CN", {month: "numeric", day: "numeric"});
  const FULL = new Intl.DateTimeFormat("zh-CN", {dateStyle: "medium", timeStyle: "short", hour12: false});
  const hm = t => { const d = toDate(t); return isNaN(d) ? "" : HM.format(d); };
  const full = t => { const d = toDate(t); return isNaN(d) ? "" : FULL.format(d); };
  const S = {home: null, summary: null, researchDraft: null, afterUnlock: null, busy: false};
  function fmtBytes(b) {
    if (b == null || !Number.isFinite(+b)) return "—";
    const u = ["B", "KB", "MB", "GB", "TB"];
    let v = Math.max(0, +b), i = 0;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return `${v >= 100 || i === 0 ? v.toFixed(0) : v.toFixed(1)} ${u[i]}`;
  }

  // "3 分钟前"; older than a day shows the date. The exact time stays in the title.
  function ago(now, t) {
    if (!t) return "";
    const m = Math.max(0, Math.round((now - t) / 60));
    if (m < 1) return "刚刚";
    if (m < 60) return `${m} 分钟前`;
    if (m < 1440) return `${Math.round(m / 60)} 小时前`;
    return MD.format(toDate(t));
  }
  const when = (now, t) => t ? `<time datetime="${esc(toDate(t).toISOString())}" title="${esc(full(t))}">${esc(ago(now, t))}</time>` : "";
  const initial = name => esc((Array.from(String(name || "?").replace(/^[^\p{L}\p{N}]+/u, ""))[0] || "?").toUpperCase());
  const avatar = (name, human = false) => `<span class="av${human ? " human" : ""}" aria-hidden="true">${human ? "人" : initial(name)}</span>`;
  const speaker = note => note.auth_channel === "dashboard_steer" ? "人工" : note.auth_channel === "admin_token" ? "管理员" : note.actor_label || "agent";
  const model = HGPhoneState.name;
  // A polled list is touched only where what it shows changed: rows are matched by their data-* key (data-task,
  // data-report, ...), inside a row nodes by position, and only the attributes and text that differ are written. A relative time ticking
  // from 3 to 4 分钟前 therefore changes one text node, and a focused link, hover or text selection elsewhere survives.
  const shown = new Map();
  const keyOf = n => { if (n.nodeType !== 1) return null; for (const a of n.attributes) if (a.name.startsWith("data-")) return `${n.tagName}|${a.name}=${a.value}`; return null; };
  function morph(from, to) {
    if (from.nodeType !== to.nodeType || from.nodeName !== to.nodeName) { from.replaceWith(to); return; }
    if (from.nodeType !== 1) { if (from.nodeValue !== to.nodeValue) from.nodeValue = to.nodeValue; return; }
    for (const a of [...from.attributes]) if (!to.hasAttribute(a.name) && !(a.name === "open" && from.tagName === "DETAILS")) from.removeAttribute(a.name);
    for (const a of to.attributes) if (from.getAttribute(a.name) !== a.value) from.setAttribute(a.name, a.value);
    reconcile(from, [...to.childNodes], false);
  }
  function reconcile(parent, next, rows = true) {
    const key = n => rows ? keyOf(n) : null, byKey = new Map();
    for (const n of parent.childNodes) { const k = key(n); if (k && !byKey.has(k)) byKey.set(k, n); }
    next.forEach((n, i) => {
      const at = parent.childNodes[i] || null, k = key(n);
      const match = k ? byKey.get(k) : at && !key(at) ? at : null;
      if (!match) { parent.insertBefore(n, at); return; }
      byKey.delete(k);
      if (match !== at) parent.insertBefore(match, at);
      morph(match, n);
    });
    while (parent.childNodes.length > next.length) parent.lastChild.remove();
  }
  const polled = id => ({set innerHTML(html) {
    if (shown.get(id) === html) return;
    shown.set(id, html);
    const fresh = document.createElement("template"); fresh.innerHTML = html;
    reconcile($(id), [...fresh.content.childNodes]);
  }});

  async function api(url, body) {
    const opt = body === undefined ? {cache: url.startsWith("/dash/api/datasets/") ? "default" : "no-store", credentials: "same-origin"}
      : {method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json", "X-HG": "1"}, body: JSON.stringify(body)};
    const r = await HGTarget.fetch(url, opt);
    if (r.status === 401) { location.href = "/dash/login?next=" + encodeURIComponent(location.pathname + location.search + location.hash); throw new Error("401"); }
    let j = {}; try { j = await r.json(); } catch (_) { /* An unknown write must not be retried automatically. */ }
    if (!r.ok) { const error = new Error(j.error || `HTTP ${r.status}`); error.data = j; error.status = r.status; throw error; }
    return j;
  }
  $("disk-open").onclick = event => {
    event.preventDefault();
    $("storage-space").showModal();
  };
  function renderSummary(s) {
    if (!s || !$("overview-kpi")) return;
    $("summary-warning").hidden = true;
    $("overview-kpi").setAttribute("aria-busy", "false");
    const rt = s.redteam || {};
    const approved = rt.approved, vetoed = rt.vetoed_active ?? rt.vetoed;
    const pending = rt.pending_redteam + rt.pending_vlm;
    updateDelivery(rt);
    const frames = rt.approved_frames ? `${rt.approved_frames.toLocaleString("zh-CN")} 帧` : "";
    $("kpi-redteam-val").innerHTML = Number.isFinite(approved) ? `<span class="ov-ok">${approved} 套已三签</span>` : '汇总待核';
    const pendDetail = (rt.pending_compact || rt.pending_raw)
      ? `（精简 ${rt.pending_compact || 0} / 原始 ${rt.pending_raw || 0}${rt.pending_vlm ? " / 视觉复核 " + rt.pending_vlm : ""}）` : "";
    $("kpi-redteam-sub").innerHTML =
      `<a class="ov-pill ov-bad" href="/dash/datasets?status=vetoed">问题标签 · VETO ${Number.isFinite(vetoed) ? vetoed : '待核'}</a> `
      + `<a class="ov-pill ov-warn" href="/dash/datasets?status=pending">待审 ${Number.isFinite(pending) ? pending : '待核'}${esc(pendDetail)}</a>`
      + (frames ? `<span class="ov-muted">${esc(frames)}</span>` : "");

    const fh = s.fleet_health || {};
    const {online_devices:online,total_devices:total,busy_devices:busy} = fh;
    const alerts = fh.alerts || [];
    $("kpi-fleet").classList.toggle("warning", !!alerts.length);
    $("kpi-fleet-val").innerHTML = Number.isFinite(online) && Number.isFinite(total)
      ? `<span class="${alerts.length ? "ov-warn-txt" : "ov-ok"}">${online} / ${total} 在线</span>` : "机群待核";
    const openAlerts = $("kpi-fleet-sub").querySelector("details")?.open;
    const phones = [...(fh.devices || []), ...(fh.retired_devices || [])];
    function describe(alert) {
      const text = alert.detail || alert.kind;
      if (!alert.serial) return text;
      const phone = phones.find(p => p.node_id === alert.node_id && p.serial === alert.serial);
      const name = model(phone || alert);
      if (text.includes(name) && name !== alert.serial) return text.replaceAll('(' + alert.serial + ')', '').replaceAll(alert.serial, '');
      return text.replaceAll(alert.serial, () => name);
    }
    const alertLine = alerts.length
      ? `<details${openAlerts ? " open" : ""}><summary>${alerts.length} 条告警 · 查看详情</summary>
        ${alerts.map(a => `<p>${esc(describe(a))}</p>`).join("")}</details>`
      : `<span class="ov-pill ov-good">健康正常</span>`;
    polled("kpi-fleet-sub").innerHTML = Number.isFinite(busy) ? `在用 ${busy} 台 ${alertLine}` : "在用状态待核";

    const rNodes = fh.retired_nodes || [], rDevs = fh.retired_devices || [];
    const rSec = $("retired-sec");
    if (rSec) {
      if (rNodes.length || rDevs.length) {
        rSec.hidden = false;
        const parts = [];
        if (rNodes.length) parts.push(`已退役节点 ${rNodes.length} 台（${rNodes.map(n => n.name || n.node_id?.slice(0, 8)).join("、")}）`);
        if (rDevs.length) parts.push(`已退役设备 ${rDevs.length} 台（${rDevs.map(d => [model(d), d.node_name].filter(Boolean).join(' · ')).join("、")}）`);
        const open = rSec.querySelector("details")?.open;
        rSec.innerHTML = `<details${open ? " open" : ""}><summary>已归档退役资产（不计入活跃告警）：${esc(parts.join(" · "))}</summary><p class="ov-muted">超过 3 天离线节点/设备已自动与现役机群分离，完整历史见 <a href="/dash/fleet">手机与节点页</a>。</p></details>`;
      } else {
        rSec.hidden = true;
      }
    }

    const rj = s.recent_jobs || [];
    const activeJobs = rj.filter(j => !unconfirmed(j) && ["running", "preparing", "queued", "blocked"].includes(j.state));
    $("kpi-jobs-val").innerHTML = activeJobs.length
      ? `<span class="ov-acc">${activeJobs.length} 个进行中</span>`
      : `<span class="ov-muted-big">暂无活跃作业</span>`;
    $("kpi-jobs-sub").innerHTML = activeJobs.length
      ? "最近作业 · " + esc(activeJobs.slice(0, 2).map(j => j.label || HGJobState.label(j)).join(" · "))
      : `最近 ${rj.length} 笔作业 · <a href="/dash/jobs">查看完整队列</a>`;

    const disks = (s.storage && s.storage.disks) || [];
    const center = disks.find(d => d.id === "center") || disks[0];
    const others = disks.filter(d => d !== center);
    $("disk-list").innerHTML = disks.map(d => {
      const text = d.pending ? "正在探测" : Number.isFinite(d.free_bytes) ?
        `空闲 ${fmtBytes(d.free_bytes)}${Number.isFinite(d.total_bytes) ? " / 共 " + fmtBytes(d.total_bytes) : ""}` : "无法读取";
      return `<p><b>${esc(d.name || d.id)}</b><br>${esc(text)}${d.below_floor ? " · 低于保留空间" : ""}</p>`;
    }).join("") || "暂无已登记的存储目标";
    const anyLow = disks.some(d => d.below_floor);
    if (disks.length > 1) $("disk-list").append("按存储目标分别显示，可能共用物理盘，容量不累加。");
    $("kpi-storage").classList.toggle("critical", anyLow);
    $("kpi-storage-val").innerHTML = center
      ? `<span class="${anyLow ? "ov-bad-txt" : ""}">${esc(fmtBytes(center.free_bytes))} 空闲</span>`
      : "—";
    $("kpi-storage-sub").innerHTML = others.length
      ? others.map(d => `<span class="ov-pill ${d.below_floor ? "ov-bad" : ""}">${esc(d.name || d.id)} ${d.pending ? "探测中" : esc(fmtBytes(d.free_bytes))}</span>`).join(" ")
      : (center ? `中心已用 ${center.used_pct ?? "—"}%` : "无存储目标");
  }

  // Optional, bounded preview strip. Never block the independent KPI or home reads.
  let deliveryKey, lastDelivery = 0;
  async function updateDelivery(rt) {
    const key = [rt.approved,rt.approved_frames].join('/');
    if (key === deliveryKey && Date.now() - lastDelivery < 60000) return;
    deliveryKey = key;
    lastDelivery = Date.now();
    const section = $("delivery-samples");
    if (!rt.approved) { section.hidden = true; return; }
    if (section.dataset.signature !== key) section.hidden = true;
    try {
      const tree = await api("/dash/api/datasets/tree");
      const assets = HGCatalog.approved(tree);
      if (deliveryKey !== key) return;
      if (!assets.length) { section.hidden = true; return; }
      const groups = new Map();
      for (const asset of assets) {
        const name = asset.game_name + ' · ' + HGCatalog.branchName(asset);
        if (!groups.has(name)) groups.set(name,[]);
        groups.get(name).push(asset);
      }
      const samples = (await api('/dash/api/datasets/samples')).items || {};
      if (deliveryKey !== key) return;
      const links = [...groups].sort((a,b) => b[1].length - a[1].length).map(([name,group]) => {
        const item = group.find(a => samples[a.result_id]?.length) || group[0];
        const link = document.createElement("a");
        link.href = HGTarget.url("/dash/datasets#result=" + encodeURIComponent(item.result_id));
        const src = HGCatalog.thumbnail(samples[item.result_id]?.at(-1)?.url);
        if (src) {
          const image = new Image();
          image.alt = "";
          image.decoding = "async";
          image.loading = "lazy";
          image.onerror = () => image.remove();
          image.src = HGTarget.url(src);
          link.append(image);
        }
        const text = document.createElement("span");
        text.textContent = name;
        const count = document.createElement("b");
        count.textContent = group.length + " 套";
        text.append(count);
        link.append(text);
        return link;
      });
      $("delivery-groups").replaceChildren(...links);
      section.dataset.signature = key;
      section.hidden = false;
    } catch (_) { if (deliveryKey === key) section.hidden = true; }
  }

  let polling = null, summaryPolling = null;
  function pollSummary() {
    if (summaryPolling) return summaryPolling;
    summaryPolling = api("/dash/api/summary")
      .then(summary => { if (summary) { S.summary = summary; renderSummary(summary); if (S.home) renderPhones(S.home); } })
      .catch(() => {
        $("summary-warning").textContent = S.summary ? "更新中断，保留上次读数，正在重试。" : "暂时无法读取汇总，正在重试。";
        $("summary-warning").hidden = false;
        if (!S.summary) {
          $("overview-kpi").setAttribute("aria-busy", "false");
          for (const sub of document.querySelectorAll(".ov-kpi-sub")) sub.textContent = "暂时无法读取，稍后自动重试";
        }
      })
      .finally(() => { summaryPolling = null; });
    return summaryPolling;
  }
  async function pollHome() {
    // Fire /dash/api/summary independently so top 4 KPI cards paint in <150ms without waiting on /dash/api/home.
    pollSummary();
    if (polling) return polling;
    polling = (async () => {
      try {
        const h = await api("/dash/api/home");
        S.home = h;
        $("live").className = "live ok"; $("live-text").textContent = `实时 · ${hm(h.now)}`;
        $("live").title = `最近更新 ${full(h.now)}`;
        renderQuestions(h); renderReviews(h); renderTasks(h); renderReports(h); renderPhones(h); renderAgents(h); renderSteerBtn(h);
        document.querySelector("main.home").setAttribute("aria-busy", "false");
      } catch (_) {
        $("live").className = "live bad"; $("live-text").textContent = "连不上节点";
        $("live").title = S.home ? `显示的是 ${full(S.home.now)} 的数据` : "还没读到数据";
        if (!S.home) polled("tasks").innerHTML = `<li class="empty-row">读不到首页数据。<button class="link-btn" type="button" data-retry>重试</button></li>`;
      } finally { polling = null; }
    })();
    return polling;
  }
  function renderSteerBtn(h) {
    const b = $("steer-btn");
    b.querySelector(".steer-label").textContent = h.steer ? "可操作" : "只读";
    b.setAttribute("aria-pressed", String(!!h.steer));
    b.classList.toggle("on", !!h.steer);
    b.title = h.steer ? "已解锁，点一下重新上锁" : "只读；点一下输入操作口令解锁";
    b.setAttribute("aria-label", h.steer ? "操作已解锁，点一下上锁" : "只读，点一下解锁操作");
    const create = $("new-btn");
    create.disabled = !h.steer;
    create.title = h.steer ? "新建任务" : "只读预览，需操作权限";
    create.setAttribute("aria-label", "新任务 · " + create.title);
    $("invite-open").hidden = !h.steer;   // 接入新 agent is for whoever has unlocked steer, as on the Agent page
  }

  const taskURL = t => HGTarget.url(t.report_url || `/dash/research?kind=research&id=${encodeURIComponent(t.id)}`);
  const chainOf = t => t.follow_ons ? `含 ${t.follow_ons} 个接续任务` : "";
  // A chain whose first task is done and a follow-on moves: which one.
  const FIRST = {delivered: "已交付", closed: "已关闭"};
  const chainNow = t => `${FIRST[t.now.first] || ""} · 接续「<a class="chain-now" href="${esc(taskURL({id: t.now.id}))}">${esc(t.now.title || t.now.id)}</a>」进行中`;
  const ownerLine = t => t.owner ? `<span class="who">${avatar(t.owner)}${esc(t.owner)}</span>` : `<span class="tag warn">无人负责</span>`;
  function phoneOf(h, jobId) {
    return h.slots.find(s => s && (s.holder?.job_id === jobId || s.global_holder?.job_id === jobId));
  }
  function unconfirmed(job) {
    const current = job.public || job;
    return current.phase === 'submission_unknown' || current.state === 'unknown';
  }
  function taskJobs(h, jobs) {
    const waiting = jobs.filter(unconfirmed);
    const current = jobs.filter(j => !unconfirmed(j)).map(j => jobChip(h, j)).join("");
    if (!waiting.length) return current;
    return current + `<details class="submission-history"><summary>受理未确认 ${waiting.length} 笔 · 不计入活跃作业</summary>
      ${waiting.map(j => jobChip(h, j)).join("")}</details>`;
  }
  function jobChip(h, j) {
    const state = j.public || j, phone = phoneOf(h, j.job_id);
    return `<span class="run"><span class="tag ${HGJobState.tone(state)}">${esc(HGJobState.label(state))}</span><span class="run-label">${esc(j.label || j.job_id)}</span>${phone ? `<span class="run-phone" title="${esc(phone.serial)}">${esc(model(phone))}</span>` : ""}${j.computer ? `<span class="run-phone">在 ${esc(j.computer)}</span>` : ""}</span>`;
  }
  function renderTasks(h) {
    const tasks = (h.tasks || []).filter(t => !["delivered", "closed"].includes(t.state));
    const total = h.task_counts?.active_chains ?? tasks.length;
    $("tasks-count").textContent = total ? total + " 个进行中" : "";
    polled("tasks").innerHTML = tasks.map(t => {
      const note = t.latest_note;
      return `<li data-task="${esc(t.id)}" class="task-row">
        <a class="task-title" href="${esc(taskURL(t))}" title="${esc(t.title || t.id)}">${esc(t.title || t.id)}</a>
        <div class="task-meta">${ownerLine(t)}${t.now ? `<span>${chainNow(t)}</span>` : t.follow_ons ? `<span>${chainOf(t)}</span>` : ""}${taskJobs(h, t.jobs)}<span class="task-time">${when(h.now, note?.updated_at || t.updated_at)}</span></div>
        ${note ? `<p class="task-note${["dashboard_steer","admin_token"].includes(note.auth_channel) ? "" : " tech"}"><span><b>${esc(speaker(note))}</b>${esc(note.text)}</span></p>` : ""}
      </li>`;
    }).join("") || `<li class="empty-row">没有进行中的任务。<button class="link-btn" type="button" data-new>${h.steer ? "新建任务" : "解锁后新建任务"}</button></li>`;
  }
  function renderReports(h) {
    const reports = (h.tasks || []).filter(t => t.state === "delivered");
    const totals = h.task_counts;
    $("reports-count").textContent = totals ? `${totals.delivered_chains} 条主线 · ${totals.delivered_tasks} 份报告 · 展示 ${reports.length} 条` :
      reports.length ? String(reports.length) : "";
    polled("reports").innerHTML = reports.map(t => `<li data-report="${esc(t.id)}"><a href="${esc(taskURL(t))}" title="${esc(t.title || t.id)}">${esc(t.title || t.id)}</a><span class="report-meta">${[esc(t.owner || "无人负责"), chainOf(t), when(h.now, t.updated_at)].filter(Boolean).join(" · ")}</span></li>`).join("")
      || `<li class="empty-row">还没有交付报告</li>`;
    // Closed tasks stay findable, folded under the reports; reopening one brings it back to 进行中.
    const closed = (h.tasks || []).filter(t => t.state === "closed");
    $("closed-sec").hidden = !closed.length; $("closed-count").textContent = closed.length ? String(closed.length) : "";
    polled("closed").innerHTML = closed.map(t => `<li data-closed="${esc(t.id)}"><a href="${esc(taskURL(t))}" title="${esc(t.title || t.id)}">${esc(t.title || t.id)}</a><span class="report-meta">${[esc(t.state_reason || ""), chainOf(t), when(h.now, t.updated_at)].filter(Boolean).join(" · ")}</span></li>`).join("");
  }

  // Who holds a phone. A research job names its label, its task and its agent.
  const taskFor = entry => entry.research_id
    ? `${esc(entry.label || entry.job_id)} · <a href="${esc(HGTarget.url(`/dash/research?kind=research&id=${encodeURIComponent(entry.research_id)}`))}" title="${esc(entry.research_title || entry.research_id)}">${esc(entry.research_title || entry.research_id)}</a>`
    : `<a href="${esc(HGTarget.url(`/dash/jobs#job=${encodeURIComponent(entry.job_id)}`))}">${esc(entry.label || entry.job_id)}</a>`;
  function holderLine(kind, entry) {
    const state = entry.state && entry.state !== "running" ? `<span class="tag off">${esc(HGJobState.label({state: entry.state}))}</span>` : "";
    return `<div class="doing" data-kind="${kind}"><span class="doing-k">${kind}</span>${entry.actor_id ? `<span class="who">${avatar(entry.actor_id)}${esc(entry.actor_id)}</span>` : ""}${state}<span class="doing-what">${taskFor(entry)}</span></div>`;
  }
  function hardwareLine(phone) {
    const detail = [phone.market_name, phone.gpu].filter(s => s && !model(phone).includes(s)).join(' · ');
    return detail && detail !== model(phone) ? `<div class="muted hardware">${esc(detail)}</div>` : "";
  }
  function summaryHolder(phone) {
    const entry = phone.summaryEntry;
    if (entry?.job_id) return holderLine("任务", entry);
    return `<div class="doing"><a href="/dash/jobs">${esc(entry?.label || "核对在用作业 →")}</a></div>`;
  }
  function phoneStatus(s, job, global) {
    if (!s.online) return `<span class="tag bad">${esc(s.state === "unauthorized" ? "设备待授权" : s.state === "offline" ? "离线" : s.state || "离线")}</span>`;
    if (job) return `<span class="tag acc">${job.reserved ? "已预留" : "使用中"}</span>`;
    if (global) return `<span class="tag acc">${global.reserved ? "全局预留" : "全局锁"}</span>`;
    if (s.holder?.kind === "external") return `<span class="tag warn">外部占用</span>`;
    if (s.activeRef) return `<span class="tag acc">使用中</span>`;
    return s.busy ? `<span class="tag warn">占用</span>` : `<span class="tag ok">空闲</span>`;
  }
  // Phones on other joined computers, from their last report: no live view, 空闲 only means last seen idle, and a phone
  // not online in the newest reading is 离线, with when one last had it online.
  function remotePhone(computer, p, now) {
    const job = p.holder;
    const there = computer.connected && p.connected !== false;
    const status = p.state === 'unauthorized' ? '<span class="tag bad">设备待授权</span>' : !computer.connected ? `<span class="tag bad">已断开</span>` : !there ? `<span class="tag bad">离线</span>`
      : job ? `<span class="tag acc">使用中</span>` : computer.stale ? `<span class="tag warn">读数过期</span>`
      : p.activeRef ? `<span class="tag acc">使用中</span>` : p.idle ? `<span class="tag ok" title="最近看到空闲，用时由那台电脑加锁">空闲</span>`
      : p.registered === false ? `<span class="tag" title="不在那台电脑的设备登记里，作业不会排到它">在线 · 未登记</span>` : `<span class="tag warn">不空闲</span>`;
    return `<div class="phone-card" data-ref="${esc(p.ref)}"><div class="meta">
      <div class="phone-head"><span class="name" title="${esc(p.serial)}">${esc(model(p) || "未知型号")}</span>${status}${warned(p, there)}</div>
      ${hardwareLine(p)}<div class="stats">${stats(p, there)}</div>
      ${!there && p.last_seen ? `<div class="doing muted">最后在线 ${when(now, p.last_seen)}</div>` : ""}${job ? holderLine("任务", job) : p.activeRef ? summaryHolder(p) : ""}${cleanedLine(p)}</div></div>`;
  }
  // A phone a person should look at (battery under 10%, a SoC at 45 °C or more), as on the 设备 page: amber tags beside
  // its state. Shown only; jobs are still sent to it.
  const warned = (p, online) => online === false ? "" : HGPhoneState.warnings({battery: {level_pct: p.battery_pct}, thermal: {soc_max_c: p.soc_c}})
    .map(text => `<span class="tag warn">${esc(text)}</span>`).join("");
  // Leftover processes the phone's computer stopped on it in the last day.
  function cleanedLine(phone, now) {
    const cleanup = HGPhoneState.cleaned({cleanups: phone.cleanups}, now);
    return cleanup ? `<div class="cleaned" title="${esc(cleanup.title)}">${esc(cleanup.text)}</div>` : "";
  }
  function renderPhones(h) {
    const health = S.summary?.fleet_health;
    const refs = new Set(health?.busy_device_refs);
    const entries = health?.busy_device_entries || [];
    const byRef = new Map(entries.map(e => [e.ref, e]));
    const bySerial = new Map(entries.map(e => [e.node_id + '/' + e.serial, e]));
    const active = new Map((health?.devices || []).map(p => [p.node_id + '/' + p.serial,p]));
    const retired = new Set((health?.retired_devices || []).map(p => p.node_id + '/' + p.serial));
    const enrich = p => {
      const node = p.ref?.split('/')[0] || HGTarget.binding()?.node_id;
      const key = node + '/' + p.serial;
      const device = active.get(key);
      // A local slot reports its serial, but the canonical ref can use a registered alias.
      const summaryEntry = byRef.get(p.ref) || bySerial.get(key);
      const activeRef = !!summaryEntry || refs.has(key) || refs.has(p.ref);
      return {...p, display_model:device?.display_model || p.display_model, activeRef, summaryEntry,
        market_name:device?.market_name || p.market_name, gpu:device?.gpu || p.gpu,
        busy:activeRef || p.busy, idle:!activeRef && p.idle, retired:p.retired || retired.has(key)};
    };
    const on = h.slots.filter(Boolean).map(enrich).filter(p => !p.retired);
    const elsewhere = (h.elsewhere || []).map(c => ({...c,phones:c.phones.map(enrich).filter(p => !p.retired)}));
    const usable = elsewhere.filter(c => c.connected);
    const idle = on.filter(s => s.online !== false && !s.busy).length + usable.reduce((n, c) => n + c.phones.filter(p => p.idle && !c.stale).length, 0);
    const total = on.length + elsewhere.reduce((n, c) => n + c.phones.length, 0);
    const offline = on.filter(s => s.online === false).length + elsewhere.reduce((n, c) => n + c.phones.filter(p => !c.connected || p.connected === false).length, 0);
    const local = on.map(s => {
      const job = s.holder?.kind === "job" ? s.holder : null, global = s.global_holder;
      const doing = (job ? holderLine(job.reserved ? "预留" : "任务", job) : "")
        + (global ? holderLine(global.reserved ? "全局预留" : "全局锁", global) : "")
        + (s.activeRef && !job && !global && !s.holder ? summaryHolder(s) : "")
        + (s.holder?.kind === "external" ? `<div class="doing"><span class="doing-k">外部</span><span class="doing-what">${esc(s.holder.label)}</span></div>`
          : !job && s.goal ? `<div class="doing"><span class="doing-k">目标</span><span class="doing-what">${esc(s.goal.summary)}</span></div>`
          : !job && s.waiting_goal ? `<div class="doing"><span class="doing-k">目标记录</span><span class="doing-what">${esc(s.waiting_goal.summary)} · 设备归属未确认</span></div>`
          : !job && !global && s.busy && !s.activeRef ? `<div class="doing muted">已占用，未记录占用者</div>` : "");
      return `<div class="phone-card"><div class="meta">
        <div class="phone-head"><span class="name" title="${esc(s.serial)}">${esc(model(s) || "未知型号")}</span>${phoneStatus(s, job, global)}${warned(s, s.online)}</div>
        ${hardwareLine(s)}<div class="stats">${stats(s, s.online !== false)}</div>
        ${doing}${cleanedLine(s, h.now)}
        <div class="phone-detail">${s.screen_on === false ? '<span class="asleep">息屏</span>' : ''}
        <a href="${esc(HGTarget.url('/dash/live?serial=' + encodeURIComponent(s.serial)))}">查看画面</a></div></div></div>`;
    }).join("");
    const empty = `<p class="empty-row">${h.fleet_age_s == null ? (h.fleet_err ? "读不到手机：" + esc(h.fleet_err) : "正在读手机状态…") : "现在没有手机接入"}</p>`;
    // One computer reads as before; with phones elsewhere, each computer gets its own heading.
    polled("phones").innerHTML = !elsewhere.length ? local || empty
      : `<div class="phone-group" data-computer="local"><h3 class="phone-computer">本机</h3>${local || empty}</div>` + elsewhere.map(c =>
        `<div class="phone-group" data-computer="${esc(c.name)}"><h3 class="phone-computer">${esc(c.name)}<span>${c.connected ? "" : "已断开 · "}${c.sampled_at ? `采样于 ${when(h.now, c.sampled_at)}` : "还没有读数"}</span></h3>${c.phones.map(p => remotePhone(c, p, h.now)).join("")}</div>`).join("");
    $("phones-more").textContent = health?.busy_device_refs && health.total_devices === total ?
      [`${health.online_devices} / ${health.total_devices} 在线`, offline && `${offline} 台离线`, `${health.busy_devices} 台在用`].filter(Boolean).join(" · ")
      : total ? [`${total} 台`, offline && `${offline} 台离线`, total > offline && (idle ? `${idle} 台空闲` : "都在用")]
      .filter(Boolean).join(" · ") : "";
  }
  function renderQuestions(h) {
    const questions = h.questions || [];
    $("ask-sec").hidden = !questions.length;
    $("questions-count").textContent = questions.length > 1 ? String(questions.length) : "";
    polled("questions").innerHTML = questions.map(q => `<li data-question="${esc(q.id)}" class="q-row">
      <a class="q-text" href="${esc(HGTarget.url(q.url))}">${esc(q.text)}</a>
      <div class="q-meta"><span class="who">${avatar(q.actor_label || "agent")}${esc(q.actor_label || "agent")}</span><span class="q-task" title="${esc(q.research_title || q.research_id)}">${esc(q.research_title || q.research_id)}</span>${when(h.now, q.updated_at)}<a class="btn sm" href="${esc(HGTarget.url(q.url))}">回复</a></div>
    </li>`).join("");
  }
  // Comparisons nobody has judged yet: the agent's question, how many items, and a way to the block on the task page.
  function renderReviews(h) {
    const reviews = h.reviews || [];
    $("review-sec").hidden = !reviews.length;
    $("reviews-count").textContent = reviews.length > 1 ? String(reviews.length) : "";
    polled("reviews").innerHTML = reviews.map(r => `<li data-review="${esc(r.id)}" class="q-row">
      <a class="q-text" href="${esc(HGTarget.url(r.url))}"><b>${esc(r.title)}</b>${r.need ? `<span class="q-need">${esc(r.need)}</span>` : ""}</a>
      <div class="q-meta"><span class="who">${avatar(r.actor_label || "agent")}${esc(r.actor_label || "agent")}</span><span class="q-task" title="${esc(r.research_title || r.research_id)}">${esc(r.research_title || r.research_id)}</span>${when(h.now, r.updated_at)}<a class="btn sm" href="${esc(HGTarget.url(r.url))}">去评 · ${r.items} 个</a></div>
    </li>`).join("");
  }
  const DUTY = {answer_note: "回应留言", urgent_note: "看紧急留言", assigned_task: "接手新任务", research_reopened: "任务重开了", process_feedback: "处理反馈",
    unblock_job: "放行任务", reset_job: "收拾中断的运行", restore_device: "还原手机", post_status: "报状态", plan_directions: "写方向",
    conclude_direction: "给方向下结论", deliver: "交付"};
  function freshness(now, at) {
    if (!at) return {cls: "off", text: "从未签到"};
    const m = (now - at) / 60;
    return {cls: m < 30 ? "ok" : m < 240 ? "warn" : "off", text: m >= 1440 ? `${Math.floor(m / 1440)} 天没签到` : `${ago(now, at)}签到`};
  }
  // Who an agent is, from the note written when it was registered: its first clause, the rest on hover.
  const role = note => note ? `<p class="agent-role" title="${esc(note)}">${esc(note.split(/[；;。\n]/)[0])}</p>` : "";
  // Why an agent is folded away under 已归档.
  const ARCHIVED = {idle: "3 天没有活动", manual: "手动归档", disabled: "已停用", tour: "体验身份"};
  function renderAgents(h) {
    const agents = h.agents || [], folded = agents.filter(a => a.archived);
    const shown = agents.filter(a => !a.archived && (!a.checkin_at || h.now - a.checkin_at <= 3 * 86400));
    const inactive = agents.filter(a => !a.archived && !shown.includes(a));
    $("agents-count").textContent = shown.length ? String(shown.length) : "";
    const row = a => {
      const f = freshness(h.now, a.checkin_at);
      const owes = [...new Set(a.owes.map(k => DUTY[k] || "待办"))].map(t => `<span class="tag warn">${esc(t)}</span>`).join("");
      const mine = a.research.length ? `<span class="agent-tasks">负责 ${a.research.length} 个任务</span>` : "";
      return `<li data-agent="${esc(a.name)}" class="agent-row">${avatar(a.name)}<div class="agent-body">
        <div class="agent-head"><b class="agent-name" title="${esc(a.name)}">${esc(a.name)}</b><span class="fresh ${f.cls}" title="${esc(a.checkin_at ? full(a.checkin_at) : "")}"><i aria-hidden="true"></i>${esc(f.text)}</span></div>
        ${role(a.note)}${a.status ? `<p class="agent-status" title="${esc(a.status.text)}">${esc(a.status.text)}</p>` : `<p class="agent-status muted">没报过状态</p>`}
        ${owes || mine || a.archived ? `<div class="agent-foot">${a.archived ? `<span class="tag">${esc(ARCHIVED[a.archived] || a.archived)}</span>` : ""}${owes}${mine}</div>` : ""}</div></li>`;
    };
    // Agents with nothing going on for three days, archived by hand or disabled fold into one line; any activity brings
    // one back. The fold stays open or closed across the page's refreshes.
    const open = document.querySelector("#agents .agent-archived")?.open || false;
    polled("agents").innerHTML = shown.map(row).join("")
      + (inactive.length ? `<li class="agent-archived-row"><details class="inactive"${document.querySelector("#agents .inactive")?.open ? " open" : ""}>
        <summary>超过 3 天未签到 · ${inactive.length} 人</summary><ul class="agent-list">${inactive.map(row).join("")}</ul></details></li>` : "")
      + (!agents.length ? `<li class="empty-row">暂无成员</li>` : "")
      + (folded.length ? `<li class="agent-archived-row"><details class="agent-archived"${open ? " open" : ""}><summary>已归档 ${folded.length} 个</summary>
        <ul class="agent-list">${folded.map(row).join("")}</ul></details></li>` : "");
  }

  // 接入新 agent: one click makes a one-use invitation and shows the whole first prompt to paste into the agent;
  // unused invitations are listed with their expiry and can be revoked.
  async function invites() {
    const list = $("invite-list");
    try {
      const value = await api("/dash/api/agent-invites"), now = Date.now() / 1000, items = value.invites || [];
      $("invite-count").textContent = items.length ? String(items.length) : "";
      list.innerHTML = items.length ? items.sort((a, b) => b.created_at - a.created_at).map(i => `<li data-invite="${esc(i.id)}">
        <span class="mono">${esc(i.id)}</span><span class="muted">${esc(full(i.created_at))} 生成 · ${i.expires_at <= now ? `<b class="expired">已过期</b>` : `${esc(left(i.expires_at - now))}后过期`}${i.note ? " · " + esc(i.note) : ""}</span>
        <button class="btn sm" type="button" data-revoke="${esc(i.id)}">撤销</button></li>`).join("") : `<li class="empty-row">没有</li>`;
    } catch (e) { list.innerHTML = `<li class="empty-row">读不到：${esc(e.message)}</li>`; }
  }
  const left = s => s > 129600 ? `${Math.round(s / 86400)} 天` : s >= 3600 ? `${Math.round(s / 3600)} 小时` : `${Math.max(1, Math.round(s / 60))} 分钟`;
  async function makeInvite() {
    const b = $("invite-make"), m = $("invite-msg");
    if (!(await needSteer(makeInvite))) return;
    b.disabled = true; m.className = "msg"; m.textContent = "生成中…";
    try {
      const v = await api("/dash/api/agent-invites", {hours: 24});
      $("invite-prompt").textContent = v.prompt; $("invite-expires").textContent = `${left(v.expires_at - v.created_at)}内有效`;
      $("invite-copied").textContent = ""; $("invite-new").hidden = false; m.textContent = "";
      if (!$("dlg-invite").open) $("dlg-invite").showModal();
      invites();
    } catch (e) { m.className = "msg err"; m.textContent = "没有生成：" + e.message; }
    finally { b.disabled = false; }
  }
  $("invite-open").addEventListener("click", makeInvite);
  $("invite-make").addEventListener("click", makeInvite);
  $("invite-copy").addEventListener("click", async () => {
    const text = $("invite-prompt").textContent, out = $("invite-copied");
    try { await navigator.clipboard.writeText(text); out.textContent = "已复制"; }
    catch (_) {   // no clipboard (http, older browsers): select it for Ctrl/⌘+C
      const range = document.createRange(); range.selectNodeContents($("invite-prompt"));
      const sel = getSelection(); sel.removeAllRanges(); sel.addRange(range); out.textContent = "已选中，按 Ctrl/⌘+C 复制";
    }
  });
  $("invite-list").addEventListener("click", async ev => {
    const b = ev.target.closest("[data-revoke]"); if (!b) return;
    b.disabled = true; b.textContent = "撤销中…";
    try {
      const r = await HGTarget.fetch("/dash/api/agent-invites/" + encodeURIComponent(b.dataset.revoke), {method: "DELETE", credentials: "same-origin", headers: {"X-HG": "1"}});
      if (!r.ok) { let j = {}; try { j = await r.json(); } catch (_) {} throw new Error(j.error || `HTTP ${r.status}`); }
      await invites();
    } catch (e) { b.disabled = false; b.textContent = "撤销"; b.title = "没有撤销：" + e.message; $("invite-msg").className = "msg err"; $("invite-msg").textContent = "没有撤销：" + e.message; }
  });
  async function needSteer(onReady) {
    if (S.home && S.home.steer) return true;
    S.afterUnlock = onReady || null;
    $("unlock-msg").textContent = ""; $("steer-pw").value = ""; $("dlg-unlock").showModal(); $("steer-pw").focus(); return false;
  }
  $("f-unlock").addEventListener("submit", async ev => {
    ev.preventDefault();
    const button = $("unlock-submit-home");
    if (button.disabled) return;
    button.disabled = true; button.textContent = "解锁中…"; $("unlock-msg").textContent = "";
    try {
      await api("/dash/api/steer/unlock", {pw: $("steer-pw").value}); $("dlg-unlock").close(); await pollHome();
      const action = S.afterUnlock; S.afterUnlock = null; if (action) await action();
    } catch (e) { $("unlock-msg").textContent = e.message; $("steer-pw").select(); }
    finally { button.disabled = false; button.textContent = "解锁"; }
  });
  $("dlg-unlock").addEventListener("close", () => { $("steer-pw").value = ""; });
  $("steer-btn").addEventListener("click", async () => {
    if (!(S.home && S.home.steer)) return needSteer();
    const b = $("steer-btn"); b.disabled = true;
    try { await api("/dash/api/steer/lock", {}); await pollHome(); }
    catch (e) {   // said on the button itself, not only in its tooltip; it stays unlocked until a lock succeeds
      b.title = "上锁失败：" + e.message; b.querySelector(".steer-label").textContent = "上锁失败"; b.classList.add("failed");
      setTimeout(() => { b.classList.remove("failed"); if (S.home) renderSteerBtn(S.home); }, 4000);
    }
    finally { b.disabled = false; }
  });
  async function steerCall(url, body, msgEl) {
    if (!HGTarget.canWrite()) { $(msgEl).textContent = HGTarget.problem() || "此节点未提供目标约束协议，操作已禁用。"; return null; }
    if (!(await needSteer(() => steerCall(url, body, msgEl)))) return null;
    const m = $(msgEl); m.className = "msg"; m.innerHTML = `<span class="spin" aria-hidden="true"></span> 提交中…`;
    try { const r = await api(url, body); m.textContent = r.note || "已保存"; return r; }
    catch (e) { if (e.data && e.data.need_steer) { await pollHome(); needSteer(); } m.className = "msg err"; m.textContent = e.message; return null; }
  }
  function openResearch() {
    const slots = (S.home && S.home.slots || []).filter(s => s && s.online);
    const keep = $("research-device").value;
    $("research-device").innerHTML = `<option value="">不限设备</option>` + slots.map(s => `<option value="${esc(s.serial)}">${esc(model(s))}${s.busy ? "（在用）" : ""}</option>`).join("");
    if (keep && slots.some(s => s.serial === keep)) $("research-device").value = keep;
    // 接续自: any task on this node, most recently active first.
    const follows = $("research-follows"), was = follows.value;
    api("/dash/api/tasks?all=1").then(v => {
      follows.innerHTML = `<option value="">不接续</option>` + v.items.map(t => `<option value="${esc(t.id)}">${esc(t.title || t.id)}</option>`).join("");
      if (v.items.some(t => t.id === was)) follows.value = was;
    }, () => {});
    if (!S.researchDraft) S.researchDraft = {id: crypto.randomUUID(), operationId: crypto.randomUUID()};
    $("research-msg").textContent = ""; $("research-msg").className = "msg";
    if (!$("dlg-research").open) $("dlg-research").showModal();
    $("research-objective").focus();
  }
  async function newResearch() {
    if (await needSteer(openResearch)) openResearch();
  }
  $("new-btn").addEventListener("click", newResearch);
  $("research-form").addEventListener("submit", async ev => {
    ev.preventDefault();
    if (S.busy) return;
    const objective = $("research-objective").value.trim(), draft = S.researchDraft;
    if (!objective) { $("research-msg").className = "msg err"; $("research-msg").textContent = "先写一句话目标"; $("research-objective").focus(); return; }
    if (!draft) return;
    const game = $("research-game").value, device = $("research-device").value;
    const data = {title: objective.split("\n", 1)[0].slice(0, 240), objective,
      game: game ? {game_id: game, game_version: null} : null, device_requirements: device ? [device] : [], follows: $("research-follows").value || null};
    S.busy = true; $("research-submit").disabled = true; $("research-submit").textContent = "创建中…";
    try {
      const r = await steerCall(`/dash/api/research-state/research/${encodeURIComponent(draft.id)}`, {
        schema: "phonefarm/research-write@1", operation_id: draft.operationId, base_revision: null,
        data, actor_label: null, reason: null}, "research-msg");
      if (!r) return;
      if (r.object?.id !== draft.id) { $("research-msg").className = "msg err"; $("research-msg").textContent = "回执不属于此任务，请核对后再继续"; return; }
      S.researchDraft = null;
      $("dlg-research").close(); location.href = HGTarget.url(`/dash/research?kind=research&id=${encodeURIComponent(draft.id)}`);
    } finally { S.busy = false; $("research-submit").disabled = !HGTarget.canWrite(); $("research-submit").textContent = "创建任务"; }
  });
  // 中文输入法选词时的回车不提交；Ctrl/⌘ + 回车提交目标
  $("research-objective").addEventListener("keydown", ev => {
    if (ev.isComposing || ev.keyCode === 229) return;
    if (ev.key === "Enter" && (ev.metaKey || ev.ctrlKey)) { ev.preventDefault(); $("research-form").requestSubmit(); }
  });
  document.querySelectorAll("dialog [data-close]").forEach(b => b.addEventListener("click", () => b.closest("dialog").close()));
  document.addEventListener("click", ev => {
    if (ev.target.closest("[data-new]")) newResearch();
    if (ev.target.closest("[data-retry]")) pollHome();
  });
  document.addEventListener("hgamey-target-change", () => { const button = $("research-submit"); if (button && !S.busy) button.disabled = !HGTarget.canWrite(); });
  function every(ms, fn) {
    let timer = null, running = false;
    const schedule = () => {
      clearTimeout(timer);
      timer = setTimeout(tick, ms);
    };
    const tick = async () => {
      clearTimeout(timer);
      timer = null;
      if (document.hidden) { schedule(); return; }
      if (running) return;
      running = true;
      try { await fn(); }
      finally { running = false; schedule(); }
    };
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) {
        pollSummary();
        if (!running) tick();
      }
    });
    window.addEventListener("pagehide", () => { clearTimeout(timer); timer = null; });
    return tick;
  }
  every(15000, pollHome)();
})();
