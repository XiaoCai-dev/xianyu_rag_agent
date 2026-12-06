/* 系统与 AI：模型配置 / 提示词编辑 / 连通性自检 */

import { api } from '../api.js?v=20261206a';
import { icon, esc, toast } from '../util.js?v=20261206a';

const GROUPS = [
  {
    title: '对话模型',
    desc: 'Bot 生成回复所用的 LLM，兼容 OpenAI 协议。',
    keys: ['API_KEY', 'MODEL_BASE_URL', 'MODEL_NAME'],
  },
  {
    title: '向量模型（RAG）',
    desc: '知识库检索的 embedding 通道，与对话模型相互独立。',
    keys: ['EMBEDDING_PROVIDER', 'EMBEDDING_API_KEY', 'EMBEDDING_BASE_URL', 'EMBEDDING_MODEL', 'RAG_MAX_DISTANCE'],
  },
  {
    title: '闲鱼接入',
    desc: '登录态与自动回复行为。Cookie 失效会导致 Bot 退出。',
    keys: ['COOKIES_STR', 'TOGGLE_KEYWORDS', 'SIMULATE_HUMAN_TYPING'],
  },
  {
    title: '运行行为',
    desc: '轮询间隔与日志级别，改完需重启 Bot 生效。',
    keys: ['CONTROL_POLL_INTERVAL', 'LOG_LEVEL'],
  },
];

const PROMPT_LABELS = {
  classify: '意图分类器',
  price: '议价专家',
  tech: '技术专家',
  default: '客服专家',
};

let root = null;
let configData = {};
let promptsData = {};
let activePrompt = 'classify';
let activeTab = 'config';

export async function render(container) {
  root = container;
  root.innerHTML = `<div class="page">
    <div class="page-head">
      <div>
        <div class="page-title">系统与 AI</div>
        <div class="page-desc">调整模型、提示词与运行参数。提示词保存后约 10 秒热更新，配置类改动需要重启 Bot。</div>
      </div>
      <div class="page-actions">
        <div class="seg" id="sys-tabs">
          <button data-tab="config" class="active">模型配置</button>
          <button data-tab="prompts">提示词</button>
          <button data-tab="check">连通性自检</button>
        </div>
      </div>
    </div>
    <div id="sys-body"></div>
  </div>`;

  root.querySelectorAll('#sys-tabs button').forEach((btn) => {
    btn.addEventListener('click', () => {
      activeTab = btn.dataset.tab;
      root.querySelectorAll('#sys-tabs button').forEach((b) => b.classList.toggle('active', b === btn));
      renderBody();
    });
  });

  renderBody();
}

function renderBody() {
  const body = root.querySelector('#sys-body');
  if (activeTab === 'config') {
    body.innerHTML = '<div class="empty">加载配置…</div>';
    loadConfig(body);
  } else if (activeTab === 'prompts') {
    body.innerHTML = '<div class="empty">加载提示词…</div>';
    loadPrompts(body);
  } else {
    renderCheck(body);
  }
}

/* ---------------------------- 配置 ---------------------------- */
async function loadConfig(body) {
  try {
    configData = await api.config();
  } catch (err) {
    body.innerHTML = `<div class="card"><div class="card-body"><div class="empty">读取配置失败：${esc(err.message)}</div></div></div>`;
    return;
  }
  renderConfig(body);
}

