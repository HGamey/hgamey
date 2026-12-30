// 全部手机: every phone on every computer that joined, as the center sees it, with what can be done to it remotely and
// links to control it or send it a job.
window.HGFleetPhones = (() => {
  'use strict';
  const view = document.getElementById('all-phones');
  const ACTIONS = [['install', '装包'], ['push', '推文件'], ['shell', '命令'], ['screenshot', '截图']];
  const STATE = {on: '在线', old: '在线', off: '离线'};

  function el(tag, text, className) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (className) node.className = className;
    return node;
  }
  function link(text, href) { const node = el('a', text, 'workspace-link'); node.href = href; return node; }
  // 在做: the task a phone is working for and how long its job has run, else 空闲. A phone that is not there: —.
  // A cell with nothing known is — under its heading; on a phone, where rows have no headings, it is left out (CSS).
  const unknown = cell => { cell.classList.add('phone-unknown'); return cell; };
  const ran = s => s < 3600 ? `${Math.max(1, Math.round(s / 60))} 分钟` : s < 172800 ? `${Math.round(s / 3600)} 小时` : `${Math.round(s / 86400)} 天`;
  function doing(holder, phone) {
    const cell = el('span', null, 'phone-work');
    if (!phone.online) { cell.textContent = view.dataset.layout === 'tree' ? '连接后核对游戏与采集能力' : '—'; return unknown(cell); }
    if (!holder && phone.state === 'old' && view.dataset.layout === 'tree') {
      cell.textContent = '请先刷新快照，核对是否空闲';
      return cell;
    }
    if (!holder) { cell.textContent = '空闲'; cell.classList.add('is-idle'); return cell; }
    const what = holder.research_title || holder.label || (holder.kind === 'external' ? '别的程序' : '一个作业');
    cell.append(holder.research_id ? link(what, `/dash/research?kind=research&id=${encodeURIComponent(holder.research_id)}`) : el('span', what));
    if (holder.started) cell.append(el('span', `已跑 ${ran(Math.max(0, Date.now() / 1000 - holder.started))}`, 'phone-note'));
    return cell;
  }

  function fields(item, node, holder, running, workKnown) {
    const phone = HGPhoneState.of(item), note = HGPhoneState.note(phone);
    const name = el('div', null, 'phone-name');
    const topology = view.dataset.layout === 'tree';
    const full = HGPhoneState.name(item);
    const label = el('strong', full, topology ? 'st-title' : '');
    label.title = full;
    name.append(label, el('span', item.serial, 'phone-serial tech'));
    const state = el('span', null, 'phone-state');
    const status = item.observation?.state === 'unauthorized' ? '设备待授权' : STATE[phone.state];
    state.append(el('i', null, 'phone-dot'), el('span', status));
    const when = phone.state === 'old' ? note || '暂无读数' : HGPhoneState.lastSeen(phone);
    if (when) state.append(el('span', when, 'phone-note'));
    if (view.dataset.layout === 'tree') {
      if (phone.state === 'old' && when) state.lastChild.classList.add('st-note');
      if (phone.state === 'off') state.children[1].classList.add('st-note');
    }
    if (phone.online) state.append(...HGPhoneState.warnings(item.observation).map(text => el('span', text, 'task-state warn')));
    const cleanup = HGPhoneState.cleaned(item.observation);
    if (cleanup) { const tag = el('span', cleanup.text, 'task-state warn phone-cleaned'); tag.title = cleanup.title; state.append(tag); }
    const task = doing(holder, phone);
    if (phone.state === 'on' && HGPhoneState.unregistered(item) && !holder && !running) {
      task.textContent = '未登记';
      task.classList.remove('is-idle');
    }
    if (!workKnown && !running && phone.online && (phone.state === 'on' || view.dataset.layout === 'list')) {
      task.textContent = '占用待核实';
      task.classList.remove('is-idle');
    }
    if (running && !holder && phone.online) {
      task.textContent = '运行中';
      task.classList.remove('is-idle');
    }
    return {phone, name, host:el('span', node, 'phone-node'), state, task};
  }
  function row(item, node, holder, running, workKnown) {
    const {phone, name, host, state, task} = fields(item, node, holder, running, workKnown);
    const li = el('li', null, `phone-row is-${phone.state}`);
    li.dataset.ref = item.ref;
    const actions = ACTIONS.filter(([action]) => (item.remote_actions || []).includes(action)).map(([, label]) => label);
    // Only a phone that is there can be controlled or sent a job.
    const go = el('span', null, 'phone-links');
    if (phone.online && item.remote_actions?.length) go.append(link('远程控制', `/dash/control?device=${encodeURIComponent(item.ref)}`));
    if (phone.online) go.append(link('派作业', `/dash/jobs?phone=${encodeURIComponent(item.ref)}`));
    const os = el('span', phone.os || '—', 'phone-os'), root = el('span', phone.root == null ? '—' : phone.root ? 'root' : '无 root', 'phone-root');
    li.append(name, host, state, task, phone.os ? os : unknown(os), phone.root == null ? unknown(root) : root,
      el('span', phone.online && actions.length ? actions.join(' · ') : '不可远程', 'phone-actions'), go);
    return li;
  }

  function describe(item, holder) {
    const phone = HGPhoneState.of(item), seen = item.observation || {};
    const meta = el('div', null, 'phone-use');
    const foreground = HGGameNames[seen.foreground?.split?.('/')[0]];
    const packages = item.installed_games || seen.installed_games || seen.installed_packages;
    const names = new Set((Array.isArray(packages) ? packages : []).filter(Boolean).map(g =>
      HGGameNames[g.package || g.game_id || g] || g.title || g.name || (typeof g === 'string' && !g.includes('.') ? g : '')).filter(Boolean));
    const gray = seen.layers?.find(l => l.layer === 'gray');
    const role = names.size ? '游戏画面采集' : item.remote_actions?.includes('install') ? '游戏安装与调试' : '';
    const purpose = item.purpose || holder?.research_title || (phone.state === 'on' ? role : '');
    if (purpose && purpose !== holder?.research_title) meta.append(el('strong',purpose));
    if (names.size) meta.append(el('span', (phone.state === 'on' ? '已装 · ' : '上次已装 · ') + [...names].join('、')));
    else if (foreground) meta.append(el('span','前台 · ' + foreground));
    else if (phone.state === 'on') meta.append(el('span', Array.isArray(packages) ?
      '未发现登记游戏' : holder ? '空闲后核对游戏' : '安装情况待核实'));
    const blocked = holder?.blocked_reason || (phone.state === 'on' && gray?.blocked_by);
    if (blocked) meta.append(el('span', blocked, 'task-state warn'));
    if (phone.state === 'on' && !blocked) meta.append(link('安排采集 →', HGTarget.url('/dash/skills?phone=' + encodeURIComponent(item.ref) + '#schedule')));
    return meta;
  }
  // The topology starts both reads. Diagnostics may mount after a fast
  // response, so let them consume that same first snapshot once. Later
  // refreshes share only pending work, never a pre-edit revision.
  const shared = new Map(), initial = new Map();
  const first = new Set(['/dash/api/nodes','/dash/api/node/devices']);
  function read(path, diagnostics = false) {
    if (diagnostics && initial.has(path)) {
      const result = initial.get(path);
      initial.delete(path);
      return result;
    }
    if (shared.has(path)) return shared.get(path);
    const request = HGTarget.fetch(path, {
      credentials:'same-origin', cache:'no-store', signal:AbortSignal.timeout(9000),
    }).then(async response => {
      if (response.ok && response.headers.get('content-type')?.includes('application/json')) return response.json();
      const auth = [401,403].includes(response.status) || response.redirected;
      const body = await response.json().catch(() => null);
      const why = typeof body?.error === 'string' ? body.error : body?.error?.message;
      throw Object.assign(new Error(auth ? '请重新登录后刷新' : why || '目录暂不可用'), {status:response.status,auth});
    }).finally(() => shared.delete(path));
    shared.set(path, request);
    if (first.delete(path) && !diagnostics) initial.set(path, request);
    return request;
  }
  function readError(error) {
    if (error?.auth || error?.status === 401) return '登录已失效，请重新登录';
    if (['TimeoutError','AbortError'].includes(error?.name) || /timed? ?out/i.test(error?.message)) return '连接超时，请重试';
    return error?.message && /[\u4e00-\u9fff]/.test(error.message) ? error.message : '连接中断，请重试';
  }
  return {row, fields, describe, read, readError};
})();
