(() => {
  'use strict';
  try {
    if (localStorage.getItem('hgamey-tech') === '1') {
      document.getElementById('m-engineering').open = true;
      document.getElementById('m-versions').checked = true;
    }
  } catch (_) { /* The disclosure still works without storage. */ }
  const $ = id => document.getElementById(id);
  const root = document.documentElement;
  const refresh = $("m-refresh"), stamp = $("m-live-stamp");

  async function loadLiveTruth(force = false) {
    refresh.disabled = true;
    refresh.setAttribute("aria-busy", "true");
    try {
      const response = await readDisplay("/dash/api/summary" + (force ? "?refresh=1" : ""), {
        credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(15000)
      });
      if (response.status === 401) {
        location.href = "/dash/login?next=" + encodeURIComponent(location.pathname + location.search);
        return;
      }
      if (!response.ok) throw new Error(response.status);
      const {redteam: rt, fleet_health: fleet, generated_at} = await response.json();
      const metrics = [rt.approved, rt.vetoed, rt.pending_redteam, rt.pending_vlm,
        rt.approved_frames, rt.pending_compact, rt.pending_raw, fleet.online_devices,
        fleet.total_devices, fleet.busy_devices, generated_at];
      if (!metrics.every(Number.isFinite) || !Array.isArray(fleet.alerts)) throw new Error("缺少汇总数据");
      const paint = (id, value, unit, sub) => {
        const label = document.createElement("small");
        label.textContent = " " + unit;
        $("m-kpi-" + id).replaceChildren(String(value), label);
        $("m-kpi-" + id + "-sub").textContent = sub;
      };
      paint("approved", rt.approved, "套", "三签通过 · " + rt.approved_frames.toLocaleString("zh-CN") + " 帧");
      paint("vetoed", rt.vetoed_active ?? rt.vetoed, "套", "待复核 · 暂停交付");
      paint("pending", rt.pending_redteam + rt.pending_vlm, "套",
        "精简 " + rt.pending_compact + " · 原始 " + rt.pending_raw + (rt.pending_vlm ? " · 视觉复核 " + rt.pending_vlm : ""));
      paint("fleet", fleet.online_devices + " / " + fleet.total_devices, "在线",
        "在用 " + fleet.busy_devices + " 台 · " + fleet.alerts.length + " 条告警");
      stamp.textContent = "更新于 " + new Date(generated_at * 1000).toLocaleTimeString("zh-CN", {hour12: false});
      stamp.dataset.state = "ok";
    } catch {
      stamp.textContent = stamp.dataset.state ? "刷新失败 · 保留上次读数" : "读取失败 · 请重试";
      if (stamp.dataset.state) stamp.dataset.state = "stale";
      else for (const item of document.querySelectorAll(".m-kpi > :last-child")) item.textContent = "数据暂不可用";
    } finally {
      refresh.disabled = false;
      refresh.setAttribute("aria-busy", "false");
    }
  }
  refresh.addEventListener("click", () => loadLiveTruth(true));
  loadLiveTruth();

  const scheme = matchMedia("(prefers-color-scheme: dark)");
  const dark = () => root.dataset.theme ? root.dataset.theme === "dark" : scheme.matches;
  const theme = $("m-theme");
  const syncTheme = () => theme.setAttribute("aria-pressed", String(dark()));
  theme.onclick = () => {
    root.dataset.theme = dark() ? "light" : "dark";
    syncTheme();
  };
  scheme.addEventListener("change", syncTheme);
  syncTheme();
  $("m-present").onclick = () => {
    $("m-present").setAttribute("aria-pressed", String(root.classList.toggle("project")));
  };

  const bar = document.querySelector(".m-topbar");
  const links = [...bar.querySelectorAll(".m-nav-links a")];
  function highlightSection() {
    const visible = links.filter(link => !link.hidden);
    const y = bar.offsetHeight + 42;
    let current = visible[0];
    for (const link of visible) {
      if ($(link.hash.slice(1)).getBoundingClientRect().top <= y) current = link;
    }
    if (innerHeight + scrollY >= root.scrollHeight - 2) current = visible[visible.length - 1];
    if (current.hasAttribute("aria-current")) return;
    for (const link of links) link.removeAttribute("aria-current");
    current.setAttribute("aria-current", "location");
  }
  new ResizeObserver(() => {
    root.style.setProperty("--bar", bar.offsetHeight + "px");
    highlightSection();
  }).observe(bar);
  addEventListener("scroll", highlightSection, {passive: true});

  const search = $("m-defect-search"), rows = [...$("m-defect-table").tBodies[0].rows];
  const stages = [...document.querySelectorAll(".m-stage")];
  const clear = $("m-clear");
  let category = "";
  function filter(tag = category) {
    category = tag;
    const q = search.value.trim().toLowerCase();
    $('m-defect-table').classList.toggle('show-versions', !!q && rows.some(row => row.cells[2].textContent.toLowerCase().includes(q)));
    let count = 0;
    for (const row of rows) {
      row.hidden = !!((tag && !row.dataset.tags.split(" ").includes(tag)) ||
        (q && !(row.textContent + " " + row.dataset.tags).toLowerCase().includes(q)));
      if (!row.hidden) count++;
    }
    for (const button of [...stages, ...$("m-tags").children]) {
      button.setAttribute("aria-pressed", String(button.dataset.layer === tag));
    }
    clear.hidden = !tag;
    clear.textContent = "清除「" + tag + "」 ×";
    $("m-count").textContent = "显示 " + count + " / " + rows.length + " 项";
    $("m-empty").hidden = count > 0;
    $("m-defect-table").hidden = count === 0;
    highlightSection();
  }
  for (const stage of stages) {
    stage.onclick = () => {
      search.value = "";
      filter(stage.dataset.layer);
      $("sec-trace").focus({preventScroll: true});
      $("sec-trace").scrollIntoView();
    };
  }
  for (const tag of ["", ...stages.map(stage => stage.dataset.layer), "阴影渲染", "深度几何", "查重空间"]) {
    const button = document.createElement("button");
    button.textContent = tag || "全部";
    button.dataset.layer = tag;
    button.onclick = () => filter(tag);
    $("m-tags").append(button);
  }
  search.oninput = () => filter();
  clear.onclick = () => { filter(""); $("m-tags").firstChild.focus({preventScroll: true}); };
  $("m-reset").onclick = () => { search.value = ""; filter(""); search.focus(); };
  filter();

  for (const btn of document.querySelectorAll("[data-copy-target]")) {
    const label = btn.textContent;
    let timer;
    btn.setAttribute("aria-live", "polite");
    btn.onclick = async () => {
      const target = $(btn.dataset.copyTarget);
      clearTimeout(timer);
      try {
        await navigator.clipboard.writeText(target.textContent);
        btn.textContent = "✓ 已复制";
        btn.classList.add("copied");
      } catch {
        // HTTP 入口可能没有 Clipboard API，保留选区供手动复制。
        const range = document.createRange();
        range.selectNodeContents(target);
        getSelection().removeAllRanges();
        getSelection().addRange(range);
        btn.textContent = "已选中，请手动复制";
      }
      timer = setTimeout(() => { btn.textContent = label; btn.classList.remove("copied"); }, 2200);
    };
  }

  // 打印时保留完整基线与缺陷表，离开打印预览后恢复演示位置与选择。
  let folded;
  addEventListener("beforeprint", () => {
    folded = [...document.querySelectorAll("details:not([open])")];
    folded.forEach(detail => { detail.open = true; });
  });
  addEventListener("afterprint", () => folded?.forEach(detail => { detail.open = false; }));

  const GALLERY_ITEMS = [
    ["08-RedTeam-Audit-20261224/08_hm71_shadow_csm_4way_2x.png", "鸿蒙 7.1 阴影 · 比较红框中悬崖边的阶梯"],
    ["08-RedTeam-Audit-20261224/12_hm71_chinju_csm4_shadow_2x.png", "镇守之森 · 对比同一片叶子边缘的清晰度"],
    ["08-RedTeam-Audit-20261224/05_rgb_plus_sidecar_panel.jpg", "本色与材质编号分开看，检查暗部黑块"],
    ["08-RedTeam-Audit-20261224/07_combat_after_56ba711_clean.jpg", "修复后 · 检查角色转身时轮廓有无残影"],
    ["08-RedTeam-Audit-20261224/11_hm71_chinju_csm4_rgb_revz.png", "反向深度 · 看角色与远处树木的明暗差异"],
    ["08-RedTeam-Audit-20261224/14_roco_1x_nomsaa_v2_contact.jpg", "洛克王国 · 看窗沿和桌腿有无棋盘格重影"],
  ];
  const gallery = $("m-gallery"), lb = $("m-lb"), image = new Image();
  image.id = "m-lb-img";
  $("m-lb-stage").append(image);
  const stage = $("m-lb-stage"), zoom = $("m-zoom"), loading = $("m-loading");
  let selected;
  function setPixels(pixels) {
    zoom.textContent = pixels ? "适应屏幕" : "1:1 原像素";
    image.style.width = pixels ? image.naturalWidth / devicePixelRatio + "px" : "";
    stage.classList.toggle("pixels", pixels);
    stage.scrollTo((stage.scrollWidth - stage.clientWidth) / 2, (stage.scrollHeight - stage.clientHeight) / 2);
  }
  function shots() { return [...gallery.querySelectorAll("button:not([hidden])")]; }
  function updateIndex() {
    const items = shots();
    $("m-index").textContent = (items.indexOf(selected) + 1) + " / " + items.length;
    $("m-prev").disabled = $("m-next").disabled = items.length < 2;
  }
  function show(button) {
    selected = button;
    updateIndex();
    const caption = button.textContent;
    $("m-lb-cap").textContent = caption;
    loading.textContent = "正在加载原图…";
    image.hidden = zoom.disabled = true;
    setPixels(false);
    image.alt = caption;
    image.src = button.dataset.full;
    if (!lb.open) lb.showModal();
    lb.classList.add("open");
  }
  function step(direction) {
    const items = shots();
    if (items.length > 1) show(items[(items.indexOf(selected) + direction + items.length) % items.length]);
  }
  image.onload = () => {
    image.hidden = zoom.disabled = false;
    loading.textContent = "";
  };
  image.onerror = () => { loading.textContent = "原图加载失败，请重新打开。"; };
  zoom.onclick = () => setPixels(!stage.classList.contains("pixels"));
  $("m-prev").onclick = () => step(-1);
  $("m-next").onclick = () => step(1);
  $("m-lb-close").onclick = () => lb.close();
  lb.onclick = e => { if (e.target === lb || e.target === stage) lb.close(); };
  lb.onclose = () => {
    lb.classList.remove("open");
    image.removeAttribute("src");
  };
  lb.onkeydown = e => {
    if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
      e.preventDefault();
      step(e.key === "ArrowLeft" ? -1 : 1);
    }
  };
  for (const [rel, caption] of GALLERY_ITEMS) {
    const button = document.createElement("button"), thumb = new Image();
    button.className = "m-shot";
    button.hidden = true;
    button.dataset.full = "/dash/meeting/" + rel;
    if (rel.includes('08_hm71_shadow')) {
      const comparison = document.createElement('span');
      comparison.className = 'm-compare';
      comparison.append(thumb);
      button.append(comparison, caption);
    } else button.append(thumb, caption);
    gallery.append(button);
    thumb.alt = "";
    thumb.decoding = "async";
    thumb.onload = () => {
      button.hidden = $("m-gallery-card").hidden = links[links.length - 1].hidden = false;
      if (lb.open) updateIndex();
      highlightSection();
    };
    thumb.onerror = () => button.remove();
    thumb.src = button.dataset.full + "?thumb=1";
    button.onclick = () => show(button);
  }
})();
