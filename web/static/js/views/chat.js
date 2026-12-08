/* 聊天界面：会话列表 + 消息气泡 + 人工回复 */

import { api } from '../api.js?v=20261206a';
import { icon, esc, avatar, relTime, fmtClock, fmtTime, toast } from '../util.js?v=20261206a';

const state = {
  list: [],
  total: 0,
  keyword: '',
  selected: null,
  detail: null,
  lastMessageId: null,
  timer: null,
  root: null,
  accounts: [],
  enabledId: null,
  sending: false,
};

function displayName(conv) {
  if (conv.nickname) return conv.nickname;
  const uid = conv.user_id || conv.chat_id || '';
  return `买家 ${String(uid).slice(-6)}`;
}

function convItem(conv) {
  const active = state.selected === conv.chat_id ? ' active' : '';
  const name = displayName(conv);
  const preview = conv.last_message || '（暂无消息）';
  const prefix = conv.last_role === 'assistant' ? '我: ' : '';
  const manual = conv.mode === 'manual';
  return `<div class="conv${active}" data-chat="${esc(conv.chat_id)}">
    ${avatar(name, conv.user_id || conv.chat_id, 36, conv.avatar_url)}
    <div class="conv-main">
      <div class="conv-line">
        <span class="conv-name">${esc(name)}</span>
        <span class="conv-time">${relTime(conv.last_active)}</span>
      </div>
      <div class="conv-preview">${esc(prefix + preview)}</div>
      <div class="conv-meta">
        ${manual ? '<span class="tag amber">人工</span>' : ''}
        ${conv.item_id ? `<span class="tag">商品 ${esc(String(conv.item_id).slice(-8))}</span>` : ''}
        <span class="tag plain">${conv.msg_count} 条</span>
      </div>
    </div>
  </div>`;
}

function renderList() {
  // 轮询请求可能在切换页面后才返回，此时 root 已被 destroy 置空
  if (!state.root) return;
  const box = state.root.querySelector('#conv-list');
  if (!box) return;
  const kw = state.keyword.trim().toLowerCase();
  const rows = kw
    ? state.list.filter(
        (c) =>
          String(c.chat_id).includes(kw) ||
          String(c.user_id || '').includes(kw) ||
          String(c.nickname || '').toLowerCase().includes(kw) ||
          String(c.last_message || '').toLowerCase().includes(kw)
      )
    : state.list;

  const countEl = state.root.querySelector('#conv-count');
  if (countEl) countEl.textContent = `${state.list.length}`;

  if (!rows.length) {
    box.innerHTML = `<div class="empty">${icon('chat', 30)}<div>${
      kw ? '没有匹配的会话' : '还没有会话记录'
    }</div></div>`;
    return;
  }

  box.innerHTML = rows.map(convItem).join('');
  box.querySelectorAll('.conv').forEach((node) => {
    node.addEventListener('click', () => selectConversation(node.dataset.chat));
  });
}

function renderEmptyChat() {
  if (!state.root) return;
  const panel = state.root.querySelector('#chat-panel');
  if (!panel) return;
  panel.innerHTML = `<div class="empty" style="margin:auto">
    ${icon('chat', 36)}
    <div>从左侧选择一个会话查看聊天记录</div>
  </div>`;
}

