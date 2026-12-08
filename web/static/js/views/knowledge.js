/* 本地知识库：统计、上传入库、文档列表、检索测试 */

import { api } from '../api.js?v=20261206a';
import { icon, esc, fmtDate, toast, openModal } from '../util.js?v=20261206a';

const MAX_FILE_BYTES = 5 * 1024 * 1024;
const ACCEPT_EXT = ['.txt', '.md'];

const SOURCE_LABEL = {
  manual_upload: '手动上传',
  env_import: '环境导入',
  api: '接口写入',
};

let root = null;
let state = { items: [], stats: null, error: null, file: null };

export async function render(container) {
  root = container;
  state.file = null;
  root.innerHTML = `<div class="page">
    <div class="page-head">
      <div>
        <div class="page-title">本地知识库</div>
        <div class="page-desc">上传店铺 FAQ、商品说明书等文档，技术类咨询会自动检索并注入回复。</div>
      </div>
      <div class="page-actions">
        <span id="kb-badge" class="kb-badge">检测中…</span>
        <button class="btn btn-sm" id="kb-refresh">${icon('refresh', 14)}刷新</button>
      </div>
    </div>

    <div class="grid grid-4" id="kb-stats"></div>

    <div class="grid grid-2 mt-16 kb-pair">
      <div class="card">
        <div class="card-head">
          <div>
            <div class="card-title">上传文档</div>
            <div class="card-desc">按空行分段后切块入库，入库即可检索，无需重启 Bot</div>
          </div>
        </div>
        <div class="card-body">
          <form id="kb-form">
            <div class="dropzone" id="kb-drop" tabindex="0" role="button" aria-label="选择或拖入文档">
              <input type="file" id="kb-file" accept=".txt,.md,text/plain,text/markdown" hidden />
              <div class="dz-idle" id="kb-dz-idle">
                <span class="dz-icon">${icon('upload', 22)}</span>
                <span class="dz-title">点击选择文件，或直接拖进来</span>
                <span class="dz-hint">支持 .txt / .md，单个文件不超过 5MB</span>
              </div>
              <div class="dz-picked" id="kb-dz-picked" hidden>
                <span class="dz-file-icon">${icon('logs', 18)}</span>
                <span class="dz-file-main">
                  <span class="dz-file-name" id="kb-file-name"></span>
                  <span class="dz-file-meta" id="kb-file-meta"></span>
                </span>
                <button type="button" class="dz-clear" id="kb-file-clear" aria-label="移除文件">${icon('x', 14)}</button>
              </div>
            </div>

            <div class="field mt-16">
              <span class="field-label">生效范围</span>
              <div class="seg-pills" id="kb-scope-pills">
                <button type="button" class="pill active" data-scope="shop">
                  <b>店铺通用</b><em>所有商品都能召回</em>
                </button>
                <button type="button" class="pill" data-scope="item">
                  <b>指定商品</b><em>只在该商品的会话里召回</em>
                </button>
              </div>
              <input type="hidden" id="kb-scope" value="shop" />
            </div>

            <label class="field" id="kb-item-field" hidden>
              <span class="field-label">商品 ID</span>
              <input class="input" id="kb-item" placeholder="例如 66950588403" />
              <div class="field-hint">可在「会话」页商品链接里找到 itemId。</div>
            </label>

            <label class="field">
              <span class="field-label">文档标题</span>
              <input class="input" id="kb-title" placeholder="留空则使用文件名" />
            </label>

            <div class="form-foot">
              <span class="small muted" id="kb-submit-hint">入库后立即可被检索</span>
              <button class="btn btn-primary" type="submit" id="kb-submit">${icon('upload', 15)}入库</button>
            </div>
          </form>
        </div>
      </div>

      <div class="card">
        <div class="card-head">
          <div>
            <div class="card-title">检索测试</div>
            <div class="card-desc">输入真实买家问法，验证召回效果，不需要重启 Bot</div>
          </div>
        </div>
        <div class="card-body">
          <label class="field">
            <span class="field-label">查询语句</span>
            <div class="input-group">
              <input class="input" id="kb-q" placeholder="例如：电池续航多久 / 支持退货吗" />
              <button class="btn btn-primary" id="kb-search">${icon('search', 14)}检索</button>
            </div>
          </label>
          <div class="row kb-query-row">
            <input class="input grow" id="kb-q-item" placeholder="商品 ID（可选）" />
            <select class="select" id="kb-q-topk">
              <option value="3">Top 3</option>
              <option value="5">Top 5</option>
              <option value="8">Top 8</option>
            </select>
          </div>
          <div class="field-hint kb-query-hint">
            不填商品 ID 只召回「店铺通用」知识；填了会连同该商品专属知识一起召回。
          </div>
          <div id="kb-result" class="hits">
            <div class="hits-empty">${icon('search', 26)}<span>检索结果会显示在这里</span></div>
          </div>
        </div>
      </div>
    </div>

    <div class="card mt-16">
      <div class="card-head">
        <div>
          <div class="card-title">已入库文档</div>
          <div class="card-desc" id="kb-doc-desc">加载中…</div>
        </div>
      </div>
      <div class="card-body flush" id="kb-list"><div class="empty">加载中…</div></div>
    </div>
  </div>`;

  bindForm();
  bindSearch();
  root.querySelector('#kb-refresh').addEventListener('click', load);
  await load();
}

