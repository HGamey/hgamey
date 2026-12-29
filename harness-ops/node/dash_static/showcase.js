// The command landing and the guided tour share one read-only snapshot per refresh.
// The historical task map has its own route and never loads on either landing.
const Q = new URLSearchParams(location.search);
const $ = id => document.getElementById(id);
const command = location.pathname.replace(/\/$/,'') === '/dash/command';
const fmt = n => Number(n).toLocaleString('zh-CN');
const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'})[c]);
const names = {tonemapped:'成片',lit_hdr:'线性光照',depth:'深度',motion_vectors:'运动矢量',albedo:'本色',normal:'法线',material:'材质',ui_layer:'透明界面'};
const keys = Object.keys(names);
const STEPS = ['交付总览','采集设备','通道覆盖','门禁复核'];
let current = -1, snapshot, activeChannel = 0, loading = false, auto = 0;
if (command) {
  document.title = '指挥中心 · HGamey';
  $('switch').textContent = '讲解大屏';
  $('switch').href = '/dash/showcase';
  document.body.classList.add('command');
}
async function read(path) {
  const res = await fetch('/dash/api/' + path,{cache:'no-store',credentials:'same-origin',signal:AbortSignal.timeout(20000)});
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
    const {redteam:rt, fleet_health:f, generated_at} = summary;
    if (![rt.approved,rt.approved_frames,rt.vetoed,rt.pending_vlm,rt.pending_redteam,f.online_devices,f.total_devices,
      f.busy_devices,generated_at].every(Number.isFinite)) throw new Error('汇总尚未完成');
    const assets = tree.tree.flatMap(os => os.games.flatMap(g => g.modalities.flatMap(t => t.datasets)))
      .filter(d => d.status_bucket === 'approved' && d.manifest_matches !== false);
    const coverage = keys.map(key => assets.filter(d => d.standard_channels?.[key]?.all_frames).length);
    const complete = assets.filter(d => keys.every(k => d.standard_channels?.[k]?.all_frames)).length;
    const gates = skills.gates.filter(g => g.category === 'redteam');
    const time = new Date(generated_at * 1000).toLocaleTimeString('zh-CN',{hour12:false});
    snapshot = {rt, f, time, phones:phones.items, coverage, complete, assets, gates,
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

// Wireframes illustrate the channel stack. Only the counters come from the capture manifests.
function sheet(key,i) {
  const lines = Array.from({length:12},(_,k) => {
    const path = Array.from({length:40},(_,j) => {
      const x = j * 10, ridge = Math.exp(-((x - 172 - k * 4) ** 2) / 6200) * (1 + Math.sin(j * .7) / 7);
      return (j ? 'L' : 'M') + x + ' ' + (80 + k * 10 - 69 * ridge).toFixed(1);
    }).join('');
    return '<path d="' + path + '"/>';
  }).join('');
  return '<div class="plane" data-plane="' + i + '" style="--i:' + i + '"><svg viewBox="0 0 390 215" aria-hidden="true">' +
    '<g fill="none" stroke="currentColor" stroke-width="1.2">' + lines + '</g></svg></div>';
}
function layers(d) {
  const buttons = keys.map((key,i) => '<button type="button" data-channel="' + i + '"><span>' + names[key] +
    '</span><b>' + d.coverage[i] + ' / ' + d.assets.length + '</b></button>').join('');
  return '<div class="layers"><div class="stack-space" aria-hidden="true"><div class="stack">' +
    keys.map(sheet).join('') + '</div></div><div class="checks"><h2>全帧齐备 / 三签集</h2>' + buttons +
    '</div></div><p class="caption" id="channel-note" aria-live="polite"></p>';
}
function highlight(i) {
  activeChannel = i;
  for (const b of document.querySelectorAll('[data-channel]')) b.setAttribute('aria-pressed',String(+b.dataset.channel === i));
  for (const p of document.querySelectorAll('[data-plane]')) p.classList.toggle('selected',+p.dataset.plane === i);
  const channel = snapshot.channels.find(c => c.channel === keys[i]);
  const description = keys[i] === 'motion_vectors' ? '记录像素位移，异环用 B 标识动体' : channel?.note_zh;
  $('channel-note').textContent = names[keys[i]] + ' · ' + (description || keys[i]);
}
$('stage').onclick = e => {
  const b = e.target.closest('[data-channel]');
  if (b) highlight(+b.dataset.channel);
};
function devices(d) {
  const shown = d.phones.slice().sort((a,b) => Number(b.connected)-Number(a.connected)).slice(0,5);
  if (!shown.length) return '<p>尚无设备登记</p>';
  const cards = shown.map((p,i) => {
    const state = !p.connected ? '离线' : p.stale ? '读数过期' : p.idle ? '空闲' : '在线';
    const model = [p.observation?.brand, p.model].filter(Boolean).join(' ') || p.node_name;
    return '<div class="handset' + (p.connected && !p.stale ? ' online' : '') + '" style="--pos:' + (i-(shown.length-1)/2) +
      '"><i></i><b>' + esc(model) + '</b><small>' + esc(p.os || p.node_name) + '</small><strong>' + state + '</strong></div>';
  }).join('');
  return '<div class="device-space">' + cards + '</div><p class="caption">按最近一次设备快照展示 ' + shown.length + ' 台</p>';
}
function gates(d) {
  const items = d.gates.map(g => {
    const count = g.stats?.evaluated;
    const percent = count && g.stats.pass_rate != null ? Math.round(g.stats.pass_rate*1000)/10 : null;
    return '<div class="check-rule"><small>' + esc(g.id) + '</small><b>' + esc(g.name_zh) + '</b>' +
      '<span>' + (percent == null ? '待评估' : percent + '%') + '</span><i style="--rate:' + (percent || 0) + '%"></i></div>';
  }).join('');
  return '<div class="rule-wall">' + items + '</div><p class="caption">历史门禁通过率 · 仅统计已评估项</p>';
}
function chapter(i,d) {
  const {rt,f,assets,complete,coverage} = d;
  const pending = rt.pending_vlm + rt.pending_redteam;
  return [
    {title:fmt(rt.approved) + ' 套已三签',lead:'文件摘要与签审记录不一致时，平台暂停交付。',
      facts:[[fmt(rt.approved_frames),'帧','已签审画面','teal'],[rt.vetoed,'套','异常待复核','gold'],[pending,'套','等待签审'],[f.online_devices,'台','在线设备']],
      to:'/dash/datasets',action:'查看交付资产', scene:layers},
    {title:f.online_devices + ' 台手机在线',lead:'按设备和图形接口选择采集方案。人工游玩时，交接后只采集画面。',
      facts:[[f.total_devices,'台','设备总数'],[f.busy_devices,'台','正在使用','teal']],
      to:'/dash/fleet',action:'打开节点树',scene:devices},
    {title:complete + ' 套全帧齐备',lead:'逐帧核对八类通道。前向渲染或纯三维采集可能不输出部分通道，展开资产可查原因。',
      facts:[[assets.length,'套','通道核对范围'],[coverage.filter(n => n > 0).length,'类','已覆盖通道','teal']],
      to:'/dash/datasets',action:'逐套看原图',scene:layers},
    {title:d.rules + ' 道校验',lead:'采集端优先修复。异常帧保留并打标，签审未通过的整组数据暂停交付。',
      facts:[[d.gates.length,'项','红队检查','teal'],[rt.vetoed,'套','带问题标签','gold']],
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
go(Number(location.hash.slice(1) || Q.get('ch') || 1) - 1);
window.__story = {go, steps:STEPS.length, get current() { return current; }};
load().then(() => { if (snapshot && (Q.get('kiosk') || Q.get('auto'))) play(current); });
