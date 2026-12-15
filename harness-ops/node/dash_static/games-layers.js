/* Registered gray-layer (.so) versions panel embedded on /dash/games. */
(() => {
  'use strict';
  const API = '/dash/api';
  const $ = id => document.getElementById(id);

  function el(tag, value, className) {
    const node = document.createElement(tag);
    if (value != null) node.textContent = String(value);
    if (className) node.className = className;
    return node;
  }

  function bytes(value) {
    if (typeof value !== 'number' || !Number.isFinite(value)) return '未知';
    if (value < 1024) return `${value} B`;
    if (value < 1048576) return `${(value / 1024).toFixed(1)} KiB`;
    return `${(value / 1048576).toFixed(2)} MiB`;
  }

  function time(value) {
    return typeof value === 'number' ? new Date(value * 1000).toLocaleString() : '未记录';
  }

  function utf8ToBase64(text) {
    const bytesArr = new TextEncoder().encode(text);
    let bin = '';
    for (let i = 0; i < bytesArr.length; i++) bin += String.fromCharCode(bytesArr[i]);
    return btoa(bin);
  }

  window.createGrayLayers = function createGrayLayers({ context, auth }) {
    let data = null;
    let loading = false;
    let busy = false;
    let loadError = '';
    let statusMessage = '';
    let statusIsError = false;

    function canWrite() {
      const ctx = context();
      return !!(ctx && ctx.canWrite && !busy);
    }

    function setMsg(id, text, isError = false) {
      const node = $(id);
      if (!node) return;
      node.textContent = text;
      node.classList.toggle('task-error', isError);
    }

    async function apiFetch(path, options = {}) {
      const response = await HGTarget.fetch(path, {
        credentials: 'same-origin',
        cache: 'no-store',
        ...options,
      });
      if (response.status === 401 || response.status === 403 || (response.redirected && new URL(response.url).pathname === '/dash/login')) {
        const error = new Error(response.status === 403 ? '没有操作权限，请先解锁操作口令。' : '登录已失效，请重新登录。');
        error.status = response.status;
        error.auth = true;
        throw error;
      }
      const ctype = response.headers.get('content-type') || '';
      if (!ctype.includes('application/json')) {
        const error = new Error(`节点未返回 JSON（HTTP ${response.status}）`);
        error.status = response.status;
        throw error;
      }
      const value = await response.json();
      if (!response.ok) {
        const error = new Error(typeof value.error === 'string' ? value.error : `请求失败（HTTP ${response.status}）`);
        error.status = response.status;
        error.code = value.code;
        throw error;
      }
      return value;
    }

    function render() {
      const panel = $('gray-layers-panel');
      if (!panel) return;
      const write = canWrite();
      const items = data?.items || [];
      const defaultIds = data?.default_layer_ids || { vulkan: data?.default_layer_id || null, gles: null };
      const vkDefaultId = defaultIds.vulkan || null;
      const glesDefaultId = defaultIds.gles || null;
      const audit = data?.audit || [];

      const countEl = $('gl-count');
      if (countEl) countEl.textContent = data ? `${items.length} 个版本` : '';

      const summaryEl = $('gl-default-summary');
      if (summaryEl) {
        if (loadError) {
          summaryEl.textContent = loadError;
          summaryEl.className = 'note task-error';
        } else if (!data) {
          summaryEl.textContent = loading ? '正在读取灰层版本…' : '尚未加载灰层版本。';
          summaryEl.className = 'note';
        } else {
          const vkItem = vkDefaultId ? items.find(i => i.layer_id === vkDefaultId) : null;
          const glesItem = glesDefaultId ? items.find(i => i.layer_id === glesDefaultId) : null;
          const vkText = vkDefaultId
            ? `当前默认版本：${vkDefaultId}${vkItem ? `（Vulkan · commit ${vkItem.source_commit} · sha256 ${vkItem.sha256.slice(0, 12)} · ${bytes(vkItem.size_bytes)}）` : ''}`
            : `未设置 Vulkan 默认登记版本（回退 ${data.fallbacks?.vulkan || data.fallback || 'knobs/gray/build/out/libVkLayer_refknobs.so'}）`;
          const glesText = glesDefaultId
            ? `；GLES 默认：${glesDefaultId}${glesItem ? `（commit ${glesItem.source_commit} · sha256 ${glesItem.sha256.slice(0, 12)} · ${bytes(glesItem.size_bytes)}）` : ''}`
            : `；GLES 默认：未设置（回退 ${data.fallbacks?.gles || 'knobs/gray/gles_build/out/libGLES_layer_refknobs.so'}）`;
          summaryEl.textContent = `${vkText}${glesText}。gray-layer 作业未指定 --so 时按 --api 自动使用对应默认版本并分发到执行机。`;
          summaryEl.className = 'note';
        }
      }

      const clearBtn = $('gl-clear-default');
      if (clearBtn) {
        clearBtn.hidden = !vkDefaultId;
        clearBtn.disabled = !write;
      }
      const clearGlesBtn = $('gl-clear-default-gles');
      if (clearGlesBtn) {
        clearGlesBtn.hidden = !glesDefaultId;
        clearGlesBtn.disabled = !write;
      }

      const regSubmit = $('gl-register-submit');
      if (regSubmit) {
        regSubmit.disabled = !write;
        regSubmit.textContent = busy ? '提交中…' : '上传并登记';
      }

      setMsg('gl-action-message', statusMessage, statusIsError);

      const tbody = $('gl-tbody');
      const table = $('gl-table');
      const emptyEl = $('gl-empty');
      if (tbody && table && emptyEl) {
        if (!items.length) {
          table.hidden = true;
          emptyEl.hidden = false;
          emptyEl.textContent = loading ? '正在读取…' : loadError ? '' : '尚未登记任何灰层版本。解锁操作后可在下方上传 .so 并登记。';
          tbody.replaceChildren();
        } else {
          table.hidden = false;
          emptyEl.hidden = true;
          tbody.replaceChildren(...items.map(item => {
            const tr = el('tr', null, item.is_default ? 'gl-row-default' : '');

            const idTd = el('td', null, 'gl-cell-id');
            const apiName = item.api || 'vulkan';
            idTd.append(el('strong', item.layer_id, 'gl-mono'), document.createTextNode(' '), el('span', apiName, 'gl-sub'));
            if (item.is_default) {
              idTd.append(document.createTextNode(' '), el('span', '默认版本', 'gl-badge-default'));
            }
            if (!item.blob_present) {
              idTd.append(document.createTextNode(' '), el('span', '文件缺失', 'gl-badge-warn'));
            }

            const commitTd = el('td', item.source_commit, 'gl-mono');

            const shaTd = el('td');
            const shaSpan = el('span', item.sha256.slice(0, 12), 'gl-mono');
            shaSpan.title = item.sha256;
            shaTd.append(shaSpan, el('div', bytes(item.size_bytes), 'gl-sub'));

            const noteTd = el('td', item.note || '—', 'gl-cell-note');

            const evTd = el('td', null, 'gl-cell-evidence');
            const jobs = Array.isArray(item.evidence_jobs) ? item.evidence_jobs : [];
            if (!jobs.length) {
              evTd.textContent = '无';
            } else {
              jobs.forEach((jid, idx) => {
                if (idx > 0) evTd.append(document.createTextNode(' '));
                const link = el('a', jid, 'gl-job-link gl-mono');
                link.href = `/dash/jobs#job=${encodeURIComponent(jid)}`;
                evTd.append(link);
              });
            }

            const regTd = el('td');
            regTd.append(el('div', item.registered_by || 'admin'), el('div', time(item.registered_at), 'gl-sub'));

            const actTd = el('td', null, 'gl-cell-actions');
            if (item.is_default) {
              actTd.append(el('span', '当前默认', 'gl-sub'));
            } else {
              const btn = el('button', '设为默认', 'ghost gl-set-default-btn');
              btn.type = 'button';
              btn.disabled = !write || !item.blob_present;
              btn.dataset.layerId = item.layer_id;
              btn.addEventListener('click', () => setDefault(item.layer_id, item.api || 'vulkan'));
              actTd.append(btn);
            }

            tr.append(idTd, commitTd, shaTd, noteTd, evTd, regTd, actTd);
            return tr;
          }));
        }
      }

      const auditList = $('gl-audit-list');
      if (auditList) {
        if (!audit.length) {
          auditList.replaceChildren(el('li', '暂无变更记录。', 'note'));
        } else {
          const actionLabels = { register: '登记版本', set_default: '设为默认', clear_default: '取消默认（回退内置）' };
          auditList.replaceChildren(...audit.map(entry => {
            const li = el('li', null, 'gl-audit-item');
            const label = actionLabels[entry.action] || entry.action;
            const detail = entry.action === 'set_default'
              ? `${entry.previous_layer_id || '内置兜底'} → ${entry.layer_id}`
              : entry.action === 'clear_default'
                ? `${entry.previous_layer_id || '无'} → 内置兜底`
                : `${entry.layer_id}（commit ${entry.source_commit || '—'} · ${(entry.sha256 || '').slice(0, 12)}）`;
            const apiTag = entry.api ? `[${entry.api}] ` : '';
            li.textContent = `${time(entry.at)} · ${entry.actor} · ${apiTag}${label} · ${detail}${entry.note ? ` · ${entry.note}` : ''}`;
            return li;
          }));
        }
      }
    }

    async function load() {
      if (context()?.disposed) return;
      loading = true;
      render();
      try {
        data = await apiFetch(`${API}/gray-layers`);
        loadError = '';
      } catch (error) {
        if (error.status === 404) {
          loadError = '此节点未启用灰层版本目录（仅中心节点保存灰层版本）。';
        } else {
          loadError = `灰层版本读取失败：${error.message}`;
        }
      } finally {
        loading = false;
        render();
      }
    }

    async function setDefault(layerId, api = 'vulkan') {
      if (!canWrite()) return;
      const label = layerId ? `将 ${api} 默认灰层切换为 ${layerId}` : `取消 ${api} 默认登记版本并回退到内置版本`;
      if (!window.confirm(`确认${label}？后续未显式指定 --so 的 ${api} gray-layer 作业将受影响。`)) return;
      busy = true;
      statusMessage = `正在${label}…`;
      statusIsError = false;
      render();
      try {
        await apiFetch(`${API}/gray-layers/default`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-HG': '1' },
          body: JSON.stringify({ layer_id: layerId, api, note: '' }),
        });
        statusMessage = layerId ? `${api} 默认灰层已设为 ${layerId}。` : `已取消 ${api} 默认登记版本，回退到内置兜底。`;
        statusIsError = false;
        await load();
      } catch (error) {
        statusMessage = `设置失败：${error.message}`;
        statusIsError = true;
        if (error.auth && auth) await auth();
      } finally {
        busy = false;
        render();
      }
    }

    async function registerSubmit(event) {
      event.preventDefault();
      if (!canWrite()) return;
      const fileInput = $('gl-file');
      const file = fileInput?.files?.[0];
      if (!file) {
        statusMessage = '请先选择要上传的 .so 文件。';
        statusIsError = true;
        render();
        return;
      }
      const api = ($('gl-api')?.value || 'vulkan').trim();
      const commit = ($('gl-commit')?.value || '').trim();
      const layerId = ($('gl-id')?.value || '').trim();
      const note = ($('gl-note')?.value || '').trim();
      const evidenceRaw = ($('gl-evidence')?.value || '').trim();
      const setDef = !!$('gl-set-default')?.checked;
      const evidence = evidenceRaw ? evidenceRaw.split(/[\s,;]+/).filter(Boolean) : [];
      const meta = {
        api,
        source_commit: commit,
        note,
        evidence_jobs: evidence,
        filename: file.name,
        set_default: setDef,
      };
      if (layerId) meta.layer_id = layerId;

      busy = true;
      statusMessage = `正在上传 ${file.name}（${bytes(file.size)}）并登记…`;
      statusIsError = false;
      render();
      try {
        const rawBytes = await file.arrayBuffer();
        const res = await apiFetch(`${API}/gray-layers`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/octet-stream',
            'X-HG': '1',
            'X-Gray-Layer-Meta-B64': utf8ToBase64(JSON.stringify(meta)),
          },
          body: rawBytes,
        });
        const rec = res.layer || {};
        statusMessage = `${res.created ? '已登记灰层版本' : '已存在相同版本'} ${rec.layer_id || commit}（${rec.api || api} · sha256 ${(rec.sha256 || '').slice(0, 12)}）${rec.is_default ? '，并已设为默认' : ''}。`;
        statusIsError = false;
        $('gl-register-form')?.reset();
        await load();
      } catch (error) {
        statusMessage = `登记失败：${error.message}`;
        statusIsError = true;
        if (error.auth && auth) await auth();
      } finally {
        busy = false;
        render();
      }
    }

    $('gl-clear-default')?.addEventListener('click', () => setDefault(null, 'vulkan'));
    $('gl-clear-default-gles')?.addEventListener('click', () => setDefault(null, 'gles'));
    $('gl-register-form')?.addEventListener('submit', registerSubmit);
    $('gl-refresh')?.addEventListener('click', load);

    return { load, update: render };
  };
})();
