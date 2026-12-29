// The catalog is a projection of the result index. No state here changes a sign-off or a frame.
window.HGCatalog = (() => {
  'use strict';
  const systems = ['纯血鸿蒙 7.1', '鸿蒙 4.3', 'Android'];
  const games = ['原神', '异环', '洛克王国', 'PUBG'];
  const types = {
    '连续帧连拍': [/连拍|连续帧|burst|sequence|temporal/i, '核对相邻帧位移与时序连续性'],
    '双目立体': [/双目|立体|stereo|binocular/i, '对照左右眼视差与深度'],
    '角色与皮肤特写': [/角色特写|皮肤|菜单|skin|menu|portrait/i, '检查皮肤材质与角色轮廓'],
    '1× 无 MSAA': [/无\s*MSAA|no[-_ ]?msaa|msaa[-_ ]?(?:off|1x)|1x[-_ ]?msaa/i, '查看未多重采样的原生边缘'],
    '战斗特效': [/战斗|特效|battle|combat|vfx/i, '检查高速运动下的粒子与遮挡'],
    '通用场景': [/.*/, '对照场景光照与几何细节'],
  };
  const standard = {tonemapped:'成片', lit_hdr:'线性光照', depth:'深度', motion_vectors:'运动矢量',
    albedo:'本色', normal:'法线', material:'材质', ui_layer:'透明界面'};
  const keys = Object.keys(standard);
  const clean = v => !!v && !/^(?:unknown|未提供|未记录|—)$/i.test(String(v).trim());
  function system(text) {
    if (/open\s*harmony\s*7\.1|纯血鸿蒙|hm71|ohos[-_ ]?71|鸿蒙\s*7\.1/i.test(text)) return systems[0];
    if (/harmonyos\s*4\.3|鸿蒙\s*4\.3|hm43/i.test(text)) return systems[1];
    if (/android|color\s*os|red\s*magic|magic\s*os|origin\s*os|hyper\s*os|one\s*ui|oxygen\s*os|oneplus|oppo|honor|nx809j|plc110|pkg110|phk110|aap-an00/i.test(text)) return systems[2];
    if (/harmony|ohos|鸿蒙/i.test(text)) return '鸿蒙（版本待核）';
    return '系统待核';
  }
  function branchName(branch) {
    if (branch.os_key === 'android' || branch.os_family === 'android') return systems[2];
    return branch.os_family === 'desktop' ? branch.os_label : system(branch.os_detail || branch.os_label);
  }
  function classify(item, gameName, model, branch) {
    const d = item.dataset, l = item.labels || {};
    const text = [l.device, model, l.system, l.os, l.api, d.capture_method, d.name, item.title, item.result_id, d.purpose].join(' ');
    const os = branch ? branchName(branch) : system(text);
    const game = gameName || (/原神|genshin|yuanshen|\bgi\b/i.test(text) ? '原神' :
      /异环|nte\b|\byh\b/i.test(text) ? '异环' : /洛克王国|\bnrc\b|\broco\b/i.test(text) ? '洛克王国' :
      /pubg/i.test(text + ' ' + l.game_id) ? 'PUBG' : '其他游戏');
    const api = /gles|opengl es/i.test(text) ? 'GLES' : /vulkan|\bvk\b/i.test(text) ? 'Vulkan' : '';
    const type = (branch?.modality_key !== 'general' && Object.hasOwn(types,branch?.modality_label) && branch.modality_label) ||
      Object.keys(types).find(t => t !== '连续帧连拍' && t !== '通用场景' && types[t][0].test(text)) ||
      (types['连续帧连拍'][0].test(text) ? '连续帧连拍' : '通用场景');
    const training = !/功能样本|功能验证|functional|probe/i.test(text) && (/训练|training/i.test(text) || ['通用场景','连续帧连拍'].includes(type));
    const hint = game === '异环' ? '动体位移与材质编号分开存' :
      game === '洛克王国' ? '多档原生画面与角色动态掩码' :
      game === '原神' && os === systems[0] ? '深度已翻转统一，近亮远暗' :
      game === '原神' && api === 'Vulkan' ? '原生反向深度，近亮远暗' :
      game === 'PUBG' ? '对照远近目标和快速转向画面' : types[type][1];
    return {os, game, api, type, hint, training, proof: types[type][1]};
  }
  function explain(key, c, spec) {
    if (key === 'motion_vectors' && c.game === '原神') {
      const formats = spec?.channels?.find(ch => ch.key === key)?.formats || [];
      return formats.length && formats.every(fmt => /\bR\s*G\s*B(?:A|\b)/i.test(fmt)) ?
        'RG全屏位移，B保留原始分量' : 'RG记录全屏像素位移';
    }
    if (key.endsWith('_alpha')) return '灰度另存着色编号，避免看图发黑';
    return {
      tonemapped:'纯三维成片，检查原生画面边缘', lit_hdr:'映射前的线性光照，保留亮部细节',
      depth:c.os === systems[0] && c.api === 'GLES' ? '已无损翻转为反向深度，近亮远暗' : c.api === 'Vulkan' ? '原生反向深度，1近0远' : '记录相机到画面的远近关系',
      motion_vectors:c.game === '异环' ? 'RG为动体位移，B=1标动体' : '记录画面像素在相邻帧间的位移',
      albedo:'去光照本色，RGB分存防黑块', normal:'表面朝向，RGB分存防黑块',
      material:'材质分区，第四通道另存灰度', ui_layer:'黑白双底还原独立透明界面', dynamic_mask:'从渲染层提取动态角色前景',
    }[key] || '扩展通道，按采集清单存储';
  }
  function channel(spec, key) {
    const standard = spec?.standard_channels?.[key];
    if (standard) return standard.present ? standard : undefined;
    return spec?.channels?.find(ch => ch.key === key);
  }
  function reason(spec, key) {
    if (!spec) return '未取得通道清单，需核对原件';
    const ch = channel(spec, key);
    if (ch) return ch.frames < spec.frames ? '仅 ' + ch.frames + '/' + spec.frames + ' 帧包含此通道' : '';
    const note = spec.missing_channels?.[key];
    if (clean(note)) return note;
    return '此批次清单未列该通道';
  }
  function dimensions(items) {
    const collect = field => [...new Set(items.map(it => it.catalog[field]))];
    const actual = collect('os');
    const wanted = [...systems].reverse();
    return {systems:[...new Set([...wanted, ...actual])], games:[...new Set([...games, ...collect('game')])], types:Object.keys(types)};
  }
  // Summarize exactly this visible cohort. A modality's server summary can include archived versions.
  function difference(rows, group) {
    if (rows.length < 2) return '';
    const ids = group?.ids;
    if (group?.text && ids.size === rows.length && rows.every(row => ids.has(row.result_id))) return group.text;
    const distinct = values => [...new Set(values.filter(clean))];
    const names = distinct(rows.map(it => it.dataset.name).filter(v => /[\u4e00-\u9fff]/.test(v)));
    const devices = distinct(rows.map(it => it.labels?.device));
    const versions = distinct(rows.map(it => it.dataset.version));
    const frames = rows.map(it => it.dataset.frames).filter(n => Number.isFinite(n) && n > 0);
    const parts = [];
    if (names.length > 1) {
      let start = 0;
      while (start < names[0].length && names.every(t => t[start] === names[0][start])) start++;
      const labels = names.slice(0, 3).map(s => s.slice(start).trim());
      const suffix = labels.every(s => /[\u4e00-\u9fff]/.test(s)) ? labels : names.slice(0, 3);
      parts.push('含' + suffix.map(s => s.length > 16 ? s.slice(0, 15) + '…' : s).join('、') + (names.length > 3 ? '等' : ''));
    }
    if (devices.length > 1) parts.push(devices.length + ' 种设备配置');
    if (frames.length === rows.length && Math.min(...frames) !== Math.max(...frames)) parts.push(`每套 ${Math.min(...frames)}–${Math.max(...frames)} 帧`);
    if (versions.length > 1) parts.push(versions.length + ' 个版本');
    return parts.join(' · ') || '分批登记，清单未区分场景';
  }
  const SHOT = /^(?:(.+?)\.)?(\d+)x(\d+)\.([A-Za-z0-9_-]+?)(\.detail|\.original)?\.(?:png|jpe?g|webp|gif|avif)$/i, JOB_REF = /^job:([0-9a-f]{12}):(.+)$/;
  const outputUrl = (job, path) => `/jobs/${encodeURIComponent(job)}/out?${new URLSearchParams({path})}`;
  // Frames whose pictures follow the naming, in the order given; null unless some frame has two tiers or more.
  function shots(entries, listed = [], multi = true) {
    const frames = new Map(listed.map(f => [f.key, {key: f.key, label: f.label || f.key, box: f.detail, pictures: new Map()}]));
    const tiers = new Map(), channels = [];
    for (const {path, url} of entries) {
      const parts = String(path).split('/'), file = parts.pop(), m = SHOT.exec(file);
      if (!m) continue;
      const key = m[1] || parts.pop() || '', tier = `${m[2]}x${m[3]}`, channel = m[4];
      if (!frames.has(key)) frames.set(key, {key, label: key, box: null, pictures: new Map()});
      frames.get(key).pictures.set(`${tier}|${channel}|${m[5] ? m[5].slice(1) : 'whole'}`, {url, path});
      tiers.set(tier, {tier, width: +m[2], height: +m[3]});
      if (!channels.includes(channel)) channels.push(channel);
    }
    const used = [...frames.values()].filter(f => f.pictures.size);
    if (!used.length || multi && !used.some(f => new Set([...f.pictures.keys()].map(k => k.split('|')[0])).size > 1)) return null;
    const known = keys;
    return {frames: used, tiers: [...tiers.values()].sort((a, b) => a.width - b.width || a.height - b.height),
      channels: channels.sort((a, b) => (known.indexOf(a) + 1 || 99) - (known.indexOf(b) + 1 || 99))};
  }

  function indexEntries(source, list) {
    const dir = String(source.path).split('/').slice(0, -1).join('/');
    return (Array.isArray(list.files) ? list.files : []).map(file => {
      const ref = JOB_REF.exec(String(file)), path = ref ? ref[2] : [dir, file].filter(Boolean).join('/');
      return {path, url:outputUrl(ref ? ref[1] : source.job_id, path)};
    });
  }
  function approved(tree) {
    return tree.tree.flatMap(os => os.games.flatMap(g => g.modalities.flatMap(t => t.datasets)))
      .filter(d => d.status_bucket === 'approved' && d.manifest_matches !== false && !d.superseded_by);
  }
  function thumbnail(path) {
    if (typeof path !== 'string' || !path.startsWith('/dash/api/')) return null;
    const url = new URL(path,location.origin);
    if (url.origin !== location.origin || !/^\/dash\/api\/(jobs\/[^/]+\/out|research-attachments\/[^/]+)$/.test(url.pathname)) return null;
    url.searchParams.set('thumb','1');
    return url.pathname + url.search;
  }
  return {approved, thumbnail, shots, indexEntries, outputUrl, difference, branchName, classify, dimensions, standard, keys, channel, reason, explain, clean};
})();