function fieldControl(key, item) {
  const label = esc(item.label || key);
  const value = item.value == null ? '' : item.value;

  if (key === 'COOKIES_STR') {
    return `<label class="field">
      <span class="field-label">${label}</span>
      <textarea class="textarea" id="cfg-${key}" spellcheck="false" style="min-height:76px;font-family:ui-monospace,Menlo,monospace;font-size:12px">${esc(value)}</textarea>
      <div class="field-hint">浏览器登录 goofish.com 后从开发者工具复制完整 Cookie。值被掩码表示未修改。</div>
    </label>`;
  }

  if (item.options) {
    return `<label class="field">
      <span class="field-label">${label}</span>
      <select class="select" id="cfg-${key}">
        ${item.options
          .map(
            (o) =>
              `<option value="${esc(o.value)}"${o.value === value ? ' selected' : ''}>${esc(o.label)}</option>`
          )
          .join('')}
      </select>
    </label>`;
  }

  const type = item.sensitive ? 'password' : 'text';
  return `<label class="field">
    <span class="field-label">${label}</span>
    <input class="input" type="${type}" id="cfg-${key}" value="${esc(value)}" spellcheck="false"
      ${item.sensitive ? 'autocomplete="off"' : ''} />
    ${item.sensitive ? '<div class="field-hint">留空或保持掩码表示不修改。</div>' : ''}
  </label>`;
}

function renderConfig(body) {
  body.innerHTML = `
    <form id="cfg-form">
      ${GROUPS.map((group) => {
        const keys = group.keys.filter((k) => configData[k]);
        if (!keys.length) return '';
        return `<div class="card">
          <div class="card-head">
            <div>
              <div class="card-title">${esc(group.title)}</div>
              <div class="card-desc">${esc(group.desc)}</div>
            </div>
          </div>
          <div class="card-body">
            <div class="grid grid-2">${keys.map((k) => fieldControl(k, configData[k])).join('')}</div>
          </div>
        </div>`;
      }).join('')}

      <div class="card">
        <div class="card-body">
          <div class="row" style="justify-content:space-between">
            <label class="row" style="gap:8px;cursor:pointer">
              <input type="checkbox" id="cfg-restart" checked />
              <span class="small">保存后重启 Bot 以加载新配置</span>
            </label>
            <div class="row">
              <button class="btn" type="button" id="cfg-test">${icon('spark', 14)}测试连通性</button>
              <button class="btn btn-primary" type="submit" id="cfg-save">保存配置</button>
            </div>
          </div>
        </div>
      </div>
    </form>`;

  root.querySelector('#cfg-save').addEventListener('click', saveConfig);
  root.querySelector('#cfg-test').addEventListener('click', () => {
    activeTab = 'check';
    root.querySelectorAll('#sys-tabs button').forEach((b) =>
      b.classList.toggle('active', b.dataset.tab === 'check')
    );
    renderBody();
  });
}

async function saveConfig(e) {
  e.preventDefault();
  const payload = {};
  Object.keys(configData).forEach((key) => {
    const node = root.querySelector(`#cfg-${key}`);
    if (!node) return;
    payload[key] = node.value;
  });
  const restart = root.querySelector('#cfg-restart').checked;

  const btn = root.querySelector('#cfg-save');
  btn.disabled = true;
  btn.textContent = '保存中…';
  try {
    const res = await api.saveConfig(payload, restart);
    toast(res.message || '配置已保存', 'ok');
    await loadConfig(root.querySelector('#sys-body'));
  } catch (err) {
    toast(err.message, 'err');
  } finally {
    btn.disabled = false;
    btn.textContent = '保存配置';
  }
}

/* ---------------------------- 提示词 ---------------------------- */
async function loadPrompts(body) {
  try {
    promptsData = await api.prompts();
  } catch (err) {
    body.innerHTML = `<div class="card"><div class="card-body"><div class="empty">读取提示词失败：${esc(err.message)}</div></div></div>`;
    return;
  }
  renderPrompts(body);
}

