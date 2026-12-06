/* 账号设置：闲鱼账号管理（添加 / 查看全部 / 启用 / 探活 / 删除） */

import { api } from '../api.js?v=20261206a';
import { icon, esc, fmtDate, avatar, toast, openModal } from '../util.js?v=20261206a';

let root = null;
let state = { items: [], enabled: null };

export async function render(container) {
  root = container;
  container.innerHTML = `<div class="page">
    <div class="page-head">
      <div>
        <div class="page-title">账号设置</div>
        <div class="page-desc">管理用于接待的闲鱼账号。同一时刻只有一个账号在线接待，切换后 Bot 会自动重启并加载新登录态。</div>
      </div>
      <div class="page-actions">
        <button class="btn" id="acc-refresh">${icon('refresh', 14)}刷新</button>
        <button class="btn btn-primary" id="acc-add">${icon('plus', 15)}添加账号</button>
      </div>
    </div>
    <div id="acc-body"><div class="empty">加载中…</div></div>
  </div>`;

  container.querySelector('#acc-add').addEventListener('click', openAddModal);
  container.querySelector('#acc-refresh').addEventListener('click', load);
  await load();
}

function loginStateTag(acc) {
  if (!acc.has_long_login) return '<span class="tag amber">无长登录</span>';
  return '<span class="tag green">可续期</span>';
}

function statusTag(acc) {
  if (acc.enabled) return '<span class="tag blue">使用中</span>';
  if (acc.status === 'ok') return '<span class="tag green">登录有效</span>';
  if (acc.status === 'invalid') return '<span class="tag red">登录失效</span>';
  return '<span class="tag">未校验</span>';
}

function renderBody() {
  const box = root.querySelector('#acc-body');
  if (!box) return;

  if (!state.items.length) {
    box.innerHTML = `<div class="card"><div class="empty">
      ${icon('account', 34)}
      <div style="margin-bottom:14px">还没有添加闲鱼账号</div>
      <button class="btn btn-primary" id="acc-empty-add">${icon('plus', 15)}添加第一个账号</button>
    </div></div>`;
    const btn = box.querySelector('#acc-empty-add');
    if (btn) btn.addEventListener('click', openAddModal);
    return;
  }

  const current = state.enabled;

  box.innerHTML = `
    ${current ? '' : `<div class="notice warn" style="margin-bottom:16px">
      ${icon('alert', 16)}
      <div>当前没有启用中的账号。Bot 启动时会因为缺少 Cookie 而退出，请在下方表格中点「启用」。</div>
    </div>`}

    <div class="card">
      <div class="card-head">
        <div>
          <div class="card-title">全部账号</div>
          <div class="card-desc">共 ${state.items.length} 个</div>
        </div>
      </div>
      <div class="card-body flush">
        <table class="table">
          <thead><tr>
            <th>账号</th><th>闲鱼 ID</th><th>登录态</th><th>状态</th><th>Cookie</th><th>添加时间</th>
            <th style="text-align:right">操作</th>
          </tr></thead>
          <tbody>${state.items.map(rowHtml).join('')}</tbody>
        </table>
      </div>
    </div>`;

  bindRows(box);
}

function rowHtml(acc) {
  return `<tr data-id="${acc.id}">
    <td>
      <div class="row" style="gap:9px">
        ${avatar(acc.nickname, acc.unb, 30)}
        <div>
          <div class="strong">${esc(acc.nickname)}</div>
          ${acc.note ? `<div class="small muted">${esc(acc.note)}</div>` : ''}
        </div>
      </div>
    </td>
    <td class="mono small">${esc(acc.unb)}</td>
    <td>${loginStateTag(acc)}<span class="small muted" style="margin-left:6px">${acc.cookie_count} 字段</span></td>
    <td>${statusTag(acc)}</td>
    <td class="mono small muted" title="已脱敏">${esc(acc.cookie_masked)}</td>
    <td class="small muted">${fmtDate(acc.created_at)}</td>
    <td style="text-align:right">
      <div class="row" style="justify-content:flex-end;gap:6px">
        ${acc.enabled
          ? '<button class="btn btn-sm" disabled>使用中</button>'
          : `<button class="btn btn-sm" data-act="enable">启用</button>`}
        <button class="btn btn-sm" data-act="verify">探活</button>
        <button class="btn btn-sm btn-danger" data-act="delete" ${acc.enabled ? 'disabled title="使用中的账号不能删除"' : ''}>
          ${icon('trash', 13)}
        </button>
      </div>
    </td>
  </tr>`;
}

