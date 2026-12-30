/* The directory, matrix and cards share a single snapshot. Open one result at a time. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id), API = '/dash/api', DASH = '—';
  const PAIRING = {simulated: ['模拟低清', 'warn'], real: ['真实配对', 'ok'], unpaired: ['无配对', 'off'], mixed: ['混合（含模拟）', 'warn']};
  const REDTEAM_BADGE = {
    archived: ['已替代归档', 'off'],
    approved: ['已三签可交付', 'ok'],
    stale: ['摘要漂移', 'bad'],
    vetoed: ['带问题标签', 'bad'],
    quarantined: ['带问题标签', 'bad'],
    pending_vlm: ['待视觉复核', 'warn'],
    pending_redteam: ['待红队签审', 'warn'],
  };
  const PREVIEW = /\.(png|jpe?g|webp|gif|avif)$/i, MIME = {png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', webp: 'image/webp', gif: 'image/gif', avif: 'image/avif'};
  const REPORTS = ['qa_report.json', 'manifest.json', 'split.json'], FIRST_PREVIEWS = 8, TEXT_LIMIT = 1 << 20;
  if (location.hash.startsWith('#register=')) {
    const url = new URL(location.href);
    url.searchParams.set('evidence', '1');
    location.replace(url);
    return;
  }
  const requested = new URLSearchParams(location.search).get('status');
  const status = ['approved', 'vetoed', 'pending', 'archived', 'all'].includes(requested) ? requested : 'approved';
  const filterState = {status, showRaw:true};
  let allLoadedItems = [];
  let hashResult = (() => {
    const m = /^#result=([^&]+)/.exec(location.hash || '');
    try { return m ? decodeURIComponent(m[1]) : null; } catch { return null; }
  })();
  let computers = new Map(), models = new Map(), games = new Map(), specsById = new Map();   // node ID → name; phone serial or alias → model; package → game; result_id → computed manifest specs
  let currentItems = [], currentTable = null, stalePoll = null;
  const deferredPolls = new Map();
  document.addEventListener('visibilitychange', () => {
    if (document.hidden || !deferredPolls.size) return;
    const pending = [...deferredPolls.values()];
    deferredPolls.clear();
    for (const resume of pending) resume();
  });
  function scheduleVisiblePoll(key, fn, delayMs, assignTimer) {
    if (document.hidden) {
      deferredPolls.set(key, fn);
      return;
    }
    deferredPolls.delete(key);
    const tid = setTimeout(fn, delayMs);
    if (assignTimer) assignTimer(tid);
  }

  // The device a person reads: phone serials and commits are technical details, folded with the separator before them;
  // a serial the phones on this center know becomes its model when the label does not name it already.
  const SERIAL = /^(?=.*\d)(?=.*[A-Z])[A-Z0-9]{8,20}$/, HASH = /^(?=.*\d)(?=.*[a-f])[0-9a-f]{7,40}$/;
  function device(label) {
    if (!label) return DASH;
    const box = el('span', null, 'ds-device'), parts = String(label).split(/(\s*[\/;,]\s*|\s+)/);
    for (let i = 0; i < parts.length; i += 2) {
      const word = parts[i], before = i ? parts[i - 1] : '', model = models.get(word);
      if (!word) { box.append(before); continue; }
      if (model || SERIAL.test(word) || HASH.test(word)) {
        const named = model && !label.includes(model.split(' ').pop());
        if (named) box.append(before, model);
        box.append(el('span', (named ? ' ' : before) + word, 'tech'));
      } else box.append(before, word);
    }
    return box;
  }

  // The game a person reads: a common game's name (game-names.js), else its title where this center has it registered,
  // which names one prepared install of it rather than the game; the package and version are technical details.
  const gameName = id => window.HGGameNames?.[id] || games.get(id);
  function game(labels) {
    const id = labels?.game_id, version = labels?.game_version, name = gameName(id);
    if (!id && !version) return DASH;
    const box = el('span', name || (id?.includes('.') ? '其他游戏' : id) || version);
    if (name) box.append(el('span', ` ${[id, version].filter(Boolean).join(' ')}`, 'tech'));
    else if (id && version) box.append(el('span', ` ${version}`, 'tech'));
    return box;
  }

  // A dataset that does not say what it is for is described from what its newest version records: the game, how its
  // pairs were made and how many frames, e.g. 原神画面，模拟低清配对，1.2 万帧.
  const PAIRED = {simulated: '模拟低清配对', real: '真实配对', unpaired: '无配对', mixed: '混合配对（含模拟）'};
  const frames = n => n >= 10000 ? `${(n / 10000).toFixed(1).replace(/\.0$/, '')} 万帧` : `${n} 帧`;
  function about(item) {
    const d = item.dataset, name = gameName(item.labels?.game_id);
    return [name && `${name}画面`, PAIRED[d.pairing], d.frames != null && frames(d.frames)].filter(Boolean).join('，');
  }

  function el(tag, value, className) { const item = document.createElement(tag); if (value != null) item.textContent = String(value); if (className) item.className = className; return item; }
  const count = n => n == null ? DASH : n.toLocaleString('zh-CN');
  function size(bytes) {
    if (bytes == null) return DASH;
    const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'], at = Math.min(units.length - 1, Math.floor(Math.log(Math.max(bytes, 1)) / Math.log(1024)));
    return `${at ? (bytes / 1024 ** at).toFixed(bytes / 1024 ** at < 100 ? 1 : 0) : bytes} ${units[at]}`;
  }
  const splits = s => s ? [s.train, s.val, s.test].map(count).join(' / ') : DASH;
  const base = path => String(path || '').split('/').pop();
  const fileName = source => base(source.path || source.name);

  async function read(path, init) {
    const response = await HGTarget.fetch(API + path, {credentials: 'same-origin', cache: /^\/datasets\/(tree|specs|samples)\b|[?&](?:list|inline)=1(?:&|$)|\/sources\//.test(path) ? 'default' : 'no-store', ...init});
    if (response.ok) return response;
    const body = await response.json().catch(() => null), reason = typeof body?.error === 'string' ? body.error : body?.error?.message;
    const err = new Error(reason || `HTTP ${response.status}`);
    err.status = response.status; err.steer = !!body?.need_steer;
    throw err;
  }
  const json = async path => (await read(path)).json();
  const postJson = async (path, data) => (await read(path, {
    method: 'POST', headers: {'Content-Type': 'application/json', 'X-HG': '1'}, body: JSON.stringify(data || {})
  })).json();
  async function readCatalog() {
    const snapshot = await json('/datasets/tree?include_raw=1&include_superseded=1&include_catalog=1').catch(() => null);
    indexBranches(snapshot?.tree);
    if (Array.isArray(snapshot?.catalog)) return snapshot.catalog;
    // Older nodes and nodes without a local tree still have the cursor API.
    const items = [];
    for (let cursor = null; ;) {
      const query = new URLSearchParams({datasets: '1', limit: '100'});
      if (cursor) query.set('cursor', cursor);
      const page = await json(`/results?${query}`);
      items.push(...page.items); cursor = page.next_cursor;
      if (!cursor) return items;
    }
  }

  // Each name once, the one with the newest registration first and a name whose every version was replaced last;
  // current versions before superseded ones.
  const nameOf = item => item.dataset.name || item.title || item.result_id, replaced = list => list.every(item => item.superseded_by);
  function grouped(items) {
    const names = new Map();
    for (const item of items) { const name = nameOf(item); if (!names.has(name)) names.set(name, []); names.get(name).push(item); }
    const newest = list => Math.max(...list.map(item => item.registered_at)), obsolete = item => item.superseded_by ? 1 : 0;
    return [...names].sort(([, a], [, b]) => replaced(a) - replaced(b) || newest(b) - newest(a)).map(([name, list]) => [name, list.sort((a, b) =>
      obsolete(a) - obsolete(b) || (a.dataset.version == null) - (b.dataset.version == null) || String(b.dataset.version).localeCompare(String(a.dataset.version), undefined, {numeric: true}) || b.registered_at - a.registered_at)]);
  }

  function auditKey(item) {
    if (item.superseded_by) return 'archived';
    const raw = item.audit_status || 'pending_redteam';
    if (raw === 'approved' && item.manifest_matches !== true) return 'stale';
    if (raw === 'quarantined') return 'vetoed';
    return raw;
  }
  function rejectionText(item) {
    if (item.superseded_by || !item.reject_reason) return '';
    const gates = auditKey(item) === 'stale' ? '摘要漂移' : item.failed_gates?.join(' · ');
    return `不行原因${gates ? '（' + gates + '）' : ''}：${item.reject_reason}`;
  }
  function isCompactItem(item) {
    const rid = String(item.result_id || '');
    const ver = String(item.dataset?.version || '');
    return rid.includes('-compact') || ver.includes('compact');
  }
  function auditBadge(item) {
    const k = auditKey(item);
    const [label, tone] = REDTEAM_BADGE[k] || REDTEAM_BADGE.pending_redteam;
    const badge = el('span', label, `tag ${tone} ds-rt-badge`);
    badge.dataset.audit = k;
    const tips = [];
    if (item.signer_actor) tips.push(`签审人：${item.signer_actor}`);
    if (item.verdict) tips.push(`结论：${item.verdict}`);
    if (item.audit_status === 'approved' && item.manifest_matches !== true) tips.push('摘要与签审快照不一致，已锁死交付');
    if (item.signoff_note) tips.push(`说明：${item.signoff_note}`);
    if (tips.length) badge.title = tips.join('\n');
    return badge;
  }
  const search = $('ds-search'), bar = $('ds-filter-bar');
  const pills = bar.querySelector('.ds-filter-pills'), controls = document.querySelector('.ds-filter-controls');
  const statusGroup = item => {
    const key = auditKey(item);
    return ['archived','approved'].includes(key) ? key : ['vetoed', 'stale'].includes(key) ? 'vetoed' : 'pending';
  };
  const catalog = window.HGCatalog;
  const leafIndex = new Map(), gapIndex = new Map();
  function indexBranches(tree) {
    leafIndex.clear();
    gapIndex.clear();
    for (const os of tree || []) {
      const osName = catalog.branchName(os);
      for (const game of os.games) {
        if (game.missing_reason_zh) gapIndex.set(osName + '/' + game.game_name, game.missing_reason_zh);
        for (const type of game.modalities) {
          const modLabel = type.modality_key === 'general' ? '通用场景' : type.modality_label;
          for (const leaf of type.datasets) leafIndex.set(leaf.result_id, {...leaf,modality_label:modLabel});
        }
      }
    }
  }
  const directory = $('ds-directory'), canvas = $('ds-canvas'), drawer = $('ds-drawer');
  const overview = document.querySelector('.ds-overview');
  const links = document.querySelector('.ds-links-bar');
  const narrow = matchMedia('(max-width: 899px)');
  function placeLinks() { (narrow.matches ? canvas : $('ds-path').parentElement).append(links); }
  narrow.addEventListener('change',placeLinks);
  placeLinks();
  let dims, readings, sampleObserver, specsReady;
  const position = {os: null, game: null, type: null};
  const button = (text, cls, action) => {
    const b = el('button', text, cls);
    b.type = 'button';
    b.onclick = action;
    return b;
  };
  const inGroup = (it, os, game, type) => (!os || it.catalog.os === os) &&
    (!game || it.catalog.game === game) && (!type || it.catalog.type === type);
  const inStatus = it => filterState.status === 'all'
    ? it.superseded_by || filterState.showRaw || isCompactItem(it)
    : statusGroup(it) === filterState.status;
  const pipelines = items => [...new Set(items.map(it => it.catalog.api).filter(Boolean))].join(' / ');
  const shortType = type => type === '角色与皮肤特写' ? '角色特写' : type || '全部';
  function navigate(os = null, game = null, type = null) {
    drawer.close();
    search.value = '';
    Object.assign(position, {os, game, type});
    applySearch();
  }
  overview.onclick = () => navigate();
  function crumbs(nav, {os, game, type}, api, total, query) {
    nav.dataset.system = os || '';
    nav.replaceChildren();
    function step(label, cls, go) {
      if (nav.childElementCount) nav.append(el('span', '›'));
      nav.append(button(label, cls, go));
    }
    step('覆盖总览', 'ds-root', () => navigate());
    if (query) step('全库搜索 · ' + total + ' 套', 'ds-type', () => { canvas.scrollTop = 0; search.focus(); });
    else if (os) {
      step(os, 'ds-system', () => navigate(os));
      if (game) {
        step([game,api].filter(Boolean).join(' · '), 'ds-game', () => navigate(os,game));
        step(shortType(type) + (total == null ? '' : ' · ' + total + ' 套'), 'ds-type', () => navigate(os,game,type));
      }
    }
    nav.lastElementChild.setAttribute('aria-current','page');
  }
  function drawDirectory(visible, query) {
    const {os,game} = position;
    overview.setAttribute('aria-pressed', String(!os && !query));
    const groups = [];
    for (const system of dims.systems) {
      const group = el('section', null, 'level-os');
      group.dataset.system = system;
      const title = button(system, 'system-label', () => navigate(system));
      title.append(el('small', visible.filter(it => inGroup(it,system)).length + ' 套'));
      group.append(title);
      for (const name of dims.games) {
        const all = allLoadedItems.filter(it => inGroup(it,system,name));
        const rows = visible.filter(it => inGroup(it,system,name));
        const link = button(name, 'level-game', () => navigate(system,name));
        link.dataset.game = name;
        const api = pipelines(rows.length ? rows : all);
        if (api) link.append(el('span', api, 'pipeline'));
        const figures = el('span',null,'ds-totals');
        const issues = all.filter(it => statusGroup(it) === 'vetoed').length;
        if (issues) {
          const alert = el('small','! ' + issues,'is-issue');
          alert.title = issues + ' 套带问题标签';
          figures.append(alert);
        }
        figures.append(el('b',all.length ? rows.length : '未采'));
        link.append(figures);
        link.classList.toggle('is-gap', !all.length);
        if (!query && os === system && game === name) link.setAttribute('aria-current','page');
        group.append(link);
      }
      groups.push(group);
    }
    directory.replaceChildren(...groups);
  }
  function matrix(os) {
    const box = el('section',null,'ds-matrix');
    box.id = 'ds-coverage';
    const systems = os ? [os] : dims.systems;
    const head = el('header');
    head.append(el('h2', os ? os + ' · 游戏覆盖' : '覆盖总览'),
      el('span', systems.length + ' 个系统  /  ' + dims.games.length + ' 款游戏'));
    box.append(head);
    const columns = el('div',null,'coverage-grid');
    for (const system of systems) {
      const col = el('section',null,'ds-column');
      col.dataset.system = system;
      const label = button(system,'system-label',() => navigate(system));
      const sets = allLoadedItems.filter(it => inGroup(it,system));
      label.append(el('small',sets.filter(inStatus).length + ' 套'));
      col.append(label);
      for (const name of dims.games) {
        const rows = sets.filter(it => inGroup(it,system,name));
        const n = countByStatus(rows);
        const cell = button(null,'coverage-cell',() => navigate(system,name));
        cell.setAttribute('aria-label', system + ' ' + name + '，交付 ' + n.approved + '，问题 ' + n.vetoed + '，待审 ' + n.pending + '，归档 ' + n.archived);
        const line = el('span');
        line.append(el('strong',name),el('b',rows.length ? rows.filter(inStatus).length + ' 套' : '未采集'));
        cell.append(line);
        if (rows.length) {
          const stats = el('span',null,'ds-stats');
          for (const [key,text] of [['approved','交付'],['vetoed','问题'],['pending','待审'],['archived','归档']]) {
            if (n[key]) stats.append(el('small',text + ' ' + n[key],key));
          }
          cell.append(stats);
        } else {
          cell.classList.add('is-gap');
          cell.append(el('small',gapIndex.get(system + '/' + name) || '尚无采集登记'));
        }
        col.append(cell);
      }
      columns.append(col);
    }
    box.append(columns);
    return box;
  }

  function countByStatus(items) {
    const counts = {all: items.length, approved: 0, vetoed: 0, pending: 0, archived: 0};
    for (const item of items) counts[statusGroup(item)]++;
    return counts;
  }
  function track(items) {
    const strip = el('span', null, 'channel-track');
    const summary = [];
    const sets = items.map(it => specsById.get(it.result_id) || leafIndex.get(it.result_id));
    catalog.keys.forEach((key,i) => {
      let complete = 0, partial = 0, absent = 0, unknown = 0;
      for (const spec of sets) {
        const ch = catalog.channel(spec,key);
        if (!(spec?.frames > 0) || !spec.standard_channels && !spec.channels) unknown++;
        else if (ch?.frames === spec.frames) complete++;
        else if (ch?.frames > 0) partial++;
        else absent++;
      }
      const state = complete === items.length ? 'full' : complete || partial ? 'part' : unknown ? 'unknown' : 'absent';
      const note = [unknown < items.length && `${complete}/${items.length} 套全帧齐全`, partial && partial + ' 套仅部分帧', absent && absent + ' 套未列',
        unknown && unknown + (specsReady ? ' 套待核' : ' 套核对中')].filter(Boolean).join('，');
      const name = catalog.standard[key] + ' ' + key + '：' + note;
      const tick = el('i', null, state);
      tick.title = name;
      tick.dataset.short = unknown === items.length ? (specsReady ? '待核' : '核对中') : `${complete}/${items.length}`;
      tick.dataset.label = '成光深运本法材界'[i];
      strip.append(tick);
      summary.push(name);
    });
    strip.setAttribute('role', 'img');
    strip.setAttribute('aria-label', summary.join('，'));
    return strip;
  }
  function checkChannels(item) {
    const box = el('section', null, 'channel-panel');
    box.dataset.rid = item.result_id;
    const s = specsById.get(item.result_id), c = item.catalog;
    if (!s || !(s.frames > 0)) {
      box.append(el('p', specsReady ? '通道清单暂不可用，无法核对覆盖情况。' : '核对通道清单中…', 'note'));
      if (specsReady) {
        const retry = el('button','重新核对','ghost');
        retry.onclick = async () => {
          retry.disabled = true;
          try {
            const result = await json('/results/' + encodeURIComponent(item.result_id) + '/specs');
            if (box.isConnected && result.specs) {
              specsById.set(item.result_id, result.specs);
              showSpecs(currentTable);
            }
          } catch { /* Keep a retry available. */ }
          finally { if (box.isConnected) { box.replaceWith(checkChannels(item)); } }
        };
        box.append(retry);
      }
      return box;
    }
    const list = el('div', null, 'channel-list');
    const extras = (s?.channels || []).map(ch => ch.key).filter(k => !catalog.keys.includes(k));
    for (const key of [...catalog.keys,...extras]) {
      const reason = catalog.reason(s,key);
      const partial = !!catalog.channel(s,key);
      const node = el('div', null, reason ? (partial ? 'partial' : 'unlisted') : 'complete');
      node.append(el('strong', (reason ? (partial ? '部分 · ' : '未列 · ') : '✓ ') + (catalog.standard[key] || (key === 'dynamic_mask' ? '动态掩码' : key.endsWith('_alpha') ? '灰度副图' : key))),
        el('code', key), el('span', reason || catalog.explain(key,c,s)));
      list.append(node);
    }
    const contract = leafIndex.get(item.result_id)?.channel_contract || s.channel_contract;
    const status = contract?.met === true ? ' · 核心通道齐全' : contract?.met === false ? ' · 核心管线待复核' : '';
    box.append(el('h3', '通道核对' + status), list);

    const qa = s?.quality_annotations;
    const annotations = s?.frame_annotations?.length ? s.frame_annotations : qa?.flagged_frames_sample?.map(f =>
      ({frame:f.frame,reason:f.reason_zh,flags:f.flags || [],gates:f.failed_gates || []}));
    if (annotations?.length) {
      const note = el('div', null, 'frame-notes');
      const lines = annotations.map(f => (/^\d+$/.test(f.frame) ? 'f' : '') + f.frame + ' ' + [f.reason, ...(f.flags || []), ...(f.gates || [])].filter(Boolean).join(' · '));
      note.append(el('h3', Math.max(lines.length,qa?.flagged_frames || 0) + '/' + s.frames + ' 帧带标签'));
      for (const line of lines) note.append(el('div', line));
      box.append(note);
    }
    if (!annotations?.length && qa?.summary_zh && qa.flagged_frames) box.append(el('p',qa.summary_zh));
    return box;
  }
  function channelChips(item) {
    const s = specsById.get(item.result_id) || leafIndex.get(item.result_id);
    const box = el('div',null,'ds-chips');
    const extras = (s?.channels || []).filter(c => c.key === 'dynamic_mask').map(c => c.key);
    for (const key of [...catalog.keys,...extras]) {
      const present = catalog.channel(s,key);
      const reason = catalog.reason(s,key);
      const known = s?.frames > 0 && (s.standard_channels || s.channels);
      const state = !known ? 'unknown' : !reason ? 'full' : present ? 'part' : 'absent';
      const chip = el('span', {full:'✓ ',part:'◐ ',unknown:'? ',absent:'— '}[state] + (catalog.standard[key] || '动态掩码'), state);
      chip.title = known ? reason || catalog.explain(key,item.catalog,s) : '通道清单待核对';
      box.append(chip);
    }
    return box;
  }
  function friendlyDevice(item) {
    const leaf = leafIndex.get(item.result_id);
    const label = item.labels?.device;
    const friendly = leaf?.display_model || models.get(label);
    if (friendly) {
      const phone = el('span',friendly,'ds-device');
      if (catalog.clean(leaf?.os_detail) && leaf.os_detail !== item.catalog.os && !friendly.includes(leaf.os_detail)) {
        phone.title = leaf.os_detail;
      }
      if (label && !friendly.includes(label) && SERIAL.test(label)) phone.append(el('span',' ' + label,'tech'));
      return phone;
    }
    return catalog.clean(label) ? device(label) : null;
  }
  function card(item, searching) {
    const d = item.dataset, c = item.catalog, rid = item.result_id;
    const node = el('article',null,'ds-version');
    Object.assign(node.dataset, {result:rid, pairing:d.pairing, audit:auditKey(item), status:statusGroup(item), system:c.os});
    const photos = el('div',null,'ds-samples');
    photos.hidden = true;
    photos.dataset.rid = rid;
    const info = el('div',null,'ds-info');
    const title = el('h3');
    const open = () => openDrawer(item);
    const name = button(nameOf(item),'ds-name',open);
    name.setAttribute('aria-haspopup','dialog');
    title.append(name);
    info.append(title);
    const reason = rejectionText(item);
    if (reason) info.append(el('div',reason,'ds-reason'));
    const tags = el('div',null,'ds-tags');
    if (searching) tags.append(button(c.os,'ds-system',() => navigate(c.os)),button(c.game,'ds-game',() => navigate(c.os,c.game)));
    tags.append(auditBadge(item));
    if (!item.superseded_by && (item.audit_status === 'approved' || item.verdict)) {
      const match = item.manifest_matches === true;
      tags.append(el('span', match ? 'SHA-256 一致' : 'SHA-256 未通过', 'ds-digest ' + (match ? 'match' : 'mismatch')));
    }
    const [word,tone] = PAIRING[d.pairing] || [];
    if (word) tags.append(el('span',word,'ds-pairing ' + tone));
    tags.append(el('span',shortType(c.type),'ds-kind'));
    const meta = el('div',null,'ds-meta');
    const qty = el('span',d.frames != null ? frames(d.frames) : '','ds-frames');
    meta.append(qty);
    if (d.size_bytes != null) meta.append(el('span',size(d.size_bytes)));
    const phone = friendlyDevice(item);
    if (phone) meta.append(phone);
    if (catalog.clean(d.version)) meta.append(el('span',d.version,'ds-ver'));
    info.append(tags,meta);
    if (item.superseded_by) {
      const by = allLoadedItems.find(it => it.result_id === item.superseded_by);
      info.append(el('small','已被 ' + (by ? nameOf(by) : item.superseded_by) + ' 取代','ds-replaced-by'));
    }
    const tech = el('div',null,'ds-facts tech');
    const gameLabel = game(item.labels);
    if (gameLabel instanceof Node) gameLabel.className = 'ds-game-label';
    tech.append(gameLabel,el('span',d.scenes ? d.scenes + ' 个场景' : '','ds-scenes'),el('span',d.capture_method,'ds-method'),el('span',d.splits ? splits(d.splits) : ''),
      el('span',null,'ds-row-specs'),el('span',null,'ds-disk'));
    info.append(tech);
    const footer = el('footer'), actions = el('div',null,'ds-actions');
    const compare = button('原图对照','ds-compare',async () => {
      const list = await fileList(rid);
      if (!node.isConnected || drawer.open) return;
      const frame = list?.frames.find(f => list.png?.[f.name]?.some(k => k.endsWith('/tonemapped')));
      const pics = frame && pngs(rid,list,frame.name,'tonemapped');
      if (!pics?.length) return open();
      await compareOriginals(pics);
    });
    actions.append(compare,button('查看详情 →','ds-open',open));
    footer.append(channelChips(item),actions);
    node.append(photos,info,footer);
    return node;
  }

  function workspace(rows, all) {
    const {os,game,type} = position;
    const banner = el('header',null,'ds-banner');
    banner.dataset.system = os;
    const title = el('div');
    const line = el('div',null,'ds-title-line');
    line.append(el('span',os,'ds-system'),el('h2',game));
    const api = pipelines(rows.length ? rows : all);
    if (api) line.append(el('span',api,'pipeline'));
    title.append(line);
    const example = rows[0] || all[0];
    if (example) title.append(el('p',example.catalog.hint));
    banner.append(title);
    if (rows.length) banner.append(track(rows));
    const tabs = el('div',null,'ds-modalities');
    tabs.setAttribute('role','group');
    tabs.setAttribute('aria-label','数据集模态');
    for (const name of [null,...dims.types]) {
      const subset = rows.filter(it => !name || it.catalog.type === name);
      const tab = button(shortType(name),'level-type',() => navigate(os,game,name));
      tab.append(el('span',subset.length));
      tab.classList.toggle('is-gap', !subset.length);
      tab.setAttribute('aria-pressed',String(name === type));
      tabs.append(tab);
    }
    currentTable.append(banner,tabs);
    const selected = rows.filter(it => !type || it.catalog.type === type);
    if (!selected.length) {
      const filtered = all.some(it => !type || it.catalog.type === type);
      const reason = filtered ? '当前签审条件下没有数据集。' :
        gapIndex.get(os + '/' + game) || (type ? game + ' 尚未登记「' + type + '」数据集。' : '尚无此组合的采集登记。');
      const msg = el('div',reason,'branch-note');
      if (filtered) msg.append(button('查看全部状态','ghost',() => pills.querySelector('[data-filter-status=all]').click()));
      else if (type) msg.append(button('查看其他模态','ghost',() => navigate(os,game)));
      currentTable.append(msg);
    }
    return selected;
  }
  function applySearch() {
    if (!readings) return;
    const query = search.value.trim().toLowerCase();
    const candidates = allLoadedItems.filter(it => !query || it.searchText.includes(query));
    const counts = countByStatus(candidates);
    for (const btn of pills.children) {
      const key = btn.dataset.filterStatus;
      btn.setAttribute('aria-pressed',String(filterState.status === key));
      btn.lastChild.textContent = counts[key];
    }
    const visible = candidates.filter(inStatus);
    controls.hidden = filterState.status !== 'all';
    drawDirectory(visible,query);
    const {os,game} = position;
    const all = allLoadedItems.filter(it => inGroup(it,os,game));
    const rows = visible.filter(it => query || inGroup(it,os,game));
    currentTable = el('div', null, 'ds-content');
    let selected = [];
    if (query) {
      currentTable.append(el('h2','搜索结果 · ' + visible.length + ' 套'));
      selected = visible;
      if (!visible.length) {
        const empty = el('div',counts.all ? '其他签审状态下有匹配结果。' : '没有匹配的数据集。','branch-note');
        empty.append(counts.all ? button('查看全部状态','ghost',() => pills.querySelector('[data-filter-status=all]').click()) :
          button('清空搜索','ghost',() => { search.value = ''; applySearch(); }));
        currentTable.append(empty);
      }
    } else if (!game) currentTable.append(matrix(os));
    else selected = workspace(rows,all);
    $('ds-count').textContent = '显示 ' + (game || query ? selected.length : rows.length) + ' 项';
    crumbs($('ds-path'),position,pipelines(rows.length ? rows : all),selected.length,query);
    if (filterState.status === 'vetoed' && selected.length) currentTable.append(el('p','整组保留，异常帧单独打标。签审未通过前禁止交付。','catalog-policy'));
    for (const [,list] of grouped(selected)) {
      for (const item of list) currentTable.append(card(item,!!query));
    }
    sampleObserver?.disconnect();
    $('datasets').replaceChildren(currentTable);
    canvas.scrollTop = 0;
    const active = currentTable.querySelector('.level-type[aria-pressed=true]');
    if (active) active.parentNode.scrollLeft = active.offsetLeft - active.parentNode.clientWidth / 2;
    showSamples(currentTable);
    showSpecs(currentTable);
    showStorage(currentTable,allLoadedItems,false,true);
  }
  search.oninput = applySearch;
  document.addEventListener('keydown', event => {
    if (search.disabled || event.isComposing || event.ctrlKey || event.metaKey || event.altKey || document.querySelector('dialog[open]')) return;
    if (event.key === '/' && !event.target.matches('input, textarea, select, [contenteditable]')) {
      event.preventDefault();
      search.focus();
      search.select();
    } else if (event.key === 'Escape' && event.target === search) {
      event.preventDefault();
      search.value = '';
      applySearch();
    }
  });
  for (const [key, label] of [['approved', '已三签交付'], ['vetoed', '带问题标签'], ['pending', '活跃待审'], ['archived', '历史归档'], ['all', '全部']]) {
    const btn = el('button', label, 'ds-filter-pill');
    btn.dataset.filterStatus = key;
    btn.title = {approved:'三签交付须通过三方签审，且清单摘要一致', vetoed:'VETO 表示本批暂缓交付，保留整组供复核',
      pending:'尚未完成签审的现行版本', archived:'已由后续版本替代，不计入当前告警', all:'包括精简集、原始集及历史版本'}[key];
    btn.append(el('span'));
    btn.onclick = () => {
      if (key === filterState.status) return;
      filterState.status = key;

      if (!search.value.trim() && position.game && !allLoadedItems.some(it => inStatus(it) && inGroup(it,position.os,position.game))) {
        firstGroup();
      }
      syncUrl(null);
      applySearch();
    };
    pills.append(btn);
  }
  function firstGroup() {
    const visible = allLoadedItems.filter(inStatus);
    const pool = visible.length ? visible : allLoadedItems;
    const os = dims.systems.find(s => pool.some(it => inGroup(it,s)));
    const game = dims.games.find(g => pool.some(it => inGroup(it,os,g)));
    Object.assign(position,{os,game,type:null});
  }
  function render(items, forceRefresh) {
    const first = !readings;
    const linked = items.find(it => it.result_id === (hashResult || drawer.dataset.result));
    if (hashResult && !linked) {
      const url = new URL(location.href);
      url.searchParams.set('evidence','1');
      location.replace(url);
      return;
    }
    hashResult = null;
    if (readings) for (const img of readings.images.values()) URL.revokeObjectURL(img.src);
    readings = {lists:new Map(),images:new Map(),forceRefresh};
    specsById.clear();
    specsReady = false;
    currentItems = items;
    bar.removeAttribute('aria-busy');
    search.disabled = false;
    document.querySelector('.ds-workspace').hidden = false;
    showMessage(items.length ? '' : '还没有登记过数据集。');
    const wasEmpty = !allLoadedItems.length;
    allLoadedItems = items;
    for (const it of items) {
      const l = it.labels || {};
      const leaf = leafIndex.get(it.result_id);
      it.catalog = catalog.classify(it, gameName(l.game_id) || leaf?.game_name, models.get(l.device),leaf);
      it.searchText = [nameOf(it), it.result_id, it.dataset.version, it.dataset.purpose, l.game_id, l.device,
        models.get(l.device), leaf?.display_model, leaf?.gpu, leaf?.os_detail, rejectionText(it), ...Object.values(it.catalog)].join(' ').toLowerCase();
    }

    dims = catalog.dimensions(items);
    if (first || wasEmpty || (position.os && !dims.systems.includes(position.os))) firstGroup();
    if (linked && first) {
      if (!inStatus(linked)) filterState.status = 'all';
      const {os,game,type} = linked.catalog;
      Object.assign(position,{os,game,type});
    }
    controls.replaceChildren();
    const rawCount = items.filter(it => !it.superseded_by && !isCompactItem(it)).length;
    if (rawCount && items.some(isCompactItem)) {
      const toggle = el('label',null,'ds-filter-check'), input = el('input');
      input.type = 'checkbox';
      input.checked = filterState.showRaw;
      input.onchange = () => { filterState.showRaw = input.checked; applySearch(); };
      toggle.append(input,'显示原始 raw (' + rawCount + ')');
      controls.append(toggle);
    } else filterState.showRaw = true;
    controls.append(accessBar());
    applySearch();
    if (linked) {
      currentTable.querySelector('[data-result="' + CSS.escape(linked.result_id) + '"]')?.scrollIntoView({block:'center'});
      openDrawer(linked, tabs.find(t => t.getAttribute('aria-selected') === 'true'));
    }
  }
  const isReplicaPresent = t => !!(t?.can_delete && (t.status === 'synced' || t.status === 'moved' || (t.status === 'failed' && t.mode === 'delete')));
  const isReplicaDeleting = t => !!(t?.status === 'running' && t.mode === 'delete');
  function refreshStaleReplicas(forceRefresh = false) {
    if (currentTable && currentTable.isConnected) showStorage(currentTable, currentItems, forceRefresh);
  }
  function renderCenterSummary(summary) {
    const old = $('ds-center-summary');
    if (old) old.remove();
    if (!summary) return;
    const arch = summary.archive || {};
    const jo = summary.job_output || {};
    if (!arch.unique_present_bytes && !jo.unique_present_bytes && !arch.apparent_sum_present_bytes) return;
    const bar = el('section', null, 'ds-center-summary tech');
    bar.id = 'ds-center-summary';
    const parts = [];
    if (arch.unique_present_bytes || arch.apparent_sum_present_bytes) {
      const main = el('div', null, 'ds-center-summary-main');
      main.append(
        el('strong', `中心归档真实占用（去重）：${size(arch.unique_present_bytes)}`),
        el('span', `（${count(arch.unique_present_files)} 个唯一文件）`, 'note'),
      );
      bar.append(main);
      const sub = el('div', null, 'ds-center-summary-sub note');
      const subParts = [
        `现行版本 ${size(arch.active_unique_present_bytes)}（${count(arch.active_versions)} 版）`,
        `仅已取代旧版 ${size(arch.superseded_only_present_bytes)}（${count(arch.superseded_versions)} 版）`,
        `各版本表观累加 ${size(arch.apparent_sum_present_bytes)}（含跨版本共享帧重复计数，非真实磁盘占用）`,
      ];
      if (jo.unique_present_bytes > 0) {
        subParts.push(`未精简原始帧（去重）${size(jo.unique_present_bytes)}`);
      }
      sub.textContent = subParts.join(' · ');
      bar.append(sub);
    } else if (jo.unique_present_bytes > 0) {
      const main = el('div', null, 'ds-center-summary-main');
      main.append(
        el('strong', `中心未精简原始帧真实占用（去重）：${size(jo.unique_present_bytes)}`),
        el('span', `（${count(jo.unique_present_files)} 个唯一文件；各版本表观累加 ${size(jo.apparent_sum_present_bytes)}）`, 'note'),
      );
      bar.append(main);
    }
    const dsBox = $('datasets');
    if (dsBox?.parentNode) dsBox.parentNode.insertBefore(bar, dsBox);
  }

  function renderRowSize(cell, c, isSuperseded) {
    if (!cell || !c) return;
    cell.replaceChildren();
    const box = el('div', null, 'ds-size-cell');
    if (!c.present_bytes) {
      box.append(el('span', '中心 0 B', 'ds-size-primary note'));
      if (c.expected_bytes > 0) {
        box.append(el('span', `原表观 ${size(c.expected_bytes)}`, 'ds-size-apparent'));
      }
    } else if (!isSuperseded) {
      const useActive = c.exclusive_active_bytes != null && c.exclusive_active_bytes !== c.exclusive_bytes;
      box.append(el('span',
        useActive ? `现行独占 ${size(c.exclusive_active_bytes)}` : `独占 ${size(c.exclusive_bytes)}`,
        'ds-size-primary'));
      const sub = [`表观 ${size(c.present_bytes)}`];
      if (useActive) sub.push(`全版独占 ${size(c.exclusive_bytes)}`);
      if (c.pinned_hardlink_bytes > 0) sub.push(`硬链接占用 ${size(c.pinned_hardlink_bytes)}`);
      box.append(el('span', sub.join(' · '), 'ds-size-apparent'));
    } else {
      box.append(el('span', `独占 ${size(c.exclusive_bytes)}`, 'ds-size-primary'));
      const sub = [`表观 ${size(c.present_bytes)}`];
      if (c.superseded_only_bytes > c.exclusive_bytes) {
        sub.push(`仅旧版 ${size(c.superseded_only_bytes)}`);
      }
      if (c.pinned_hardlink_bytes > 0) sub.push(`硬链接占用 ${size(c.pinned_hardlink_bytes)}`);
      box.append(el('span', sub.join(' · '), 'ds-size-apparent'));
    }
    cell.append(box);
  }

  function renderStorageTargets(targets) {
    const old = $('ds-storage-targets');
    if (old) old.remove();
    if (!targets || !targets.length) return;
    const ROLE_LABEL = {replica: '副本', cold: '冷存储', archive: '归档', other: '存储'};
    const bar = el('section', null, 'ds-center-summary ds-storage-targets tech');
    bar.id = 'ds-storage-targets';
    const head = el('div', null, 'ds-center-summary-main');
    head.append(el('strong', '外部存储目标空间'));
    bar.append(head);
    const list = el('div', null, 'ds-storage-targets-list');
    for (const t of targets) {
      const row = el('div', null, 'ds-storage-target-row');
      row.dataset.targetId = t.id;
      const nameEl = el('span', t.name, 'ds-target-name');
      const roleEl = el('span', ROLE_LABEL[t.role] || t.role, 'note');
      row.append(nameEl, roleEl);
      const sp = t.space;
      const floorText = t.min_free_bytes != null ? size(t.min_free_bytes) : DASH;
      if (!t.available) {
        row.append(
          el('span', `不可用 · 保底 ${floorText}`, 'tag bad'),
          el('span', t.unavailable_reason || '存储目标不可用', 'note task-error'),
        );
      } else if (!sp || !sp.ok || sp.free_bytes == null) {
        row.append(
          el('span', `空间未知 · 保底 ${floorText}`, 'tag bad'),
          el('span', sp?.error || '无法探测剩余空间（已按不足拒绝写入）', 'note task-error'),
        );
      } else {
        const totalNote = sp.total_bytes > 0 ? ` / 总 ${size(sp.total_bytes)}` : '';
        const text = sp.below_floor
          ? `空间不足 · 剩余 ${size(sp.free_bytes)} / 保底 ${floorText}${totalNote}`
          : `剩余 ${size(sp.free_bytes)} / 保底 ${floorText}${totalNote}`;
        row.append(el('span', text, `tag ${sp.below_floor ? 'bad' : 'ok'}`));
      }
      if (t.deferred_auto_sync_count > 0) {
        row.append(el('span', `${count(t.deferred_auto_sync_count)} 个版本空间不足，未同步`, 'tag warn'));
      }
      list.append(row);
    }
    bar.append(list);
    const dsBox = $('datasets');
    if (dsBox?.parentNode) dsBox.parentNode.insertBefore(bar, dsBox);
  }

  async function showStorage(table, items, forceRefresh = false, reuse = false) {
    if (stalePoll) { clearTimeout(stalePoll); stalePoll = null; }
    let found;
    if (!table.isConnected) return;
    if (!reuse || !readings.storage) readings.storage = json((forceRefresh || reuse && readings.forceRefresh) ? '/datasets/storage?refresh=1' : '/datasets/storage');
    try { found = await readings.storage; } catch (_) { return; }
    if (!table.isConnected) return;
    const byRid = found.items || {};
    const centerByRid = found.center_by_result || {};

    renderCenterSummary(found.center_summary);
    renderStorageTargets(found.targets || []);

    for (const old of table.querySelectorAll('.ds-stale-tag, .ds-autosync-tag')) old.remove();
    const oldBanner = $('ds-stale-replicas');
    if (oldBanner) oldBanner.remove();

    const stale = [];
    let anyAutoRunning = false;
    const byId = new Map(items.map(it => [it.result_id, it]));
    for (const item of items) {
      const locs = byRid[item.result_id] || [];
      const tr = table.querySelector(`.ds-version[data-result="${CSS.escape(item.result_id)}"]`);
      const firstCell = tr?.querySelector('.ds-facts');
      if (tr && centerByRid[item.result_id]) {
        renderRowSize(tr.querySelector('.ds-disk'), centerByRid[item.result_id], !!item.superseded_by);
      }
      if (!item.superseded_by) {
        for (const t of locs) {
          let label = null, tone = null;
          if (t.status === 'deferred_space') {
            label = `空间不足，未同步 · ${t.name}`;
            tone = 'warn';
          } else if (t.role === 'replica' && t.actor === 'auto') {
            if (t.status === 'running' && t.mode === 'sync') {
              anyAutoRunning = true;
              label = `自动同步中 · ${t.name}`;
              tone = 'warn';
            } else if (t.status === 'failed' && t.mode === 'sync') {
              label = `自动同步失败 · ${t.name}${t.error ? `：${t.error}` : ''}`;
              tone = 'bad';
            }
          }
          if (label && firstCell) {
            const tag = el('span', label, `tag ${tone} ds-autosync-tag`);
            if (t.error) tag.title = t.error;
            const specsEl = firstCell.querySelector('.ds-row-specs');
            if (specsEl) firstCell.insertBefore(tag, specsEl); else firstCell.append(tag);
          }
        }
        continue;
      }
      const activeLocs = locs.filter(t => isReplicaPresent(t) || isReplicaDeleting(t));
      if (!activeLocs.length) continue;
      for (const t of activeLocs) {
        stale.push({item, t});
        if (firstCell) {
          const tag = el('span', isReplicaDeleting(t) ? `正在从 ${t.name} 删除` : `仍在 ${t.name}`, 'tag warn ds-stale-tag');
          const specsEl = firstCell.querySelector('.ds-row-specs');
          if (specsEl) firstCell.insertBefore(tag, specsEl); else firstCell.append(tag);
        }
      }
    }

    if (!stale.length) {
      if (anyAutoRunning) scheduleVisiblePoll('storage', () => showStorage(table, items), 6000, t => { stalePoll = t; });
      return;
    }
    const banner = el('section', null, 'ds-stale-banner tech');
    banner.id = 'ds-stale-replicas';
    const hasColdStale = stale.some(({t}) => t.role === 'cold');
    const hasReplicaStale = stale.some(({t}) => t.role !== 'cold');
    const bannerTitle = hasColdStale && hasReplicaStale
      ? `待清理外部存储：${count(stale.length)} 个已被取代的旧版本仍在外部存储上`
      : hasColdStale
        ? `待清理冷存储：${count(stale.length)} 个已被取代的旧版本仍在冷存储上`
        : `待清理副本：${count(stale.length)} 个已被取代的旧版本仍在存储副本上`;
    banner.append(el('h3', bannerTitle));
    const list = el('div', null, 'ds-stale-list');
    const msg = el('p', null, 'ds-compact-msg note'); msg.hidden = true;
    const setMsg = (text, isErr = false) => { msg.textContent = text || ''; msg.hidden = !text; msg.classList.toggle('task-error', isErr); };
    let unlockedAction = null;
    function showBannerUnlock(retryFn) {
      unlockedAction = retryFn;
      let form = banner.querySelector('.ds-unlock');
      if (!form) {
        form = el('form', null, 'ds-unlock');
        const input = el('input'); input.type = 'password'; input.placeholder = '输入操作口令以执行'; input.autocomplete = 'off'; input.required = true;
        const submit = el('button', '解锁并继续', 'ds-button primary'); submit.type = 'submit';
        const cancel = el('button', '取消', 'ds-button'); cancel.type = 'button';
        cancel.onclick = () => { form.remove(); unlockedAction = null; };
        form.append(el('span', '需要操作口令：', 'note'), input, submit, cancel);
        form.onsubmit = async ev => {
          ev.preventDefault();
          const pw = input.value; input.value = ''; submit.disabled = true;
          try {
            await postJson('/steer/unlock', {pw});
            form.remove(); setMsg('');
            const fn = unlockedAction; unlockedAction = null;
            if (fn) await fn();
          } catch (err) {
            setMsg(`解锁失败：${err.message}`, true);
            submit.disabled = false;
          }
        };
        banner.append(form);
      }
      form.querySelector('input')?.focus();
    }

    let anyDeleting = false;
    for (const {item, t} of stale) {
      const rid = item.result_id;
      const repName = byId.has(item.superseded_by) ? `${nameOf(byId.get(item.superseded_by))} ${byId.get(item.superseded_by).dataset?.version ?? ''}`.trim() : item.superseded_by;
      const line = el('div', null, 'ds-stale-item');
      line.dataset.result = rid;
      line.dataset.target = t.id;
      line.append(
        el('strong', `${nameOf(item)} ${item.dataset?.version ?? ''}`.trim()),
        el('span', rid, 'mono note'),
        el('span', `已被 ${repName} 取代`, 'note'),
        el('span', `${t.name}${t.actual_bytes != null ? ` · ${size(t.actual_bytes)}` : ''}`, 'tag warn'),
      );
      if (t.status === 'failed' && t.error) {
        line.append(el('span', `上次删除失败：${t.error}`, 'note task-error'));
      }
      if (isReplicaDeleting(t)) {
        anyDeleting = true;
        line.append(el('span', '正在删除…', 'note'));
        if (t.job_id) {
          const jbtn = el('button', '查看删除作业', 'ds-button'); jbtn.type = 'button';
          jbtn.onclick = () => { location.href = HGTarget.url(`/dash/jobs#job=${encodeURIComponent(t.job_id)}`); };
          line.append(jbtn);
        }
      } else if (t.available) {
        const delBtn = writeButton(`从${t.name}删除`, 'ds-button ds-danger');
        delBtn.type = 'button';
        delBtn.onclick = () => {
          const key = `${rid}::${t.id}`;
          let box = banner.querySelector(`.ds-stale-confirm[data-key="${CSS.escape(key)}"]`);
          if (box) { box.remove(); return; }
          for (const old of banner.querySelectorAll('.ds-stale-confirm')) old.remove();
          box = el('div', null, 'ds-purge-confirm ds-stale-confirm');
          box.dataset.key = key;
          const isSharedCold = t.layout === 'archive_frames';
          box.append(el('p',
            `确认从${t.name}删除已被取代的版本 ${rid}？`
            + (t.actual_files != null ? `（上次核对 ${count(t.actual_files)} 个文件 / ${size(t.actual_bytes)}）` : '')
            + (isSharedCold
              ? `只删除该版本在${t.name}中未被其他版本引用的帧文件并解除登记，被其他冷存储版本或中心缺盘版本共享的文件会自动保留，不影响中心数据与副本。`
              : `只删除该版本在${t.name}上的独立目录，不影响其他版本和中心数据。`)));
          const actions = el('div', null, 'ds-purge-actions');
          const okBtn = writeButton(`确认从${t.name}删除`, 'ds-button ds-danger'); okBtn.type = 'button';
          const cancelBtn = el('button', '取消', 'ds-button'); cancelBtn.type = 'button';
          cancelBtn.onclick = () => box.remove();
          const doDelete = async () => {
            okBtn.disabled = true; setMsg(`正在提交从${t.name}删除 ${rid} 的作业…`);
            try {
              await postJson(`/results/${encodeURIComponent(rid)}/storage/delete`, {target_id: t.id, confirm_result_id: rid});
              box.remove();
              setMsg(`已启动从${t.name}删除 ${rid} 的作业。`);
              document.dispatchEvent(new CustomEvent('hg-storage-changed', {detail: {rid}}));
              await showStorage(table, items);
            } catch (err) {
              okBtn.disabled = false;
              if (err.steer) { setMsg('从副本删除版本需要管理员操作口令。', true); showBannerUnlock(doDelete); }
              else setMsg(`删除失败：${err.message}`, true);
            }
          };
          okBtn.onclick = doDelete;
          actions.append(okBtn, cancelBtn);
          box.append(actions);
          banner.append(box);
        };
        line.append(delBtn);
      } else {
        line.append(el('span', t.unavailable_reason || '存储目标当前不可用', 'note'));
      }
      list.append(line);
    }
    banner.append(list, msg);
    const dsBox = $('datasets');
    dsBox.parentNode.insertBefore(banner, dsBox);
    if (anyDeleting || anyAutoRunning) {
      scheduleVisiblePoll('storage', () => showStorage(table, items), 6000, t => { stalePoll = t; });
    }
  }
  function specRowText(s) {
    const parts = [];
    if (s.tiers?.length) parts.push(s.tiers.map(t => t.label).join('/'));
    if (s.channels?.length) parts.push(s.channels.map(c => c.label).join('/'));
    if (s.segments) {
      parts.push(s.segments.is_sequence ? `${count(s.segments.contiguous_runs)} 连续段` : '单帧离散');
    }
    parts.push(s.timing?.present ? '含时间戳' : '无时间戳');
    if (s.qc?.available) parts.push(s.qc.verdict === 'passed' ? `QC 通过 (${count(s.qc.kept)}/${count(s.qc.evaluated)})` : `QC 告警 (${count(s.qc.kept)}/${count(s.qc.evaluated)})`);
    else parts.push('无 QC');
    return parts.join(' · ');
  }
  async function showSpecs(table) {
    let found;
    try { found = (await (readings.specs ??= json('/datasets/specs'))).items || {}; }
    catch (_) { found = {}; }
    if (!table.isConnected) return;
    if (!specsReady) {
      for (const [id, spec] of Object.entries(found)) specsById.set(id, spec);
      specsReady = true;
    }
    const byId = new Map(currentItems.map(it => [it.result_id, it]));
    for (const box of drawer.querySelectorAll('.channel-panel')) box.replaceWith(checkChannels(byId.get(box.dataset.rid)));
    const meter = table.querySelector('.channel-track');
    if (meter) meter.replaceWith(track(currentItems.filter(it => inStatus(it) && inGroup(it,position.os,position.game))));
    for (const node of table.querySelectorAll('.ds-version')) {
      const item = byId.get(node.dataset.result);
      const s = specsById.get(item.result_id);
      node.querySelector('.ds-chips').replaceWith(channelChips(item));
      if (s?.frames != null) node.querySelector('.ds-frames').textContent = frames(s.frames);
      if (s?.scenes?.count) node.querySelector('.ds-scenes').textContent = s.scenes.count + ' 个场景';
      if (s) node.querySelector('.ds-row-specs').textContent = specRowText(s);
    }
  }
  async function showSamples(table) {
    let found;
    try { found = (await (readings.samples ??= json(readings.forceRefresh ? '/datasets/samples?refresh=1' : '/datasets/samples'))).items || {}; } catch (_) { return; }
    if (!table.isConnected) return;
    sampleObserver = new IntersectionObserver((entries, observer) => {
      for (const {target, isIntersecting} of entries) {
        if (!isIntersecting || !target.isConnected || target.closest('[hidden]')) continue;
        observer.unobserve(target);
        target.src = target.dataset.src;
      }
    }, {root:canvas,rootMargin:'480px 0px'});
    for (const box of table.querySelectorAll('.ds-samples')) {
      const rid = box.dataset.rid;
      const chosen = found[rid];
      if (!chosen?.length) continue;
      for (const sample of chosen) {
        const figure = el('figure', null, 'ds-sample'), image = el('img');
        const src = catalog.thumbnail(sample.url);
        if (!src) continue;
        Object.assign(image, {alt: sample.label, loading: 'lazy', decoding: 'async'});
        image.dataset.src = HGTarget.url(src);
        sampleObserver.observe(image);
        image.onerror = () => { figure.remove(); box.hidden = !box.children.length; };
        const preview = el('button');
        preview.type = 'button';
        preview.onclick = () => sampleZoom(image, sample, rid);
        preview.append(image);
        const caption = el('figcaption', sample.label);
        caption.title = '轻载缩略图';
        figure.append(preview, caption);
        box.append(figure);
      }
      box.hidden = !box.children.length;
    }
  }
  function showMessage(text, retry) {
    const box = $('message'); box.hidden = !text; box.textContent = text || ''; box.classList.toggle('task-error', !!retry);
    if (retry) { const again = el('button', '重试', 'ghost'); again.type = 'button'; again.onclick = retry; box.append(' ', again); }
  }
  async function load(forceRefresh = false) {
    $('refresh').disabled = true;
    try {
      const node = await HGTarget.ready();
      if (!node.capabilities?.includes('results.index-v1')) return showMessage('这个节点读不了数据集。');
      const [items] = await Promise.all([readCatalog(),
        json('/access').then(value => { access = value; }, () => { access = null; }),
        json('/nodes').then(value => { computers = new Map((value.items || []).map(item => [item.node_id, item.name])); }, () => {}),
        json('/phones').then(value => {
          models = new Map();
          for (const phone of value.items || []) {
            const seen = phone.observation || {}, model = phone.display_model || [seen.brand, seen.model || phone.model].filter(Boolean).join(' ');
            if (model) for (const name of [phone.serial, phone.device_id, ...(phone.aliases || [])]) if (name) models.set(name, model);
          }
        }, () => {}),
        json('/games').then(value => {
          games = new Map();
          for (const entry of value.items || []) {
            const app = entry.manifest?.application?.package, title = (entry.title || entry.manifest?.title || '').split(/ \/ | · /)[0].trim();
            if (app && title && !games.has(app)) games.set(app, title);
          }
        }, () => {})]);
      render(items, forceRefresh);
      if (document.documentElement.classList.contains('show-tech')) loadUnreferencedJobs();
    } catch (error) { showMessage(`数据集没读出来：${error.message}`, () => load(forceRefresh)); }
    finally { $('refresh').disabled = false; }
  }

  // ── Center space cleanup: unreferenced jobs, purged capture leftovers, legacy archive trees (offload to cold / discard / batch) ──
  const cleanupFilter = {category: 'all', minMb: '', endedBefore: ''};
  let cleanupPoll = null;
  async function loadUnreferencedJobs(notice = '') {
    const box = $('unreferenced-jobs');
    if (!box) return;
    if (cleanupPoll) { clearTimeout(cleanupPoll); cleanupPoll = null; }
    const params = new URLSearchParams({limit: '100', category: cleanupFilter.category || 'all'});
    const minMbNum = Number(cleanupFilter.minMb);
    if (cleanupFilter.minMb !== '' && Number.isFinite(minMbNum) && minMbNum > 0) {
      params.set('min_bytes', String(Math.round(minMbNum * 1024 * 1024)));
    }
    if (cleanupFilter.endedBefore) params.set('ended_before', cleanupFilter.endedBefore);
    let data;
    try { data = await json(`/jobs/unreferenced-outputs?${params}`); }
    catch (_) { box.hidden = true; return; }

    const items = data.cleanup_items || data.items || [];
    const recentDiscards = data.recent_discards || [];
    const recentOffloads = data.recent_offloads || [];
    const recentArchiveDiscards = data.recent_archive_discards || [];
    const unknownRefs = data.unknown_references || [];
    const activeOffloads = data.active_offload_jobs || [];
    const coldTargets = (data.cold_targets || []).filter(t => t.available);
    const defaultCold = coldTargets[0] || null;
    const discardBlocked = !!(data.discard_blocked || unknownRefs.length);
    const hasFilter = cleanupFilter.category !== 'all' || !!cleanupFilter.minMb || !!cleanupFilter.endedBefore;
    const offloadedCount = data.summary?.offloaded_job?.count ?? (data.offloaded_job_items || []).length;
    if (
      !items.length && !offloadedCount && !recentDiscards.length && !recentOffloads.length
      && !recentArchiveDiscards.length && !unknownRefs.length && !activeOffloads.length
      && !notice && !hasFilter
    ) {
      box.hidden = true;
      box.replaceChildren();
      return;
    }

    const fmtTime = ts => ts ? new Date(ts * 1000).toLocaleString('zh-CN', {hour12: false}) : DASH;
    const CAT_META = {
      unreferenced_job: ['未引用作业', 'off'],
      purged_capture_leftover: ['采集残留', 'warn'],
      offloaded_job: ['已迁冷存储', 'warn'],
      legacy_archive: ['遗留归档', 'warn'],
    };

    box.replaceChildren();
    const head = el('div', null, 'ds-unreferenced-head');
    const title = el('h2', '中心空间清理与冷存储迁移（未引用作业 / 已精简采集残留 / 已迁冷存储 / 遗留归档目录）');
    title.id = 'unreferenced-heading';
    const sum = data.summary || {};
    const totSum = sum.total || {count: data.unreferenced_count || 0, apparent_bytes: data.unreferenced_total_bytes || 0, reclaimable_bytes: data.unreferenced_total_bytes || 0};
    const offSum = sum.offloaded_job || {count: 0, apparent_bytes: 0, reclaimable_bytes: 0};
    const activeSum = cleanupFilter.category === 'offloaded_job' ? offSum : totSum;
    const sumParts = [
      `筛选命中 ${count(data.cleanup_count ?? items.length)} 项`,
      cleanupFilter.category === 'offloaded_job'
        ? `可释放冷存储 ${size(activeSum.reclaimable_bytes)}`
        : `可释放 ${size(activeSum.reclaimable_bytes)}`,
    ];
    if (activeSum.apparent_bytes !== activeSum.reclaimable_bytes) {
      sumParts.push(`表观 ${size(activeSum.apparent_bytes)}`);
    }
    const summaryEl = el('span', sumParts.join(' · '), 'note');
    const reloadBtn = el('button', '刷新列表', 'ghost'); reloadBtn.type = 'button';
    reloadBtn.onclick = () => loadUnreferencedJobs();
    const right = el('div', null, 'ds-storage-row');
    right.append(summaryEl, reloadBtn);
    head.append(title, right);
    box.append(head);

    // Filter bar
    const filterBar = el('form', null, 'ds-cleanup-filters');
    const catSel = document.createElement('select');
    catSel.id = 'cleanup-category';
    for (const [val, lbl] of [
      ['all', `全部中心可清理项（${count(totSum.count)}）`],
      ['unreferenced_job', `未引用作业（${count(sum.unreferenced_job?.count ?? data.unreferenced_count ?? 0)}）`],
      ['purged_capture_leftover', `已精简采集残留（${count(sum.purged_capture_leftover?.count ?? 0)}）`],
      ['offloaded_job', `已迁冷存储（${count(offSum.count)}，${size(offSum.reclaimable_bytes)}）`],
      ['legacy_archive', `遗留归档目录（${count(sum.legacy_archive?.count ?? 0)}）`],
    ]) {
      const opt = document.createElement('option'); opt.value = val; opt.textContent = lbl;
      if (val === cleanupFilter.category) opt.selected = true;
      catSel.append(opt);
    }
    const minInput = document.createElement('input');
    minInput.id = 'cleanup-min-mb'; minInput.type = 'number'; minInput.min = '0'; minInput.step = 'any';
    minInput.placeholder = '大小下限 (MB)'; minInput.value = cleanupFilter.minMb;
    const dateInput = document.createElement('input');
    dateInput.id = 'cleanup-ended-before'; dateInput.type = 'date';
    dateInput.value = cleanupFilter.endedBefore; dateInput.title = '完成时间早于此日期';
    const applyBtn = el('button', '筛选', 'ds-button'); applyBtn.type = 'submit';
    const resetBtn = el('button', '重置', 'ghost'); resetBtn.type = 'button';
    resetBtn.onclick = () => {
      cleanupFilter.category = 'all'; cleanupFilter.minMb = ''; cleanupFilter.endedBefore = '';
      loadUnreferencedJobs();
    };
    filterBar.onsubmit = ev => {
      ev.preventDefault();
      cleanupFilter.category = catSel.value;
      cleanupFilter.minMb = minInput.value.trim();
      cleanupFilter.endedBefore = dateInput.value.trim();
      loadUnreferencedJobs();
    };
    filterBar.append(
      el('label', '类别：', 'note'), catSel,
      el('label', '最小(MB)：', 'note'), minInput,
      el('label', '早于日期：', 'note'), dateInput,
      applyBtn, resetBtn,
    );
    box.append(filterBar);

    const msg = el('p', null, 'ds-compact-msg note'); msg.hidden = true;
    const setMsg = (text, isErr = false) => { msg.textContent = text || ''; msg.hidden = !text; msg.classList.toggle('task-error', isErr); };
    if (notice) setMsg(notice);
    let unlockedAction = null;
    function showDiscardUnlock(retryFn) {
      unlockedAction = retryFn;
      let form = box.querySelector('.ds-unlock');
      if (!form) {
        form = el('form', null, 'ds-unlock');
        const input = el('input'); input.type = 'password'; input.placeholder = '输入操作口令以执行'; input.autocomplete = 'off'; input.required = true;
        const submit = el('button', '解锁并继续', 'ds-button primary'); submit.type = 'submit';
        const cancel = el('button', '取消', 'ds-button'); cancel.type = 'button';
        cancel.onclick = () => { form.remove(); unlockedAction = null; };
        form.append(el('span', '需要操作口令：', 'note'), input, submit, cancel);
        form.onsubmit = async ev => {
          ev.preventDefault();
          const pw = input.value; input.value = ''; submit.disabled = true;
          try {
            await postJson('/steer/unlock', {pw});
            form.remove(); setMsg('');
            const fn = unlockedAction; unlockedAction = null;
            if (fn) await fn();
          } catch (err) {
            setMsg(`解锁失败：${err.message}`, true);
            submit.disabled = false;
          }
        };
        box.append(form);
      }
      form.querySelector('input')?.focus();
    }

    if (activeOffloads.length) {
      const ab = el('div', null, 'ds-stale-banner ds-active-offloads');
      ab.append(el('h3', `进行中的冷存储迁移 / 取回作业（${count(activeOffloads.length)}）`));
      for (const aj of activeOffloads) {
        const line = el('p', null, 'note mono');
        const link = el('a', aj.job_id, 'ds-compact-link');
        link.href = HGTarget.url(`/dash/jobs#job=${encodeURIComponent(aj.job_id)}`);
        line.append(link, ` · ${aj.label || aj.mode} · 状态 ${aj.queue_state}`);
        ab.append(line);
      }
      box.append(ab);
      scheduleVisiblePoll('cleanup', () => loadUnreferencedJobs(), 6000, t => { cleanupPoll = t; });
    }

    if (unknownRefs.length) {
      const warn = el('div', null, 'ds-purge-confirm ds-unknown-refs');
      warn.append(el('p',
        `存在 ${count(unknownRefs.length)} 项引用未知的平台记录（缺失、超限或解析失败），无法排除引用关系，已禁止迁移和丢弃操作：`));
      const ulist = el('div', null, 'ds-stale-list');
      for (const u of unknownRefs) {
        const line = el('p', `${u.result_id} · ${u.source || 'manifest'} · ${u.reason}`, 'note mono');
        ulist.append(line);
      }
      warn.append(ulist);
      box.append(warn);
    }

    const confirmHost = el('div');
    if (items.length) {
      const selected = new Map(); // item_id -> item
      const batchBar = el('div', null, 'ds-cleanup-batch');
      const selAllLabel = el('label', null, 'note ds-check-label');
      const selAll = document.createElement('input'); selAll.type = 'checkbox'; selAll.id = 'cleanup-select-all';
      selAllLabel.append(selAll, ' 全选当前列表');
      const selSummary = el('span', '已选 0 项', 'note');
      let coldSel = null;
      const coldOptionText = ct => {
        const sp = ct.space;
        const floorText = ct.min_free_bytes != null ? size(ct.min_free_bytes) : DASH;
        if (sp && sp.ok && sp.free_bytes != null) return `${ct.name}（剩余 ${size(sp.free_bytes)} / 保底 ${floorText}）`;
        return `${ct.name}（空间未知 / 保底 ${floorText}）`;
      };
      if (coldTargets.length > 1) {
        coldSel = document.createElement('select');
        coldSel.id = 'cleanup-cold-target';
        for (const ct of coldTargets) {
          const opt = document.createElement('option'); opt.value = ct.id; opt.textContent = coldOptionText(ct);
          coldSel.append(opt);
        }
      }
      const chosenCold = () => {
        if (!coldTargets.length) return null;
        if (coldSel) return coldTargets.find(c => c.id === coldSel.value) || coldTargets[0];
        return defaultCold;
      };
      const batchOffloadBtn = el('button', defaultCold ? `批量迁到${defaultCold.name}` : '批量迁到冷存储', 'ds-button primary ds-batch-offload-btn');
      batchOffloadBtn.type = 'button'; batchOffloadBtn.disabled = true;
      const batchDiscardBtn = el('button', '批量丢弃', 'ds-button ds-danger ds-batch-discard-btn');
      batchDiscardBtn.type = 'button'; batchDiscardBtn.disabled = true;
      if (coldSel) {
        coldSel.onchange = () => {
          const c = chosenCold();
          if (c) batchOffloadBtn.textContent = `批量迁到${c.name}`;
        };
      }

      const updateSelectionUI = () => {
        const list = [...selected.values()];
        const appBytes = list.reduce((s, it) => s + (it.apparent_bytes ?? it.out_bytes ?? 0), 0);
        const recBytes = list.reduce((s, it) => s + (it.reclaimable_bytes ?? it.out_bytes ?? 0), 0);
        selSummary.textContent = list.length
          ? `已选 ${count(list.length)} 项 · 表观 ${size(appBytes)} · 真实可释放 ${size(recBytes)}`
          : '已选 0 项';
        const allOffloadable = list.length > 0 && list.every(it => it.can_offload) && !!chosenCold();
        const allDiscardable = list.length > 0 && list.every(it => it.can_discard);
        batchOffloadBtn.disabled = !access?.steer || !HGTarget.canWrite() || discardBlocked || !allOffloadable;
        batchDiscardBtn.disabled = !access?.steer || !HGTarget.canWrite() || discardBlocked || !allDiscardable;
        selAll.checked = items.length > 0 && list.length === items.length;
      };

      const openBatchConfirm = action => {
        const list = [...selected.values()];
        if (!list.length || discardBlocked) return;
        const cold = chosenCold();
        if (action === 'offload' && !cold) return;
        confirmHost.replaceChildren();
        const cbox = el('div', null, 'ds-purge-confirm ds-batch-confirm');
        cbox.dataset.action = action;
        const appBytes = list.reduce((s, it) => s + (it.apparent_bytes ?? it.out_bytes ?? 0), 0);
        const recBytes = list.reduce((s, it) => s + (it.reclaimable_bytes ?? it.out_bytes ?? 0), 0);
        const jobIds = list.filter(it => it.job_id).map(it => it.job_id);
        const archiveTrees = list.filter(it => it.tree_name).map(it => it.tree_name);
        if (action === 'offload') {
          cbox.append(el('p',
            `确认批量迁到冷存储「${cold.name}」：共 ${count(list.length)} 项，`
            + `表观 ${size(appBytes)}，真实可释放 ${size(recBytes)}？`
            + '系统将逐作业拷贝并逐文件核对字节数，通过后才删中心副本，并按作业逐条写入审计记录（采集残留会自动保留受引用来源文件）。'));
        } else {
          const jobItems = list.filter(it => it.job_id);
          const allColdJobs = jobItems.length > 0 && jobItems.every(it => it.category === 'offloaded_job');
          const leftoverCount = jobItems.filter(it => it.category === 'purged_capture_leftover').length;
          const unrefCount = jobItems.filter(it => it.category !== 'offloaded_job' && it.category !== 'purged_capture_leftover').length;
          const batchScope = allColdJobs ? 'cold' : 'center';
          const anyLingeringCold = !allColdJobs && list.some(it => it.has_cold_copy);
          cbox.dataset.scope = batchScope;
          let targetBreakdown = '';
          if (allColdJobs) {
            const byTarget = new Map();
            for (const it of list) {
              const tkey = it.cold_target_id || '';
              const tname = it.cold_target_name || tkey || '未知目标';
              const cur = byTarget.get(tkey) || {name: tname, n: 0, bytes: 0};
              cur.n += 1;
              cur.bytes += (it.reclaimable_bytes ?? it.out_bytes ?? 0);
              byTarget.set(tkey, cur);
            }
            targetBreakdown = '目标分布：' + [...byTarget.values()]
              .map(v => `冷存储「${v.name}」（${count(v.n)} 项，${size(v.bytes)}）`).join('、') + '。';
          }
          const parts = [];
          if (allColdJobs) {
            parts.push(`${count(jobIds.length)} 个冷存储作业副本（仅删所选目标上的冷存储副本目录，不动其他冷存储或中心目录）`);
          } else {
            if (unrefCount) parts.push(`${count(unrefCount)} 个中心未引用作业（仅删中心 _jobs/<id>/out）`);
            if (leftoverCount) parts.push(`${count(leftoverCount)} 个已精简采集残留（仅删未入清单残留文件，中心自动保留受引用来源文件）`);
          }
          if (archiveTrees.length) parts.push(`${count(archiveTrees.length)} 个遗留归档目录`);
          cbox.append(el('p',
            `确认批量丢弃：共 ${count(list.length)} 项（${parts.join('，')}），表观 ${size(appBytes)}，真实可释放 ${size(recBytes)}？`
            + targetBreakdown
            + (anyLingeringCold ? '其中部分作业在冷存储仍有历史副本，本次仅删除中心目录并保留冷存储副本。' : '')
            + '操作不可恢复，审计按作业/目录逐条记录。'));
        }
        const noteInput = el('input', null, 'ds-discard-note');
        noteInput.type = 'text'; noteInput.maxLength = 500;
        noteInput.placeholder = action === 'offload' ? '说明（可选，例如：常规腾空间迁冷存储）' : '说明（可选，例如：确认无用试跑清理）';
        const actions = el('div', null, 'ds-purge-actions');
        const okBtn = el('button',
          action === 'offload' ? `确认批量迁到${cold.name}（${count(list.length)} 项）` : `确认批量丢弃（${count(list.length)} 项）`,
          action === 'offload' ? 'ds-button primary' : 'ds-button ds-danger');
        okBtn.type = 'button';
        const cancelBtn = el('button', '取消', 'ds-button'); cancelBtn.type = 'button';
        cancelBtn.onclick = () => cbox.remove();
        const doBatch = async () => {
          okBtn.disabled = true;
          setMsg(action === 'offload' ? `正在提交批量迁冷存储作业（${count(list.length)} 项）…` : `正在批量丢弃（${count(list.length)} 项）…`);
          try {
            const body = {
              action,
              confirm_count: list.length,
            };
            if (action === 'offload') {
              body.job_ids = jobIds;
              body.archive_trees = archiveTrees;
              if (cold) body.target_id = cold.id;
            } else if (cbox.dataset.scope === 'cold') {
              body.scope = 'cold';
              body.cold_copies = list.map(it => ({job_id: it.job_id, target_id: it.cold_target_id}));
            } else {
              body.job_ids = jobIds;
              body.archive_trees = archiveTrees;
              if (jobIds.length) body.scope = 'center';
            }
            if (noteInput.value.trim()) body.note = noteInput.value.trim();
            const rec = await postJson('/jobs/cleanup/batch', body);
            cbox.remove();
            if (action === 'offload') {
              await loadUnreferencedJobs(`已启动批量迁冷存储作业 ${rec.job?.id || ''}（共 ${count(rec.count)} 项，预计释放 ${size(rec.reclaimable_bytes)}）。`);
            } else {
              await loadUnreferencedJobs(`已完成批量丢弃（共 ${count(rec.count)} 项，删除 ${count(rec.deleted_files)} 个文件，表观 ${size(rec.apparent_bytes)}，真实释放 ${size(rec.reclaimable_bytes)}），已逐条记入审计。`);
              if (rec.cold_deleted_bytes > 0) refreshStaleReplicas(true);
            }
          } catch (err) {
            okBtn.disabled = false;
            if (err.steer) { setMsg('批量清理需要管理员操作口令。', true); showDiscardUnlock(doBatch); }
            else setMsg(`批量操作失败：${err.message}`, true);
          }
        };
        okBtn.onclick = doBatch;
        actions.append(okBtn, cancelBtn);
        cbox.append(noteInput, actions);
        confirmHost.append(cbox);
      };
      batchOffloadBtn.onclick = () => openBatchConfirm('offload');
      batchDiscardBtn.onclick = () => openBatchConfirm('discard');

      batchBar.append(selAllLabel, selSummary);
      if (coldSel) batchBar.append(coldSel);
      batchBar.append(batchOffloadBtn, batchDiscardBtn);

      const wrap = el('div', null, 'ds-scroll'), table = el('table', null, 'ds-unref-table');
      const thead = el('thead'), htr = el('tr');
      for (const [label, cls] of [[''], ['类别'], ['ID / 目录'], ['命令 / 说明'], ['完成时间'], ['可释放 / 表观', 'num'], ['文件数', 'num'], ['操作']]) {
        htr.append(el('th', label, cls));
      }
      thead.append(htr); table.append(thead);
      const tbody = el('tbody');
      const rowChecks = [];
      for (const item of items) {
        const tr = el('tr');
        const itemId = item.item_id || (item.job_id ? `job:${item.job_id}` : `archive:${item.tree_name}`);
        if (item.job_id) tr.dataset.job = item.job_id;
        if (item.cold_target_id) tr.dataset.target = item.cold_target_id;
        if (item.tree_name) tr.dataset.archiveTree = item.tree_name;
        tr.dataset.category = item.category || 'unreferenced_job';

        const cbTd = el('td');
        const cb = document.createElement('input');
        cb.type = 'checkbox'; cb.className = 'ds-cleanup-check';
        cb.onchange = () => {
          if (cb.checked) selected.set(itemId, item); else selected.delete(itemId);
          updateSelectionUI();
        };
        rowChecks.push([cb, itemId, item]);
        cbTd.append(cb);

        const [catWord, catTone] = CAT_META[item.category] || ['未引用作业', 'off'];
        const catTd = el('td');
        catTd.append(el('span', catWord, `tag ${catTone}`));

        const idTd = el('td');
        if (item.job_id) {
          const link = el('a', item.job_id, 'ds-compact-link mono');
          link.href = HGTarget.url(`/dash/jobs#job=${encodeURIComponent(item.job_id)}`);
          idTd.append(link);
        } else {
          idTd.append(el('span', `archive/${item.tree_name}/`, 'mono'));
        }

        const descTd = el('td', null, 'ds-unref-label');
        if (item.category === 'legacy_archive') {
          descTd.textContent = `遗留硬链接树（与 frames/ 共享 ${size(item.shared_with_frames_bytes)}，删后不影响现行归档）`;
        } else {
          const mainDesc = [item.bin, item.label].filter(Boolean).join(' · ') || DASH;
          descTd.append(el('div', mainDesc));
          if (item.category === 'purged_capture_leftover') {
            const note = el('div',
              `已精简原始采集残留（关联数据集 ${(item.datasets || []).slice(0, 2).join('、')}`
              + (item.protected_files ? `；中心自动保留受引用文件 ${count(item.protected_files)} 个` : '') + '）',
              'note');
            descTd.append(note);
          } else if (item.category === 'offloaded_job') {
            const availNote = item.cold_available ? '' : '（冷存储当前不可用，暂不可丢弃）';
            const modePrefix = item.offload_mode === 'leftover' ? '非引用采集残留' : '';
            const stateNote = item.cold_state === 'restored_lingering'
              ? `${modePrefix}已取回至中心，冷存储仍留有历史副本：`
              : item.cold_state === 'historical_copy'
                ? `${modePrefix}历史冷存储副本：`
                : `${modePrefix}已迁至冷存储`;
            const partialNote = item.discard_status === 'partial_failed' || item.discard_status === 'unverified_deleted'
              ? ` · 上次丢弃未核验完成（已删 ${size(item.discard_deleted_bytes)} / 计划 ${size(item.discard_planned_bytes)}，可重试继续完成）`
              : '';
            descTd.append(el('div',
              `${stateNote}「${item.cold_target_name || item.cold_target_id}」（${item.cold_rel_path || ''}）${availNote}${partialNote}`,
              'note'));
          } else {
            const extra = [];
            if (item.outcome) extra.push(`结果：${item.outcome}`);
            if (item.has_cold_copy) {
              const coldNames = (item.cold_targets && item.cold_targets.length)
                ? item.cold_targets.map(c => c.target_name || c.target_id).join('、')
                : (item.cold_target_name || item.cold_target_id);
              extra.push(`冷存储「${coldNames}」仍有历史副本`);
            }
            if (extra.length) descTd.append(el('div', extra.join(' · '), 'note'));
          }
        }

        const sizeTd = el('td', null, 'num');
        const recB = item.reclaimable_bytes ?? item.out_bytes ?? 0;
        const appB = item.apparent_bytes ?? item.out_bytes ?? 0;
        const sbox = el('div', null, 'ds-size-cell');
        sbox.append(el('span', size(recB), 'ds-size-primary'));
        if (appB !== recB) {
          sbox.append(el('span', `表观 ${size(appB)}`, 'ds-size-apparent'));
        }
        sizeTd.append(sbox);

        const actTd = el('td');
        const actWrap = el('div', null, 'ds-storage-row');
        if (item.can_offload && item.job_id) {
          const offBtn = writeButton('迁冷存储', 'ds-button'); offBtn.type = 'button';
          if (discardBlocked) offBtn.disabled = true;
          offBtn.onclick = () => {
            if (discardBlocked) return;
            const cold = chosenCold();
            if (!cold) return;
            let cbox = confirmHost.querySelector(`.ds-offload-confirm[data-job="${CSS.escape(item.job_id)}"]`);
            if (cbox) { cbox.remove(); return; }
            confirmHost.replaceChildren();
            cbox = el('div', null, 'ds-purge-confirm ds-offload-confirm');
            cbox.dataset.job = item.job_id;
            cbox.append(el('p',
              `确认将作业 ${item.job_id} 的${item.category === 'purged_capture_leftover' ? '非引用采集残留' : '输出'}（${size(recB)}，${count(item.out_files)} 个文件）迁到冷存储「${cold.name}」？`
              + '系统会先拷到冷存储并逐文件核对，通过后再删除中心副本，作业页会记录冷存储位置和取回入口。'));
            const noteInput = el('input', null, 'ds-discard-note');
            noteInput.type = 'text'; noteInput.maxLength = 500;
            noteInput.placeholder = '说明（可选）';
            const actions = el('div', null, 'ds-purge-actions');
            const okBtn = writeButton(`确认迁到${cold.name}`, 'ds-button primary'); okBtn.type = 'button';
            const cancelBtn = el('button', '取消', 'ds-button'); cancelBtn.type = 'button';
            cancelBtn.onclick = () => cbox.remove();
            const doOffload = async () => {
              okBtn.disabled = true; setMsg(`正在提交作业 ${item.job_id} 迁到${cold.name}的任务…`);
              try {
                const body = {confirm_job_id: item.job_id, target_id: cold.id};
                if (noteInput.value.trim()) body.note = noteInput.value.trim();
                const rec = await postJson(`/jobs/${encodeURIComponent(item.job_id)}/offload-output`, body);
                cbox.remove();
                await loadUnreferencedJobs(`已启动迁移作业 ${rec.job?.id || ''}，将 ${item.job_id} 迁到${cold.name}。`);
              } catch (err) {
                okBtn.disabled = false;
                if (err.steer) { setMsg('迁到冷存储需要管理员操作口令。', true); showDiscardUnlock(doOffload); }
                else setMsg(`迁移失败：${err.message}`, true);
              }
            };
            okBtn.onclick = doOffload;
            actions.append(okBtn, cancelBtn);
            cbox.append(noteInput, actions);
            confirmHost.append(cbox);
          };
          actWrap.append(offBtn);
        }

        if (item.can_discard && item.job_id) {
          const isCold = item.category === 'offloaded_job';
          const isLeftover = item.category === 'purged_capture_leftover';
          const isResume = isCold && (item.discard_status === 'partial_failed' || item.discard_status === 'unverified_deleted');
          const delBtn = writeButton(isResume ? '继续丢弃冷副本' : (isCold ? '丢弃冷副本' : (isLeftover ? '丢弃残留' : '丢弃')), 'ds-button ds-danger'); delBtn.type = 'button';
          if (discardBlocked) {
            delBtn.disabled = true;
            delBtn.title = '存在引用未知的已登记结果，暂时不可丢弃';
          }
          delBtn.onclick = () => {
            if (discardBlocked) return;
            const targetKey = isCold ? (item.cold_target_id || '') : '';
            let cbox = confirmHost.querySelector(
              `.ds-discard-confirm[data-job="${CSS.escape(item.job_id)}"][data-target="${CSS.escape(targetKey)}"]`
            );
            if (cbox) { cbox.remove(); return; }
            confirmHost.replaceChildren();
            cbox = el('div', null, 'ds-purge-confirm ds-discard-confirm');
            cbox.dataset.job = item.job_id;
            cbox.dataset.target = targetKey;
            const coldNames = (item.cold_targets && item.cold_targets.length)
              ? item.cold_targets.map(c => c.target_name || c.target_id).join('、')
              : (item.cold_target_name || item.cold_target_id);
            cbox.append(el('p', isCold
              ? `确认${isResume ? '继续' : ''}丢弃冷存储「${item.cold_target_name || item.cold_target_id}」中作业 ${item.job_id} 的副本（${item.cold_rel_path || ''}，${size(item.out_bytes)}，${count(item.out_files)} 个文件）？`
                + (isResume ? `上次删除中途失败（已删 ${size(item.discard_deleted_bytes)} / 计划 ${size(item.discard_planned_bytes)}），继续将接续原审计记录完成剩余清理。` : '')
                + '将仅永久删除该冷存储目标上的副本目录，不动其他冷存储或中心目录，保留中心 meta.json 与执行日志，操作不可恢复。'
              : isLeftover
                ? `确认丢弃已精简采集作业 ${item.job_id} 的未引用残留（${size(item.out_bytes)}，${count(item.out_files)} 个文件）？`
                  + '将仅删除未入清单的残留文件以释放中心空间'
                  + (item.protected_files ? `，中心自动保留 ${count(item.protected_files)} 个受引用来源文件` : '')
                  + '，保留 meta.json 与执行日志，操作不可恢复。'
                : `确认丢弃未登记作业 ${item.job_id} 的中心输出目录（${size(item.out_bytes)}，${count(item.out_files)} 个文件）？`
                  + '将仅删除中心 _jobs/<id>/out 下的全部文件以释放中心空间'
                  + (item.has_cold_copy ? `（冷存储「${coldNames}」上的历史副本将保留，如需清理请切换至「已迁冷存储」类别）` : '')
                  + '，保留 meta.json 与执行日志，操作不可恢复。'));
            const noteInput = el('input', null, 'ds-discard-note');
            noteInput.type = 'text'; noteInput.maxLength = 500;
            noteInput.placeholder = isCold ? '说明（可选，例如：用户批准释放冷存储空间）' : (isLeftover ? '说明（可选，例如：清理已精简采集拒收残留）' : '说明（可选，例如：采集异常重采）');
            const actions = el('div', null, 'ds-purge-actions');
            const okBtn = writeButton(`确认丢弃 ${item.job_id}`, 'ds-button ds-danger'); okBtn.type = 'button';
            const cancelBtn = el('button', '取消', 'ds-button'); cancelBtn.type = 'button';
            cancelBtn.onclick = () => cbox.remove();
            const doDiscard = async () => {
              okBtn.disabled = true; setMsg(`正在丢弃作业 ${item.job_id} 的${isLeftover ? '采集残留' : '输出'}…`);
              try {
                const body = isCold
                  ? {confirm_job_id: item.job_id, scope: 'cold', target_id: item.cold_target_id}
                  : {confirm_job_id: item.job_id, scope: 'center'};
                if (noteInput.value.trim()) body.note = noteInput.value.trim();
                const rec = await postJson(`/jobs/${encodeURIComponent(item.job_id)}/discard-output`, body);
                cbox.remove();
                await loadUnreferencedJobs(`已丢弃作业 ${rec.job_id} 的${isCold ? '冷存储副本' : (isLeftover ? '非引用采集残留' : '输出')}（释放 ${size(rec.deleted_bytes)}，${count(rec.deleted_files)} 个文件），已写入审计记录。`);
                if (rec.cold_deleted_bytes > 0) refreshStaleReplicas(true);
              } catch (err) {
                okBtn.disabled = false;
                if (err.steer) { setMsg('丢弃作业输出需要管理员操作口令。', true); showDiscardUnlock(doDiscard); }
                else setMsg(`丢弃失败：${err.message}`, true);
              }
            };
            okBtn.onclick = doDiscard;
            actions.append(okBtn, cancelBtn);
            cbox.append(noteInput, actions);
            confirmHost.append(cbox);
          };
          actWrap.append(delBtn);
        }

        if (item.can_discard && item.tree_name) {
          const delBtn = writeButton('丢弃', 'ds-button ds-danger'); delBtn.type = 'button';
          if (discardBlocked) delBtn.disabled = true;
          delBtn.onclick = () => {
            if (discardBlocked) return;
            let cbox = confirmHost.querySelector(`.ds-archive-discard-confirm[data-tree="${CSS.escape(item.tree_name)}"]`);
            if (cbox) { cbox.remove(); return; }
            confirmHost.replaceChildren();
            cbox = el('div', null, 'ds-purge-confirm ds-archive-discard-confirm');
            cbox.dataset.tree = item.tree_name;
            cbox.append(el('p',
              `确认丢弃遗留归档目录 archive/${item.tree_name}/（${count(item.files)} 个文件，表观 ${size(item.apparent_bytes)}，扣除与 frames/ 硬链接后真实可释放 ${size(item.reclaimable_bytes)}）？`
              + '该目录不被任何已登记数据集引用，删除不会影响 frames/ 下的现行数据。'));
            const noteInput = el('input', null, 'ds-discard-note');
            noteInput.type = 'text'; noteInput.maxLength = 500;
            noteInput.placeholder = '说明（可选，例如：清理旧手工硬链接树）';
            const actions = el('div', null, 'ds-purge-actions');
            const okBtn = writeButton(`确认丢弃 ${item.tree_name}`, 'ds-button ds-danger'); okBtn.type = 'button';
            const cancelBtn = el('button', '取消', 'ds-button'); cancelBtn.type = 'button';
            cancelBtn.onclick = () => cbox.remove();
            const doTreeDiscard = async () => {
              okBtn.disabled = true; setMsg(`正在丢弃遗留归档目录 ${item.tree_name}…`);
              try {
                const body = {confirm_tree_name: item.tree_name};
                if (noteInput.value.trim()) body.note = noteInput.value.trim();
                const rec = await postJson(`/archive-trees/${encodeURIComponent(item.tree_name)}/discard`, body);
                cbox.remove();
                await loadUnreferencedJobs(`已丢弃遗留归档目录 ${rec.tree_name}（表观 ${size(rec.apparent_bytes)}，真实释放 ${size(rec.reclaimable_bytes)}），已记入审计。`);
              } catch (err) {
                okBtn.disabled = false;
                if (err.steer) { setMsg('丢弃遗留归档目录需要管理员操作口令。', true); showDiscardUnlock(doTreeDiscard); }
                else setMsg(`丢弃失败：${err.message}`, true);
              }
            };
            okBtn.onclick = doTreeDiscard;
            actions.append(okBtn, cancelBtn);
            cbox.append(noteInput, actions);
            confirmHost.append(cbox);
          };
          actWrap.append(delBtn);
        }
        actTd.append(actWrap);

        tr.append(
          cbTd,
          catTd,
          idTd,
          descTd,
          el('td', fmtTime(item.ended || item.started || item.mtime)),
          sizeTd,
          el('td', count(item.out_files ?? item.files), 'num'),
          actTd,
        );
        tbody.append(tr);
      }
      selAll.onchange = () => {
        selected.clear();
        for (const [cb, itemId, item] of rowChecks) {
          cb.checked = selAll.checked;
          if (selAll.checked) selected.set(itemId, item);
        }
        updateSelectionUI();
      };
      table.append(tbody); wrap.append(table);
      box.append(batchBar, confirmHost, msg, wrap);
    } else {
      box.append(confirmHost, msg, el('p', '当前筛选条件下没有可清理项。', 'note'));
    }

    if (recentOffloads.length) {
      const obox = el('div', null, 'ds-purge-history ds-offload-history');
      obox.append(el('p', '最近冷存储迁移 / 取回记录：', 'note'));
      for (const h of recentOffloads.slice(0, 10)) {
        const line = el('p', null, 'note mono');
        const link = el('a', h.job_id, 'ds-compact-link');
        link.href = HGTarget.url(`/dash/jobs#job=${encodeURIComponent(h.job_id)}`);
        const verb = h.mode === 'restored'
          ? '取回'
          : h.mode === 'discarded'
            ? '丢弃冷副本'
            : h.mode === 'discard_failed'
              ? '丢弃冷副本部分失败'
              : h.mode === 'discard_unverified'
                ? '丢弃冷副本待核验'
                : h.mode === 'discard_pending'
                  ? '丢弃冷副本中'
                  : h.mode === 'leftover' ? '迁残留' : '迁冷存储';
        line.append(
          `${fmtTime(h.at)} · ${h.actor} ${verb} `, link,
          ` → ${h.target_name}（${size(h.offloaded_bytes)}，${count(h.offloaded_files)} 文件）`
          + (h.note ? ` · ${h.note}` : ''),
        );
        obox.append(line);
      }
      box.append(obox);
    }

    if (recentDiscards.length || recentArchiveDiscards.length) {
      const hbox = el('div', null, 'ds-purge-history ds-discard-history');
      hbox.append(el('p', '最近丢弃记录：', 'note'));
      for (const h of recentDiscards.slice(0, 10)) {
        const line = el('p', null, 'note mono');
        const link = el('a', h.job_id, 'ds-compact-link');
        link.href = HGTarget.url(`/dash/jobs#job=${encodeURIComponent(h.job_id)}`);
        const partial = h.status === 'partial_failed' || h.status === 'unverified_deleted';
        const verb = h.scope === 'cold'
          ? (partial ? '丢弃冷副本部分失败' : '丢弃冷副本')
          : (partial ? '丢弃部分失败' : '丢弃');
        const sizeText = partial
          ? `已删 ${size(h.deleted_bytes)} / 计划 ${size(h.planned_bytes)}（${count(h.deleted_files)}/${count(h.planned_files)} 文件`
          : `释放 ${size(h.deleted_bytes)}（${count(h.deleted_files)} 个文件`;
        line.append(
          `${fmtTime(h.at)} · ${h.actor} ${verb} `, link,
          ` · ${sizeText}`
          + (h.cold_target_name || h.cold_target_id ? `，冷存储 ${h.cold_target_name || h.cold_target_id}` : '')
          + '）'
          + (h.error ? ` · 错误：${h.error}` : '')
          + (h.note ? ` · ${h.note}` : ''),
        );
        hbox.append(line);
      }
      for (const a of recentArchiveDiscards.slice(0, 10)) {
        hbox.append(el('p',
          `${fmtTime(a.at)} · ${a.actor} 丢弃归档目录 archive/${a.tree_name}/ · 表观 ${size(a.apparent_bytes)}，真实释放 ${size(a.reclaimable_bytes)}（${count(a.deleted_files)} 个文件）`
          + (a.note ? ` · ${a.note}` : ''),
          'note mono'));
      }
      box.append(hbox);
    }
    box.hidden = false;
  }

  function section(title) { const box = el('section', null, 'ds-section'); box.append(el('h3', title)); return box; }
  function signoffRow(rs) {
    const latest = rs.latest || rs;
    const rtRow = el('div', null, 'ds-storage-row ds-rt-detail');
    const k = auditKey(rs);
    const reason = rejectionText(rs);
    if (reason) rtRow.append(el('div', reason, 'ds-reason'));
    const note = latest.note ?? rs.signoff_note;
    if (note) rtRow.append(el('div', '签审原文：' + note, 'ds-signoff-note tech'));
    const rtParts = [];
    if (latest.signer_actor) rtParts.push(`签审人 ${latest.signer_actor}`);
    if (latest.verdict) rtParts.push(`结论 ${latest.verdict}`);
    if (rs.manifest_matches === true) rtParts.push('manifest_sha256 一致');
    else if (latest.manifest_sha256 || latest.verdict || k === 'stale') rtParts.push('manifest_sha256 未通过校验');
    else rtParts.push('暂无签审摘要');
    if (k !== 'approved') rtParts.push('#258 硬锁 · 禁止同步交付机');
    if (latest.audit_git_commit) rtParts.push(`门禁版本 ${latest.audit_git_commit.slice(0, 7)}`);
    if (rtParts.length) rtRow.append(el('span', rtParts.join(' · '), 'ds-compact-summary tech'));
    return rtRow;
  }

  const tabs = [...$('ds-tabs').children];
  function switchTab(tab) {
    for (const b of tabs) {
      const active = b === tab;
      b.setAttribute('aria-selected',String(active));
      b.tabIndex = active ? 0 : -1;
      $(b.getAttribute('aria-controls')).hidden = !active;
    }
    if (tab.id === 'downloads-tab') startReport();
    drawer.scrollTop = 0;
  }
  tabs.forEach((b,i) => {
    b.onclick = () => switchTab(b);
    b.onkeydown = e => {
      const next = {ArrowLeft:(i+2)%3,ArrowRight:(i+1)%3,Home:0,End:2}[e.key];
      if (next == null) return;
      e.preventDefault();
      tabs[next].focus();
      switchTab(tabs[next]);
    };
  });
  function syncUrl(item) {
    const url = new URL(location.href);
    url.hash = item ? 'result=' + encodeURIComponent(item.result_id) : '';
    if (url.searchParams.has('status') || filterState.status !== 'approved') url.searchParams.set('status',filterState.status);
    history.replaceState(history.state,'',url);
  }
  if (!('closedBy' in drawer)) {
    let pressed;
    const outside = e => e.clientX < drawer.getBoundingClientRect().left;
    drawer.onpointerdown = e => { pressed = outside(e); };
    drawer.onpointerup = e => { if (pressed && outside(e)) drawer.close(); };
  }
  drawer.onclose = () => {
    if (drawer.open) return;
    syncUrl(null);
    detailController?.abort();
    delete drawer.dataset.result;
    for (const panel of drawer.querySelectorAll('[role=tabpanel]')) panel.replaceChildren();
  };
  let detailController;
  function openDrawer(item, tab = tabs[0]) {
    detailController?.abort();
    detailController = new AbortController();
    const c = item.catalog;
    drawer.dataset.result = item.result_id;
    syncUrl(item);
    crumbs(drawer.querySelector('nav'),c,c.api);
    $('ds-title').textContent = nameOf(item);
    const row = drawer.querySelector('.ds-versions');
    const versions = allLoadedItems.filter(it => inGroup(it,c.os,c.game) && nameOf(it) === nameOf(item));
    row.replaceChildren(auditBadge(item));
    if (versions.length > 1) {
      for (const version of grouped(versions)[0][1]) {
        const btn = button(version.dataset.version || version.result_id,'ds-version-option',() =>
          openDrawer(version,tabs.find(t => t.getAttribute('aria-selected') === 'true')));
        btn.setAttribute('aria-pressed',String(version === item));
        btn.title = REDTEAM_BADGE[auditKey(version)]?.[0] || '待审';
        row.append(btn);
      }
    } else if (catalog.clean(item.dataset.version)) row.append(el('span',item.dataset.version));
    for (const panel of drawer.querySelectorAll('[role=tabpanel]')) panel.replaceChildren();
    const images = el('div'), downloads = el('div');
    $('ds-images').append(images);
    $('ds-downloads').append(downloads);
    $('ds-channels').append(checkChannels(item));
    switchTab(tab);
    if (!drawer.open) drawer.showModal();
    else row.querySelector('[aria-pressed=true]')?.focus({preventScroll:true});
    detail(images,downloads,item);
  }

  async function detail(images, downloads, item) {
    const evidence = el('div');
    evidence.append(signoffRow(item));
    downloads.replaceChildren(evidence);
    images.replaceChildren(el('p','正在读取…','note'));
    let value;
    try { value = await json('/results/' + encodeURIComponent(item.result_id)); }
    catch (error) {
      for (const box of [images,downloads]) {
        const line = el('p','读取失败 · ' + error.message,'task-error');
        line.append(button('重试','ghost',() => detail(images,downloads,item)));
        box.replaceChildren(...(box === downloads ? [evidence] : []),line);
      }
      return;
    }
    if (!images.isConnected) return;
    const m = value.manifest, sources = m.sources || [], current = new Map((value.current?.sources || []).map(s => [s.name, s]));
    const pictures = sources.filter(s => PREVIEW.test(fileName(s)));
    const reports = REPORTS.map(file => [file, sources.find(s => fileName(s) === file)]);
    const manifest = sources.find(s => s.name === MANIFEST);
    if (manifest) reports.push(['dataset-manifest.json',manifest]);
    const index = sources.find(s => fileName(s) === INDEX && s.kind === 'job_output');
    const others = sources.filter(s => !pictures.includes(s) && !reports.some(([, r]) => r === s));
    const head = el('p', null, 'ds-record'), ran = value.provenance?.execution_node_id;
    head.append(el('span', m.title), el('span', new Date(value.registered_at * 1000).toLocaleString()));
    if (ran && ran !== value.node_id) head.append(el('span', '采集于 ' + (computers.get(ran) || ran)));
    const get = {rid: item.result_id, list: sources.some(s => s.name === MANIFEST) ? fileList(item.result_id) : Promise.resolve(null)};
    const d = item.dataset;
    images.replaceChildren(el('p',catalog.clean(d.purpose) ? d.purpose : about(item),'ds-purpose'), originals(get));
    const named = shots(pictures.map(source => ({path: source.path || source.filename || source.name, url: current.get(source.name)?.url})));
    if (index) images.append(indexed(index, current.get(index.name), pictures, current, get));
    else if (named) images.append(pairs(named, get));
    else if (pictures.length) images.append(previews(pictures, current));
    const tech = el('section',null,'ds-tech');
    tech.append(head,el('p',item.result_id,'mono ds-rid'),whereFrom(item,value,sources,others,current),files(reports,current));
    downloads.prepend(getting(get,current.get(MANIFEST)));
    downloads.append(accessBar(),storagePanel(item.result_id,evidence),compactPanel(item.result_id,current),specsPanel(item.result_id),tech);
    if (!$('ds-downloads').hidden) startReport();
  }

  // Steer is independent of node binding. Unknown permissions are read-only.
  let access;
  function updateAccess() {
    const allowed = HGTarget.canWrite() && access?.steer;
    for (const b of document.querySelectorAll('[data-write]')) {
      if (!allowed && !b.disabled) {
        b.disabled = true;
        b.dataset.locked = '1';
        b.title = '只读，请先解锁操作';
      } else if (allowed && b.dataset.locked) {
        b.disabled = false;
        delete b.dataset.locked;
        b.removeAttribute('title');
      }
    }
    for (const bar of document.querySelectorAll('.ds-access')) {
      bar.hidden = !!allowed;
      bar.querySelector('form').hidden = !access?.steer_configured || !HGTarget.canWrite();
    }
  }
  document.addEventListener('hgamey-target-change', updateAccess);
  let updatingAccess = false;
  function writeButton(label, cls) {
    const b = el('button',label,cls);
    b.dataset.write = '';
    if (!updatingAccess) {
      updatingAccess = true;
      queueMicrotask(() => { updatingAccess = false; updateAccess(); });
    }
    return b;
  }
  function accessBar() {
    const bar = el('div',null,'ds-access'), form = el('form'), input = el('input');
    input.type = 'password';
    input.placeholder = '操作口令';
    input.autocomplete = 'off';
    input.required = true;
    const note = el('span','只读模式');
    form.append(input,el('button','解锁操作','ds-button'));
    form.onsubmit = async e => {
      e.preventDefault();
      try {
        await postJson('/steer/unlock',{pw:input.value});
        access = await json('/access');
        updateAccess();
      } catch (err) { note.textContent = err.message; }
      finally { input.value = ''; }
    };
    bar.append(note,form);
    queueMicrotask(updateAccess);
    return bar;
  }
  // ── Downloads (GET /results/<id>/download, from the dataset manifest): the whole version and its manifest here, a
  // frame beside its title, a tier's original picture and its file under it: raw, or a lossless .png / .exr.
  const MANIFEST = 'dataset-manifest';
  function fileLink(text, href, name, className) {
    const a = el('a', text, className); a.href = HGTarget.url(href); a.download = name;
    return a;
  }
  const downloadUrl = (rid, query) => `${API}/results/${encodeURIComponent(rid)}/download${query ? `?${new URLSearchParams(query)}` : ''}`;
  function getting(get, manifest) {
    const bar = el('div', null, 'ds-get');
    if (manifest?.url) bar.append(fileLink('下载清单', API + manifest.url, `${get.rid}-dataset-manifest.json`, 'ds-button'));
    get.list.then(found => {
      if (found) bar.prepend(fileLink(`下载全部（${size(found.archive_bytes)}）`, downloadUrl(get.rid), found.filename, 'ds-button primary'));
    });
    return bar;
  }

  // ── Computed dataset specifications (from dataset-manifest.json & release-qc.json; never hand-filled) ──
  function specsPanel(rid) {
    const slot = el('div', null, 'ds-specs');
    function draw(s) {
      if (!s) return;
      const dl = el('dl', null, 'ds-specs-grid');
      const add = (label, nodeOrText) => {
        if (!catalog.clean(nodeOrText)) return;
        dl.append(el('dt', label));
        const dd = el('dd');
        if (nodeOrText instanceof Node) dd.append(nodeOrText); else dd.textContent = String(nodeOrText);
        dl.append(dd);
      };
      add('分辨率档位', s.tiers?.length ? s.tiers.map(t => `${t.label} (${t.tier})`).join('、') : DASH);
      add('通道', s.channels?.length ? s.channels.map(c => {
        const ext = c.extensions?.length ? ` [${c.extensions.map(e => e.replace(/^\./, '').toUpperCase()).join('/')}]` : '';
        return `${c.label}${ext}`;
      }).join('、') : DASH);
      add('帧数', `${count(s.frames)} 帧（${count(s.storage?.files)} 个文件）`);
      const sceneList = Object.entries(s.scenes?.counts || {}).map(([k, v]) => `${k} ${count(v)}`).join('、');
      add('场景数', sceneList ? `${count(s.scenes?.count)}（${sceneList}）` : count(s.scenes?.count));
      if (s.segments) {
        if (s.segments.is_sequence) {
          const gapLabel = s.timing?.present && s.segments.max_gap_s ? `，间隔 ≤ ${s.segments.max_gap_s} s` : '';
          let text = `${count(s.segments.contiguous_runs)} 段（最长连续 ${count(s.segments.longest_run)} 帧${gapLabel}）`;
          if (typeof s.segments.frame_contiguous_runs === 'number' && s.timing?.present) {
            text += `；仅按帧号连续：${count(s.segments.frame_contiguous_runs)} 段（最长 ${count(s.segments.frame_longest_run)} 帧）`;
          }
          add('连续段数', text);
        } else {
          add('连续段数', `单帧离散（${count(s.frames)} 帧，无连续段）`);
        }
      }
      if (s.timing?.present) {
        const parts = [`${count(s.timing.frames_with_timestamp)}/${count(s.frames)} 帧`];
        if (s.timing.interval_ms) {
          parts.push(`间隔中位 ${s.timing.interval_ms.median} ms，p95 ${s.timing.interval_ms.p95} ms，最大 ${s.timing.interval_ms.max} ms`);
        }
        if (s.timing.has_engine_dt) parts.push('含引擎 dt');
        add('时间戳 / 帧间隔', `有（${parts.join('，')}）`);
      } else {
        add('时间戳 / 帧间隔', '无');
      }
      const qcBox = el('span', null, 'ds-specs-qc');
      if (s.qc?.available) {
        qcBox.append(el('span', s.qc.verdict === 'passed' ? 'QC 通过' : 'QC 有告警',
          `tag ${s.qc.verdict === 'passed' ? 'ok' : 'warn'}`));
        const qcParts = [`保留 ${count(s.qc.kept)} / ${count(s.qc.evaluated)} 帧`];
        if (s.qc.rejected > 0) qcParts.push(`剔除 ${count(s.qc.rejected)} 帧`);
        if (s.qc.native_history_kept > 0) qcParts.push(`含首帧原生历史 ${count(s.qc.native_history_kept)} 帧`);
        if (s.qc.fence_failed > 0) qcParts.push(`围栏失败 ${count(s.qc.fence_failed)} 帧`);
        if (s.qc.unreplayed_kept > 0) qcParts.push(`未重放光照 ${count(s.qc.unreplayed_kept)} 帧`);
        const reasons = Object.entries(s.qc.rejected_reasons || {}).map(([k, v]) => `${k}: ${count(v)}`);
        if (reasons.length) qcParts.push(`剔除原因：${reasons.join('、')}`);
        const lap = Object.values(s.qc.native_lap_ratio || {}).map(r => `${r.label} ${r.min}–${r.max}（中位 ${r.median}）`);
        if (lap.length) qcParts.push(`原生清晰度比：${lap.join('；')}`);
        qcBox.append(' ', el('span', qcParts.join(' · ')));
      } else {
        qcBox.append(el('span', '无 QC 记录', 'note'));
      }
      add('QC 结论', qcBox);
      slot.replaceChildren(dl);
    }
    if (specsById.has(rid)) draw(specsById.get(rid));
    else queueMicrotask(async () => {
      const snapshot = readings;
      try {
        const batched = await snapshot.specs?.catch(() => null);
        const spec = batched?.items?.[rid] || (await json(`/results/${encodeURIComponent(rid)}/specs`))?.specs;
        if (!spec || snapshot !== readings) return;
        specsById.set(rid,spec);
        draw(spec);
        if (!batched?.items?.[rid] && slot.isConnected) showSpecs(currentTable);
      } catch { /* The channel panel offers a manual retry. */ }
    });
    return slot;
  }

  // ── Compaction (lossless PNG/EXR job + verification summary) & confirmed, audited raw deletion ──
  function compactPanel(rid, current) {
    const slot = el('div', null, 'ds-compact tech');
    let poll = null, unlockedAction = null;
    const stopPoll = () => { if (poll) { clearTimeout(poll); poll = null; } };
    const fmtTime = ts => ts ? new Date(ts * 1000).toLocaleString('zh-CN', {hour12: false}) : DASH;

    function showUnlock(msgEl, retryFn) {
      unlockedAction = retryFn;
      let form = slot.querySelector('.ds-unlock');
      if (!form) {
        form = el('form', null, 'ds-unlock');
        const input = el('input'); input.type = 'password'; input.placeholder = '输入操作口令以执行'; input.autocomplete = 'off'; input.required = true;
        const submit = el('button', '解锁并继续', 'ds-button primary'); submit.type = 'submit';
        const cancel = el('button', '取消', 'ds-button'); cancel.type = 'button';
        cancel.onclick = () => { form.remove(); unlockedAction = null; };
        form.append(el('span', '需要操作口令：', 'note'), input, submit, cancel);
        form.onsubmit = async ev => {
          ev.preventDefault();
          const pw = input.value; input.value = '';
          submit.disabled = true;
          try {
            await postJson('/steer/unlock', {pw});
            form.remove();
            msgEl.textContent = '';
            const fn = unlockedAction; unlockedAction = null;
            if (fn) await fn();
          } catch (err) {
            msgEl.textContent = `解锁失败：${err.message}`;
            submit.disabled = false;
          }
        };
        slot.append(form);
      }
      form.querySelector('input')?.focus();
    }

    async function refresh(fromPoll = false) {
      stopPoll();
      let info;
      try { info = await json(`/results/${encodeURIComponent(rid)}/compact`); }
      catch (_) { return; }
      if (!slot.isConnected) return;
      if (fromPoll && !info.active_job && info.compact_result_id) {
        // Compact job finished and registered a new result; reload table so the new version appears.
        load();
        return;
      }
      slot.replaceChildren();
      const bar = el('div', null, 'ds-compact-bar'), msg = el('p', null, 'ds-compact-msg note');
      msg.hidden = true;
      const setMsg = (text, isErr = false) => { msg.textContent = text || ''; msg.hidden = !text; msg.classList.toggle('task-error', isErr); };

      if (info.is_compact || info.compact_report) {
        const rep = info.compact_report || {};
        bar.append(el('span', rep.bit_exact === false ? '精简版（校验未通过）' : '无损精简版 · 逐位校验通过',
          `tag ${rep.bit_exact === false ? 'bad' : 'ok'}`));
        const parts = [];
        if (rep.verified_files != null) parts.push(`${count(rep.verified_files)} 个文件`);
        else if (rep.total_frames != null) parts.push(`${count(rep.total_frames)} 帧`);
        if (rep.raw_bytes != null && rep.compact_bytes != null) {
          const r = rep.ratio ? `，${Number(rep.ratio).toFixed(2)}×` : '';
          parts.push(`raw ${size(rep.raw_bytes)} → ${size(rep.compact_bytes)}${r}`);
        }
        if (rep.converted_frames != null && rep.skipped_frames != null && rep.skipped_frames > 0) {
          parts.push(`新转 ${count(rep.converted_frames)} / 跳过已校验 ${count(rep.skipped_frames)} 帧`);
        }
        if (parts.length) bar.append(el('span', parts.join(' · '), 'ds-compact-summary'));
        if (rep.job_id) {
          const jbtn = el('button', '查看精简作业', 'ds-button');
          jbtn.type = 'button';
          jbtn.onclick = () => { location.href = HGTarget.url(`/dash/jobs#job=${encodeURIComponent(rep.job_id)}`); };
          bar.append(jbtn);
        }
        const repSrc = current.get('compact-report');
        if (repSrc?.url) {
          const rbtn = el('button', '下载校验报告', 'ds-button');
          rbtn.type = 'button';
          rbtn.onclick = () => { location.href = HGTarget.url(API + repSrc.url); };
          bar.append(rbtn);
        }
      } else if (info.has_manifest) {
        if (info.active_job) {
          bar.append(el('span', '精简作业进行中', 'tag warn'));
          const jbtn = el('button', '查看精简作业', 'ds-button');
          jbtn.type = 'button';
          jbtn.onclick = () => { location.href = HGTarget.url(`/dash/jobs#job=${encodeURIComponent(info.active_job.job_id)}`); };
          bar.append(jbtn);
          scheduleVisiblePoll(`compact:${rid}`, () => { if (slot.isConnected) refresh(true); }, 6000, t => { poll = t; });
        } else if (info.can_compact) {
          const btn = writeButton(info.resumable ? '继续精简（断点续跑）' : '生成精简版', 'ds-button');
          btn.type = 'button';
          const runCompact = async () => {
            btn.disabled = true; setMsg('正在提交精简作业…');
            try {
              const res = await postJson(`/results/${encodeURIComponent(rid)}/compact`, {});
              setMsg(`已启动精简作业 ${res.job.id} → ${res.target_result_id}`);
              await refresh();
            } catch (err) {
              btn.disabled = false;
              if (err.steer) { setMsg('需要操作口令才能启动精简作业。', true); showUnlock(msg, runCompact); }
              else setMsg(`启动精简失败：${err.message}`, true);
            }
          };
          btn.onclick = runCompact;
          bar.append(btn);
        } else if (!info.archive_configured) {
          bar.append(el('span', '中心未配置 --dataset-archive，不能生成精简版', 'note'));
        } else if (info.compact_result_id) {
          bar.append(el('span', '已有精简版', 'tag ok'));
        }

        const purge = info.purge;
        if (purge?.eligible) {
          const delBtn = writeButton(`删除原始帧（可释放 ${size(purge.deletable_bytes)}）`, 'ds-button ds-danger');
          delBtn.type = 'button';
          delBtn.onclick = () => {
            let box = slot.querySelector('.ds-purge-confirm');
            if (box) { box.remove(); return; }
            box = el('div', null, 'ds-purge-confirm');
            const desc = [
              `确认删除 ${rid} 的 ${count(purge.deletable_files)} 个原始帧文件（共 ${size(purge.deletable_bytes)}）？`,
              `已逐位核对替代精简版：${purge.compact_result_id}（${count(purge.verified_frames)} / ${count(purge.total_frames)} 帧）。`,
            ];
            if (purge.protected_files > 0) desc.push(`另有 ${count(purge.protected_files)} 个文件仍被其他未替代版本引用，将保留。`);
            box.append(el('p', desc.join(' ')));
            const actions = el('div', null, 'ds-purge-actions');
            const confirmBtn = writeButton('确认删除原始帧', 'ds-button ds-danger'); confirmBtn.type = 'button';
            const cancelBtn = el('button', '取消', 'ds-button'); cancelBtn.type = 'button';
            cancelBtn.onclick = () => box.remove();
            const doPurge = async () => {
              confirmBtn.disabled = true; setMsg('正在删除原始帧…');
              try {
                const rec = await postJson(`/results/${encodeURIComponent(rid)}/purge-raw`, {confirm_result_id: rid});
                box.remove();
                setMsg(`已删除 ${count(rec.deleted_files)} 个原始文件（释放 ${size(rec.deleted_bytes)}），已记入审计日志。`);
                await refresh();
              } catch (err) {
                confirmBtn.disabled = false;
                if (err.steer) { setMsg('删除原始帧需要管理员操作口令。', true); showUnlock(msg, doPurge); }
                else setMsg(`删除原始帧失败：${err.message}`, true);
              }
            };
            confirmBtn.onclick = doPurge;
            actions.append(confirmBtn, cancelBtn);
            box.append(actions);
            slot.append(box);
          };
          bar.append(delBtn);
        } else if (info.compact_result_id && purge?.reason && !(purge.history?.length)) {
          bar.append(el('span', purge.reason, 'note'));
        }
      }

      if (bar.children.length) slot.append(bar);
      slot.append(msg);

      const pastJobs = (info.jobs || []).filter(j => j.job_id !== info.active_job?.job_id && j.source_result_id === rid);
      if (pastJobs.length && !info.is_compact) {
        const jlist = el('div', null, 'ds-compact-jobs');
        for (const j of pastJobs.slice(0, 3)) {
          const line = el('p', null, 'note');
          const b = el('button', '查看上次精简作业', 'ghost');
          b.type = 'button';
          b.onclick = () => { location.href = HGTarget.url(`/dash/jobs#job=${encodeURIComponent(j.job_id)}`); };
          line.append(b, ` · ${j.outcome || j.state} · ${fmtTime(j.ended || j.started)}`);
          if (j.note) line.append(` · ${j.note}`);
          jlist.append(line);
        }
        slot.append(jlist);
      }

      if (info.purge?.history?.length) {
        const hbox = el('div', null, 'ds-purge-history');
        hbox.append(el('p', '原始帧删除记录：', 'note'));
        for (const h of info.purge.history) {
          hbox.append(el('p',
            `${fmtTime(h.at)} · ${h.actor} 删除 ${count(h.deleted_files)} 个文件（释放 ${size(h.deleted_bytes)}）`
            + (h.protected_files ? `，保留 ${count(h.protected_files)} 个共享文件` : '')
            + ` · 替代版本 ${h.compact_result_id}`,
            'note mono'));
        }
        slot.append(hbox);
      }
    }
    refresh();
    return slot;
  }

  // ── Extra storage locations (LAN replica, cold storage): per-version presence, file/byte verification, sync & move jobs ──
  function storagePanel(rid, evidence) {
    const slot = el('div', null, 'ds-storage');
    let poll = null, unlockedAction = null;
    const stopPoll = () => { if (poll) { clearTimeout(poll); poll = null; } };
    const fmtTime = ts => ts ? new Date(ts * 1000).toLocaleString('zh-CN', {hour12: false}) : DASH;
    const CENTER_KIND = {archive: '中心存档', job_output: '中心原始作业', mixed: '中心存档与作业'};

    function showUnlock(msgEl, retryFn) {
      unlockedAction = retryFn;
      let form = slot.querySelector('.ds-unlock');
      if (!form) {
        form = el('form', null, 'ds-unlock');
        const input = el('input'); input.type = 'password'; input.placeholder = '输入操作口令以执行'; input.autocomplete = 'off'; input.required = true;
        const submit = el('button', '解锁并继续', 'ds-button primary'); submit.type = 'submit';
        const cancel = el('button', '取消', 'ds-button'); cancel.type = 'button';
        cancel.onclick = () => { form.remove(); unlockedAction = null; };
        form.append(el('span', '需要操作口令：', 'note'), input, submit, cancel);
        form.onsubmit = async ev => {
          ev.preventDefault();
          const pw = input.value; input.value = '';
          submit.disabled = true;
          try {
            await postJson('/steer/unlock', {pw});
            form.remove();
            msgEl.textContent = '';
            const fn = unlockedAction; unlockedAction = null;
            if (fn) await fn();
          } catch (err) {
            msgEl.textContent = `解锁失败：${err.message}`;
            submit.disabled = false;
          }
        };
        slot.append(form);
      }
      form.querySelector('input')?.focus();
    }

    async function refresh() {
      stopPoll();
      let info;
      try { info = await json(`/results/${encodeURIComponent(rid)}/storage`); }
      catch (_) { return; }
      if (!slot.isConnected) return;
      slot.replaceChildren();
      if (evidence && info.redteam_signoff) evidence.replaceChildren(signoffRow(info.redteam_signoff));
      if (!info.has_manifest) return;
      const targets = info.targets || [];
      if (!targets.length && info.center?.status === 'present') return;

      const list = el('div', null, 'ds-storage-list'), msg = el('p', null, 'ds-compact-msg note');
      msg.hidden = true;
      const setMsg = (text, isErr = false) => { msg.textContent = text || ''; msg.hidden = !text; msg.classList.toggle('task-error', isErr); };

      if (info.redteam_signoff && !evidence) list.append(signoffRow(info.redteam_signoff));

      if (info.center) {
        const c = info.center, row = el('div', null, 'ds-storage-row');
        const label = CENTER_KIND[c.kind] || '中心存储';
        const tone = c.status === 'present' ? 'ok' : c.status === 'partial' ? 'warn' : 'off';
        const stateText = c.status === 'present' ? '已核对' : c.status === 'partial' ? '部分在盘' : '已挪走 / 不在盘';
        const cParts = [];
        if (c.exclusive_bytes != null) {
          if (c.exclusive_active_bytes != null && c.exclusive_active_bytes !== c.exclusive_bytes) {
            cParts.push(`现行独占 ${size(c.exclusive_active_bytes)}`);
            cParts.push(`全版本独占 ${size(c.exclusive_bytes)}`);
          } else {
            cParts.push(`独占 ${size(c.exclusive_bytes)}`);
          }
          if (c.superseded_only_bytes > c.exclusive_bytes) {
            cParts.push(`仅旧版占用 ${size(c.superseded_only_bytes)}`);
          }
          cParts.push(`表观 ${size(c.present_bytes)}（${count(c.present_files)}/${count(c.expected_files)} 个数据文件）`);
          if (c.pinned_hardlink_bytes > 0) {
            cParts.push(`外部硬链接占用 ${size(c.pinned_hardlink_bytes)}`);
          }
          if (c.shared_present_bytes > 0) {
            cParts.push(`与其他版本/硬链接共享 ${size(c.shared_present_bytes)}`);
          }
        } else {
          cParts.push(`${count(c.present_files)}/${count(c.expected_files)} 个数据文件，表观 ${size(c.present_bytes)}`);
        }
        row.append(
          el('span', `${label} · ${stateText}`, `tag ${tone}`),
          el('span', cParts.join(' · '), 'ds-compact-summary'),
        );
        list.append(row);
      }

      let anyRunning = false;
      for (const t of targets) {
        const row = el('div', null, 'ds-storage-row');
        let tone = 'off', stateWord = '未同步';
        const isAuto = t.actor === 'auto';
        if (t.status === 'running') {
          anyRunning = true; tone = 'warn';
          stateWord = t.mode === 'move' ? '挪动中' : t.mode === 'delete' ? '删除中' : (isAuto ? '自动同步中' : '同步中');
        } else if ((t.status === 'synced' || t.status === 'moved') && t.verified) {
          tone = 'ok'; stateWord = t.status === 'moved' ? '已挪动并核对' : (isAuto ? '已自动同步并核对' : '已同步并核对');
        } else if (t.status === 'deferred_space') {
          tone = 'warn'; stateWord = '空间不足，未同步';
        } else if (t.status === 'deleted') {
          tone = 'off'; stateWord = '已从目标删除';
        } else if (t.status === 'failed') { tone = 'bad'; stateWord = isAuto ? '自动同步失败' : '上次失败'; }
        row.append(el('span', `${t.name} · ${stateWord}`, `tag ${tone}`));

        const summaryParts = [];
        if (t.space) {
          const floorText = t.min_free_bytes != null ? size(t.min_free_bytes) : DASH;
          if (t.space.ok && t.space.free_bytes != null) {
            summaryParts.push(`目标剩余 ${size(t.space.free_bytes)} / 保底 ${floorText}`);
          } else {
            summaryParts.push(`目标空间未知 / 保底 ${floorText}`);
          }
        }
        if (t.status === 'deleted') {
          if (t.removed_target_files > 0) {
            summaryParts.push(`已删除 ${count(t.removed_target_files)} 个文件（释放 ${size(t.removed_target_bytes)}）`);
            if (t.protected_files > 0) summaryParts.push(`保留共享 ${count(t.protected_files)} 个`);
          } else if (t.protected_files > 0) {
            summaryParts.push(`已解除冷存储登记（共享的 ${count(t.protected_files)} 个文件仍被其他版本引用，已保留）`);
          } else {
            summaryParts.push(t.layout === 'archive_frames' ? '冷存储中已无该版本文件' : '目标目录已不存在');
          }
          if (t.verified_at) summaryParts.push(`核对于 ${fmtTime(t.verified_at)}`);
        } else {
          if (t.actual_files != null && t.expected_files != null) {
            summaryParts.push(`文件 ${count(t.actual_files)}/${count(t.expected_files)}`);
          }
          if (t.actual_bytes != null && t.expected_bytes != null) {
            summaryParts.push(`数据 ${size(t.actual_bytes)}/${size(t.expected_bytes)}`);
          }
          if (t.verified && t.verified_at) summaryParts.push(`核对于 ${fmtTime(t.verified_at)}`);
          if (t.removed_source_files > 0) summaryParts.push(`已清中心 ${count(t.removed_source_files)} 个文件`);
          if (t.protected_files > 0) summaryParts.push(`保留共享 ${count(t.protected_files)} 个`);
        }
        if (t.error) summaryParts.push(t.error);
        if (!t.available && t.unavailable_reason) summaryParts.push(t.unavailable_reason);
        if (summaryParts.length) {
          row.append(el('span', summaryParts.join(' · '),
            (t.status === 'failed' || t.status === 'deferred_space')
              ? 'ds-compact-summary task-error' : 'ds-compact-summary'));
        }

        if (t.job_id) {
          const jbtn = el('button', t.status === 'running' ? '查看进行中作业' : '查看存储作业', 'ds-button');
          jbtn.type = 'button';
          jbtn.onclick = () => { location.href = HGTarget.url(`/dash/jobs#job=${encodeURIComponent(t.job_id)}`); };
          row.append(jbtn);
        }

        const canSync = t.available && t.status !== 'running'
          && (t.can_sync ?? (info.center?.status === 'present'));
        const canMove = t.available && t.status !== 'running' && t.modes?.includes('move')
          && (t.can_move ?? (info.center?.status === 'present'));
        if (canSync && t.modes?.includes('sync')) {
          const syncBtn = writeButton((t.verified && t.status !== 'deleted') ? `重新同步到${t.name}` : `同步到${t.name}`, 'ds-button');
          syncBtn.type = 'button';
          const doSync = async () => {
            syncBtn.disabled = true; setMsg(`正在提交同步到${t.name}的作业…`);
            try {
              await postJson(`/results/${encodeURIComponent(rid)}/storage/sync`, {target_id: t.id});
              setMsg(`已启动同步到${t.name}的作业。`);
              await refresh();
              refreshStaleReplicas();
            } catch (err) {
              syncBtn.disabled = false;
              if (err.steer) { setMsg('需要操作口令才能启动同步作业。', true); showUnlock(msg, doSync); }
              else setMsg(`同步失败：${err.message}`, true);
            }
          };
          syncBtn.onclick = doSync;
          row.append(syncBtn);
        }

        if (canMove) {
          const alreadyOnTarget = t.move_already_on_target_files || 0;
          const moveBtn = writeButton(alreadyOnTarget > 0 ? `补完挪动到${t.name}` : `挪动到${t.name}`, 'ds-button ds-danger');
          moveBtn.type = 'button';
          moveBtn.onclick = () => {
            let box = slot.querySelector(`.ds-move-confirm[data-target="${CSS.escape(t.id)}"]`);
            if (box) { box.remove(); return; }
            for (const old of slot.querySelectorAll('.ds-move-confirm, .ds-delete-confirm')) old.remove();
            box = el('div', null, 'ds-purge-confirm ds-move-confirm');
            box.dataset.target = t.id;
            const moveLead = alreadyOnTarget > 0
              ? `确认补完 ${rid} 到${t.name}的挪动？中心当前在盘 ${count(info.center.present_files)} 个数据文件（表观 ${size(info.center.present_bytes)}），其余 ${count(alreadyOnTarget)} 个中心缺失文件已在${t.name}核对一致。`
              : `确认将 ${rid} 的 ${count(info.center.present_files)} 个数据文件（独占 ${size(info.center.exclusive_bytes ?? info.center.present_bytes)}，表观 ${size(info.center.present_bytes)}）挪动到${t.name}？`;
            box.append(el('p',
              moveLead
              + '系统会先完整复制并核对全部文件数和字节数，校验通过后才清理中心源文件；被其他尚未挪动到该目标的已登记版本（含已取代旧版）引用的共享文件会自动保留。'));
            const actions = el('div', null, 'ds-purge-actions');
            const okBtn = writeButton(`确认挪动到${t.name}`, 'ds-button ds-danger'); okBtn.type = 'button';
            const cancelBtn = el('button', '取消', 'ds-button'); cancelBtn.type = 'button';
            cancelBtn.onclick = () => box.remove();
            const doMove = async () => {
              okBtn.disabled = true; setMsg(`正在提交挪动到${t.name}的作业…`);
              try {
                await postJson(`/results/${encodeURIComponent(rid)}/storage/move`, {target_id: t.id, confirm_result_id: rid});
                box.remove();
                setMsg(`已启动挪动到${t.name}的作业。`);
                await refresh();
                refreshStaleReplicas();
              } catch (err) {
                okBtn.disabled = false;
                if (err.steer) { setMsg('挪动数据需要管理员操作口令。', true); showUnlock(msg, doMove); }
                else setMsg(`挪动失败：${err.message}`, true);
              }
            };
            okBtn.onclick = doMove;
            actions.append(okBtn, cancelBtn);
            box.append(actions);
            slot.append(box);
          };
          row.append(moveBtn);
        }

        const canDelete = t.available && t.status !== 'running' && t.can_delete
          && (t.status === 'synced' || t.status === 'moved' || t.status === 'failed');
        if (canDelete) {
          const delBtn = writeButton(`从${t.name}删除`, 'ds-button ds-danger');
          delBtn.type = 'button';
          delBtn.onclick = () => {
            let box = slot.querySelector(`.ds-delete-confirm[data-target="${CSS.escape(t.id)}"]`);
            if (box) { box.remove(); return; }
            for (const old of slot.querySelectorAll('.ds-move-confirm, .ds-delete-confirm')) old.remove();
            box = el('div', null, 'ds-purge-confirm ds-delete-confirm');
            box.dataset.target = t.id;
            const isSharedCold = t.layout === 'archive_frames';
            box.append(el('p',
              `确认从${t.name}删除版本 ${rid}？`
              + (t.actual_files != null ? `（上次核对 ${count(t.actual_files)} 个文件 / ${size(t.actual_bytes)}）` : '')
              + (isSharedCold
                ? `只删除该版本在${t.name}中未被其他版本引用的帧文件并解除登记，被其他冷存储版本或中心缺盘版本共享的文件会自动保留，不影响中心数据与副本。`
                : `只删除该版本在${t.name}上的独立目录，不影响其他版本和中心数据。`)));
            const actions = el('div', null, 'ds-purge-actions');
            const okBtn = writeButton(`确认从${t.name}删除`, 'ds-button ds-danger'); okBtn.type = 'button';
            const cancelBtn = el('button', '取消', 'ds-button'); cancelBtn.type = 'button';
            cancelBtn.onclick = () => box.remove();
            const doDelete = async () => {
              okBtn.disabled = true; setMsg(`正在提交从${t.name}删除的作业…`);
              try {
                await postJson(`/results/${encodeURIComponent(rid)}/storage/delete`, {target_id: t.id, confirm_result_id: rid});
                box.remove();
                setMsg(`已启动从${t.name}删除的作业。`);
                await refresh();
                refreshStaleReplicas();
              } catch (err) {
                okBtn.disabled = false;
                if (err.steer) { setMsg('从存储目标删除版本需要管理员操作口令。', true); showUnlock(msg, doDelete); }
                else setMsg(`删除失败：${err.message}`, true);
              }
            };
            okBtn.onclick = doDelete;
            actions.append(okBtn, cancelBtn);
            box.append(actions);
            slot.append(box);
          };
          row.append(delBtn);
        } else if (
          t.role === 'cold' && t.layout === 'archive_frames' && t.status !== 'running'
          && (t.status === 'synced' || t.status === 'moved' || t.status === 'failed')
          && t.delete_blocked_reason
        ) {
          row.append(el('span', `暂不可从${t.name}删除：${t.delete_blocked_reason}`, 'note ds-cold-delete-blocked'));
        }
        list.append(row);
      }

      if (list.children.length) slot.append(list);
      slot.append(msg);
      if (info.history?.length) {
        const MODE_LABEL = {sync: '同步', move: '挪动', delete: '删除'};
        const hbox = el('div', null, 'ds-purge-history ds-storage-history');
        hbox.append(el('p', '存储操作记录：', 'note'));
        for (const h of info.history.slice(0, 5)) {
          const verb = MODE_LABEL[h.mode] || h.mode;
          let detailText = '';
          if (h.status === 'deleted') {
            if (h.removed_target_files > 0) {
              detailText = `删除 ${count(h.removed_target_files)} 个文件（释放 ${size(h.removed_target_bytes)}）`
                + (h.protected_files > 0 ? `，保留共享 ${count(h.protected_files)} 个` : '');
            } else if (h.protected_files > 0) {
              detailText = `已解除冷存储登记，保留共享 ${count(h.protected_files)} 个`;
            } else {
              detailText = '目标目录已不存在';
            }
          } else if (h.status === 'deferred_space') {
            detailText = `空间不足，未同步：${h.error || '目标剩余空间低于保底'}`;
          } else if (h.status === 'failed') {
            const partialPrefix = (h.mode === 'delete' && h.removed_target_files > 0)
              ? `已删 ${count(h.removed_target_files)} 个文件 / ${size(h.removed_target_bytes)}，`
              : '';
            detailText = `失败（${partialPrefix}${h.error || '未知错误'}）`;
          } else {
            detailText = `核对 ${count(h.actual_files)} 个文件（${size(h.actual_bytes)}）`;
            if (h.removed_source_files > 0) detailText += `，清中心 ${count(h.removed_source_files)} 个`;
          }
          hbox.append(el('p',
            `${fmtTime(h.at)} · ${h.actor} ${verb} @ ${h.target_name} · ${detailText}${h.job_id ? ` · 作业 ${h.job_id}` : ''}`,
            'note mono'));
        }
        slot.append(hbox);
      }
      if (anyRunning) {
        scheduleVisiblePoll(`storage-detail:${rid}`, async () => { if (!slot.isConnected) return; await refresh(); refreshStaleReplicas(true); }, 6000, t => { poll = t; });
      }
    }
    const onExternalChange = ev => {
      if (!slot.isConnected) return;
      if (ev.detail?.rid === rid) refresh();
    };
    document.addEventListener('hg-storage-changed', onExternalChange, {signal:detailController.signal});
    refresh();
    return slot;
  }

  // ── Paired previews: the same frame at every tier side by side, one channel at a time, whole or as one detail region
  // in each tier's own pixels. Whole, each tier is as wide as its own pixels at one scale, so a bigger tier reads bigger,
  // and opens at its original size when there is one. Pictures are named <frame>/<W>x<H>.<channel>[.detail|.original].<ext>
  // (or <frame>.<W>x<H>.…), as registered picture sources or listed in a previews.json index; an index entry is
  // job:<job>:<path>, or a path beside the index.
  const INDEX = 'previews.json', FIRST_FRAMES = 4;
  const {shots, standard:CHANNEL} = catalog;
  function indexed(source, state, pictures, current, get) {
    const box = el('div', null, 'ds-pairs-slot'), fallback = () => pictures.length ? previews(pictures, current) : el('span');
    (async () => {
      box.replaceChildren(el('p', '正在读取…', 'note'));
      try {
        if (!state?.url) throw new Error('原件读不到');
        const list = await (await read(state.url, {signal: AbortSignal.timeout(60000)})).json();
        if (!box.isConnected) return;
        const entries = catalog.indexEntries(source, list);
        const found = shots(entries, (Array.isArray(list.frames) ? list.frames : []).filter(f => typeof f?.key === 'string'));
        if (found && Array.isArray(list.channels)) found.channels.sort((a, b) => (list.channels.indexOf(a) + 1 || 99) - (list.channels.indexOf(b) + 1 || 99));
        if (found && typeof list.detail?.label === 'string') found.detailLabel = list.detail.label;
        box.replaceWith(found ? pairs(found, get) : fallback());
      } catch (error) {
        const line = el('p', `预览没读出来：${error.message} `, 'task-error'), again = el('button', '重试', 'ghost');
        again.type = 'button'; again.onclick = () => box.replaceWith(indexed(source, state, pictures, current, get)); line.append(again);
        box.replaceChildren(line);
      }
    })();
    return box;
  }
  function pairs(found, get) {
    const box = section(`逐帧预览 · ${found.frames.length} 帧`); box.classList.add('ds-pairs');
    const detailed = found.frames.some(f => [...f.pictures.keys()].some(k => k.endsWith('|detail')));
    const view = {channel: found.channels[0], detail: false}, list = el('div', null, 'ds-pair-frames'), loaded = new Map();
    const choice = (options, chosen, pick) => {
      const group = el('div', null, 'ds-pair-choice');
      for (const [value, label] of options) {
        const button = el('button', label, 'ghost'); button.type = 'button'; button.dataset.value = String(value);
        button.setAttribute('aria-pressed', String(value === chosen));
        button.onclick = () => { for (const b of group.children) b.setAttribute('aria-pressed', String(b === button)); pick(value); };
        group.append(button);
      }
      return group;
    };
    const bar = el('div', null, 'ds-pair-bar');
    if (found.channels.length > 1) bar.append(choice(found.channels.map(c => [c, CHANNEL[c] || c]), view.channel, c => { view.channel = c; redraw(); }));
    // An index may say how its detail regions were chosen (detail.label); it shows with the details.
    const note = el('span', found.detailLabel || '', 'ds-pair-note'); note.hidden = true;
    if (detailed) bar.append(choice([[false, '整幅'], [true, '细节']], false, d => { view.detail = d; note.hidden = !d; redraw(); }));
    if (detailed && found.detailLabel) bar.append(note);
    if (found.frames.some(f => f.box?.length === 4)) bar.append(el('small','红框标出「细节」放大的取景区。','crop-caption'));
    if (bar.children.length) box.append(bar);
    let shown = 0;
    const more = el('button', '', 'ghost'); more.type = 'button';
    const queue = [], signal = detailController.signal;
    let active = 0;
    async function imageUrl(url) {
      if (active >= 4) await new Promise(resolve => queue.push(resolve));
      active++;
      try {
        const res = await read(url, {signal:AbortSignal.any([signal,AbortSignal.timeout(60000)])});
        const blob = await res.blob();
        if (signal.aborted) throw new Error('已刷新');
        const local = URL.createObjectURL(blob);
        signal.addEventListener('abort', () => URL.revokeObjectURL(local), {once:true});
        return local;
      } finally {
        active--;
        queue.shift()?.();
      }
    }
    const blob = url => {
      if (!loaded.has(url)) loaded.set(url, imageUrl(url)
        .catch(error => { loaded.delete(url); throw error; }));
      return loaded.get(url);
    };
    async function tile(figure, frame, tier) {
      const {channel, detail} = view, shot = el('button', null, 'ds-pair-shot'), full = frame.pictures.get(`${tier.tier}|${channel}|original`);
      const original = detail ? null : full, picture = frame.pictures.get(`${tier.tier}|${channel}|${detail ? 'detail' : 'whole'}`) || original;
      const caption = el('figcaption'), size = el('span', `${tier.width}×${tier.height}`), name = `${frame.key}_${tier.tier}_${channel}`;
      shot.type = 'button'; caption.dataset.hint = '轻载缩略图'; caption.append(el('span', `${tier.height}p`), size);
      if (full?.url) caption.append(fileLink('原图', API + full.url, `${name}.png`));
      get?.list.then(found => {
        if (!found?.names.has(frame.key) || !found.tiers[tier.tier]?.includes(channel)) return;
        const extension = found.extensions[`${tier.tier}/${channel}`];   // none when frames differ: the server names it
        caption.append(fileLink(extension === '.raw' ? '原始文件' : '文件', downloadUrl(get.rid, {frame: frame.key, tier: tier.tier, channel}),
          extension ? name + extension : ''));
      });
      figure.replaceChildren(shot, caption);
      if (!picture) { shot.textContent = '该档未登记样图'; shot.disabled = true; return; }
      if (!picture.url) { shot.textContent = '原件读不到'; shot.classList.add('failed'); return; }
      try {
        const image = el('img'); image.alt = picture.path; image.src = await blob(picture.url);
        if (detail) image.classList.add('ds-pixels');
        shot.append(image);
        if (!detail && frame.box?.length === 4) {
          const [x0, y0, x1, y1] = frame.box, mark = el('span', null, 'ds-pair-box');
          Object.assign(mark.style, {left: `${x0 * 100}%`, top: `${y0 * 100}%`, width: `${(x1 - x0) * 100}%`, height: `${(y1 - y0) * 100}%`});
          shot.append(mark);
        }
        image.decode().then(() => { if (detail) size.textContent = `${image.naturalWidth}×${image.naturalHeight}`; }, () => {});
        shot.onclick = async () => {
          const exact = !detail && get ? originalAt(pngs(get.rid, await get.list, frame.key, channel), tier.tier) : null;
          enlarge(image.src, picture.path, detail, exact || original);
        };
      } catch (_) { shot.textContent = '没读到，点这里重试'; shot.classList.add('failed'); shot.onclick = () => tile(figure, frame, tier); }
    }
    function draw(frame, row) {
      const title = el('div', null, 'ds-pair-title');
      title.append(el('h4', frame.label));
      row.dataset.frame = frame.key; row.replaceChildren(title);
      get?.list.then(found => {
        const it = found?.names.has(frame.key) && found.frames.find(f => f.name === frame.key);
        if (it) title.append(fileLink(`下载这一帧（${size(it.bytes)}）`, downloadUrl(get.rid, {frame: frame.key}), `${get.rid}-${frame.key}.tar`));
      });
      const tiles = el('div', null, 'ds-pair-row'), widths = found.tiers.map(t => t.width).sort((a, b) => b - a);
      tiles.style.setProperty('--tiers', found.tiers.length);
      if (!view.detail) {
        tiles.classList.add('ds-true-size');
        for (const [name, value] of [['--sum', widths.reduce((a, b) => a + b, 0)], ['--pair', widths[0] + (widths[1] || 0)], ['--max', widths[0]]])
          tiles.style.setProperty(name, value);
      }
      row.append(tiles);
      return Promise.all(found.tiers.map(tier => {
        const figure = el('figure', null, 'ds-pair-tile'); tiles.append(figure);
        figure.style.setProperty('--w', tier.width); figure.style.setProperty('--h', tier.height);
        return tile(figure, frame, tier);
      }));
    }
    async function next() {
      const batch = found.frames.slice(shown, shown + FIRST_FRAMES); shown += batch.length;
      more.hidden = shown >= found.frames.length; more.textContent = `再看 ${found.frames.length - shown} 帧`;
      for (const frame of batch) { const row = el('section', null, 'ds-pair-frame'); list.append(row); await draw(frame, row); }
    }
    async function redraw() {
      for (const row of list.children) await draw(found.frames.find(f => f.key === row.dataset.frame), row);
    }
    more.onclick = next; box.append(list, more); next();
    return box;
  }
  function previews(pictures, current) {
    const box = section(`预览 · ${pictures.length} 张`), grid = el('div', null, 'ds-previews');
    let shown = 0;
    const more = el('button', '', 'ghost'); more.type = 'button';
    async function next() {
      const batch = pictures.slice(shown, shown + FIRST_PREVIEWS); shown += batch.length;
      more.hidden = shown >= pictures.length; more.textContent = `再看 ${pictures.length - shown} 张`;
      const tiles = batch.map(source => { const tile = el('button', null, 'ds-preview'); tile.type = 'button'; tile.title = source.name; grid.append(tile); return [tile, source]; });
      for (const [tile, source] of tiles) await picture(tile, source, current.get(source.name));   // one at a time, in order
    }
    more.onclick = next; box.append(grid, more); next();
    return box;
  }
  async function picture(tile, source, state) {
    tile.classList.remove('failed'); tile.textContent = ''; tile.onclick = null;
    if (!state?.url) { tile.textContent = '原件读不到'; tile.classList.add('failed'); return; }
    try {
      const signal = detailController.signal;
      const bytes = await (await read(state.url, {signal: AbortSignal.timeout(60000)})).arrayBuffer();
      if (signal.aborted) return;
      const image = el('img'); image.alt = source.name;
      image.src = URL.createObjectURL(new Blob([bytes], {type: MIME[fileName(source).split('.').pop().toLowerCase()]}));
      signal.addEventListener('abort', () => URL.revokeObjectURL(image.src), {once:true});
      tile.append(image);
      tile.onclick = () => enlarge(image.src, source.name);
    } catch (_) { tile.textContent = '没读到，点这里重试'; tile.classList.add('failed'); tile.onclick = () => picture(tile, source, state); }
  }
  function whereFrom(item, value, sources, others, current) {
    const box = section('原件和来源'), d = item.dataset, labels = value.manifest.labels || {}, links = el('p', null, 'ds-links');
    if (catalog.clean(d.location)) box.append(el('p', d.location, 'ds-location'));
    const add = (label, text, href) => { const a = el('a', text); a.href = HGTarget.url(href); links.append(el('span', label, 'note'), a); };
    if (labels.research_id) add('研究', labels.research_id, `/dash/research?kind=research&id=${encodeURIComponent(labels.research_id)}`);
    if (labels.direction_id) add('方向', labels.direction_id, `/dash/research?kind=direction&id=${encodeURIComponent(labels.direction_id)}`);
    for (const job of new Set([value.manifest.job_id, ...sources.map(s => s.job_id)].filter(Boolean))) add('任务', job, `/dash/jobs#job=${encodeURIComponent(job)}`);
    add('完整记录', item.result_id, `/dash/datasets?evidence=1#result=${encodeURIComponent(item.result_id)}`);
    for (const source of others) {
      const state = current.get(source.name);
      if (state?.url) { const a = el('a', source.name); a.href = HGTarget.url(API + state.url); links.append(el('span', '其他文件', 'note'), a); }
      else links.append(el('span', '其他文件', 'note'), el('span', source.name));
    }
    box.append(links);
    return box;
  }

  function startReport() {
    const reports = $('ds-downloads').querySelector('[data-reports]');
    if (!reports) return;
    delete reports.dataset.reports;
    reports.querySelector('button').click();
  }
  function files(reports,current) {
    const box = section('清单和 QA 报告'), tabs = el('div',null,'ds-versions'), content = el('div',null,'ds-file');
    for (const [file,source] of reports) {
      if (!source) continue;
      const pre = el('pre',null,'command-box');
      const btn = button(file,'ds-version-option',() => {
        for (const b of tabs.children) b.setAttribute('aria-pressed',String(b === btn));
        if (!pre.hasChildNodes()) report(pre,current.get(source.name));
        content.replaceChildren(pre);
      });
      tabs.append(btn);
    }
    if (!tabs.childElementCount) return el('span');
    box.append(tabs,content);
    box.dataset.reports = '';
    return box;
  }
  // A file too long to show stops at the limit, with the way to the whole of it.
  async function report(pre, state) {
    pre.textContent = '正在读取…';
    if (!state?.url) { pre.textContent = '原件读不到'; return; }
    try {
      const response = await read(state.url, {headers: {Range: `bytes=0-${TEXT_LIMIT - 1}`}}), text = await response.text(), total = Number(response.headers.get('X-Total-Size')) || 0;
      if (total > TEXT_LIMIT) {
        const note = el('p', `文件 ${size(total)}，这里只显示开头 ${size(TEXT_LIMIT)}。`, 'note'), whole = el('a', '下载完整文件');
        whole.href = HGTarget.url(API + state.url); note.append(' ', whole);
        pre.textContent = text; pre.before(note);
        return;
      }
      try { pre.textContent = JSON.stringify(JSON.parse(text), null, 2); } catch (_) { pre.textContent = text; }
    } catch (error) {
      pre.textContent = `没读到：${error.message}\n`;
      const again = el('button', '重试', 'ghost'); again.type = 'button'; again.onclick = () => report(pre, state); pre.append(again);
    }
  }

  // The manifest names the exact frame. Never substitute another frame or a preview for a missing tier.
  function pngs(rid, listing, frame, channel) {
    const entries = listing?.png?.[frame] || [];
    return entries.filter(entry => entry.endsWith('/' + channel)).map(entry => {
      const tier = entry.split('/')[0];
      const height = specsById.get(rid)?.tiers?.find(t => t.tier === tier)?.height || Number(tier.match(/(?:x|^)(\d+)p?$/)?.[1]);
      return {height, tier, path: '第 ' + (listing.frames.findIndex(f => f.name === frame) + 1) + ' 帧 · ' + (catalog.standard[channel] || channel), url: downloadUrl(rid,{frame,tier,channel,inline:1}).slice(API.length)};
    }).sort((a,b) => b.height - a.height);
  }
  function originalAt(list, tier) {
    const source = list.find(it => it.tier === tier);
    if (!source) return null;
    const compare = list.find(it => it.height === (source.height === 540 ? 1440 : 540));
    return {...source, compare};
  }
  async function compareOriginals(shots) {
    const main = shots.find(p => p.height === 1440) || shots[0];
    if (zoom.open) return;
    await enlarge('',main.path,false,originalAt(shots,main.tier));
    if (zoom.open && !compare.hidden) compare.click();
  }
  function originals(get) {
    const line = el('div', null, 'originals');
    get.list.then(list => {
      if (!list) { line.textContent = '原图清单不可用，仅可查看已登记的样图。'; return; }
      const frame = el('select');
      frame.setAttribute('aria-label', '选择原图帧');
      for (const [i, f] of list.frames.entries()) frame.append(new Option('第 ' + (i + 1) + ' 帧', f.name));
      const channels = el('select');
      channels.setAttribute('aria-label', '原图通道');
      const buttons = el('div');
      const sideBySide = button('同区对照','ghost',() => compareOriginals(pngs(get.rid,list,frame.value,channels.value)));
      function tiers() {
        const shots = pngs(get.rid, list, frame.value, channels.value);
        sideBySide.hidden = !shots.some(p => p.height === 540) || !shots.some(p => p.height === 1440);
        buttons.replaceChildren();
        if (!shots.length) buttons.textContent = '此帧无无损 PNG，请下载原始文件。';
        for (const shot of shots) {
          const btn = el('button', '查看原图 · ' + shot.tier, 'ghost');
          btn.onclick = () => enlarge('', shot.path, false, originalAt(shots,shot.tier));
          buttons.append(btn);
        }
      }
      frame.onchange = () => {
        const names = new Set((list.png?.[frame.value] || []).map(k => k.split('/')[1]));
        channels.replaceChildren();
        for (const name of names) channels.append(new Option(catalog.standard[name] || name,name));
        channels.hidden = !names.size;
        if (names.has('tonemapped')) channels.value = 'tonemapped';
        tiers();
      };
      channels.onchange = tiers;
      line.append(frame, channels, buttons, sideBySide);
      frame.onchange();
    });
    return line;
  }
  // The row, thumbnail and comparison share the same manifest for one refresh.
  function fileList(rid) {
    const {lists} = readings;
    if (!lists.has(rid)) {
      lists.set(rid, json(`/results/${encodeURIComponent(rid)}/download?list=1`)
        .then(found => ({...found, names:new Set(found.frames.map(f => f.name))}))
        .catch(() => { lists.delete(rid); return null; }));
    }
    return lists.get(rid);
  }
  let sampleRequest = 0;
  async function sampleZoom(image, sample, rid) {
    const seq = ++sampleRequest;
    const source = sample.original;
    if (!source) {
      const full = new URL(HGTarget.url(sample.url), location.origin);
      full.searchParams.delete('thumb');
      return enlarge(full.href, sample.label);
    }
    const list = await fileList(rid);
    if (seq !== sampleRequest || !image.isConnected || zoom.open) return;
    const shots = pngs(rid, list, source.frame, source.channel);
    return enlarge(image.src, sample.label, false, originalAt(shots, source.tier));
  }

  const zoom = $('zoom'), stage = zoom.querySelector('.pixel-stage');
  const pane = stage.firstElementChild;
  let zoomImage = new Image(), zooming, scale = 0;
  pane.append(zoomImage);
  const sizeOf = img => img.naturalWidth + ' × ' + img.naturalHeight;
  function centerOf(box) {
    return [(box.scrollLeft + box.clientWidth / 2) / box.scrollWidth, (box.scrollTop + box.clientHeight / 2) / box.scrollHeight];
  }
  function move(box, [x,y]) {
    box.scrollLeft = x * box.scrollWidth - box.clientWidth / 2;
    box.scrollTop = y * box.scrollHeight - box.clientHeight / 2;
  }
  function setPixels(level, at = centerOf(pane)) {
    scale = level;
    // Equal pane and image dimensions keep the same UV window, even for rounded tier widths.
    const images = [...stage.querySelectorAll('img')];
    if (!images.length) return;
    const ref = images.reduce((a,b) => a.naturalHeight >= b.naturalHeight ? a : b);
    if (!ref?.naturalHeight) return;
    const factor = scale ? scale / devicePixelRatio : Math.min(...images.flatMap(i =>
      [i.parentNode.clientWidth / ref.naturalWidth, i.parentNode.clientHeight / ref.naturalHeight]));
    for (const img of images) {
      img.style.width = ref.naturalWidth * factor + 'px';
      img.style.height = ref.naturalHeight * factor + 'px';
      img.classList.toggle('ds-original', !!scale);
      const ratio = ref.naturalHeight * factor * devicePixelRatio / img.naturalHeight;
      img.style.imageRendering = ratio > 1 ? 'pixelated' : '';
      img.title = sizeOf(img) + ' · ' + Math.round(ratio * 100) + '%';
    }
    for (const img of images) move(img.parentNode, at);
    if (images.length === 2) $('zoom-status').textContent = images.map(i => i.title).join(' 对照 ');
    $('zoom-toggle').textContent = scale === 1 ? '适应屏幕' : '1:1 原像素';
    for (const b of zoom.querySelectorAll('[data-zoom]')) b.setAttribute('aria-pressed', String(+b.dataset.zoom === scale));
  }
  $('zoom-toggle').onclick = () => setPixels(scale === 1 ? 0 : 1);
  for (const b of zoom.querySelectorAll('[data-zoom]')) b.onclick = () => setPixels(+b.dataset.zoom === scale ? 0 : +b.dataset.zoom);
  $('zoom-close').onclick = () => zoom.close();
  let pan;
  stage.addEventListener('pointerdown', e => {
    pan = null;
    if (!scale || e.pointerType !== 'mouse' || e.button !== 0 || e.target.tagName !== 'IMG') return;
    e.preventDefault();
    const box = e.target.parentNode;
    pan = {box, x:e.clientX, y:e.clientY, left:box.scrollLeft, top:box.scrollTop};
    e.target.setPointerCapture(e.pointerId);
  });
  stage.addEventListener('pointermove', e => {
    if (!pan || !e.buttons || !e.target.hasPointerCapture(e.pointerId)) return;
    const dx = e.clientX - pan.x, dy = e.clientY - pan.y;
    if (Math.abs(dx) + Math.abs(dy) < 3) return;
    pan.moved = true;
    pan.box.scrollTo(pan.left - dx, pan.top - dy);
  });
  zoom.onclick = e => {
    if (!pan?.moved && (e.target === zoom || e.target === pane || e.target === zoomImage)) zoom.close();
    pan = null;
  };
  window.addEventListener('resize', () => { if (zoom.open) setPixels(scale); });
  // One comparison pair per snapshot. Reuse either side even when the user
  // opens the other thumbnail first. Drop the oldest decoded image on eviction.
  async function originalImage(source, request) {
    const {images} = readings;
    const img = images.get(source.url) || await decode(source, request);
    if (!img || zooming !== request) return;
    if (images === readings.images) {
      images.delete(source.url);
      images.set(source.url,img);
      request.urls = request.urls.filter(url => url !== img.src);
      if (images.size > 2) {
        const oldest = images.keys().next().value;
        URL.revokeObjectURL(images.get(oldest).src);
        images.delete(oldest);
      }
    }
    return img;
  }
  async function decode(source, request) {
    const {signal} = request.controller;
    const timer = setTimeout(() => request.controller.abort(), 120000);
    try {
      // readWithBackoff handles the headers only. A PNG body can still be interrupted.
      for (let attempt = 0; attempt < 3; attempt++) {
        const response = await read(source.url, {signal, ...(attempt ? {cache:'reload'} : {})});
        if (response.redirected && new URL(response.url).pathname === '/dash/login') throw Object.assign(Error(), {status:401});
        try {
          const blob = await response.blob();
          if (zooming !== request) return;
          const img = new Image();
          img.src = URL.createObjectURL(blob);
          request.urls.push(img.src);
          await img.decode();
          if (zooming === request) return img;
          return;
        } catch (error) {
          if (signal.aborted || attempt === 2 || !['TypeError','EncodingError'].includes(error.name)) throw error;
          $('zoom-status').textContent = '原图传输中断，正在重试…';
          await new Promise(resolve => setTimeout(resolve, 250 * 2 ** attempt));
          if (zooming !== request || signal.aborted) return;
        }
      }
    } finally { clearTimeout(timer); }
  }
  function imageError(error) {
    if ([401,403].includes(error.status)) return '原图访问受限，请核对登录权限';
    if (error.status === 404) return '清单中的对照原图未找到';
    if (error.status === 415) return '此通道不支持原图预览';
    if (error.name === 'EncodingError') return '原图无法解码，请核对文件';
    return '原图传输中断，请重试';
  }
  const compare = $('zoom-compare');
  compare.onclick = async () => {
    const request = zooming, at = centerOf(pane);
    if (stage.children.length > 1) {
      stage.lastChild.remove();
      compare.textContent = '同区对照';
      $('zoom-status').textContent = '原图 ' + sizeOf(zoomImage);
      setPixels(scale, at);
      return;
    }
    compare.disabled = true;
    try {
      const img = await originalImage(request.compare, request);
      if (!img) return;
      const box = el('div');
      img.alt = request.compare.path;
      box.tabIndex = 0;
      box.append(img);
      stage.append(box);
      $('zoom-status').textContent = sizeOf(zoomImage) + ' 对照 ' + sizeOf(img);
      compare.textContent = '单图';
      setPixels(scale, at);
    } catch (error) {
      if (zooming === request) $('zoom-status').textContent = imageError(error);
    } finally { if (zooming === request) compare.disabled = false; }
  };
  // Only the actively manipulated pane drives the other. Avoid reciprocal scroll events at image edges.
  let driver = pane;
  for (const name of ['wheel','pointerdown','touchstart','focusin']) stage.addEventListener(name, e => {
    driver = e.target.closest('.pixel-stage > div') || pane;
  }, {passive:true});
  stage.addEventListener('scroll', e => {
    if (stage.children.length === 2 && e.target === driver) move(driver === pane ? stage.lastChild : pane, centerOf(driver));
  }, true);
  async function enlarge(src, alt, pixels, original) {
    if (zoom.open) return;
    const wanted = zooming = {urls:[], controller:new AbortController(), compare:original?.compare};

    $('zoom-caption').textContent = alt;
    $('zoom-status').textContent = original?.url ? '加载原图…' : '加载预览…';
    const buttons = zoom.querySelectorAll('[data-zoom], #zoom-toggle');
    for (const b of buttons) b.disabled = true;
    compare.hidden = true;
    compare.textContent = '同区对照';
    compare.disabled = false;
    zoom.showModal();
    scale = 0;
    let full;
    if (original?.url) {
      try { full = await originalImage(original, wanted); }
      catch (error) {
        if (zooming !== wanted) return;
        if (!src) { $('zoom-status').textContent = imageError(error); return; }
      }
    }
    if (zooming !== wanted) return;
    try {
      if (!full && !src) throw Error();
      zoomImage = full || new Image();
      zoomImage.classList.toggle('ds-pixels', !!pixels);
      zoomImage.alt = full ? original.path : alt;
      if (!full) zoomImage.src = src;
      pane.replaceChildren(zoomImage);
      if (!full) await zoomImage.decode();
      if (zooming !== wanted) return;
      const mismatch = full && original.height && original.height !== zoomImage.naturalHeight;
      $('zoom-status').textContent = (full ? '原图 ' : '仅预览 ') + sizeOf(zoomImage) + (mismatch ? ' · 与登记档位不符' : '');
      compare.hidden = !full || !wanted.compare;
      for (const b of buttons) b.disabled = false;
      setPixels(0, [.5,.5]);
    } catch {
      if (zooming === wanted) $('zoom-status').textContent = '原件无法读取，请检查存储状态';
    }
  }
  zoom.addEventListener('close', () => {
    zooming?.controller.abort();
    for (const url of zooming?.urls || []) URL.revokeObjectURL(url);
    stage.replaceChildren(pane);
    zoomImage = new Image();
    pane.replaceChildren(zoomImage);
    zooming = null;
    driver = pane;
  });
  $('shell-tech').addEventListener('click', () => {
    if (document.documentElement.classList.contains('show-tech')) loadUnreferencedJobs();
  });
  $('refresh').addEventListener('click', () => load(true));
  load();
})();