function renderChat() {
  if (!state.root) return;
  const panel = state.root.querySelector('#chat-panel');
  if (!panel) return;
  const conv = state.list.find((c) => c.chat_id === state.selected);
  const detail = state.detail;
  if (!conv || !detail) {
    renderEmptyChat();
    return;
  }

  // 轮询重渲染时保留用户正在输入的草稿，否则打字打一半会被冲掉
  const draft = panel.querySelector('#composer-input')?.value || '';

  const buyer = detail.buyer || {};
  const name = buyer.nickname || displayName(conv);
  const buyerId = buyer.user_id || conv.user_id || conv.chat_id;
  const item = detail.item || {};
  const messages = detail.messages || [];
  const manual = detail.mode === 'manual';

  panel.innerHTML = `
    <div class="chat-head">
      <div class="chat-user">
        ${avatar(name, buyerId, 34, buyer.avatar_url)}
        <div>
          <div class="chat-user-name">${esc(name)}</div>
          <div class="chat-user-id">用户 ID ${esc(buyerId)}</div>
        </div>
        ${detail.bargain_count ? `<span class="tag amber">已议价 ${detail.bargain_count} 轮</span>` : ''}
      </div>
      <div class="row">
        <span class="tag ${manual ? 'amber' : 'green'}" id="mode-tag">${
          manual ? '人工接管' : '自动回复'
        }</span>
        ${item.item_id ? `<span class="tag">商品 ${esc(String(item.item_id))}</span>` : ''}
        ${
          manual
            ? `<button class="btn btn-sm" id="chat-auto">${icon('refresh', 14)}恢复自动</button>`
            : ''
        }
        <button class="btn btn-sm" id="chat-refresh">${icon('refresh', 14)}刷新</button>
      </div>
    </div>
    <div class="msg-scroll" id="msg-scroll">
      ${
        messages.length
          ? messages.map((m) => bubble(m, buyer)).join('')
          : '<div class="empty">该会话暂无消息</div>'
      }
    </div>
    <div class="composer">
      <div class="composer-box">
        <textarea id="composer-input" placeholder="输入消息回复买家 —— Enter 发送，Shift+Enter 换行"></textarea>
        <div class="composer-foot">
          <span class="composer-note">共 ${messages.length} 条消息${
            item.price ? ` · 商品价 ¥${esc(item.price)}` : ''
          }</span>
          <button class="btn btn-sm btn-primary" id="composer-send">${icon('send', 14)}发送</button>
        </div>
      </div>
    </div>
  `;

  const input = panel.querySelector('#composer-input');
  if (input && draft) input.value = draft;

  const refresh = panel.querySelector('#chat-refresh');
  if (refresh) refresh.addEventListener('click', () => loadDetail(state.selected, true));

  const autoBtn = panel.querySelector('#chat-auto');
  if (autoBtn) autoBtn.addEventListener('click', restoreAuto);

  const sendBtn = panel.querySelector('#composer-send');
  if (sendBtn) sendBtn.addEventListener('click', sendCurrent);

  if (input) {
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        sendCurrent();
      }
    });
  }

  scrollToBottom();
}

function bubble(msg, buyer) {
  const mine = msg.role === 'assistant';
  const intentTag =
    mine && msg.intent
      ? `<span class="tag ${
          msg.intent === 'price' ? 'amber' : msg.intent === 'tech' ? 'blue' : 'green'
        }">${esc(intentLabel(msg.intent))}</span>`
      : '';
  const peerName = (buyer && buyer.nickname) || '买';
  const peerAvatar = mine ? '' : (buyer && buyer.avatar_url) || '';
  return `<div class="msg-row${mine ? ' me' : ''}">
    ${avatar(mine ? '店' : peerName, mine ? 'seller' : msg.id, 32, peerAvatar)}
    <div class="msg-body">
      <div class="bubble">${esc(msg.content)}</div>
      <div class="msg-meta">
        <span>${fmtTime(msg.timestamp) || fmtClock(msg.timestamp)}</span>
        ${intentTag}
      </div>
    </div>
  </div>`;
}

function intentLabel(intent) {
  return (
    { price: '议价', tech: '技术', default: '客服', no_reply: '未回复' }[intent] || intent
  );
}

function scrollToBottom() {
  const box = state.root.querySelector('#msg-scroll');
  if (box) box.scrollTop = box.scrollHeight;
}

/* ---------------- 人工回复 ---------------- */

async function sendCurrent() {
  if (state.sending || !state.selected) return;
  const input = state.root.querySelector('#composer-input');
  if (!input) return;

  const text = input.value.trim();
  if (!text) {
    toast('消息不能为空', 'err');
    return;
  }

  const buyer = (state.detail && state.detail.buyer) || {};
  const sendBtn = state.root.querySelector('#composer-send');

  state.sending = true;
  if (sendBtn) sendBtn.disabled = true;
  try {
    const res = await api.sendMessage(state.selected, text, buyer.user_id || '', '');
    input.value = '';
    toast(res.message || '已加入发送队列', 'ok');
    // 发送是异步的（Bot 轮询队列后才真正发出），先刷新把模式切过去
    await loadDetail(state.selected, false);
    await loadList(true);
  } catch (err) {
    toast(err.message, 'err');
  } finally {
    state.sending = false;
    if (sendBtn) sendBtn.disabled = false;
  }
}

async function restoreAuto() {
  if (!state.selected) return;
  if (!window.confirm('恢复 Bot 自动回复？之后该会话的新消息将由 Bot 自动处理。')) return;
  try {
    await api.setConversationMode(state.selected, 'auto');
    toast('已恢复自动回复', 'ok');
    await loadDetail(state.selected, false);
    await loadList(true);
  } catch (err) {
    toast(err.message, 'err');
  }
}

/* ---------------- 顶部账号切换 ---------------- */

