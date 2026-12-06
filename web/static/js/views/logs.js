/* 运行日志：分进程查看、级别/关键字过滤、自动刷新、下载与清空 */

import { api } from '../api.js?v=20261206a';
import { icon, esc, toast, debounce } from '../util.js?v=20261206a';

const LEVELS = ['', 'DEBUG', 'INFO', 'WARNING', 'ERROR'];

const state = {
  source: 'bot',
  level: '',
  keyword: '',
  lines: 300,
  auto: true,
  timer: null,
  root: null,
  lastSignature: '',
};

export async function render(container) {
  state.root = container;
  state.lastSignature = '';

  container.innerHTML = `<div class="page">
    <div class="page-head">
      <div>
        <div class="page-title">运行日志</div>
        <div class="page-desc">Bot 与 Web 两个进程的日志分别落盘，这里直接读取文件尾部。</div>
      </div>
      <div class="page-actions">
        <span class="row small muted" style="gap:6px">
          <span class="dot-live"></span><span id="log-status">实时刷新中</span>
        </span>
      </div>
    </div>

    <div class="card">
      <div class="log-toolbar">
        <div class="seg" id="log-sources">
          <button data-source="bot" class="active">Bot 主进程</button>
          <button data-source="web">Web 服务</button>
        </div>
        <select class="select" id="log-level" style="width:130px">
          ${LEVELS.map((l) => `<option value="${l}">${l || '全部级别'}</option>`).join('')}
        </select>
        <input class="input grow" id="log-keyword" placeholder="关键字过滤（不区分大小写）" />
        <select class="select" id="log-lines" style="width:110px">
          <option value="200">200 行</option>
          <option value="300" selected>300 行</option>
          <option value="800">800 行</option>
          <option value="2000">2000 行</option>
        </select>
        <label class="row small" style="gap:6px;cursor:pointer">
          <input type="checkbox" id="log-auto" checked /><span>自动刷新</span>
        </label>
        <button class="btn btn-sm" id="log-refresh">${icon('refresh', 14)}刷新</button>
        <button class="btn btn-sm" id="log-download">${icon('download', 14)}下载</button>
        <button class="btn btn-sm btn-danger" id="log-clear">${icon('trash', 13)}清空</button>
      </div>
      <div class="log-meta" id="log-meta"></div>
      <div class="log-body" id="log-body"><div class="empty">加载中…</div></div>
    </div>
  </div>`;

  bind();
  await load();
  startAuto();
}

function bind() {
  const root = state.root;

  root.querySelectorAll('#log-sources button').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.source = btn.dataset.source;
      root.querySelectorAll('#log-sources button').forEach((b) => b.classList.toggle('active', b === btn));
      state.lastSignature = '';
      load();
    });
  });

  root.querySelector('#log-level').addEventListener('change', (e) => {
    state.level = e.target.value;
    state.lastSignature = '';
    load();
  });

  root.querySelector('#log-lines').addEventListener('change', (e) => {
    state.lines = Number(e.target.value);
    state.lastSignature = '';
    load();
  });

  root.querySelector('#log-keyword').addEventListener(
    'input',
    debounce((e) => {
      state.keyword = e.target.value.trim();
      state.lastSignature = '';
      load();
    }, 320)
  );

  root.querySelector('#log-auto').addEventListener('change', (e) => {
    state.auto = e.target.checked;
    if (state.auto) startAuto();
    else stopAuto();
    updateStatus();
  });

  root.querySelector('#log-refresh').addEventListener('click', load);

  root.querySelector('#log-download').addEventListener('click', async () => {
    try {
      const blob = await api.downloadLog(state.source);
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `${state.source}.log`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1500);
    } catch (err) {
      toast(err.message, 'err');
    }
  });

  root.querySelector('#log-clear').addEventListener('click', async () => {
    if (!window.confirm(`确定清空 ${state.source} 日志？文件会被截断，不删除。`)) return;
    try {
      await api.clearLogs(state.source);
      state.lastSignature = '';
      await load();
      toast('日志已清空', 'ok');
    } catch (err) {
      toast(err.message, 'err');
    }
  });
}

function updateStatus() {
  const el = state.root && state.root.querySelector('#log-status');
  if (el) el.textContent = state.auto ? '实时刷新中' : '已暂停';
}

/**
 * 日志文件的新鲜度提示。
 * 没有它很容易踩坑：进程早停了，页面上还留着几天前的红色报错，
 * 看起来像是"刚刚出错了"。超过 1 小时就标黄提醒。
 */
function renderMeta(data) {
  const el = state.root && state.root.querySelector('#log-meta');
  if (!el) return;

  if (!data.exists || !data.mtime) {
    el.textContent = '';
    el.className = 'log-meta';
    return;
  }

  const d = new Date(data.mtime * 1000);
  const p = (n) => String(n).padStart(2, '0');
  const stamp = `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  const ageMin = Math.floor((Date.now() - data.mtime * 1000) / 60000);

  let age;
  if (ageMin < 1) age = '刚刚';
  else if (ageMin < 60) age = `${ageMin} 分钟前`;
  else if (ageMin < 1440) age = `${Math.floor(ageMin / 60)} 小时前`;
  else age = `${Math.floor(ageMin / 1440)} 天前`;

  const stale = ageMin >= 60;
  el.className = stale ? 'log-meta stale' : 'log-meta';
  el.innerHTML = stale
    ? `该日志最后写入于 <b>${stamp}</b>（${age}）—— 进程可能已停止，下方内容是历史记录，不是刚刚发生的错误。`
    : `日志最后写入于 <b>${stamp}</b>（${age}）`;
}

async function load() {
  const body = state.root && state.root.querySelector('#log-body');
  if (!body) return;

  try {
    const data = await api.logs(state.source, state.lines, state.level, state.keyword);

    renderMeta(data);

    if (!data.exists) {
      body.innerHTML = `<div class="empty">${esc(data.message || '日志文件尚未生成')}</div>`;
      return;
    }

    const lines = data.lines || [];
    const signature = `${lines.length}:${lines.length ? lines[lines.length - 1].message : ''}`;
    if (signature === state.lastSignature) return;
    state.lastSignature = signature;

    if (!lines.length) {
      body.innerHTML = '<div class="empty">当前过滤条件下没有日志</div>';
      return;
    }

    const nearBottom = body.scrollHeight - body.scrollTop - body.clientHeight < 80;
    body.innerHTML = lines
      .map(
        (l) => `<div class="log-line">
          <span class="log-time">${esc((l.time || '').slice(11) || '')}</span>
          <span class="log-level lv-${esc(l.level || '')}">${esc(l.level || '-')}</span>
          <span class="log-msg">${esc(l.message)}</span>
        </div>`
      )
      .join('');
    if (nearBottom) body.scrollTop = body.scrollHeight;
  } catch (err) {
    body.innerHTML = `<div class="empty">读取失败：${esc(err.message)}</div>`;
  }
}

function startAuto() {
  stopAuto();
  state.timer = setInterval(() => {
    if (document.hidden) return;
    load();
  }, 3000);
  updateStatus();
}

function stopAuto() {
  if (state.timer) clearInterval(state.timer);
  state.timer = null;
  updateStatus();
}

export function destroy() {
  stopAuto();
  state.root = null;
}
