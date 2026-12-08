/* API 客户端：统一带令牌、统一错误提示、401 自动回登录页 */

const TOKEN_KEY = 'xy_token';

export const session = {
  get token() {
    return localStorage.getItem(TOKEN_KEY) || '';
  },
  set token(value) {
    if (value) localStorage.setItem(TOKEN_KEY, value);
    else localStorage.removeItem(TOKEN_KEY);
  },
  clear() {
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem('xy_user');
  },
  get user() {
    try {
      return JSON.parse(localStorage.getItem('xy_user') || 'null');
    } catch {
      return null;
    }
  },
  set user(value) {
    if (value) localStorage.setItem('xy_user', JSON.stringify(value));
    else localStorage.removeItem('xy_user');
  },
};

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

/** 401 时由 app.js 注册的回调接管（跳登录页） */
let onUnauthorized = () => {};
export function setUnauthorizedHandler(fn) {
  onUnauthorized = fn;
}

async function request(path, options = {}) {
  const { method = 'GET', body, form, raw } = options;
  const headers = {};
  const token = session.token;
  if (token) headers.Authorization = `Bearer ${token}`;

  let payload;
  if (form) {
    payload = form;
  } else if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
    payload = JSON.stringify(body);
  }

  let resp;
  try {
    resp = await fetch(`/api${path}`, { method, headers, body: payload });
  } catch (e) {
    throw new ApiError('网络请求失败，请确认服务是否在运行', 0);
  }

  if (resp.status === 401) {
    session.clear();
    onUnauthorized();
    throw new ApiError('登录已过期，请重新登录', 401);
  }

  if (raw) {
    if (!resp.ok) throw new ApiError(`请求失败（${resp.status}）`, resp.status);
    return resp;
  }

  const text = await resp.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = text;
  }

  if (!resp.ok) {
    const detail =
      (data && (data.detail || data.message || data.error)) || `请求失败（${resp.status}）`;
    throw new ApiError(typeof detail === 'string' ? detail : JSON.stringify(detail), resp.status);
  }
  return data;
}

export const api = {
  get: (path) => request(path),
  post: (path, body) => request(path, { method: 'POST', body }),
  put: (path, body) => request(path, { method: 'PUT', body }),
  del: (path) => request(path, { method: 'DELETE' }),
  upload: (path, formData) => request(path, { method: 'POST', form: formData }),

  // ---- 账号 ----
  bootstrapInfo: () => request('/auth/bootstrap-info'),
  login: (username, password) => request('/auth/login', { method: 'POST', body: { username, password } }),
  register: (username, password) =>
    request('/auth/register', { method: 'POST', body: { username, password } }),
  me: () => request('/auth/me'),
  users: () => request('/auth/users'),
  changePassword: (old_password, new_password) =>
    request('/auth/password', { method: 'POST', body: { old_password, new_password } }),

  // ---- 业务 ----
  dashboard: () => request('/dashboard'),

  accounts: () => request('/accounts'),
  addAccount: (nickname, cookies, note = '') =>
    request('/accounts', { method: 'POST', body: { nickname, cookies, note } }),
  enableAccount: (id) => request(`/accounts/${id}/enable`, { method: 'PUT' }),
  verifyAccount: (id) => request(`/accounts/${id}/verify`, { method: 'POST' }),
  deleteAccount: (id) => request(`/accounts/${id}`, { method: 'DELETE' }),
  conversations: (page = 1, size = 30) => request(`/conversations?page=${page}&size=${size}`),
  conversation: (chatId) => request(`/conversations/${encodeURIComponent(chatId)}`),
  sendMessage: (chatId, text, userId = '', itemId = '') =>
    request(`/conversations/${encodeURIComponent(chatId)}/send`, {
      method: 'POST',
      body: { text, user_id: userId, item_id: itemId },
    }),
  setConversationMode: (chatId, mode) =>
    request(`/conversations/${encodeURIComponent(chatId)}/mode`, {
      method: 'PUT',
      body: { mode },
    }),

  ragList: () => request('/rag'),
  ragIngest: (formData) => request('/rag/ingest', { method: 'POST', form: formData }),
  ragDelete: (docId) => request(`/rag/${encodeURIComponent(docId)}`, { method: 'DELETE' }),
  ragRebind: (docId, itemId, scope = 'item') => {
    const params = new URLSearchParams({ item_id: itemId, scope });
    return request(`/rag/${encodeURIComponent(docId)}/rebind?${params.toString()}`, { method: 'POST' });
  },
  ragChunks: (docId) => request(`/rag/${encodeURIComponent(docId)}/chunks`),
  ragSearch: (q, itemId = '', topK = 3) => {
    const params = new URLSearchParams({ q, top_k: String(topK) });
    if (itemId) params.set('item_id', itemId);
    return request(`/rag/search?${params.toString()}`);
  },

  prompts: () => request('/prompts'),
  savePrompt: (key, content, reload = true) =>
    request(`/prompts/${encodeURIComponent(key)}`, { method: 'PUT', body: { content, reload } }),

  config: () => request('/config'),
  saveConfig: (data, restart = true) => request('/config', { method: 'PUT', body: { ...data, restart } }),
  selftest: (targets) => request('/config/test', { method: 'POST', body: { targets } }),

  logSources: () => request('/logs/sources'),
  logs: (source = 'bot', lines = 300, level = '', keyword = '') => {
    const params = new URLSearchParams({ source, lines: String(lines) });
    if (level) params.set('level', level);
    if (keyword) params.set('keyword', keyword);
    return request(`/logs?${params.toString()}`);
  },
  clearLogs: (source) => request(`/logs?source=${source}`, { method: 'DELETE' }),
  downloadLog: async (source) => {
    const resp = await request(`/logs/download?source=${source}`, { raw: true });
    return resp.blob();
  },
};
