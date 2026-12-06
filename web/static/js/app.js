/* 应用入口：登录守卫 + hash 路由 + 侧边栏 */

import { icon, toast, openModal } from './util.js?v=20261206a';
import { api, session, setUnauthorizedHandler, ApiError } from './api.js?v=20261206a';

import * as chatView from './views/chat.js?v=20261206a';
import * as accountView from './views/account.js?v=20261206a';
import * as knowledgeView from './views/knowledge.js?v=20261206a';
import * as systemView from './views/system.js?v=20261206a';
import * as logsView from './views/logs.js?v=20261206a';

const ROUTES = [
  { key: 'chat', label: '聊天界面', icon: 'chat', view: chatView },
  { key: 'account', label: '账号设置', icon: 'account', view: accountView },
  { key: 'knowledge', label: '本地知识库', icon: 'knowledge', view: knowledgeView },
  { key: 'system', label: '系统与 AI', icon: 'system', view: systemView },
  { key: 'logs', label: '运行日志', icon: 'logs', view: logsView },
];

const DEFAULT_ROUTE = 'chat';

const el = {
  login: document.getElementById('login'),
  app: document.getElementById('app'),
  nav: document.getElementById('nav'),
  view: document.getElementById('view'),
  sidebar: document.getElementById('sidebar'),
};

let currentKey = null;

/* ------------------------------------------------------------------ */
/* 登录页                                                              */
/* ------------------------------------------------------------------ */
function showLogin(message) {
  el.app.hidden = true;
  el.login.hidden = false;
  const pwd = document.getElementById('login-password');
  if (pwd) pwd.value = '';
  if (message) setLoginError('login', message);

  api
    .bootstrapInfo()
    .then((info) => {
      const hint = document.getElementById('pwd-hint');
      if (hint) hint.hidden = !info.has_initial_password;
    })
    .catch(() => {});
}

function setLoginError(which, message) {
  const box = document.getElementById(`${which}-error`);
  if (!box) return;
  if (message) {
    box.textContent = message;
    box.hidden = false;
  } else {
    box.hidden = true;
  }
}

function bindLogin() {
  document.getElementById('login-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const btn = document.getElementById('login-submit');
    const username = document.getElementById('login-username').value.trim();
    const password = document.getElementById('login-password').value;
    if (!username || !password) return;

    btn.disabled = true;
    btn.textContent = '登录中…';
    setLoginError('login', '');
    try {
      const data = await api.login(username, password);
      session.token = data.token;
      session.user = data.user;
      await enterApp();
    } catch (err) {
      setLoginError('login', err.message || '登录失败');
    } finally {
      btn.disabled = false;
      btn.textContent = '登 录';
    }
  });
}

/* ------------------------------------------------------------------ */
/* 主应用                                                              */
/* ------------------------------------------------------------------ */
function renderNav() {
  el.nav.innerHTML = ROUTES.map(
    (r) => `<button class="nav-item" data-route="${r.key}">
      <span class="ico">${icon(r.icon)}</span>
      <span class="label">${r.label}</span>
    </button>`
  ).join('');

  el.nav.querySelectorAll('.nav-item').forEach((btn) => {
    btn.addEventListener('click', () => {
      location.hash = `#/${btn.dataset.route}`;
    });
  });
}

function currentRoute() {
  const raw = (location.hash || '').replace(/^#\/?/, '').trim();
  return ROUTES.find((r) => r.key === raw) || ROUTES.find((r) => r.key === DEFAULT_ROUTE);
}

async function mountRoute() {
  const route = currentRoute();

  if (currentKey && currentKey !== route.key) {
    const prev = ROUTES.find((r) => r.key === currentKey);
    if (prev && typeof prev.view.destroy === 'function') {
      try {
        prev.view.destroy();
      } catch {
        /* 视图卸载失败不应阻断导航 */
      }
    }
  }

  currentKey = route.key;
  el.nav.querySelectorAll('.nav-item').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.route === route.key);
  });
  el.view.classList.toggle('is-chat', route.key === 'chat');

  el.view.innerHTML = '';
  try {
    await route.view.render(el.view);
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) return;
    el.view.innerHTML = `<div class="page"><div class="card"><div class="card-body">
      <div class="empty">页面加载失败：${err.message || err}</div>
    </div></div></div>`;
  }
}

async function enterApp() {
  el.login.hidden = true;
  el.app.hidden = false;
  renderNav();
  if (!location.hash) location.hash = `#/${DEFAULT_ROUTE}`;
  await mountRoute();
}

function bindApp() {
  document.getElementById('logout-btn').addEventListener('click', () => {
    session.clear();
    currentKey = null;
    location.hash = '';
    showLogin();
    toast('已退出登录');
  });

  document.getElementById('password-btn').addEventListener('click', openPasswordModal);

  document.getElementById('collapse-btn').addEventListener('click', () => {
    const collapsed = el.app.classList.toggle('collapsed');
    localStorage.setItem('xy_sidebar_collapsed', collapsed ? '1' : '0');
  });

  if (localStorage.getItem('xy_sidebar_collapsed') === '1') {
    el.app.classList.add('collapsed');
  }

  window.addEventListener('hashchange', () => {
    if (!el.app.hidden) mountRoute();
  });

  // 静态标记里的图标占位
  document.querySelectorAll('[data-icon]').forEach((node) => {
    node.innerHTML = icon(node.dataset.icon);
  });
}

/* ------------------------------------------------------------------ */
/* 修改平台登录密码                                                    */
/* ------------------------------------------------------------------ */
function openPasswordModal() {
  openModal({
    title: '修改登录密码',
    body: `<form id="pwd-form">
      <label class="field">
        <span class="field-label">当前密码</span>
        <input class="input" type="password" id="m-old" autocomplete="current-password" required />
      </label>
      <label class="field">
        <span class="field-label">新密码</span>
        <input class="input" type="password" id="m-new" autocomplete="new-password" required />
        <div class="field-hint">至少 6 位。改完后初始密码文件会被自动删除。</div>
      </label>
      <label class="field mb-0">
        <span class="field-label">确认新密码</span>
        <input class="input" type="password" id="m-new2" autocomplete="new-password" required />
      </label>
    </form>`,
    footer: `<button class="btn" data-act="cancel">取消</button>
             <button class="btn btn-primary" data-act="save">保存</button>`,
    onMount(root, close) {
      root.querySelector('[data-act="cancel"]').addEventListener('click', close);
      root.querySelector('[data-act="save"]').addEventListener('click', async (e) => {
        const btn = e.currentTarget;
        const oldPwd = root.querySelector('#m-old').value;
        const newPwd = root.querySelector('#m-new').value;
        const newPwd2 = root.querySelector('#m-new2').value;

        if (newPwd !== newPwd2) {
          toast('两次输入的新密码不一致', 'err');
          return;
        }
        btn.disabled = true;
        btn.textContent = '保存中…';
        try {
          const data = await api.changePassword(oldPwd, newPwd);
          if (data.token) session.token = data.token;
          toast('密码已更新', 'ok');
          close();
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

/* ------------------------------------------------------------------ */
/* 启动                                                                */
/* ------------------------------------------------------------------ */
setUnauthorizedHandler(() => {
  currentKey = null;
  showLogin('登录已过期，请重新登录');
});

async function boot() {
  bindLogin();
  bindApp();

  if (!session.token) {
    showLogin();
    return;
  }

  try {
    const data = await api.me();
    session.user = data.user;
    await enterApp();
  } catch {
    showLogin();
  }
}

boot();