function bindRows(box) {
  box.querySelectorAll('tr[data-id]').forEach((tr) => {
    const id = Number(tr.dataset.id);
    tr.querySelectorAll('[data-act]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const act = btn.dataset.act;
        if (act === 'enable') return enableAccount(id, btn);
        if (act === 'verify') return verifyAccount(id, btn);
        if (act === 'delete') return deleteAccount(id);
      });
    });
  });
}

async function load() {
  try {
    const data = await api.accounts();
    state.items = data.items || [];
    state.enabled = data.enabled || null;
  } catch (err) {
    root.querySelector('#acc-body').innerHTML = `<div class="card"><div class="card-body">
      <div class="empty">加载失败：${esc(err.message)}</div></div></div>`;
    return;
  }
  renderBody();
}

async function enableAccount(id, btn) {
  const acc = state.items.find((a) => a.id === id);
  if (!window.confirm(`切换到「${acc ? acc.nickname : '该账号'}」？Bot 会重启一次以加载新登录态。`)) return;

  btn.disabled = true;
  btn.textContent = '切换中…';
  try {
    const res = await api.enableAccount(id);
    toast(res.message || '已切换账号', 'ok');
    await load();
  } catch (err) {
    toast(err.message, 'err');
    btn.disabled = false;
    btn.textContent = '启用';
  }
}

async function verifyAccount(id, btn) {
  btn.disabled = true;
  btn.textContent = '探活中…';
  try {
    const res = await api.verifyAccount(id);
    toast(res.ok ? `登录态有效（${res.unb || ''}）` : res.detail || '登录态失效', res.ok ? 'ok' : 'err');
    await load();
  } catch (err) {
    toast(err.message, 'err');
    btn.disabled = false;
    btn.textContent = '探活';
  }
}

async function deleteAccount(id) {
  const acc = state.items.find((a) => a.id === id);
  if (!window.confirm(`删除账号「${acc ? acc.nickname : id}」？仅删除本地记录，不影响闲鱼端。`)) return;
  try {
    await api.deleteAccount(id);
    toast('已删除', 'ok');
    await load();
  } catch (err) {
    toast(err.message, 'err');
  }
}

function openAddModal() {
  openModal({
    title: '添加闲鱼账号',
    body: `<form id="add-form">
      <label class="field">
        <span class="field-label">备注名称</span>
        <input class="input" id="af-name" placeholder="例如 主号 / 小号（留空自动生成）" />
      </label>
      <label class="field mb-0">
        <span class="field-label">Cookie</span>
        <textarea class="textarea" id="af-cookie" spellcheck="false"
          style="min-height:120px;font-family:ui-monospace,Menlo,monospace;font-size:12px"
          placeholder="浏览器登录 goofish.com → F12 → Network → 任意请求 → 复制 Cookie 整行"></textarea>
        <div class="field-hint">
          必须包含 <code>unb</code>、<code>_m_h5_tk</code>、<code>cookie2</code>、<code>cna</code>；
          带 <code>havana_lgc2_77</code> 才能自动续期。
        </div>
      </label>
    </form>`,
    footer: `<button class="btn" data-act="cancel">取消</button>
             <button class="btn btn-primary" data-act="save">保存</button>`,
    onMount(modal, close) {
      modal.querySelector('[data-act="cancel"]').addEventListener('click', close);
      modal.querySelector('[data-act="save"]').addEventListener('click', async (e) => {
        const btn = e.currentTarget;
        const nickname = modal.querySelector('#af-name').value.trim();
        const cookies = modal.querySelector('#af-cookie').value.trim();
        if (!cookies) {
          toast('请粘贴 Cookie', 'err');
          return;
        }
        btn.disabled = true;
        btn.textContent = '保存中…';
        try {
          const res = await api.addAccount(nickname, cookies);
          toast(`账号已保存（闲鱼 ID ${res.account.unb}）`, 'ok');
          close();
          await load();
        } catch (err) {
          toast(err.message, 'err');
        } finally {
          btn.disabled = false;
          btn.textContent = '保存';
        }
      });
    },
  });
}

export function destroy() {
  root = null;
}
