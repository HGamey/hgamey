// The command landing and the guided tour share one read-only snapshot per refresh.
// The historical task map has its own route and never loads on either landing.
const Q = new URLSearchParams(location.search);
const $ = id => document.getElementById(id);
let command = location.pathname.replace(/\/$/,'') === '/dash/command';
const fmt = n => Number(n).toLocaleString('zh-CN');
const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'})[c]);
const {standard:names,keys} = HGCatalog;
const STEPS = ['交付总览','采集设备','通道覆盖','门禁复核'];
let current = -1, snapshot, activeChannel = 0, loading = false, auto = 0;
function mode() {
  document.title = (command ? '指挥中心' : '交付演示') + ' · HGamey';
  $('switch').textContent = command ? '演示模式' : '指挥中心';
  $('switch').href = command ? '/dash/showcase' : '/dash/command';
  document.body.classList.toggle('command',command);
  [...$('dots').children].forEach((li,i) => li.firstChild.textContent = command ? STEPS[i] : '');
}
$('switch').onclick = e => {
  if (e.metaKey || e.ctrlKey || e.altKey || e.shiftKey) return;
  e.preventDefault();
  stopAuto();
  history.pushState(null,'',$('switch').pathname + location.search + location.hash);
  command = !command;
  mode();
  render();
  if (!command && !document.fullscreenElement) document.documentElement.requestFullscreen?.().catch(() => {});
  if (command && document.fullscreenElement) document.exitFullscreen().catch(() => {});
};
addEventListener('popstate', () => {
  stopAuto();
  command = location.pathname.replace(/\/$/,'') === '/dash/command';
  mode();
  go(Number(location.hash.slice(1) || 1) - 1);
  render();
});
async function read(path) {
  const res = await readDisplay('/dash/api/' + path,{cache:path.includes('/sources/') || path.startsWith('datasets/') ? 'default' : 'no-store',credentials:'same-origin',signal:AbortSignal.timeout(20000)});
  if (res.status === 401) {
    location.href = '/dash/login?next=' + encodeURIComponent(location.pathname + location.search + location.hash);
    throw new Error('请重新登录');
  }
  if (!res.ok) throw new Error('服务暂时不可用');
  return res.json();
}
async function load() {
  if (loading || document.hidden) return;
  loading = true;
  try {
    const [summary, tree, skills, phones] = await Promise.all(['summary','datasets/tree','skills-gates','phones'].map(read));
    const {redteam, fleet_health:f, generated_at} = summary;
    const rt = {...redteam,vetoed:redteam.vetoed_active ?? redteam.vetoed};
    if (![rt.approved,rt.approved_frames,rt.vetoed,rt.pending_vlm,rt.pending_redteam,f.online_devices,f.total_devices,
      f.busy_devices,generated_at].every(Number.isFinite)) throw new Error('汇总尚未完成');
    const assets = HGCatalog.approved(tree);
    const coverage = keys.map(key => assets.filter(d => d.standard_channels?.[key]?.all_frames).length);
    const gates = skills.gates;
    const time = new Date(generated_at * 1000).toLocaleTimeString('zh-CN',{hour12:false});
    snapshot = {rt, f, time, phones:phones.items.filter(p => !p.retired), coverage, assets, gates,
      rules:skills.gates.length, matched:assets.length === rt.approved, channels:tree.standard_channels};
    $('src').textContent = '更新于 ' + time;
    $('empty').hidden = true;
    render();
    window.__ready = true;
  } catch (error) {
    if (snapshot) $('src').textContent = '更新中断 · 保留 ' + snapshot.time;
    else {
      $('load-state').textContent = '暂时无法读取完整实盘';
      $('retry').hidden = false;
    }
  } finally { loading = false; }
}
$('retry').onclick = load;
setInterval(load,30000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });

