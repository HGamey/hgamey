// A phone as the center sees it, the same on every page: on when its computer's link is up and the newest reading has it
// online (old when that reading is stale: shown as usual, with the reading's age); otherwise off, with when a reading
// last had it online.
window.HGPhoneState = (() => {
  'use strict';
  const os = text => text && text.replace(/\s*\(SDK \d+\)$/, '').replace(/^OpenHarmony-(\d+\.\d+).*$/, 'OpenHarmony $1');
  function age(at) {
    const s = Math.max(0, Date.now() / 1000 - at);
    if (s < 60) return '刚刚';
    if (s < 3600) return `${Math.floor(s / 60)} 分钟前`;
    if (s < 86400) return `${Math.floor(s / 3600)} 小时前`;
    return `${Math.floor(s / 86400)} 天前`;
  }
  // Device aliases are useful. Hardware serials belong in technical details.
  function name(item) {
    const seen = item.observation || item, id = item.device_id || item.serial;
    const model = seen.model || item.model;
    const brand = seen.brand && model && !model.toLowerCase().startsWith(seen.brand.toLowerCase()) ? seen.brand : '';
    const alias = [item.label, id].find(s => s && !/^(?:hdc:|adb:)?(?=.*\d)[A-Za-z0-9]{9,}$/i.test(s));
    const friendly = item.display_model || item.market_name || [brand, model].filter(Boolean).join(' ');
    return friendly && friendly !== item.serial ? friendly : alias || (item.node_name ? item.node_name + ' 设备' : '设备');
  }
  const unregistered = p => p.registered === false || p.device_binding === null;
  function of(item) {
    const seen = item.observation || {}, read = seen.online != null;
    const state = !item.connected ? 'off' : item.stale ? 'old' : 'on';
    return {state, online: state !== 'off', read: read && item.sampled_at, seen: read, last: item.last_seen,
            title: seen.brand && seen.model ? `${seen.brand} ${seen.model}` : item.model || item.device_id,
            os: os(seen.os), root: read ? !!seen.root : null, transport: seen.transport};
  }
  const lastSeen = phone => phone.state === 'off' && phone.last ? `最后在线 ${age(phone.last)}` : '';
  const note = phone => phone.state === 'off' ? ['离线', lastSeen(phone)].filter(Boolean).join(' · ')
    : phone.state === 'old' && phone.read ? `读数 ${age(phone.read)}` : '';
  // A phone a person should look at, from its reading: battery under 10%, or a SoC at 45 °C or more. Shown only; jobs
  // are still sent to it.
  const LOW_PCT = 10, HOT_C = 45;
  function warnings(seen) {
    const level = seen?.battery?.level_pct, heat = seen?.thermal?.soc_max_c, out = [];
    if (typeof level === 'number' && level < LOW_PCT) out.push(`电量低 ${level}%`);
    if (typeof heat === 'number' && heat >= HOT_C) out.push(`过热 ${heat} °C`);
    return out;
  }
  // Leftover processes the node stopped on this phone in the last day (phone_cleanup): one line, each process on hover.
  const ran = s => { const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
    return d ? `${d} 天 ${h} 小时` : h ? `${h} 小时 ${m} 分` : `${Math.max(1, m)} 分`; };
  function cleaned(seen, now = Date.now() / 1000) {
    const processes = (seen?.cleanups || []).filter(c => c.at >= now - 86400).flatMap(c => c.processes || []);
    return processes.length ? {text: `清理了 ${processes.length} 个残留进程`,
      title: processes.map(p => `${p.name}（PID ${p.pid}，跑了 ${ran(p.elapsed_s)}）`).join('\n')} : null;
  }
  return {of, name, unregistered, note, lastSeen, age, os, warnings, cleaned};
})();
