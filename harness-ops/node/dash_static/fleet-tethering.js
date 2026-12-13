// 经中心上网 (gnirehtet): center relay service status + per-phone reverse/tun0 checks and enable/disable controls.
(() => {
  'use strict';
  const API = '/dash/api', $ = id => document.getElementById(id);
  const STATE_LABEL = {active: ['已开启', 'ok'], partial: ['部分就绪', 'warn'], off: ['未开启', 'unknown'], offline: ['离线', 'unknown']};
  let busy = false, pendingUnlock = null;

  function el(tag, text, cls) {
    const n = document.createElement(tag);
    if (text != null) n.textContent = String(text);
    if (cls) n.className = cls;
    return n;
  }

  function showMessage(text, isErr) {
    const box = $('tethering-message');
    box.textContent = text || '';
    box.hidden = !text;
    box.classList.toggle('task-error', !!isErr);
  }

  async function req(path, init) {
    const response = await HGTarget.fetch(API + path, {credentials: 'same-origin', cache: 'no-store', ...init});
    if (response.ok) return response.json();
    const body = await response.json().catch(() => null);
    const reason = typeof body?.error === 'string' ? body.error : body?.error?.message;
    const err = new Error(reason || `HTTP ${response.status}`);
    err.status = response.status;
    err.steer = !!body?.need_steer;
    throw err;
  }

  const getJson = path => req(path);
  const postJson = (path, data) => req(path, {
    method: 'POST',
    headers: {'Content-Type': 'application/json', 'X-HG': '1'},
    body: JSON.stringify(data || {}),
  });

  function showUnlock(retryFn) {
    pendingUnlock = retryFn;
    const slot = $('tethering-unlock');
    slot.replaceChildren();
    const form = el('form', null, 'tether-unlock');
    const input = el('input');
    input.type = 'password';
    input.placeholder = '输入操作口令';
    input.autocomplete = 'current-password';
    input.required = true;
    const ok = el('button', '解锁并继续', 'ghost');
    ok.type = 'submit';
    const cancel = el('button', '取消', 'ghost');
    cancel.type = 'button';
    cancel.onclick = () => { slot.replaceChildren(); pendingUnlock = null; };
    const status = el('span', '', 'note');
    form.append(el('span', '操作口令：'), input, ok, cancel, status);
    form.onsubmit = async e => {
      e.preventDefault();
      ok.disabled = true;
      status.textContent = '验证中…';
      try {
        await postJson('/steer/unlock', {pw: input.value});
        slot.replaceChildren();
        const fn = pendingUnlock;
        pendingUnlock = null;
        if (fn) await fn();
      } catch (err) {
        status.textContent = err.message;
        ok.disabled = false;
      }
    };
    slot.append(form);
    input.focus();
  }

  function chip(label, value, tone) {
    return el('span', `${label}：${value}`, `tether-chip ${tone || ''}`.trim());
  }

  function renderRelay(relay) {
    const box = $('tethering-relay');
    box.replaceChildren();
    if (!relay) return;
    box.append(
      el('span', relay.running ? 'relay 运行中' : 'relay 未运行', `task-state ${relay.running ? '' : 'warn'}`),
      el('span', `${relay.service} (${relay.service_state}) · 端口 ${relay.port}${relay.port_listening ? ' 监听中' : ' 未监听'}`, 'tech'),
    );
    if (!relay.bin_available) box.append(el('span', '未找到 gnirehtet', 'task-state warn'));
    const startBtn = $('tethering-relay-start');
    startBtn.hidden = !(!relay.running && relay.can_start);
  }

  function renderPhone(phone, relay) {
    const li = el('li', null, 'tether-row');
    li.dataset.serial = phone.serial;
    li.dataset.state = phone.state;

    const name = el('div', null, 'tether-phone');
    name.append(el('strong', phone.label || phone.serial), el('span', phone.serial, 'tech tether-serial'));

    const [stText, stTone] = STATE_LABEL[phone.state] || [phone.state, 'unknown'];
    const st = el('span', stText, `task-state ${stTone === 'ok' ? '' : stTone}`.trim());

    const checks = el('div', null, 'tether-checks');
    checks.append(chip('服务', relay?.running ? '正常' : '未启动', relay?.running ? 'ok' : 'warn'));
    if (phone.adb_connected) {
      checks.append(
        chip('reverse', phone.reverse ? '已建立' : '未建立', phone.reverse ? 'ok' : 'bad'),
        chip('tun0', phone.tun0 ? (phone.tun0_ip || '已启动') : '未启动', phone.tun0 ? 'ok' : 'bad'),
      );
      if (phone.apk_installed === false) checks.append(chip('APK', '未安装', 'warn'));
    } else {
      checks.append(chip('reverse', '—', 'bad'), chip('tun0', '—', 'bad'));
    }

    const actions = el('div', null, 'tether-actions');
    if (phone.adb_connected) {
      if (!phone.active) {
        const onBtn = el('button', '开启', 'ghost tether-enable');
        onBtn.type = 'button';
        onBtn.disabled = !relay?.bin_available;
        const doEnable = async () => {
          onBtn.disabled = true;
          showMessage(`正在为 ${phone.label || phone.serial} 开启经中心上网…`, false);
          try {
            const res = await postJson(`/tethering/phones/${encodeURIComponent(phone.serial)}/enable`, {});
            await load(true);
            showMessage(res?.note || `${phone.label || phone.serial} 已开启经中心上网`, false);
          } catch (err) {
            onBtn.disabled = false;
            if (err.steer) { showMessage('需要操作口令', true); showUnlock(doEnable); }
            else showMessage(err.message, true);
          }
        };
        onBtn.addEventListener('click', doEnable);
        actions.append(onBtn);
      }
      if (phone.active || phone.reverse || phone.tun0) {
        const offBtn = el('button', '关闭', 'ghost tether-disable');
        offBtn.type = 'button';
        const doDisable = async () => {
          offBtn.disabled = true;
          showMessage(`正在关闭 ${phone.label || phone.serial} 经中心上网…`, false);
          try {
            await postJson(`/tethering/phones/${encodeURIComponent(phone.serial)}/disable`, {});
            await load(true);
            showMessage(`${phone.label || phone.serial} 已关闭经中心上网`, false);
          } catch (err) {
            offBtn.disabled = false;
            if (err.steer) { showMessage('需要操作口令', true); showUnlock(doDisable); }
            else showMessage(err.message, true);
          }
        };
        offBtn.addEventListener('click', doDisable);
        actions.append(offBtn);
      }
    }

    li.append(name, st, checks, actions);
    return li;
  }

  function render(data) {
    const section = $('phone-tethering');
    if (!data || !data.available) {
      section.hidden = true;
      return;
    }
    section.hidden = false;
    renderRelay(data.relay);
    const list = $('tethering-list');
    const phones = data.phones || [];
    if (!phones.length) {
      list.replaceChildren();
      showMessage('本节点当前无 ADB 手机。', false);
      return;
    }
    list.replaceChildren(...phones.map(p => renderPhone(p, data.relay)));
  }

  async function load(force) {
    if (busy) return;
    busy = true;
    try {
      const data = await getJson('/tethering' + (force ? '?refresh=1' : ''));
      render(data);
    } catch (err) {
      if (!$('phone-tethering').hidden) showMessage(`读取失败：${err.message}`, true);
    } finally {
      busy = false;
    }
  }

  $('tethering-refresh').addEventListener('click', () => { showMessage('', false); load(true); });
  $('tethering-relay-start').addEventListener('click', () => {
    const doStart = async () => {
      const btn = $('tethering-relay-start');
      btn.disabled = true;
      showMessage('正在启动 relay 服务…', false);
      try {
        await postJson('/tethering/relay/start', {});
        await load(true);
        showMessage('relay 服务已启动', false);
      } catch (err) {
        btn.disabled = false;
        if (err.steer) { showMessage('需要操作口令', true); showUnlock(doStart); }
        else showMessage(err.message, true);
      }
    };
    doStart();
  });
  $('refresh-fleet')?.addEventListener('click', () => load(true));
  load(false);
})();
