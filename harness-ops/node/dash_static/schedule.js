// Only expand server-provided templates. Device selection and locks stay with the platform.
(async () => {
  'use strict';
  const {ready, api, fetchTags, el, label} = HGSkills;
  const $ = id => document.getElementById(id);
  const initial = await ready;
  if (!initial) return;
  const recipes = initial.capture_recipes || [];
  let phones = [], layers = [], access, generation = 0, plan, job, pending, controlBusy = false;
  const phone = () => phones.find(p => p.ref === $('device').value);
  const recipe = () => recipes.find(r => r.recipe_id === $('recipe').value);
  const mode = () => $('capture').elements.mode.value;
  const writable = () => access?.steer && HGTarget.canWrite();
  const manual = $('modes').querySelector('[value=human_only]');
  const key = 'hg-capture-' + HGTarget.binding().node_id;
  const status = (id, value) => { $(id).textContent = value; };
  function enable() {
    $('launch').disabled = !writable() || !plan || !phone() || !$('layer').value || !!pending || !!job;
    $('send-note').disabled = !writable() || !$('research').value;
    $('pause').disabled = !writable() || controlBusy || !job?.controls?.pause_supported;
    $('resume').disabled = !writable() || controlBusy || !job?.controls?.resume_supported;
  }
  function options(id, hint, pairs) {
    $(id).replaceChildren(new Option(hint,''), ...pairs.map(([v, text, disabled]) => {
      const item = new Option(text,v);
      item.disabled = !!disabled;
      return item;
    }));
  }
  function osTag(p) {
    const os = [p.os,p.platform,p.observation?.transport].join(' ');
    if (/openharmony|ohos|hdc/i.test(os)) return 'os:openharmony-7.1';
    if (/harmonyos|鸿蒙/i.test(os)) return 'os:harmonyos-4.3';
    return /android|adb/i.test(os) ? 'os:android' : '';
  }
  function devices() {
    const p = phone(), os = p && osTag(p);
    const packages = p?.observation?.installed_games;
    const installed = Array.isArray(packages) && new Set(packages);
    const eligible = recipes.filter(r => !os || r.skill_tags.includes(os));
    options('recipe', eligible.length ? '选择游戏与管线' : '该系统暂无采集方案',
      eligible.map(r => {
        const missing = installed && !installed.has(r.game_id);
        const note = missing ? ' · 未安装' : p && !installed ? ' · 安装情况待核实' : '';
        return [r.recipe_id,r.game_name + ' · ' + (r.api === 'gles' ? 'GLES' : 'Vulkan') + note,missing];
      }));
    changeRecipe();
  }
  // Older --human-play scripts still tap through startup. Entry must also be manual.
  const manualReady = r => r?.human_only_supported && r.supported_modes.includes('human_only') &&
    ['--human-play','--manual-entry'].every(flag => r.argv_templates?.human_only?.includes(flag));
  $('manual-link').addEventListener('click', () => {
    // Record the user's requested mode even before a compatible recipe is selected.
    manual.checked = true;
    match();
  });
  function changeRecipe() {
    const r = recipe();
    const available = layers.filter(l => l.blob_present && (l.api || 'vulkan') === r?.gray_layer_api);
    options('layer', !r ? '先选游戏' : available.length ? '选择已验证的版本' : '当前管线缺少可用灰层',
      available.map(l => [l.layer_id,l.layer_id]));
    manual.disabled = !manualReady(r);
    // Never switch a human-only request to auto implicitly.
    // Keep the requested mode visible. match() blocks unsupported combinations.
    match();
  }
  async function match() {
    const token = ++generation, r = recipe(), p = phone(), human = mode() === 'human_only';
    plan = null;
    enable();
    $('burst-field').hidden = $('burst').disabled = human;
    $('human-fields').hidden = $('duration').disabled = $('interval').disabled = !human;
    status('mode-note',human && r && manual.disabled ? '当前方案不支持人工操作，请更换采集方案。' : human ? '请亲自进入游戏并操作。平台仅截帧，结束或取消会关闭游戏。' :
      !r || !manual.disabled ? '' : r.human_only_supported || r.human_only_unavailable_reason_zh?.includes('自动点击') ? '旧版脚本进游戏时可能自动点击，已停用人工模式。' :
        '此方案暂不支持全程零触控，人工模式不可用。');
    if (!p || !r || !mode()) return status('plan','选择手机、采集方案和操作方式后，系统会匹配 Skill。');
    if (!p.connected || p.stale) return status('plan','设备快照已失效，请刷新核对。');
    if (!r.available || !/^[a-f0-9]{40}$/.test(initial.experiments_head))
      return status('plan',r.unavailable_reason_zh || '中心尚无可用的实验镜像。');
    const template = r.argv_templates?.[mode()];
    if (!r.supported_modes.includes(mode()) || !template?.includes('{serial}') ||
        (human && !manualReady(r)))
      return status('plan','此方案缺少可执行的采集指令。');
    const os = osTag(p);
    const tags = r.skill_tags.filter(t => !t.startsWith('os:') || !os || t === os);
    if (human) tags.push('mode:human-only');
    status('plan','正在核对方案…');
    try {
      const data = await fetchTags(tags);
      if (token !== generation) return;
      const current = data.capture_recipes.find(x => x.recipe_id === r.recipe_id);
      if (!current?.available || (human && !manualReady(current)) || data.experiments_head !== initial.experiments_head ||
          JSON.stringify(current.argv_templates[mode()]) !== JSON.stringify(template))
        throw new Error('采集方案已变化，请刷新页面后重新核对。');
      const sim = data.simulation;
      const proof = el('details');
      const list = el('ul');
      list.append(...sim.matched_skills.map(s => el('li',s.summary_20zh)));
      proof.append(el('summary',sim.matched_skills.length + ' 项能力 · ' + sim.activated_gates.length + ' 道关联门禁'),
        el('small',tags.map(label).join(' / ')),list,el('small','镜像 ' + data.experiments_head.slice(0,8)));
      $('plan').replaceChildren(el('strong', [p.model || p.node_name, r.game_name, human ? '人工游玩' : '自动操控'].join(' · ')),proof);
      if (!sim.matched_skills.length) return $('plan').append(el('p','没有匹配的 Skill，无法下发。'));
      plan = {template,tags,ref:p.ref,recipe:r.recipe_id,mode:mode()};
      enable();
    } catch (e) { if (token === generation) status('plan',e.message); }
  }
  function remember(value) {
    pending = value;
    try {
      if (value) sessionStorage.setItem(key,JSON.stringify(value));
      else sessionStorage.removeItem(key);
    } catch (_) { /* The in-page guard remains active. */ }
    enable();
  }
  function showJob(result) {
    if (!result?.id || pending && result.capture_mode !== pending.mode) throw new Error('采集模式回执待核对');
    job = result;
    remember(null);
    $('recover').hidden = true;
    $('job-tools').hidden = false;
    $('job-link').href = '/dash/jobs#job=' + encodeURIComponent(job.id);
    status('receipt','作业已登记 · ' + job.id);
    const state = job.queue?.state || job.state;
    const phase = {preparing:'准备采集环境',finalizing:'正在保存结果',finished:'采集流程已结束',queued:'正在排队'}[job.phase];
    status('job-state', job.controls?.resume_supported ? '已暂停排队' : job.controls?.pause_supported ?
      '等待执行，可暂停排队' : job.exit != null ? '已结束，退出码 ' + job.exit :
        phase || (state === 'running' || state === 'claimed' ? '正在执行，仅排队时支持暂停。' : '正在核对作业状态'));
    enable();
  }
  async function readJob() {
    const id = job?.id;
    if (!id || controlBusy || document.hidden) return;
    try {
      const result = await api('jobs/' + encodeURIComponent(id));
      if (!controlBusy && id === job?.id && result.id === id) showJob(result);
    } catch (e) { if (id === job?.id) status('job-state','读取进度失败，' + e.message); }
  }
  async function submit(e) {
    e.preventDefault();
    if ($('launch').disabled || !writable() || plan.mode !== mode() || phone().ref !== plan.ref ||
        recipe().recipe_id !== plan.recipe) return;
    const scene = $('scene').value.trim();
    if (!/^[\p{L}\p{N}][\p{L}\p{N} ._-]*$/u.test(scene)) return status('receipt','场景名称请使用文字、数字、空格或连接符。');
    const args = {'{serial}':'@serial','{burst}':$('burst').value,'{play_seconds}':$('duration').value,
      '{interval}':$('interval').value,'{scene}':scene};
    const argv = plan.template.map(s => args[s] || s);
    if (argv.some(s => /[{}]/.test(s))) return status('receipt','方案参数不完整，请核对配方。');
    const request = {bin:recipe().bin,experiment:{commit:initial.experiments_head},device_access:'write',
      device_ref:plan.ref,gray_layer:$('layer').value,argv,label:recipe().game_name + ' · ' + scene,
      capture_mode:plan.mode,skill_tags:plan.tags};
    remember({id:crypto.randomUUID(),mode:plan.mode});
    status('receipt','等待中心回执…');
    try {
      showJob(await api('jobs',request,{'X-Request-ID':pending.id}));
    } catch (error) {
      if (error.status >= 400 && error.status < 500 && error.status !== 409) {
        remember(null);
        status('receipt',error.message);
        if (error.status === 403) await checkAccess();
      } else recovery();
    }
  }
  function recovery() {
    status('receipt','下发结果未确认，请先核对原请求 ' + pending.id);
    $('recover').hidden = false;
  }
  $('recover').onclick = async () => {
    try { showJob(await api('requests/' + encodeURIComponent(pending.id))); }
    catch (error) { status('receipt',error.message + '，没有再次下发。'); }
  };
  $('next').onclick = () => {
    job = null;
    $('job-tools').hidden = true;
    status('receipt','');
    enable();
  };
  for (const action of ['pause','resume']) $(action).onclick = async () => {
    if (!job || $(action).disabled) return;
    const id = job.id;
    controlBusy = $('next').disabled = true;
    enable();
    try {
      const r = await api('jobs/' + encodeURIComponent(id) + '/' + action,{});
      if (r.job_id !== id || r.paused !== (action === 'pause')) throw new Error('暂停状态尚未确认');
      if (r.state === 'queued') {
        job.controls = {...job.controls,pause_supported:!r.paused,resume_supported:r.paused};
      }
      status('job-state',r.paused ? '已暂停排队' : '已恢复排队');
    } catch (error) { status('job-state',error.message); }
    finally { controlBusy = $('next').disabled = false; enable(); }
  };
  async function checkAccess() {
    access = null;
    try {
      access = await api('access');
      $('access-form').hidden = !access.steer_configured || !HGTarget.canWrite();
      $('access-pw').hidden = access.steer;
      status('access-action', access.steer ? '锁定操作' : '解锁操作');
      status('access-state', writable() ? '操作已解锁' : '只读预览，需操作权限才能下发。');
    } catch (e) { status('access-state',e.message); }
    enable();
  }
  $('access-form').onsubmit = async e => {
    e.preventDefault();
    const pw = $('password').value;
    $('password').value = '';
    $('access-action').disabled = true;
    try {
      await api(access?.steer ? 'steer/lock' : 'steer/unlock',access?.steer ? {} : {pw});
      await checkAccess();
    } catch (error) { status('access-state',error.message); }
    finally { $('access-action').disabled = false; }
  };
  $('guidance').ontoggle = async () => {
    if (!$('guidance').open || $('research').options.length) return;
    try {
      const tasks = await api('tasks');
      options('research',tasks.items.length ? '选择要留言的任务' : '还没有研究任务',tasks.items.map(t => [t.id,t.title || t.id]));
    } catch (error) { status('note-state',error.message); }
  };
  $('research').onchange = enable;
  $('note-form').onsubmit = async e => {
    e.preventDefault();
    const text = $('note').value.trim();
    if (!writable() || !text || $('send-note').disabled) return;
    const id = crypto.randomUUID(), op = crypto.randomUUID();
    $('send-note').disabled = true;
    try {
      const result = await api('research-state/note/' + id,{schema:'phonefarm/research-write@1',operation_id:op,
        base_revision:null,actor_label:null,reason:null,data:{research_id:$('research').value,text,reply_to:null,decision:null}});
      if (result.operation_id !== op || result.object?.id !== id) throw new Error('留言回执未确认');
      $('note').value = '';
      status('note-state','留言已记录，等待负责人回应。');
    } catch (error) { status('note-state',error.message + ' · 操作 ' + op); }
    finally { enable(); }
  };
  $('device').onchange = devices;
  $('recipe').onchange = changeRecipe;
  $('modes').onchange = match;
  $('layer').onchange = enable;
  $('capture').onsubmit = submit;
  try {
    const saved = JSON.parse(sessionStorage.getItem(key));
    if (saved?.id) { pending = saved; recovery(); }
  } catch (_) { /* Session storage may be unavailable. */ }
  await checkAccess();
  try {
    const [fleet, versions] = await Promise.all([api('phones'),api('gray-layers')]);
    phones = fleet.items.filter(p => p.connected && !p.stale && !p.retired);
    layers = versions.items;
    const counts = new Map(), positions = new Map();
    const phoneName = p => [p.node_name,p.display_model || p.model].filter(Boolean).join(' · ');
    for (const p of phones) counts.set(phoneName(p),(counts.get(phoneName(p)) || 0) + 1);
    options('device',phones.length ? '选择在线手机' : '暂无在线手机',phones.map(p => {
      const name = phoneName(p);
      const number = (positions.get(name) || 0) + 1;
      positions.set(name,number);
      return [p.ref,counts.get(name) > 1 ? name + ' · ' + number + ' 号' : name,false];
    }));
    const link = new URLSearchParams(location.search).get('phone');
    if (phones.some(p => p.ref === link && p.connected && !p.stale)) $('device').value = link;
    devices();
    if (location.hash === '#schedule') $('schedule').scrollIntoView();
  } catch (e) { status('plan','采集资源读取失败，' + e.message); }
  setInterval(readJob,5000);
})();