function renderAccountTabs() {
  const box = state.root && state.root.querySelector('#acc-tabs');
  if (!box) return;

  if (!state.accounts.length) {
    box.innerHTML = `<span class="acc-tab-loading">还没有闲鱼账号，先去<a href="#/account">添加一个</a></span>`;
    return;
  }

  box.innerHTML = state.accounts
    .map((acc) => {
      const active = acc.id === state.enabledId ? ' active' : '';
      const name = acc.nickname || `账号 ${String(acc.unb).slice(-4)}`;
      const dotClass = acc.status === 'invalid' ? ' red' : acc.enabled ? '' : ' gray';
      return `<button class="acc-tab${active}" data-acc="${acc.id}" title="${esc(acc.unb)}">
        <span class="acc-dot${dotClass}"></span>
        <span class="acc-tab-name">${esc(name)}</span>
      </button>`;
    })
    .join('');

  box.querySelectorAll('.acc-tab').forEach((btn) => {
    btn.addEventListener('click', () => switchAccount(Number(btn.dataset.acc)));
  });
}

async function loadAccounts() {
  try {
    const data = await api.accounts();
    state.accounts = data.items || [];
    state.enabledId = data.enabled ? data.enabled.id : null;
  } catch (err) {
    state.accounts = [];
    state.enabledId = null;
  }
  renderAccountTabs();
}

async function switchAccount(id) {
  if (id === state.enabledId) return;
  const acc = state.accounts.find((a) => a.id === id);
  if (!acc) return;
  if (!window.confirm(`切换到「${acc.nickname}」？Bot 会重启一次以加载新登录态。`)) return;

  try {
    const res = await api.enableAccount(id);
    toast(res.message || '已切换账号', 'ok');
    state.enabledId = id;
    state.accounts.forEach((a) => {
      a.enabled = a.id === id;
    });
    renderAccountTabs();
  } catch (err) {
    toast(err.message, 'err');
  }
}

async function loadList(silent) {
  try {
    const data = await api.conversations(1, 50);
    state.list = data.items || [];
    state.total = data.total || 0;
    if (!state.root) return; // 已切走页面，别再碰 DOM
    const totalEl = state.root.querySelector('#conv-total');
    if (totalEl) totalEl.textContent = `共 ${state.total} 个`;
    renderList();
    if (!state.selected && state.list.length) {
      await selectConversation(state.list[0].chat_id);
    }
  } catch (err) {
    if (!silent) toast(err.message, 'err');
  }
}

async function selectConversation(chatId) {
  state.selected = chatId;
  renderList();
  await loadDetail(chatId, false);
}

async function loadDetail(chatId, manual) {
  try {
    const detail = await api.conversation(chatId);
    const messages = detail.messages || [];
    const lastId = messages.length ? messages[messages.length - 1].id : null;
    // 模式变化也要重渲染，否则点了「恢复自动」界面还挂着人工接管的按钮
    const modeChanged = (state.detail && state.detail.mode) !== detail.mode;
    const changed = lastId !== state.lastMessageId || !state.detail || modeChanged;

    state.detail = detail;
    state.lastMessageId = lastId;

    if (changed) {
      renderChat();
      if (manual) toast('已刷新', 'ok');
    }
  } catch (err) {
    toast(err.message, 'err');
  }
}

export async function render(root) {
  state.root = root;
  state.selected = null;
  state.detail = null;
  state.lastMessageId = null;
  state.keyword = '';
  state.accounts = [];
  state.enabledId = null;
  state.sending = false;

  root.innerHTML = `<div class="page chat">
    <div class="acc-switch">
      <div class="acc-tabs" id="acc-tabs">
        <span class="acc-tab-loading">加载账号…</span>
      </div>
      <a class="acc-manage" href="#/account">管理账号</a>
    </div>
    <div class="chat-layout">
      <section class="conv-panel">
        <div class="conv-top">
          <div class="conv-title">会话列表 <span class="conv-count" id="conv-count">0</span></div>
          <div class="search">
            ${icon('search', 15)}
            <input class="input" id="conv-search" placeholder="搜索买家昵称 / ID / 消息内容" />
          </div>
        </div>
        <div class="conv-sub"><span>全部会话</span><span id="conv-total"></span></div>
        <div class="conv-list" id="conv-list"></div>
      </section>
      <section class="chat-panel" id="chat-panel"></section>
    </div>
  </div>`;

  const search = root.querySelector('#conv-search');
  search.addEventListener('input', (e) => {
    state.keyword = e.target.value;
    renderList();
  });

  await loadAccounts();
  await loadList(false);

  // 静默轮询：列表 10s，当前会话 8s
  state.timer = setInterval(() => {
    if (document.hidden) return;
    loadList(true);
    if (state.selected) loadDetail(state.selected, false);
  }, 8000);
}

export function destroy() {
  if (state.timer) clearInterval(state.timer);
  state.timer = null;
  state.root = null;
  state.detail = null;
}