/* ------------------------------ 统计区 ------------------------------ */
function renderStats() {
  const box = root.querySelector('#kb-stats');
  const badge = root.querySelector('#kb-badge');
  const s = state.stats;

  if (state.error) {
    badge.className = 'kb-badge err';
    badge.innerHTML = `${icon('alert', 12)}未就绪`;
    box.innerHTML = `<div class="card" style="grid-column:1/-1">
      <div class="card-body">
        <div class="row" style="gap:10px;align-items:flex-start">
          <span style="color:var(--amber);display:flex">${icon('alert', 18)}</span>
          <div>
            <div style="font-weight:600">知识库未就绪</div>
            <div class="small muted mt-8">${esc(state.error)}</div>
            <div class="small muted mt-8">
              常见原因：未安装 <code>chromadb</code> / <code>onnxruntime</code>，或 <code>EMBEDDING_PROVIDER</code> 配置有误。
              可在「系统与 AI → 连通性自检」中检查向量模型。
            </div>
          </div>
        </div>
      </div>
    </div>`;
    return;
  }

  const emb = (s && s.embedding) || {};
  const providerLabel = { api: '在线接口', local: '本地 ONNX', off: '已关闭' }[emb.provider] || '—';
  const hybrid = s && s.retrieval === 'hybrid';
  const isApi = emb.provider === 'api';
  const threshold = s ? (isApi ? s.max_distance : s.lex_min) : null;
  const thresholdFoot = isApi ? '余弦距离，越小越严格' : '词法覆盖率低于该值不注入';

  badge.className = 'kb-badge ok';
  badge.innerHTML = `${icon('check', 12)}${hybrid ? '混合检索' : '向量检索'}`;

  box.innerHTML = `
    <div class="card"><div class="stat">
      <div class="stat-label">文档数</div>
      <div class="stat-value">${s ? s.doc_count : '—'}</div>
      <div class="stat-foot">已登记的文档条目</div>
    </div></div>
    <div class="card"><div class="stat">
      <div class="stat-label">向量块</div>
      <div class="stat-value">${s ? s.vector_count : '—'}</div>
      <div class="stat-foot">切块后的检索单元</div>
    </div></div>
    <div class="card"><div class="stat">
      <div class="stat-label">向量模型</div>
      <div class="stat-value sm">${esc(providerLabel)}</div>
      <div class="stat-foot" title="${esc(emb.model || '未配置')}">${esc(emb.model || '未配置')}</div>
    </div></div>
    <div class="card"><div class="stat">
      <div class="stat-label">命中阈值</div>
      <div class="stat-value sm">${threshold === null || threshold === undefined ? '—' : Number(threshold).toFixed(2)}</div>
      <div class="stat-foot">${esc(thresholdFoot)}</div>
    </div></div>`;
}

