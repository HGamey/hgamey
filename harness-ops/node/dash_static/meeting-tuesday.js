// 周二需求方复盘页：直读 /dash/api/summary 实时库真值 + 10 行缺陷检索 + 轻量化缩略图 (?thumb=1) 预览与 1:1 原图灯箱
(function () {
  "use strict";
  const $ = id => document.getElementById(id);

  async function loadLiveTruth() {
    try {
      const resp = await fetch("/dash/api/summary", {credentials: "same-origin", cache: "no-store"});
      if (resp.status === 401) {
        location.href = "/dash/login?next=" + encodeURIComponent(location.pathname + location.search);
        return;
      }
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const s = await resp.json();
      const rt = s.redteam || {};
      const fh = s.fleet_health || {};
      const approved = rt.approved ?? 0;
      const vetoed = rt.vetoed ?? 0;
      const pending = rt.pending_redteam ?? 0;
      const frames = rt.approved_frames ? rt.approved_frames.toLocaleString("zh-CN") + " 帧" : "";

      if ($("m-kpi-approved")) $("m-kpi-approved").textContent = `${approved} 套`;
      if ($("m-kpi-approved-sub")) {
        $("m-kpi-approved-sub").textContent =
          `直读中控实时签审库（含核心训练与样本桶${frames ? "，合计 " + frames : ""}）`;
      }
      if ($("m-kpi-vetoed")) $("m-kpi-vetoed").textContent = `${vetoed} 套已硬锁`;
      if ($("m-kpi-vetoed-sub")) {
        $("m-kpi-vetoed-sub").textContent =
          `HTTP 409 禁推交付机 · 另有 ${pending} 套待审（精简 ${rt.pending_compact ?? 0} / 原始 ${rt.pending_raw ?? 0}）`;
      }
      if ($("m-kpi-fleet")) {
        $("m-kpi-fleet").textContent = `${fh.online_devices ?? 0} / ${fh.total_devices ?? 0} 在线`;
      }
      if ($("m-kpi-fleet-sub")) {
        const retiredN = (fh.retired_nodes_count ?? 0) + (fh.retired_devices_count ?? 0);
        const alertsN = (fh.alerts || []).length;
        $("m-kpi-fleet-sub").textContent =
          (alertsN ? `${alertsN} 条活跃告警` : "活跃机群正常") + (retiredN ? ` · 已分离 ${retiredN} 项退役资产` : "");
      }
      if ($("m-live-stamp")) {
        const dt = s.generated_at ? new Date(s.generated_at * 1000).toLocaleString("zh-CN", {hour12: false}) : "刚刚";
        $("m-live-stamp").textContent = `实时库真值同步于 ${dt}（零漂移）`;
      }
    } catch (_) {
      if ($("m-live-stamp")) $("m-live-stamp").textContent = "无法读取实时库（请确认已登录看板）";
    }
  }

  // 10-row defect traceability search filter
  const searchInput = $("m-defect-search");
  if (searchInput) {
    searchInput.addEventListener("input", () => {
      const q = searchInput.value.trim().toLowerCase();
      for (const tr of document.querySelectorAll("#m-defect-table tbody tr")) {
        tr.hidden = !!q && !tr.textContent.toLowerCase().includes(q);
      }
    });
  }

  // Copy CLI commands helper
  for (const btn of document.querySelectorAll("[data-copy-target]")) {
    btn.addEventListener("click", async () => {
      const target = $(btn.dataset.copyTarget);
      if (!target) return;
      try {
        await navigator.clipboard.writeText(target.textContent);
        btn.textContent = "已复制";
        setTimeout(() => { btn.textContent = "复制命令"; }, 1800);
      } catch (_) {
        btn.textContent = "请手动选择复制";
      }
    });
  }

  // Optional visual evidence gallery: loads lightweight ?thumb=1 JPEG previews, opens 1:1 original in lightbox.
  // Do NOT set loading="lazy" while #m-gallery-card starts hidden (HTML spec defers lazy loads inside display:none).
  const GALLERY_ITEMS = [
    ["08-RedTeam-Audit-20261224/08_hm71_shadow_csm_4way_2x.png", "HM 7.1 CSM 4× 阴影清晰度修复前后对照"],
    ["08-RedTeam-Audit-20261224/12_hm71_chinju_csm4_shadow_2x.png", "镇守之森原场景 CSM 4× 实拍对比（+140% 边缘梯度）"],
    ["08-RedTeam-Audit-20261224/05_rgb_plus_sidecar_panel.jpg", "PNG Alpha 剥离为无损灰度 Sidecar：黑块彻底清零"],
    ["08-RedTeam-Audit-20261224/07_combat_after_56ba711_clean.jpg", "Vulkan 时序截断根治战斗特效边缘虚影（修复后）"],
    ["08-RedTeam-Audit-20261224/11_hm71_chinju_csm4_rgb_revz.png", "统一 Reverse-Z 深度与纯 RGB 交付通道实拍"],
    ["08-RedTeam-Audit-20261224/14_roco_1x_nomsaa_v2_contact.jpg", "洛克 1× 无 MSAA 纯净样板（零棋盘格/零贴墙）"],
  ];
  const galleryBox = $("m-gallery");
  const galleryCard = $("m-gallery-card");
  const lb = $("m-lb"), lbImg = $("m-lb-img"), lbCap = $("m-lb-cap");
  if (galleryBox && galleryCard) {
    for (const [rel, caption] of GALLERY_ITEMS) {
      const fig = document.createElement("figure");
      fig.className = "m-shot";
      const img = document.createElement("img");
      img.decoding = "async";
      img.alt = caption;
      img.dataset.full = `/dash/meeting/${rel}`;
      img.addEventListener("load", () => {
        galleryCard.hidden = false;
      });
      img.addEventListener("error", () => { fig.remove(); });
      img.src = `/dash/meeting/${rel}?thumb=1`;
      const cap = document.createElement("figcaption");
      cap.textContent = caption;
      fig.append(img, cap);
      fig.addEventListener("click", () => {
        if (!lb || !lbImg) return;
        lbImg.src = img.dataset.full;
        lbImg.alt = caption;
        if (lbCap) lbCap.textContent = caption + "（1:1 原图）";
        lb.classList.add("open");
      });
      galleryBox.append(fig);
    }
  }
  if ($("m-lb-close") && lb) {
    $("m-lb-close").addEventListener("click", () => lb.classList.remove("open"));
    lb.addEventListener("click", e => { if (e.target === lb || e.target === $("m-lb-stage")) lb.classList.remove("open"); });
    document.addEventListener("keydown", e => { if (e.key === "Escape" && lb.classList.contains("open")) lb.classList.remove("open"); });
  }

  loadLiveTruth();
})();