// Resolve one approved preview index, never fill a missing plane from another frame or set.
let selectedPreview;
async function preview(assets) {
  const available = (await read('datasets/samples')).items || {};
  const ranked = assets.filter(a => available[a.result_id]?.some(s => s.original))
    .sort((a,b) => count(b) - count(a));
  function count(a) { return keys.filter(k => a.standard_channels?.[k]?.all_frames).length; }
  const asset = ranked[0] || assets.find(a => available[a.result_id]?.length);
  if (!asset) return;
  const value = await read('results/' + encodeURIComponent(asset.result_id));
  const current = new Map((value.current?.sources || []).map(s => [s.name,s.url]));
  const sources = value.manifest.sources || [];
  const index = sources.find(s => s.kind === 'job_output' && s.path?.split('/').pop() === 'previews.json');
  const url = index && current.get(index.name);
  const entries = url && /^\/(?:jobs\/[a-f0-9]+\/out\?|results\/[^/]+\/sources\/[^/]+$)/.test(url) ?
    HGCatalog.indexEntries(index,await read(url.slice(1))) :
    sources.filter(s => current.get(s.name)).map(s => ({
      path:s.path || s.filename || s.name,
      url:s.kind === 'job_output' ? HGCatalog.outputUrl(s.job_id,s.path) :
        s.kind === 'attachment' ? '/research-attachments/' + encodeURIComponent(s.attachment_id) : null
    }));
  const shots = HGCatalog.shots(entries,[],false);
  if (!shots) return;
  const frame = shots.frames.find(f => f.key === available[asset.result_id]?.[0]?.original?.frame) || shots.frames[0], images = new Map();
  for (const key of keys) {
    for (const {tier} of shots.tiers) {
      const picture = frame.pictures.get(`${tier}|${key}|whole`) || frame.pictures.get(`${tier}|${key}|original`);
      const thumb = picture?.url && HGCatalog.thumbnail('/dash/api' + picture.url);
      if (thumb) { images.set(key,thumb); break; }
    }
  }
  return {images,asset};
}
function mountPreview(d) {
  if (!d.assets.length) return;
  const signature = JSON.stringify(d.assets.map(a => [a.result_id,a.version]));
  if (selectedPreview?.signature !== signature) {
    const pending = preview(d.assets).catch(() => {
      if (selectedPreview?.signature === signature) selectedPreview = null;
    });
    selectedPreview = {signature,pending};
  }
  const stack = document.querySelector('.stack');
  selectedPreview.pending.then(result => {
    if (!result || !stack.isConnected) return;
    for (const [key,url] of result.images) {
      const plane = stack.querySelector(`[data-plane="${keys.indexOf(key)}"]`);
      const img = new Image();
      img.alt = names[key];
      img.decoding = 'async';
      img.onload = () => {
        if (!plane.isConnected) return;
        plane.replaceChildren(img);
        plane.dataset.source = result.asset.game_name + ' · ' + HGCatalog.branchName(result.asset);
        if (keys[activeChannel] === key) highlight(activeChannel);
      };
      img.src = url;
    }
  });
}
function sheet(key,i) {
  const cells = snapshot.assets.map(d => d.standard_channels?.[key]?.all_frames ? '<i class="present"></i>' : '<i></i>');
  return `<div class="plane" data-plane="${i}" style="--i:${i}"><div class="coverage-cells">${cells.join('')}</div></div>`;
}
function layers(d) {
  const buttons = keys.map((key,i) => '<button type="button" data-channel="' + i + '"><span>' + names[key] +
    '</span><b>' + d.coverage[i] + ' / ' + d.assets.length + '</b></button>').join('');
  return '<div class="layers"><div class="stack-space" aria-hidden="true"><div class="stack">' +
    keys.map(sheet).join('') + '</div></div><div class="checks"><h2>全帧覆盖 / 已三签</h2>' + buttons +
    '</div></div><p class="caption" id="channel-note" aria-live="polite"></p>';
}
function highlight(i) {
  activeChannel = i;
  for (const b of document.querySelectorAll('[data-channel]')) b.setAttribute('aria-pressed',String(+b.dataset.channel === i));
  for (const p of document.querySelectorAll('[data-plane]')) p.classList.toggle('selected',+p.dataset.plane === i);
  const channel = snapshot.channels.find(c => c.channel === keys[i]);
  const description = keys[i] === 'motion_vectors' ? '记录像素位移，异环用 B 标识动体' : channel?.note_zh;
  const source = document.querySelector('.plane.selected').dataset.source;
  $('channel-note').textContent = names[keys[i]] + ' · ' + (description || '') +
    (source ? ' · ' + source + ' 同帧缩略图' : ' · 清单示意，每格一套');
}
$('stage').onclick = e => {
  const b = e.target.closest('[data-channel]');
  if (b) highlight(+b.dataset.channel);
};
function devices(d) {
  const refs = new Set(d.f.busy_device_refs);
  const busy = p => refs.has(p.ref) || refs.has(p.node_id + '/' + p.serial);
  const shown = d.phones.slice().sort((a,b) => Number(busy(b))-Number(busy(a)) || Number(b.connected)-Number(a.connected)).slice(0,5);
  if (!shown.length) return '<p>尚无设备登记</p>';
  const cards = shown.map((p,i) => {
    const state = p.observation?.state === 'unauthorized' ? '设备待授权' : !p.connected ? '离线' :
      p.stale ? '读数过期' : busy(p) ? '在用' : HGPhoneState.unregistered(p) ? '在线 · 未登记' : p.idle ? '空闲' : '在线';
    const model = HGPhoneState.name(p);
    return '<div class="handset' + (p.connected && !p.stale ? ' online' : '') + '" style="--pos:' + (i-(shown.length-1)/2) +
      '"><i></i><b>' + esc(model) + '</b><small>' + esc([HGPhoneState.os(p.os),p.node_name].filter(Boolean).join(' · ')) + '</small><strong>' + state + '</strong></div>';
  }).join('');
  return '<div class="device-space">' + cards + '</div><p class="caption">设备快照 · 显示 ' + shown.length + ' 台</p>';
}
function gates(d) {
  const items = d.gates.map(g => {
    const labels = {SPATIAL_FENCE:'空间围栏',CHANNEL_BASELINE:'8通道标注',REDTEAM_SIGNOFF_HARD_LOCK:'三签锁'};
    const s = g.stats;
    const percent = s?.evaluated && s.pass_rate != null ? (s.pass_pct ?? s.pass * 100 / s.evaluated).toFixed(1) : null;
    const hard = Object.hasOwn(labels, g.id);
    const stats = hard ? '硬门禁 · 强制启用' : percent ? `${s.pass}/${s.evaluated} · ${percent}%` : s?.skip ? `跳过 ${s.skip} 次` : '待评估';
    return '<div class="check-rule"><small>' + esc(labels[g.id] || g.id) + '</small><b>' + esc(g.name_zh.replace(/^#\d+\s*/,'')) + '</b>' +
      '<span>' + esc(stats) + '</span>' + (hard ? '' : '<i style="--rate:' + (percent || 0) + '%"></i>') + '</div>';
  }).join('');
  return '<div class="rule-wall">' + items + '</div><p class="caption">历史通过次数 / 已评估次数 · 跳过项不计入分母</p>';
}
// A missing-channel note can describe a defect. Only an explicit verdict is evidence of compliance.
function contractSummary(assets) {
  const byProfile = new Map();
  let met = 0, evaluated = 0, missingNotes = 0;
  for (const asset of assets) {
    const rule = asset.channel_contract;
    if (typeof rule?.met !== 'boolean') continue;
    evaluated++;
    if (rule.met) met++;
    if (rule.missing_notes_complete === false) missingNotes++;
    if (rule.profile_zh) {
      const counts = byProfile.get(rule.profile_zh) || {met:0,total:0};
      counts.total++;
      if (rule.met) counts.met++;
      byProfile.set(rule.profile_zh,counts);
    }
  }
  const unknown = assets.length - evaluated;
  if (!evaluated) return {
    title:assets.length + ' 套通道清单',
    lead:'按管线核对通道。前向渲染和纯三维采集的输出可能不同。',
  };
  const parts = [...byProfile].map(([profile,n]) => profile + ' ' + n.met + '/' + n.total + ' 套达标');
  if (missingNotes) parts.push(missingNotes + ' 套未记录缺失原因');
  if (unknown) parts.push('另有 ' + unknown + ' 套待核');
  return {
    title:met + ' / ' + evaluated + ' 套达标',
    lead:parts.join('\n') || '按对应管线的必需通道逐帧核对。',
  };
}
function chapter(i,d) {
  const {rt,f,assets,coverage} = d;
  const pending = rt.pending_vlm + rt.pending_redteam;
  return [
    {title:fmt(rt.approved) + ' 套已三签',lead:'文件摘要与签审记录不一致时，平台暂停交付。',
      facts:[[fmt(rt.approved_frames),'帧','已签审画面','teal'],[rt.vetoed,'套','异常待复核','gold'],[pending,'套','等待签审'],[f.online_devices,'台','在线设备']],
      to:'/dash/datasets',action:'查看交付资产', scene:layers},
    {title:f.online_devices + ' 台手机在线',lead:'按设备和图形接口选择采集方案。人工游玩时，交接后只采集画面。',
      facts:[[f.total_devices,'台','采样设备'],[f.busy_devices,'台','正在使用','teal']],
      to:'/dash/fleet',action:'查看设备结构图',scene:devices},
    {...contractSummary(assets),
      facts:[[assets.length,'套','核心通道核对范围'],[coverage.filter(n => n > 0).length,'类','已覆盖通道','teal']],
      to:'/dash/datasets',action:'逐套看原图',scene:layers},
    {title:d.rules + ' 道校验',lead:'采集端优先修复。异常帧保留并打标，签审未通过的整组数据暂停交付。',
      facts:[[d.gates.filter(g => g.category === 'redteam').length,'项','红队检查','teal'],[rt.vetoed,'套','带问题标签','gold']],
      to:'/dash/skills#rules',action:'查看规则与证据',scene:gates},
  ][i];
}
function render() {
  if (current < 0 || !snapshot) return;
  const s = chapter(current,snapshot);
  $('kicker').textContent = (command ? '指挥中心' : '交付评审') + ' / ' + STEPS[current];
  $('title').textContent = s.title;
  $('lead').textContent = !snapshot.matched && s.scene === layers ? '汇总与通道清单更新时点不同，覆盖数以当前清单为准。' : s.lead;
  $('facts').innerHTML = s.facts.map(([n,unit,what,tone]) => '<div class="' + (tone || '') + '"><dt>' + esc(n) +
    '<small>' + unit + '</small></dt><dd>' + what + '</dd></div>').join('');
  $('drill').textContent = s.action + ' →';
  $('drill').href = s.to;
  const focus = document.activeElement?.dataset.channel;
  $('stage').innerHTML = s.scene(snapshot);
  $('stage').dataset.scene = current;
  if (s.scene === layers) {
    highlight(activeChannel);
    mountPreview(snapshot);
    if (focus != null) $('stage').querySelector('[data-channel="' + focus + '"]')?.focus({preventScroll:true});
  }
}
const dotsBox = $('dots');
STEPS.forEach((title,i) => {
  const b = document.createElement('button');
  b.type = 'button';
  b.setAttribute('aria-label',title);
  b.title = title;
  if (command) b.textContent = title;
  b.onclick = () => { stopAuto(); go(i); };
  const li = document.createElement('li');
  li.append(b);
  dotsBox.append(li);
});
function go(i) {
  if (!Number.isInteger(i)) i = 0;
  i = Math.max(0, Math.min(STEPS.length - 1, i));
  if (i === current) return;
  current = i;
  render();
  if (!reduced) $('copy').animate([{opacity:.3,translate:'0 6px'},{opacity:1,translate:'0 0'}],{duration:240});
  for (const [k,li] of [...dotsBox.children].entries()) {
    const b = li.firstChild;
    if (k === i) b.setAttribute('aria-current','step');
    else b.removeAttribute('aria-current');
  }
  $('count').textContent = (i + 1) + ' / ' + STEPS.length;
  $('prev').disabled = i === 0;
  $('next').disabled = i === STEPS.length - 1;
  history.replaceState(null,'',location.pathname + location.search + '#' + (i + 1));
}
$('prev').addEventListener('click', () => { stopAuto(); go(current - 1); });
$('next').addEventListener('click', () => { stopAuto(); go(current + 1); });
$('full').addEventListener('click', () => fullscreen());
function fullscreen() { if (document.fullscreenElement) document.exitFullscreen(); else document.documentElement.requestFullscreen?.().catch(() => {}); }
addEventListener('keydown', e => {
  if (e.isComposing || e.ctrlKey || e.metaKey || e.altKey) return;
  const next = ['ArrowRight', 'ArrowDown', 'PageDown', ' '].includes(e.key), back = ['ArrowLeft', 'ArrowUp', 'PageUp'].includes(e.key);
  if ((next || back) && e.target.closest?.('button, a') && e.key === ' ') return;
  if (next) { e.preventDefault(); stopAuto(); go(current + 1); }
  else if (back) { e.preventDefault(); stopAuto(); go(current - 1); }
  else if (e.key === 'Home') { stopAuto(); go(0); } else if (e.key === 'End') { stopAuto(); go(STEPS.length - 1); }
  else if (/^[1-9]$/.test(e.key)) { stopAuto(); go(Number(e.key) - 1); }
  else if (e.key === 'f' || e.key === 'F') fullscreen();
});
addEventListener('hashchange', () => { const n = Number(location.hash.slice(1)); if (n) go(n - 1); });
function stopAuto() { auto++; }
async function play(from) {
  const mine = ++auto, hold = Math.max(3000,Number(Q.get('hold')) || 9000);
  for (let i = from; i < STEPS.length; i++) {
    if (mine !== auto) return;
    go(i);
    await new Promise(resolve => setTimeout(resolve,hold));
  }
  if (mine !== auto) return;
  window.__done = true;
  if (Q.get('kiosk')) location.href = command ? '/dash/showcase?kiosk=loop' : '/dash/command?view=map&kiosk=loop';
}
mode();
go(Number(location.hash.slice(1) || Q.get('ch') || 1) - 1);
window.__story = {go, steps:STEPS.length, get current() { return current; }};
load().then(() => { if (snapshot && (Q.get('kiosk') || Q.get('auto'))) play(current); });
