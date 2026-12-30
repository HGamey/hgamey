// Matching, gate statistics and capture templates come from the same node.
window.HGSkills = (() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const el = (tag, text, cls) => {
    const n = document.createElement(tag);
    if (text != null) n.textContent = text;
    if (cls) n.className = cls;
    return n;
  };
  const names = {
    'os:android':'Android', 'os:harmonyos-4.3':'鸿蒙 4.3', 'os:openharmony-7.1':'纯血鸿蒙 7.1',
    'game:gi':'原神', 'game:roco':'洛克王国', 'game:yh':'异环', 'game:pubg':'PUBG',
    'api:vulkan':'Vulkan', 'api:gles':'GLES', 'engine:ue4-forward':'UE4 前向', 'engine:ue5':'UE5', 'engine:unity':'Unity',
    'mode:human-only':'人工操作', 'stage:capture':'采集', 'stage:audit':'验收', 'stage:cts':'兼容性',
    'stage:diagnose':'诊断', 'stage:remote-ops':'远程操作', 'stage:onboarding':'接入', 'stage:optimize':'优化',
    'stage:research':'研究', 'gpu:tbdr':'TBDR', 'scope:all-games':'全部游戏'
  };
  const label = tag => names[tag] || tag.split(':').pop();
  async function api(path, body, headers = {}) {
    const opts = {cache:'no-store', signal:AbortSignal.timeout(20000)};
    if (body) Object.assign(opts, {method:'POST', headers:{'Content-Type':'application/json','X-HG':'1', ...headers},
      body:JSON.stringify(body)});
    const r = await HGTarget.fetch('/dash/api/' + path, opts);
    const data = await r.json();
    if (!r.ok) throw Object.assign(new Error(data.error?.message || data.error || '请求未通过'), {status:r.status});
    return data;
  }
  const fetchTags = tags => api('skills-gates?' + new URLSearchParams({tags:tags.join(',')}));
  const picks = ['os:android','game:gi','api:vulkan','stage:capture'];
  const groupsZh = {os:'系统',game:'游戏',api:'图形接口',stage:'阶段',mode:'操控',engine:'引擎',gpu:'架构'};
  // Mirror match_skills for the diagram only. Scheduling still verifies against the node.
  function simulate(skills, tags) {
    const matched = [], skipped = [], activated = new Set();
    const selected = new Map(tags.map(tag => [tag.split(':')[0],tag]));
    for (const item of skills) {
      const declared = item.tags || [];
      const global = item.layer === 'universal' && declared.includes('scope:all-games');
      const shared = declared.filter(tag => tags.includes(tag)).sort();
      let why = '';
      for (const [group, title] of Object.entries(groupsZh)) {
        if (group === 'stage' && global) continue;
        const accepts = declared.filter(t => t.startsWith(group + ':'));
        if (!accepts.length) continue;
        const picked = selected.get(group);
        if (group === 'mode' && !picked) why = '需要明确选择操控模式';
        if (picked && !accepts.includes(picked)) {
          why = title + '限定为' + accepts.map(label).join('或') + '，当前选择' + label(picked);
          break;
        }
      }
      if (!tags.length || why || (!global && !shared.length)) {
        skipped.push({name:item.name,skip_reason_zh:why || '未匹配所选标签'});
        continue;
      }
      matched.push({...item,matched_tags:shared.length ? shared : ['scope:all-games']});
      for (const id of item.gates) activated.add(id);
    }
    return {selected_tags:tags, matched_skills:matched, unmatched_skills:skipped, activated_gates:[...activated]};
  }
  function controls(data) {
    const groups = data.tags_by_group;
    for (const [group, title] of Object.entries(groupsZh)) {
      if (!groups[group]?.length) continue;
      const field = el('fieldset');
      field.append(el('legend', title));
      for (const tag of groups[group]) {
        const wrap = el('label'), input = el('input');
        Object.assign(input, {type:'checkbox',value:tag,name:group,checked:picks.includes(tag)});
        wrap.append(input, label(tag));
        field.append(wrap);
      }
      $('tag-picks').append(field);
    }
    $('tag-picks').onchange = ({target}) => {
      for (const input of target.closest('fieldset').querySelectorAll('input')) if (input !== target) input.checked = false;
      const tags = [...$('tag-picks').querySelectorAll(':checked')].map(i => i.value);
      render({...data, simulation:simulate(data.skills,tags)});
      connect();
    };
  }
  const gateLabels = {SPATIAL_FENCE:'空间围栏',CHANNEL_BASELINE:'8通道标注',REDTEAM_SIGNOFF_HARD_LOCK:'三签锁'};
  const gateLabel = id => gateLabels[id] || id;
  function skill(item, meta, selected) {
    const row = el('details', null, 'skill-branch');
    if (selected) row.dataset.tags = item.matched_tags.join(' ');
    const title = el('summary', meta.summary_20zh || item.name);
    title.append(el('span', selected ? item.matched_tags.map(label).join(' · ') : item.skip_reason_zh));
    row.append(title, el('p', item.name + ' · v' + meta.version));
    if (meta.review_points?.length) {
      const points = el('ul');
      points.append(...meta.review_points.map(text => el('li', text)));
      row.append(points);
    } else if (meta.description) row.append(el('p',meta.description));
    const t = meta.telemetry;
    if (t?.gate_pass_pct != null || t?.gate_pass_rate != null) {
      const pct = t.gate_pass_pct ?? 100 * t.gate_pass_rate;
      row.append(el('p',`关联门禁通过率 ${pct.toFixed(1)}% · 通过 ${t.gate_pass} · 异常 ${t.gate_fail}`));
    }
    if (t?.recent_job_hits) row.append(el('p','近期作业标签命中 ' + t.recent_job_hits + ' 次，失败 ' + t.recent_job_failures + ' 次。需复核具体版本和原因。'));
    if (meta.gates.length) row.append(el('small',meta.gates.map(gateLabel).join(' · ')));
    return row;
  }
  function gate(item, active) {
    const row = el('article', null, active ? 'is-active' : '');
    const id = gateLabel(item.id);
    const required = item.category === 'platform_lock';
    if (required) row.classList.add('always');
    row.setAttribute('aria-label',id + (required ? ' 交付必检' : active ? ' 匹配' : ' 未匹配'));
    row.append(el('small',(required ? '交付必检 · ' : active ? '✓ ' : '') + id),
      el('h3',item.name_zh.replace(/^#\d+\s*/,'')),el('p',item.summary_20zh));
    const s = item.stats;
    if (Object.hasOwn(gateLabels, item.id)) {
      row.append(el('small', '硬门禁 · 强制启用'));
    } else if (s?.evaluated && s.pass_rate != null) {
      const bar = el('progress');
      bar.max = 1;
      bar.value = s.pass_rate;
      bar.setAttribute('aria-label','门禁通过率');
      row.append(bar,el('small', `${(s.pass_pct ?? 100 * s.pass / s.evaluated).toFixed(1)}% 通过 · ${s.pass}/${s.evaluated} 次 · ${s.fail} 异常 · ${s.skip} 跳过`));
    } else row.append(el('small', s?.skip ? `尚未评估 · ${s.skip} 跳过` : '尚无评估记录'));
    return row;
  }
  // Each line connects a checked dimension to one matching registry entry.
  const routes = $('routes');
  function connect() {
    const box = routes.getBoundingClientRect();
    routes.replaceChildren();
    if (!box.width || $('simulation').hasAttribute('aria-busy')) return;
    const source = $('tag-picks').getBoundingClientRect().right - box.left + 8;
    const target = $('matched').getBoundingClientRect().left - box.left + 7;
    const mid = (source + target) / 2;
    const active = new Map([...$('tag-picks').querySelectorAll(':checked')].map(input => {
      const rect = input.getBoundingClientRect();
      return [input.value, rect.top + rect.height / 2 - box.top];
    }));
    const game = [...active.keys()].find(tag => tag.startsWith('game:'));
    $('matched').querySelectorAll('.skill-branch').forEach(row => {
      const rect = row.querySelector('summary').getBoundingClientRect();
      const end = rect.top + 22 - box.top;
      const line = document.createElementNS('http://www.w3.org/2000/svg','path');
      const paths = row.dataset.tags.split(' ').map(tag => {
        const y = active.get(tag === 'scope:all-games' ? game : tag);
        return y == null ? '' : `M${source},${y} C${mid},${y} ${mid},${end} ${target},${end}`;
      });
      line.setAttribute('d',paths.join(' '));
      routes.append(line);
      const dots = [];
      const highlight = () => {
        const active = row.matches(':hover,:focus-within');
        line.classList.toggle('traced',active);
        dots.splice(0).forEach(dot => dot.remove());
        if (!active || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
        for (const path of paths.filter(Boolean)) {
          const dot = document.createElementNS(routes.namespaceURI,'circle');
          dot.setAttribute('r','3');
          const travel = document.createElementNS(routes.namespaceURI,'animateMotion');
          travel.setAttribute('path',path);
          travel.setAttribute('dur','1.7s');
          travel.setAttribute('repeatCount','indefinite');
          dot.append(travel);
          routes.append(dot);
          dots.push(dot);
        }
      };
      highlight();
      row.onmouseenter = row.onmouseleave = highlight;
      const summary = row.querySelector('summary');
      summary.onfocus = summary.onblur = highlight;
    });
  }
  const observer = new ResizeObserver(connect);
  observer.observe($('tag-picks'));
  observer.observe($('matched'));
  $('matched').addEventListener('toggle',connect,true);
  function render(data) {
    const {skills, gates, simulation:sim} = data;
    const meta = new Map(skills.map(s => [s.name,s]));
    const matched = sim.matched_skills, skipped = sim.selected_tags.length ? sim.unmatched_skills :
      skills.map(s => ({name:s.name,skip_reason_zh:'请先选择标签'}));
    $('matched-count').textContent = '匹配 ' + matched.length + ' 项能力 · ' + sim.activated_gates.length + ' 道门禁';
    $('match-status').textContent = matched.length ? sim.selected_tags.map(label).join(' / ') : '调整标签，查看可用能力。';
    $('active-gates').replaceChildren(...sim.activated_gates.map(id => {
      const link = el('a', gateLabel(id));
      link.href = '#gate-' + id;
      return link;
    }));
    $('matched').replaceChildren();
    for (const [key,title] of [['platform_capability','平台基础能力'],['pluggable_skill','可插拔业务 Skill']]) {
      const rows = matched.filter(i => i.asset_kind === key);
      if (rows.length) $('matched').append(el('h3',title), ...rows.map(i => skill(i,meta.get(i.name),true)));
    }
    $('skipped').hidden = !skipped.length;
    $('skipped').querySelector('summary').textContent = '未匹配 ' + skipped.length + ' 项，查看原因';
    $('skipped').querySelector('div').replaceChildren(...skipped.map(i => skill(i,meta.get(i.name),false)));
    $('gate-list').replaceChildren(...gates.map(item => {
      const card = gate(item,sim.activated_gates.includes(item.id));
      card.id = 'gate-' + item.id;
      return card;
    }));
  }
  const ready = fetchTags(picks).then(data => {
    controls(data);
    render({...data, simulation:simulate(data.skills,picks)});
    const policy = data.governance;
    for (const step of policy.lifecycle) {
      const li = el('li');
      li.append(el('h3',step.title_zh),el('p',step.detail_zh));
      $('lifecycle').append(li);
    }
    $('feedback').append(...policy.bad_skill_feedback.steps_zh.map(s => el('li',s)));
    $('priority').textContent = policy.priority_rule;
    $('registry-message').hidden = true;
    return data;
  }).catch(e => { $('registry-message').textContent = '能力目录读取失败，已停止下发。' + e.message; });
  return {api, fetchTags, ready, el, label};
})();