function renderPrompts(body) {
  const keys = Object.keys(promptsData);
  if (!keys.includes(activePrompt)) activePrompt = keys[0];
  const current = promptsData[activePrompt] || {};

  body.innerHTML = `<div class="card">
    <div class="card-head">
      <div class="prompt-tabs">
        ${keys
          .map(
            (k) =>
              `<button class="prompt-tab${k === activePrompt ? ' active' : ''}" data-prompt="${k}">${esc(
                PROMPT_LABELS[k] || k
              )}</button>`
          )
          .join('')}
      </div>
      <div class="row">
        <span class="small muted mono">${esc(current.path || '')}</span>
        <button class="btn btn-primary btn-sm" id="prompt-save">保存并热更新</button>
      </div>
    </div>
    <div class="card-body">
      <textarea class="textarea" id="prompt-text" spellcheck="false"
        style="min-height:420px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;line-height:1.8">${esc(
          current.content || ''
        )}</textarea>
      <div class="field-hint">保存后写入 <code>prompts/</code>，并通过命令队列通知 Bot 重载，约 10 秒内生效。</div>
    </div>
  </div>`;

  body.querySelectorAll('[data-prompt]').forEach((btn) => {
    btn.addEventListener('click', () => {
      activePrompt = btn.dataset.prompt;
      renderPrompts(body);
    });
  });

  body.querySelector('#prompt-save').addEventListener('click', async () => {
    const btn = body.querySelector('#prompt-save');
    const content = body.querySelector('#prompt-text').value;
    btn.disabled = true;
    btn.textContent = '保存中…';
    try {
      const res = await api.savePrompt(activePrompt, content, true);
      promptsData[activePrompt].content = content;
      toast(res.message || '已保存', 'ok');
    } catch (err) {
      toast(err.message, 'err');
    } finally {
      btn.disabled = false;
      btn.textContent = '保存并热更新';
    }
  });
}

/* ---------------------------- 自检 ---------------------------- */
function renderCheck(body) {
  body.innerHTML = `<div class="card">
    <div class="card-head">
      <div>
        <div class="card-title">连通性自检</div>
        <div class="card-desc">用当前配置真实发一次请求，验证三项是否可用。</div>
      </div>
      <button class="btn btn-primary btn-sm" id="check-all">${icon('spark', 14)}全部检测</button>
    </div>
    <div class="card-body" id="check-box">
      ${checkItem('llm', '对话模型', '等待检测', 'wait')}
      ${checkItem('embedding', '向量模型', '等待检测', 'wait')}
      ${checkItem('cookie', '闲鱼 Cookie', '等待检测', 'wait')}
    </div>
  </div>`;

  root.querySelector('#check-all').addEventListener('click', () => runCheck(['llm', 'embedding', 'cookie']));
}

function checkItem(target, name, detail, state, ms) {
  return `<div class="check-item" id="check-${target}">
    <div class="check-icon ${state}">${state === 'ok' ? '✓' : state === 'fail' ? '✕' : '·'}</div>
    <div class="check-main">
      <div class="check-name">${esc(name)}</div>
      <div class="check-detail">${esc(detail)}</div>
    </div>
    <div class="check-ms">${ms ? `${ms} ms` : ''}</div>
  </div>`;
}

async function runCheck(targets) {
  const btn = root.querySelector('#check-all');
  btn.disabled = true;
  btn.textContent = '检测中…';
  targets.forEach((t) => {
    const node = root.querySelector(`#check-${t}`);
    if (node) node.querySelector('.check-detail').textContent = '检测中…';
  });

  try {
    const res = await api.selftest(targets);
    (res.results || []).forEach((r) => {
      const node = root.querySelector(`#check-${r.target}`);
      if (!node) return;
      node.outerHTML = checkItem(
        r.target,
        { llm: '对话模型', embedding: '向量模型', cookie: '闲鱼 Cookie' }[r.target] || r.target,
        r.detail || (r.ok ? '正常' : '失败'),
        r.ok ? 'ok' : 'fail',
        r.latency_ms
      );
    });
    toast(res.all_ok ? '全部检测通过' : '存在未通过的检测项', res.all_ok ? 'ok' : 'err');
  } catch (err) {
    toast(err.message, 'err');
  } finally {
    btn.disabled = false;
    btn.innerHTML = `${icon('spark', 14)}全部检测`;
  }
}

export function destroy() {
  root = null;
}