/* ------------------------------ 文档列表 ------------------------------ */
function renderList() {
  const box = root.querySelector('#kb-list');
  const desc = root.querySelector('#kb-doc-desc');
  if (desc) desc.textContent = `共 ${state.items.length} 篇`;

  if (!state.items.length) {
    box.innerHTML = `<div class="empty">${icon('knowledge', 32)}<div>还没有文档，先上传一篇试试</div></div>`;
    return;
  }

  box.innerHTML = `<table class="table">
    <thead><tr>
      <th>标题</th><th>范围</th><th>商品</th><th class="num">块数</th><th>来源</th><th>创建时间</th><th style="text-align:right">操作</th>
    </tr></thead>
    <tbody>${state.items
      .map(
        (d) => `<tr>
          <td class="strong">${esc(d.title || '未命名')}</td>
          <td>${d.scope === 'item' ? '<span class="tag amber">商品专属</span>' : '<span class="tag blue">店铺通用</span>'}</td>
          <td class="mono small">${
            d.item_id
              ? `${esc(d.item_id)}<div class="small muted" style="font-family:inherit">${
                  d.item_title ? esc(d.item_title) : '库里暂无这件商品的信息'
                }</div>`
              : '<span class="muted">—</span>'
          }</td>
          <td class="num">${esc(d.chunk_count)}</td>
          <td class="small muted">${esc(SOURCE_LABEL[d.source] || d.source || '—')}</td>
          <td class="small muted">${fmtDate(d.created_at)}</td>
          <td class="cell-actions">
            <button class="btn btn-sm btn-ghost" data-chunks="${esc(d.doc_id)}" title="预览切块">
              ${icon('logs', 13)}分块
            </button>
            ${
              d.scope === 'item'
                ? `<button class="btn btn-sm btn-ghost" data-rebind="${esc(d.doc_id)}" title="换绑到另一个商品">${icon('link', 13)}改绑定</button>`
                : ''
            }
            <button class="btn btn-sm btn-danger" data-del="${esc(d.doc_id)}">${icon('trash', 13)}删除</button>
          </td>
        </tr>`
      )
      .join('')}</tbody>
  </table>`;

  box.querySelectorAll('[data-del]').forEach((btn) => {
    btn.addEventListener('click', () => removeDoc(btn.dataset.del));
  });
  box.querySelectorAll('[data-rebind]').forEach((btn) => {
    btn.addEventListener('click', () => rebindDoc(btn.dataset.rebind));
  });
  box.querySelectorAll('[data-chunks]').forEach((btn) => {
    btn.addEventListener('click', () => previewChunks(btn.dataset.chunks));
  });
}

async function previewChunks(docId) {
  try {
    const data = await api.ragChunks(docId);
    const doc = data.doc || {};
    const chunks = data.chunks || [];
    const body = chunks.length
      ? `<div class="chunk-list">${chunks
          .map(
            (c, i) => `<div class="chunk">
            <div class="chunk-head"><span class="hit-rank">${i + 1}</span>
              <span class="small muted">${esc(c.content.length)} 字</span></div>
            <div class="chunk-body">${esc(c.content)}</div>
          </div>`
          )
          .join('')}</div>`
      : '<div class="empty">这篇文档没有切出任何块</div>';
    openModal({
      title: `分块预览 · ${doc.title || '未命名'}（${chunks.length} 块）`,
      body,
    });
  } catch (err) {
    toast(err.message, 'err');
  }
}

/* ------------------------------ 数据加载 ------------------------------ */
async function load() {
  try {
    const data = await api.ragList();
    state.items = data.items || [];
    state.stats = data.stats || null;
    state.error = null;
  } catch (err) {
    state.items = [];
    state.stats = null;
    state.error = err.message || '未知错误';
  }
  if (!root) return; // 请求返回前已切走页面
  renderStats();
  renderList();
}

