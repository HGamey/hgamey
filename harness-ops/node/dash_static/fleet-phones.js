// 全部手机: every phone on every computer that joined, as the center sees it, with what can be done to it remotely and
// links to control it or send it a job.
(() => {
  'use strict';
  const API = '/dash/api', $ = id => document.getElementById(id);
  const ACTIONS = [['install', '装包'], ['push', '推文件'], ['shell', '命令'], ['screenshot', '截图']];
  const STATE = {on: '在线', old: '在线', off: '离线'};
  let busy = false;

  function el(tag, text, className) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (className) node.className = className;
    return node;
  }
  function link(text, href) { const node = el('a', text, 'workspace-link'); node.href = href; return node; }
  async function json(path) {
    const response = await HGTarget.fetch(API + path, {credentials: 'same-origin', cache: 'no-store'});
    if (response.ok) return response.json();
    const body = await response.json().catch(() => null);
    throw new Error(body?.error || `HTTP ${response.status}`);
  }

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

  function row(item, node, holder) {
    const phone = HGPhoneState.of(item), note = HGPhoneState.note(phone);
    const li = el('li', null, `phone-row is-${phone.state}`);
    li.dataset.ref = item.ref;
    const name = el('div', null, 'phone-name');
    name.append(el('strong', phone.title), el('span', item.serial, 'phone-serial'));
    const state = el('span', null, 'phone-state');
    state.append(el('i', null, 'phone-dot'), el('span', STATE[phone.state]));
    const when = phone.state === 'old' ? note || '暂无读数' : HGPhoneState.lastSeen(phone);
    if (when) state.append(el('span', when, 'phone-note'));
    if (phone.online) state.append(...HGPhoneState.warnings(item.observation).map(text => el('span', text, 'task-state warn')));
    const cleanup = HGPhoneState.cleaned(item.observation);
    if (cleanup) { const tag = el('span', cleanup.text, 'task-state warn phone-cleaned'); tag.title = cleanup.title; state.append(tag); }
    const actions = ACTIONS.filter(([action]) => (item.remote_actions || []).includes(action)).map(([, label]) => label);
    // Only a phone that is there can be controlled or sent a job.
    const go = el('span', null, 'phone-links');
    if (phone.online && item.remote_actions?.length) go.append(link('远程控制', `/dash/control?device=${encodeURIComponent(item.ref)}`));
    if (phone.online) go.append(link('派作业', `/dash/jobs?phone=${encodeURIComponent(item.ref)}`));
    const os = el('span', phone.os || '—', 'phone-os'), root = el('span', phone.root == null ? '—' : phone.root ? 'root' : '无 root', 'phone-root');
    li.append(name, el('span', node, 'phone-node'), state, doing(holder, phone), phone.os ? os : unknown(os), phone.root == null ? unknown(root) : root,
      el('span', actions.length ? actions.join(' · ') : '不可远程', 'phone-actions'), go);
    return li;
  }

  const view = $('all-phones'), list = $('all-phones-list');
  let snapshot;
  function connector() {
    const svg = document.createElementNS('http://www.w3.org/2000/svg','svg');
    svg.setAttribute('viewBox','0 0 30 28');
    svg.setAttribute('aria-hidden','true');
    svg.innerHTML = '<path d="M1 0v18q0 9 9 9h20" fill="none" stroke="currentColor" stroke-width="1.5"/>';
    return svg;
  }
  function describe(item, holder) {
    const phone = HGPhoneState.of(item), seen = item.observation || {};
    const meta = el('div', null, 'phone-use');
    const foreground = HGGameNames[seen.foreground?.split?.('/')[0]];
    const packages = item.installed_games || seen.installed_games || seen.installed_packages;
    const names = new Set((Array.isArray(packages) ? packages : []).map(g =>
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
  function draw() {
    if (!snapshot) return;
    const {hosts, items, holder, center} = snapshot;
    const flat = view.dataset.layout === 'list';
    const closed = new Set([...list.querySelectorAll('details:not([open])')].map(el => el.dataset.host));
    const focused = document.activeElement.closest('#all-phones-list [data-ref]');
    const focusedHost = document.activeElement.closest('.topology-host > summary')?.parentElement.dataset.host;
    const href = focused && document.activeElement.getAttribute('href');
    const nodes = document.createDocumentFragment();
    if (flat) {
      const ul = el('ul', null, 'phone-list');
      ul.append(...items.map(item => row(item, hosts.get(item.node_id), holder(item))));
      nodes.append(ul);
    } else {
      const heading = el('div', null, 'topology-root');
      heading.append(el('i', null, 'phone-dot'), el('strong','调度中心'), el('span',hosts.size + ' 个节点'));
      nodes.append(heading);
      const trunk = el('div', null, 'topology-hosts');
      for (const [id, name] of hosts) {
        const onHost = items.filter(item => item.node_id === id);
        const online = onHost.filter(item => HGPhoneState.of(item).online).length;
        const branch = el('details',null,'topology-host'), label = el('summary');
        branch.dataset.host = id;
        branch.open = !closed.has(id);
        label.append(connector(), el('strong',name), el('span',id === center ? '本机' : '执行节点'),
          el('span',onHost.length ? online + ' / ' + onHost.length + ' 在线' : '暂无手机登记'));
        const ul = el('ul',null,'phone-list');
        for (const item of onHost) {
          const job = holder(item);
          const card = row(item, name, job);
          card.append(describe(item,job),connector());
          ul.append(card);
        }
        branch.append(label,ul);
        trunk.append(branch);
      }
      nodes.append(trunk);
    }
    list.replaceChildren(nodes);
    if (focusedHost) [...list.querySelectorAll('.topology-host')].find(el =>
      el.dataset.host === focusedHost)?.querySelector('summary')?.focus({preventScroll:true});
    if (href) [...list.querySelectorAll('a')].find(a => a.closest('[data-ref]')?.dataset.ref === focused.dataset.ref &&
      a.getAttribute('href') === href)?.focus({preventScroll:true});
  }
  for (const btn of view.querySelectorAll('[data-layout-choice]')) btn.onclick = () => {
    view.dataset.layout = btn.dataset.layoutChoice;
    for (const option of view.querySelectorAll('[data-layout-choice]')) option.setAttribute('aria-pressed',String(option === btn));
    draw();
  };

  async function refresh() {
    if (busy || document.hidden) return;
    busy = true;
    try {
      const [nodes, phones, registry, work] = await Promise.all([json('/nodes'), json('/phones'),
        json('/node/devices').catch(() => ({devices: []})), json('/phone-work').catch(() => ({local: {}, remote: {}}))]);
      // Retired registrations on the center are not phones.
      const retired = new Set(registry.devices.filter(device => !device.enabled).map(device => device.device_id));
      const local = nodes.local;
      const names = new Map([[local.node_id, local.host?.hostname || '中心'], ...nodes.items.map(entry => [entry.node_id, entry.name])]);
      const items = phones.items.filter(item => !(item.node_id === local.node_id && retired.has(item.device_id)));
      const online = items.filter(item => HGPhoneState.of(item).online).length;
      $('all-phones-count').textContent = `${items.length} 台 · ${online} 台在线`;
      const holder = item => item.node_id === local.node_id ? work.local[item.serial] : work.remote[item.ref];
      for (const item of items) if (!names.has(item.node_id)) names.set(item.node_id,item.node_name || '执行节点');
      snapshot = {hosts:names, center:local.node_id, items, holder};
      draw();
      $('all-phones-message').textContent = items.length ? '' : '还没有手机。';
    } catch (error) {
      $('all-phones-message').textContent = `读取失败：${error.message}`;
    } finally { busy = false; }
  }
  $('refresh-fleet').addEventListener('click', refresh);
  document.addEventListener('visibilitychange', refresh);
  setInterval(refresh, 30000);
  refresh();
})();
