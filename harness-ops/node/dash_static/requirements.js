/* 要求对照: structured requirement status, live platform evidence links, and direct rerun triggers. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id), API = '/dash/api', DASH = '—';
  const STATUS = {
    met: ['已满足', 'ok'],
    in_progress: ['待完成', 'warn'],
    research: ['待研究', 'off'],
    unsupported: ['不支持', 'off'],
    blocked: ['受阻', 'bad'],
  };
  const EV_KIND = {
    dataset: '数据集',
    result: '结果',
    job: '作业',
    research: '任务',
    game: '游戏',
  };
  const JOB_STATE = {
    queued: '排队中',
    claimed: '执行中',
    running: '运行中',
    blocked: '阻塞',
    finished: '已结束',
    succeeded: '成功',
    failed: '失败',
    cancelled: '已取消',
  };
  let latestData = null, statusFilter = '', editMode = false, pendingUnlockAction = null;

  function el(tag, text, cls) {
    const n = document.createElement(tag);
    if (text != null) n.textContent = String(text);
    if (cls) n.className = cls;
    return n;
  }

  function showMessage(text, isErr) {
    const box = $('message');
    box.textContent = text || '';
    box.hidden = !text;
    box.classList.toggle('err', !!isErr);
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
  const delJson = path => req(path, {
    method: 'DELETE',
    headers: {'X-HG': '1'},
  });

  function showUnlock(retryFn) {
    pendingUnlockAction = retryFn;
    const slot = $('req-unlock-slot');
    slot.replaceChildren();
    const form = el('form', null, 'req-unlock');
    const input = el('input');
    input.type = 'password';
    input.placeholder = '输入操作口令';
    input.autocomplete = 'current-password';
    input.required = true;
    const ok = el('button', '解锁并继续');
    ok.type = 'submit';
    const cancel = el('button', '取消', 'ghost');
    cancel.type = 'button';
    cancel.onclick = () => { slot.replaceChildren(); pendingUnlockAction = null; };
    const status = el('span', '', 'note');
    form.append(el('span', '操作口令：'), input, ok, cancel, status);
    form.onsubmit = async e => {
      e.preventDefault();
      ok.disabled = true;
      status.textContent = '验证中…';
      try {
        await postJson('/steer/unlock', {pw: input.value});
        slot.replaceChildren();
        const fn = pendingUnlockAction;
        pendingUnlockAction = null;
        if (fn) await fn();
      } catch (err) {
        status.textContent = err.message;
        ok.disabled = false;
      }
    };
    slot.append(form);
    input.focus();
  }

  const WARNING = {no_evidence: '已满足，但没有可查的证据', superseded_evidence: '证据里有已被取代的数据集', superseded_result: '证据里有已被取代的结果', auto_rule_empty: '有证据规则没选到任何数据集'};

  function evidenceMeta(ev) {
    const r = ev.resolved || {};
    if (!r.exists) return '未找到';
    if (ev.kind === 'dataset') {
      const parts = [];
      if (r.version) parts.push(r.version);
      if (r.frames != null) parts.push(`${r.frames}帧`);
      if (Array.isArray(r.tiers) && r.tiers.length) parts.push(r.tiers.join('/'));
      if (r.qc_verdict === 'passed') parts.push('QC通过');
      else if (r.qc_verdict === 'warn') parts.push('QC告警');
      if (r.superseded) parts.push(r.superseded_by ? `已被 ${r.superseded_by} 替代` : '已替代');
      return parts.join(' · ');
    }
    if (ev.kind === 'job') {
      const st = r.outcome || r.state;
      return JOB_STATE[st] || st || '';
    }
    if (ev.kind === 'result') {
      const parts = [];
      if (r.outcome) parts.push(JOB_STATE[r.outcome] || r.outcome);
      if (r.superseded) parts.push(r.superseded_by ? `已被 ${r.superseded_by} 替代` : '已替代');
      return parts.join(' · ');
    }
    if (ev.kind === 'research') {
      return ({active: '进行中', delivered: '已交付', closed: '已关闭'}[r.state] || r.state || '');
    }
    return '';
  }

  function ruleText(rule) {
    return Object.entries(rule).filter(([k]) => k !== 'kind').map(([k, v]) => `${k}=${v}`).join(' ');
  }

  function renderEvidence(list, auto) {
    const autoItems = auto?.items || [];
    if (!(list && list.length) && !autoItems.length && !auto?.unavailable) return el('span', DASH, 'note');
    const box = el('div', null, 'req-ev-list');
    for (const ev of [...(list || []), ...autoItems]) {
      const a = el('a', null, 'req-ev' + (ev.resolved?.exists === false ? ' missing' : ''));
      a.href = HGTarget.url(ev.href || '/dash');
      a.append(el('span', EV_KIND[ev.kind] || ev.kind, 'req-ev-kind'), el('span', ev.label || ev.id));
      const meta = evidenceMeta(ev);
      if (meta) a.append(el('span', meta, 'req-ev-meta'));
      if (ev.auto) a.classList.add('auto');
      box.append(a);
    }
    if (auto?.more) {
      const more = el('a', `另 ${auto.more} 份`, 'req-ev req-ev-more');
      more.href = HGTarget.url('/dash/api/datasets/catalog.html');
      box.append(more);
    }
    if (auto?.unavailable) box.append(el('span', '证据规则暂时无法读取目录', 'note'));
    return box;
  }

  function renderRerun(item) {
    const box = el('div', null, 'req-rerun-box');
    const rr = item.rerun;
    const note = el('span', '', 'req-run-note');
    note.hidden = true;
    const setNote = (text, isErr) => {
      note.textContent = text || '';
      note.hidden = !text;
      note.classList.toggle('err', !!isErr);
    };

    if (rr && rr.can_trigger) {
      const btn = el('button', rr.label || '重跑', 'req-run-btn');
      btn.type = 'button';
      const trigger = async () => {
        btn.disabled = true;
        setNote('提交中…', false);
        try {
          const res = await postJson(`/requirements/${encodeURIComponent(item.id)}/rerun`, {});
          setNote('', false);
          await load();
          if (res?.job_id) showMessage(`已触发重跑：作业 ${res.job_id}`, false);
        } catch (err) {
          btn.disabled = false;
          if (err.steer) {
            setNote('需要操作口令', true);
            showUnlock(trigger);
          } else {
            setNote(err.message, true);
          }
        }
      };
      btn.addEventListener('click', trigger);
      box.append(btn);
    } else if (rr && rr.kind === 'link' && rr.href) {
      const a = el('a', rr.label || '打开', 'req-link-btn');
      a.href = HGTarget.url(rr.href);
      box.append(a);
    }

    if (item.last_run && item.last_run.job_id) {
      const lr = item.last_run;
      const st = lr.outcome || lr.state || '';
      const label = JOB_STATE[st] || st;
      const a = el('a', `最近重跑${label ? ' · ' + label : ''}`, 'req-last-run');
      a.href = HGTarget.url(lr.href || `/dash/jobs#job=${encodeURIComponent(lr.job_id)}`);
      box.append(a);
    }

    if (editMode) {
      const editBtn = el('button', '编辑', 'req-row-btn');
      editBtn.type = 'button';
      editBtn.addEventListener('click', () => openDialog(item));
      const delBtn = el('button', '删除', 'req-row-btn danger');
      delBtn.type = 'button';
      const doDelete = async () => {
        if (!window.confirm(`删除条目「${item.title}」？`)) return;
        try {
          await delJson(`/requirements/${encodeURIComponent(item.id)}`);
          await load();
        } catch (err) {
          if (err.steer) showUnlock(doDelete);
          else showMessage(err.message, true);
        }
      };
      delBtn.addEventListener('click', doDelete);
      box.append(editBtn, delBtn);
    }

    if (!box.childNodes.length) return el('span', DASH, 'note');
    box.append(note);
    return box;
  }

  function renderSummary(summary) {
    const bar = $('req-summary');
    bar.replaceChildren();
    if (!summary || !summary.total) return;
    const entries = [['', `全部 ${summary.total}`]];
    for (const [key, [label]] of Object.entries(STATUS)) {
      if (summary[key]) entries.push([key, `${label} ${summary[key]}`]);
    }
    for (const [key, text] of entries) {
      const b = el('button', text, 'req-filter');
      b.type = 'button';
      b.setAttribute('aria-pressed', String(statusFilter === key));
      b.addEventListener('click', () => {
        statusFilter = key;
        render(latestData);
      });
      bar.append(b);
    }
  }

  function renderUnlinked(data) {
    const box = $('req-unlinked');
    if (!box) return;
    box.replaceChildren();
    if (!data || !(data.total || data.internal)) { box.hidden = true; return; }
    box.hidden = false;
    if (data.total) {
      box.append(el('h2', `未归属的现行数据集 ${data.total} 份`),
        el('p', '这些数据集已登记并在交付目录里，但上面没有任何一项把它们列为证据。', 'note'));
    }
    if (data.internal) box.append(el('p', `另有 ${data.internal} 份内部验证样例（非需求方要的数据），不计入未归属。`, 'note'));
    for (const g of data.games) {
      const list = el('div', null, 'req-ev-list');
      for (const d of g.datasets) {
        const a = el('a', null, 'req-ev');
        a.href = HGTarget.url('/dash/datasets#result=' + encodeURIComponent(d.result_id));
        a.append(el('span', d.name || d.result_id));
        const meta = [d.version, d.frames != null ? `${d.frames}帧` : null].filter(Boolean).join(' · ');
        if (meta) a.append(el('span', meta, 'req-ev-meta'));
        list.append(a);
      }
      box.append(el('h3', `${g.game}（${g.datasets.length}）`), list);
    }
  }

  function render(data) {
    const board = $('req-board');
    renderSummary(data?.summary);
    const groups = (data?.groups || []).map(g => ({
      ...g,
      items: statusFilter ? g.items.filter(i => i.status === statusFilter) : g.items,
    })).filter(g => g.items.length);

    if (!groups.length) {
      board.hidden = true;
      board.replaceChildren();
      showMessage(data?.summary?.total ? '当前筛选下无条目。' : '还没有登记要求对照条目。', false);
      return;
    }
    showMessage('', false);
    board.hidden = false;

    const table = el('table', null, 'req-table');
    const thead = el('thead'), hr = el('tr');
    for (const h of ['项', '状态', '证据', '重跑']) hr.append(el('th', h));
    thead.append(hr);
    table.append(thead);

    for (const grp of groups) {
      const tbody = el('tbody');
      const gtr = el('tr', null, 'req-group');
      const gth = el('th', grp.name);
      gth.colSpan = 4;
      gtr.append(gth);
      tbody.append(gtr);

      for (const item of grp.items) {
        const tr = el('tr', null, 'req-row');
        tr.dataset.reqId = item.id;
        tr.dataset.status = item.status;

        const tdItem = el('td', null, 'req-item');
        const titleEl = el('span', item.title, 'req-title');
        titleEl.append(el('span', item.id, 'tech req-id'));
        tdItem.append(titleEl);
        if (item.fact) tdItem.append(el('span', item.fact, 'req-fact'));

        const [sLabel, sTone] = STATUS[item.status] || [item.status, 'off'];
        const tdStatus = el('td', null, 'req-status');
        tdStatus.append(el('span', sLabel, `tag ${sTone}`));

        const tdEv = el('td', null, 'req-evidence');
        tdEv.append(renderEvidence(item.evidence, item.auto_evidence));
        if (item.auto_evidence?.rules?.length) {
          const note = el('span', '自动：' + item.auto_evidence.rules.map(ruleText).join('；'), 'req-auto-rule');
          tdEv.append(note);
        }
        for (const w of item.warnings || []) {
          if (WARNING[w]) tdEv.append(el('span', WARNING[w], 'tag warn req-warn'));
        }

        const tdRerun = el('td', null, 'req-rerun');
        tdRerun.append(renderRerun(item));

        tr.append(tdItem, tdStatus, tdEv, tdRerun);
        tbody.append(tr);
      }
      table.append(tbody);
    }
    board.replaceChildren(table);
  }

  function openDialog(item) {
    const dlg = $('req-dialog'), form = $('req-form'), msg = $('req-form-msg');
    msg.hidden = true;
    msg.textContent = '';
    $('req-dialog-title').textContent = item ? `编辑条目：${item.id}` : '新增条目';
    form.elements.id.value = item?.id || '';
    form.elements.id.readOnly = !!item;
    form.elements.group.value = item?.group || '';
    form.elements.group_order.value = item?.group_order ?? 0;
    form.elements.item_order.value = item?.item_order ?? 0;
    form.elements.title.value = item?.title || '';
    form.elements.status.value = item?.status || 'in_progress';
    form.elements.fact.value = item?.fact || '';
    const rawEv = (item?.evidence || []).map(({kind, id, label}) => label ? {kind, id, label} : {kind, id});
    form.elements.evidence.value = JSON.stringify(rawEv, null, 2);
    form.elements.auto_evidence.value = JSON.stringify(item?.auto_evidence?.rules || [], null, 2);
    if (item?.rerun) {
      const cleanRr = {...item.rerun};
      delete cleanRr.can_trigger;
      delete cleanRr.source_job;
      if (cleanRr.kind !== 'link') delete cleanRr.href;
      form.elements.rerun.value = JSON.stringify(cleanRr, null, 2);
    } else {
      form.elements.rerun.value = '';
    }
    dlg.showModal();
  }

  $('req-cancel').addEventListener('click', () => $('req-dialog').close());
  $('req-form').addEventListener('submit', async e => {
    e.preventDefault();
    const form = e.target, msg = $('req-form-msg');
    msg.hidden = true;
    let evidence, rerun, auto_evidence;
    try {
      evidence = JSON.parse(form.elements.evidence.value.trim() || '[]');
      auto_evidence = JSON.parse(form.elements.auto_evidence.value.trim() || '[]');
      const rrText = form.elements.rerun.value.trim();
      rerun = rrText ? JSON.parse(rrText) : null;
    } catch (err) {
      msg.textContent = `JSON 格式错误：${err.message}`;
      msg.hidden = false;
      return;
    }
    const payload = {
      id: form.elements.id.value.trim(),
      group: form.elements.group.value.trim(),
      group_order: Number(form.elements.group_order.value) || 0,
      item_order: Number(form.elements.item_order.value) || 0,
      title: form.elements.title.value.trim(),
      status: form.elements.status.value,
      fact: form.elements.fact.value.trim(),
      evidence,
      auto_evidence,
      rerun,
    };
    const save = async () => {
      try {
        await postJson('/requirements', payload);
        $('req-dialog').close();
        await load();
      } catch (err) {
        if (err.steer) {
          $('req-dialog').close();
          showUnlock(save);
        } else {
          msg.textContent = err.message;
          msg.hidden = false;
        }
      }
    };
    await save();
  });

  $('req-edit-toggle').addEventListener('click', () => {
    editMode = !editMode;
    $('req-edit-toggle').setAttribute('aria-pressed', String(editMode));
    $('req-add').hidden = !editMode;
    if (latestData) render(latestData);
  });
  $('req-add').addEventListener('click', () => openDialog(null));
  $('refresh').addEventListener('click', load);

  let loadRound = 0;
  async function load() {
    try {
      const round = ++loadRound;
      const data = await getJson('/requirements');
      if (round !== loadRound) return;
      latestData = data;
      render(latestData);
      renderUnlinked(null);  // the list drawn for the previous table no longer matches this one
      // the catalog scan is slower than the table, so it fills in after the table is up;
      // only the newest load may draw it, or a slow earlier answer would undo a refresh
      const unlinked = getJson('/datasets/unlinked');
      unlinked.then(d => { if (round === loadRound) renderUnlinked(d); },
                    () => { if (round === loadRound) renderUnlinked(null); });
    } catch (err) {
      showMessage(`加载失败：${err.message}`, true);
    }
  }

  load();
})();