/* ------------------------------ 上传表单 ------------------------------ */
function pickFile(file) {
  if (!file) return;
  const lower = file.name.toLowerCase();
  if (!ACCEPT_EXT.some((ext) => lower.endsWith(ext))) {
    toast('只支持 .txt / .md 文档', 'err');
    return;
  }
  if (file.size > MAX_FILE_BYTES) {
    toast('文件超过 5MB，请拆分后再上传', 'err');
    return;
  }
  state.file = file;
  renderPickedFile();
}

function renderPickedFile() {
  const idle = root.querySelector('#kb-dz-idle');
  const picked = root.querySelector('#kb-dz-picked');
  const file = state.file;
  if (!file) {
    idle.hidden = false;
    picked.hidden = true;
    root.querySelector('#kb-submit-hint').textContent = '入库后立即可被检索';
    return;
  }
  idle.hidden = true;
  picked.hidden = false;
  root.querySelector('#kb-file-name').textContent = file.name;
  root.querySelector('#kb-file-meta').textContent = `${fmtSize(file.size)} · 待入库`;
  root.querySelector('#kb-submit-hint').textContent = `将切块入库：${file.name}`;
}

function fmtSize(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function bindForm() {
  const drop = root.querySelector('#kb-drop');
  const fileInput = root.querySelector('#kb-file');
  const scopeInput = root.querySelector('#kb-scope');
  const itemField = root.querySelector('#kb-item-field');

  const openPicker = () => fileInput.click();
  drop.addEventListener('click', (e) => {
    if (e.target.closest('#kb-file-clear')) return;
    openPicker();
  });
  drop.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      openPicker();
    }
  });
  fileInput.addEventListener('change', () => pickFile(fileInput.files[0]));

  ['dragenter', 'dragover'].forEach((type) => {
    drop.addEventListener(type, (e) => {
      e.preventDefault();
      drop.classList.add('is-drag');
    });
  });
  ['dragleave', 'dragend'].forEach((type) => {
    drop.addEventListener(type, () => drop.classList.remove('is-drag'));
  });
  drop.addEventListener('drop', (e) => {
    e.preventDefault();
    drop.classList.remove('is-drag');
    const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
    if (file) pickFile(file);
  });

  root.querySelector('#kb-file-clear').addEventListener('click', (e) => {
    e.stopPropagation();
    state.file = null;
    fileInput.value = '';
    renderPickedFile();
  });

  root.querySelectorAll('#kb-scope-pills .pill').forEach((pill) => {
    pill.addEventListener('click', () => {
      root.querySelectorAll('#kb-scope-pills .pill').forEach((p) => p.classList.remove('active'));
      pill.classList.add('active');
      scopeInput.value = pill.dataset.scope;
      itemField.hidden = pill.dataset.scope !== 'item';
    });
  });

  root.querySelector('#kb-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const file = state.file || fileInput.files[0];
    if (!file) {
      toast('请先选择文件', 'err');
      drop.classList.add('is-error');
      setTimeout(() => drop.classList.remove('is-error'), 900);
      return;
    }
    const scopeVal = scopeInput.value;
    const itemId = root.querySelector('#kb-item').value.trim();
    if (scopeVal === 'item' && !itemId) {
      toast('范围选了「指定商品」时必须填商品 ID', 'err');
      return;
    }

    const form = new FormData();
    form.append('file', file);
    form.append('scope', scopeVal);
    if (itemId) form.append('item_id', itemId);
    const title = root.querySelector('#kb-title').value.trim();
    if (title) form.append('title', title);

    const btn = root.querySelector('#kb-submit');
    btn.disabled = true;
    btn.innerHTML = '<span class="spin-inline"></span>入库中…';
    try {
      const res = await api.ragIngest(form);
      toast(`已入库 ${res.ingested_chunks} 个块`, 'ok');
      root.querySelector('#kb-form').reset();
      state.file = null;
      itemField.hidden = true;
      root.querySelectorAll('#kb-scope-pills .pill').forEach((p, i) => {
        p.classList.toggle('active', i === 0);
      });
      scopeInput.value = 'shop';
      renderPickedFile();
      await load();
    } catch (err) {
      toast(err.message, 'err');
    } finally {
      btn.disabled = false;
      btn.innerHTML = `${icon('upload', 15)}入库`;
    }
  });
}

/* ------------------------------ 检索测试 ------------------------------ */
function renderHits(items, query) {
  const box = root.querySelector('#kb-result');
  if (!items.length) {
    box.innerHTML = `<div class="hits-empty">${icon('search', 26)}
      <span>「${esc(query)}」没有命中任何知识</span>
      <span class="small muted">低于命中阈值时不会注入，属于正常结果</span></div>`;
    return;
  }
  box.innerHTML = items
    .map((it, i) => {
      const pct = Math.max(2, Math.min(100, Math.round((it.score || 0) * 100)));
      const scopeTag =
        it.scope === 'item'
          ? `<span class="tag amber">商品专属</span>`
          : `<span class="tag blue">店铺通用</span>`;
      return `<div class="hit">
        <div class="hit-top">
          <span class="hit-rank">${i + 1}</span>
          <span class="hit-title">${esc(it.title || '未命名文档')}</span>
          ${scopeTag}
          <span class="hit-score">${(it.score || 0).toFixed(2)}</span>
        </div>
        <div class="hit-body">${esc(it.content)}</div>
        <div class="hit-foot">
          <span class="score-bar"><i style="width:${pct}%"></i></span>
          <span class="small muted">词法 ${(it.lexical || 0).toFixed(2)} · 向量 ${(it.vector || 0).toFixed(2)}</span>
        </div>
      </div>`;
    })
    .join('');
}

function bindSearch() {
  const run = async () => {
    const q = root.querySelector('#kb-q').value.trim();
    const box = root.querySelector('#kb-result');
    if (!q) {
      box.innerHTML = `<div class="hits-empty">${icon('search', 26)}<span>先输入一句买家可能会问的话</span></div>`;
      return;
    }
    const itemId = root.querySelector('#kb-q-item').value.trim();
    const topK = root.querySelector('#kb-q-topk').value;
    box.innerHTML = '<div class="hits-empty"><span class="spin-inline"></span><span>检索中…</span></div>';
    try {
      const res = await api.ragSearch(q, itemId, topK);
      renderHits(res.items || [], q);
    } catch (err) {
      box.innerHTML = `<div class="hits-empty" style="color:var(--red)">${icon('alert', 22)}<span>${esc(err.message)}</span></div>`;
    }
  };

  root.querySelector('#kb-search').addEventListener('click', run);
  ['#kb-q', '#kb-q-item'].forEach((sel) => {
    root.querySelector(sel).addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        run();
      }
    });
  });
}

/* ------------------------------ 改绑定 ------------------------------ */
/**
 * 商品下架重发会换 item_id，知识还绑在旧 ID 上时，新链接的会话永远查不到 ——
 * 表现为「知识库明明有商品 FAQ，回复却像自己编的」。这里只改元数据，
 * 不重算向量、也不改变已经确认过的切块。
 */
async function rebindDoc(docId) {
  const raw = window.prompt('把这篇知识改绑到哪个商品 ID？\n（闲鱼商品链接里的 id= 后面那串数字）', '');
  if (raw === null) return;
  const itemId = raw.trim();
  if (!itemId) return toast('商品 ID 不能为空', 'err');
  if (!/^\d+$/.test(itemId)) return toast('商品 ID 应该是一串数字', 'err');
  try {
    const res = await api.ragRebind(docId, itemId);
    toast(`已改绑到 ${res.item_id}，更新 ${res.rebound_chunks} 个块`, 'ok');
    await load();
  } catch (err) {
    toast(err.message || '改绑定失败', 'err');
  }
}

/* ------------------------------ 删除 ------------------------------ */
async function removeDoc(docId) {
  if (!window.confirm('删除后该文档的向量块会一并清理，确定继续？')) return;
  try {
    const res = await api.ragDelete(docId);
    toast(`已删除，清理 ${res.removed} 个块`, 'ok');
    await load();
  } catch (err) {
    toast(err.message, 'err');
  }
}

export function destroy() {
  root = null;
  state.file = null;
}
