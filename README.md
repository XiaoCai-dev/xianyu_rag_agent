# 🤖 闲鱼智能客服系统 · Xianyu RAG Agent

[![Python](https://img.shields.io/badge/Python-3.10+-blue)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115-009688)](https://fastapi.tiangolo.com/)
[![Frontend](https://img.shields.io/badge/Frontend-Vanilla_ESM-42b883)](https://developer.mozilla.org/docs/Web/JavaScript/Guide/Modules)
[![ChromaDB](https://img.shields.io/badge/ChromaDB-0.5-FF6F00)](https://www.trychroma.com/)
[![LLM](https://img.shields.io/badge/LLM-OpenAI_API-7C3AED)](https://dashscope.aliyun.com/)
[![Docker](https://img.shields.io/badge/Deploy-Docker_Compose-2496ED)](./docker-compose.yml)
[![License](https://img.shields.io/badge/License-MIT-green)](./LICENSE)

> 闲鱼卖家的 7×24 自动值守方案 —— 常被叫做「**闲鱼自动回复机器人**」「**闲鱼客服助手**」「**闲鱼自动发货**工具」。
>
> WebSocket 实时接管会话，多专家 Agent 分流回复，RAG 知识库保证每句话有出处，配套一套完整的可视化管控台。

---

## 📸 界面预览

> 截图取自本地实际运行的管理后台。**图中账号、买家昵称、会话内容、日志均为演示用虚构数据**，不含任何真实信息。

### 登录页

<div align="center">
  <img src="./images/ui-login.png" width="900" alt="登录页">
  <br>
  <em>首次启动自动创建 admin 并生成随机密码，业务数据全程留在本机</em>
</div>

### 聊天界面

<div align="center">
  <img src="./images/ui-chat.png" width="900" alt="聊天界面">
  <br>
  <em>左侧会话列表（搜索 / 分页 / 人工接管标记），右侧消息气泡带意图标签、议价轮次与商品信息</em>
</div>

### 本地知识库

<div align="center">
  <img src="./images/ui-knowledge.png" width="900" alt="本地知识库">
  <br>
  <em>拖拽入库 → 按店铺 / 指定商品分范围 → 文档可分块预览、改绑定、删除</em>
</div>

<div align="center">
  <img src="./images/ui-knowledge-search.png" width="900" alt="检索测试">
  <br>
  <em>检索测试直接看到综合得分、词法覆盖率与向量相似度 —— 召回不准时先看这里</em>
</div>

### 账号设置

<div align="center">
  <img src="./images/ui-account.png" width="900" alt="账号设置">
  <br>
  <em>多账号管理：Cookie 自动掩码、长登录 token 检测、真实探活、一键切换启用</em>
</div>

### 系统与 AI

<div align="center">
  <img src="./images/ui-system-config.png" width="900" alt="模型配置">
  <br>
  <em>模型 / 向量 / 行为参数在线编辑，保存即写回 .env；密钥输入框只显示掩码</em>
</div>

<div align="center">
  <img src="./images/ui-system-prompts.png" width="900" alt="提示词编辑">
  <br>
  <em>四个专家的提示词在线编辑，保存后经命令队列热更新，无需重启 Bot</em>
</div>

### 运行日志

<div align="center">
  <img src="./images/ui-logs.png" width="900" alt="运行日志">
  <br>
  <em>Bot / Web 双进程日志分源查看，支持级别过滤、关键字搜索、自动刷新与下载</em>
</div>

---

## 📖 项目简介

闲鱼卖家普遍遇到三个问题：**半夜的咨询没人回、回复全靠个人经验、出了问题只能翻终端日志**。

这个项目把三件事串成一条闭环：

1. **接管会话** —— WebSocket 长连接订阅闲鱼 IM，新消息秒级到达；
2. **决定怎么回** —— 关键词规则 + LLM 意图分类，把消息分给议价 / 技术 / 客服三个专家；
3. **回复有依据** —— 技术类与售后类问题先检索店铺知识库，命中的内容按优先级注入 prompt。

再配一套管理后台，让「知识怎么加、回复为什么这么答、进程到底在干什么」都能在浏览器里看清楚。

### 它能做什么

| 能力 | 说明 |
|------|------|
| 🔄 **7×24 自动值守** | WebSocket 长连接实时接管会话，断线自动重连并补拉漏掉的历史 |
| 🧭 **多专家 Agent 路由** | 关键词规则 + LLM 意图分类，分发到议价 / 技术 / 客服三路专家 |
| 📚 **RAG 知识库** | 上传店铺 FAQ、商品说明书，检索命中后按优先级注入 prompt |
| 🎯 **混合召回** | 向量相似度 + 中文字符级词法覆盖率双路打分，本地模型下也不会瞎召回 |
| 💬 **上下文感知** | SQLite 持久化对话，议价轮次追踪，带上下文生成 |
| 👥 **多账号管理** | 多个闲鱼号入库，切换时写回 `.env` 并通知 Bot 重启加载新登录态 |
| 🖐️ **人工接管** | 会话级 auto / manual 切换，接管期间 Bot 不再插话 |
| 🔗 **知识改绑定** | 商品下架重发换了 `item_id`，一键改绑，不重算向量、不改变切块 |
| 🔧 **零中间件通信** | SQLite 命令队列，Web 下发指令 → Bot 轮询执行 |
| 🛡️ **优雅降级** | RAG / LLM 异常自动跳过，不影响主流程；未命中时明确告知模型「无依据」而不是让它编 |

---

## 🏗️ 系统架构

```
┌──────────────────────────────────────────────────────────────┐
│                     Bot 主进程 (main.py)                      │
│                                                              │
│  WebSocket 长连接 ←→ 闲鱼 IM                                  │
│       │                                                      │
│       ▼                                                      │
│  消息解密 → 时效过滤 → 人工接管判断                            │
│       │                                                      │
│       ▼                                                      │
│  IntentRouter (关键词规则 + LLM 意图分类)                     │
│       │                                                      │
│   ┌───┼───────────┬──────────────┐                           │
│   ▼   ▼           ▼              ▼                           │
│ PriceAgent  TechAgent   DefaultAgent   ClassifyAgent         │
│ (议价专家)  (技术专家)   (客服专家)     (意图分类)             │
│              │ RAG 混合召回 + 优先级注入 ↑                     │
│              └───────┬────────────────────────────┘           │
│                      │                                       │
│  控制队列轮询 (每10s) ← 执行 Web 下发的命令                    │
│      restart_bot / reload_prompts / reload_rag / send_message │
└──────────┬───────────────────────┬──────────────────────────┘
           │ 读写                    │ 读写
   ┌───────▼──────────┐     ┌───────▼──────────┐
   │  SQLite           │     │  ChromaDB        │
   │  chat_history.db  │     │  data/chroma/    │
   │                   │     │                  │
   │  - messages       │     │  - vectors       │
   │  - items          │     │  - metadata      │
   │  - contacts       │     │  - cosine search │
   │  - rag_documents  │     └───────┬──────────┘
   │  - chat_modes     │             │
   │  - accounts       │             │
   │  - control_queue  │             │
   └───────┬───────────┘             │
           │ 读写                     │
┌──────────▼──────────────────────────▼─────────────────────────┐
│                Web 进程 (FastAPI :8000)                        │
│                                                              │
│  ┌────────┐ ┌────────┐ ┌──────────┐ ┌────────┐ ┌──────────┐  │
│  │聊天界面 │ │账号设置 │ │本地知识库 │ │系统与AI │ │运行日志  │  │
│  └────────┘ └────────┘ └──────────┘ └────────┘ └──────────┘  │
│                                                              │
│        原生 ES Module + Hash 路由（零依赖、零构建）             │
└──────────────────────────────────────────────────────────────┘
```

### 技术栈

| 层级 | 技术 | 用途 |
|------|------|------|
| **LLM** | 任意 OpenAI 兼容接口（默认 DashScope 通义千问） | 对话生成 + 意图分类 |
| **向量** | 在线 embedding 接口 / ChromaDB 内置 ONNX | 文档向量化，两种来源可切换 |
| **Agent** | Python + OpenAI SDK | 多专家路由、RAG 注入、动态温度 |
| **向量库** | ChromaDB | 持久化向量 + 元数据过滤 |
| **存储** | SQLite | 对话、商品、买家、账号、命令队列 |
| **后端** | FastAPI + Uvicorn | REST API + 静态资源托管 |
| **前端** | 原生 ES Module + Hash 路由 | 侧边栏后台，零依赖零构建，无 CDN |
| **鉴权** | HMAC 令牌 + PBKDF2 | 无状态登录态，业务接口统一校验 |
| **接入** | WebSockets | 闲鱼 IM 实时收发 |
| **部署** | Docker Compose | bot + web 双容器编排 |

---

## 🚀 快速开始

### 环境要求

- Python 3.10+
- 一个 LLM API Key（默认阿里云百炼 DashScope，也支持任何 OpenAI 兼容服务）

### 1. 克隆 & 安装

```bash
git clone <repo-url>
cd xianyu_rag_agent
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

### 2. 配置环境变量

```bash
cp .env.example .env
```

必填项只有四个：

```bash
API_KEY=你的API_KEY
MODEL_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
MODEL_NAME=qwen-max
COOKIES_STR=闲鱼网页端复制的完整Cookie
```

其余都有可用的默认值：

| 变量 | 默认 | 说明 |
|------|------|------|
| `EMBEDDING_PROVIDER` | `auto` | `auto` 填了 Key 走在线、否则走本地；也可强制 `local` / `api` / `off` |
| `EMBEDDING_MODEL` | `text-embedding-v3` | 在线向量模型名 |
| `RAG_MAX_DISTANCE` | 在线 0.45 / 本地 0.75 | 余弦距离上限，越小越严格 |
| `RAG_LEX_MIN` | 在线 0.50 / 本地 0.30 | 词法覆盖率下限，低于该值不注入 |
| `RAG_AGENTS` | `tech,default` | 哪些专家接知识库，逗号分隔 |
| `SIMULATE_HUMAN_TYPING` | `False` | 模拟人工输入延迟 |
| `CONTROL_POLL_INTERVAL` | `10` | 控制队列轮询间隔（秒） |
| `LOG_LEVEL` | `INFO` | 改 `DEBUG` 可在网页看到更详细的检索过程 |
| `LOG_DIR` | `data/logs` | 日志目录，「运行日志」页读这里 |
| `CHAT_DB_PATH` | `data/chat_history.db` | 业务库路径 |
| `ALLOW_REGISTER` | `0` | 置 `1` 才开放平台注册入口 |

> **获取 Cookie**：浏览器打开 [goofish.com](https://www.goofish.com) 登录 → F12 → Network → 任意请求 → 复制 `Cookie`。
>
> 这些配置都可以不手改 `.env`：模型与向量参数在网页 **「系统与 AI」** 页填写保存，闲鱼账号在 **「账号设置」** 页管理。

### 3. 启动 Bot

```bash
python main.py
```

### 4. 启动可视化平台（另开终端）

```bash
uvicorn web.app:app --host 0.0.0.0 --port 8000
```

### 5. 首次登录

平台接口默认全部需要登录。**首次启动会自动创建管理员账号并生成随机密码**：

```bash
cat data/initial_password.txt
```

用户名固定 `admin`，密码在该文件与启动日志里。登录后请在左下角 **「修改密码」** 改成自己的密码，改密成功后该文件自动删除。

> 忘记密码：删掉 `data/auth.db` 再重启即可重新生成（只丢平台账号，不影响业务数据）。

浏览器打开 `http://localhost:8000` 即可进入后台。

---

## 🖥️ 管理后台

左侧边栏五个页面，底部固定「修改密码 / 收起侧边栏 / 退出登录」。

| 页面 | 能做什么 |
|------|----------|
| **聊天界面** | 会话列表（搜索、分页、人工接管标记）；消息气泡区分买家 / Bot，Bot 回复带意图标签；顶部显示买家昵称、`user_id`、议价轮次、商品与当前模式；支持人工回复（Enter 发送，Shift+Enter 换行）；8 秒静默轮询 |
| **账号设置** | 添加闲鱼账号（粘贴 Cookie 自动解析 `unb`）；Cookie 掩码展示、字段数与长登录 token 检测；真实探活；切换启用（写回 `.env` 并通知 Bot 重启）；删除 |
| **本地知识库** | 拖拽上传 `.txt` / `.md`（≤5MB）；选择店铺通用或指定商品；文档列表支持分块预览、改绑定、删除；右侧检索测试显示综合得分 / 词法覆盖率 / 向量相似度 |
| **系统与 AI** | 三个 tab：模型配置（LLM / 向量 / 行为，保存即写 `.env`）、提示词在线编辑（保存触发热更新）、连通性自检（对话模型 / 向量模型 / Cookie） |
| **运行日志** | Bot 与 Web 分源查看，级别过滤、关键字搜索、行数选择、自动刷新、下载与清空 |

---

## 📚 RAG 知识库

### 网页方式（推荐）

进入 **「本地知识库」**：

1. 拖入 `.txt` / `.md` 文档；
2. 选择生效范围 —— **店铺通用**（所有会话可召回）或 **指定商品**（只在含该 `item_id` 的会话里召回）；
3. 填写标题后点「入库」，切块与向量化即时完成，**无需重启 Bot**；
4. 右侧输入真实买家问法做检索测试，每条命中显示综合得分与两路信号的贡献。

文档列表里三个动作值得留意：

- **分块** —— 看这篇文档实际被切成了哪些块。召回不准时先看这里，多半是切块把不相关内容合并到了一起（默认 400 字符 / 重叠 50 / 小于 80 字符的块会与相邻块合并）。
- **改绑定** —— 商品下架重发换了 `item_id` 时用。只改元数据，不重算向量、不改变已确认的切块边界，改完自动通知 Bot 作废检索缓存。
- **删除** —— 连同该文档的向量块一起清理。

### 命令行方式

```bash
# 入库店铺通用知识
python -m xianyu_rag_agent.rag.cli ingest docs/policy.txt --scope shop --title "退换货政策"

# 入库某商品的专属知识
python -m xianyu_rag_agent.rag.cli ingest docs/phone.txt --scope item --item-id 123456 --title "参数与成色"

# 检索测试 / 列表 / 统计 / 删除
python -m xianyu_rag_agent.rag.cli search "电池续航多久" --item-id 123456
python -m xianyu_rag_agent.rag.cli list
python -m xianyu_rag_agent.rag.cli stats
python -m xianyu_rag_agent.rag.cli delete <doc_id>
```

### 检索是怎么打分的

单靠向量在中文场景下不够可靠：本地 `all-MiniLM-L6-v2` 是英文语料训练的，中文进 tokenizer 后大量退化成 `[UNK]`，实测「怎么发货」和「能退货吗」算出的余弦距离完全一样 —— 纯向量召回等价于随机取 top-k，而且**不会报错**。

所以检索层走混合召回：

| 信号 | 本地向量模型 | 在线向量模型 |
|------|--------------|--------------|
| 词法覆盖率（中文字符级） | 权重 0.65 | 权重 0.35 |
| 向量相似度 | 权重 0.35 | 权重 0.65 |
| 相关度闸门 | 词法覆盖率 ≥ 0.30 | 词法 ≥ 0.50，或余弦距离 ≤ 0.45 兜底 |

换向量模型后若发现「该命中的被滤掉」，把 `RAG_MAX_DISTANCE` 调大；若发现「问无关问题也被注入」，把 `RAG_LEX_MIN` 调高。这两个参数都能在网页上改。

### 注入策略（治幻觉的关键两处）

- **命中时**：注入块显式声明「优先级高于上文所有风格限制」，否则会被客服提示词里的「具体细节以商品描述为准」压掉 —— 知识库明明有保修条款，模型仍然回「以详情页为准」。
- **未命中时**：不静默跳过，而是注入一条约束「本次未检索到相关店铺规则，涉及发货 / 退换 / 保修 / 运费不要编造数字」。明确告知「无依据」比放宽召回更能压住幻觉。

### 回归自检

改完检索逻辑记得跑一遍，它会检查「该命中的命中、不该命中的不注入、注入是否真的进了 prompt」：

```bash
python scripts/verify_rag.py            # 独立临时库，不碰 data/chroma
python scripts/verify_rag.py --verbose  # 打印每条候选的分数
```

覆盖 6 项：切块入库、混合召回命中、无关问题不命中、不同问题召回不同块、删除后向量同步清空、注入是否进 prompt（用假 LLM 客户端截获，不花钱）。

---

## 🔍 运维与排障

### 1. 配置自检（推荐第一步）

进入 **「系统与 AI」→「连通性自检」**，点「全部检测」：

| 检测项 | 做什么 |
|--------|--------|
| 对话模型 | 用当前 Key / 地址 / 模型名发一次最小请求 |
| 向量模型 | 实际做一次向量化，确认 RAG 通道可用 |
| 闲鱼 Cookie | 校验必需字段 → 真实取一次 IM Token（失败会先走一次 `hasLogin` 刷新，与 Bot 行为一致） |

三项全绿即可放心启动 `python main.py`。

### 2. 换向量模型不用手动清库

Chroma 集合的维度在第一次写入时就固定了。从 `local`（384 维）切到在线模型（如 `bge-m3`，1024 维）后，旧集合会一直报 `Embedding dimension ... does not match collection dimensionality ...`。

现在入库时会自动检测维度差异：空集合直接重建；已有数据则**先用新模型重算全部旧块**再重建（算完才删，失败不丢知识）。检索侧遇到维度不一致只降级为词法检索并打警告，不会偷偷改库。切完模型建议顺手重启 Bot，让它换掉旧的集合句柄。

### 3. 日志去哪看

- 网页 **「运行日志」**：分进程查看，支持级别 / 关键字过滤与自动刷新。
- 文件：`data/logs/bot.log`、`data/logs/web.log`（10MB 轮转，保留 10 份）。
- 想看检索细节：把 `LOG_LEVEL` 设为 `DEBUG`，保存后重启 Bot。

### 4. 配置改动如何生效

| 改动 | 生效方式 |
|------|----------|
| 提示词 | 写入命令队列，Bot 下个轮询周期（默认 10s）热重载，**无需重启** |
| 知识库（入库 / 改绑定 / 删除） | Web 侧立即生效；Bot 侧收到 `reload_rag` 作废检索缓存 |
| `.env` 类配置 | Web 立即生效；Bot 需重启 —— 页面勾选「保存后重启 Bot」即可 |

---

## 🐳 Docker 部署

```bash
# 1) 宿主机准备 .env（容器会挂载它，网页改配置也写回这里）
cp .env.example .env && vim .env

# 2) 构建并启动
docker compose up -d --build

# 3) 验证
curl http://localhost:8000/api/health     # {"status":"ok"}
docker compose ps                         # web 应为 healthy
```

两个容器：

| 容器 | 职责 |
|------|------|
| **bot** | WebSocket 接入 + Agent 路由 + RAG 检索 + 命令轮询 |
| **web** | 可视化平台（FastAPI :8000，宿主机另映射 8010） |

两者共享 `./data`、`./prompts` 卷与 `./.env`。

### 容器环境下的几个坑（都已在代码里处理）

| 事项 | 说明 |
|------|------|
| **镜像预置本地向量模型** | 构建阶段预热 `all-MiniLM-L6-v2`（约 80MB），`EMBEDDING_PROVIDER=local` 开箱可用；构建时网络不通则首次使用会重新下载 |
| **重启靠 `restart: always`** | 网页保存 `.env` 后下发 `restart_bot`，Bot 进程主动退出由 Docker 拉起。**不要改成 `no`** |
| ⚠️ **容器内不能用 SIGTERM 自杀** | 容器里 `python main.py` 是 **PID 1**，内核对 PID 1 的默认信号处置是「忽略」，`os.kill(getpid(), SIGTERM)` 会被静默丢弃（表现为命令 ack 成功但配置从未生效、`RestartCount` 不变）。因此重启走 `os._exit(0)`，另单独注册 SIGTERM handler 让 `docker stop` 能优雅退出 |
| **日志不无限增长** | 应用日志 10MB 轮转保留 10 份；容器 stdout 限 10MB × 3 |
| **时区** | 已设 `TZ=Asia/Shanghai`，统计按北京时间 |
| **`RUNNING_IN_DOCKER=1`** | 让 Bot 用容器重启策略而不是本地 `execv` |
| **`.env` 缺失自愈** | 宿主机没有 `.env` 时 Docker 会把 bind mount 建成同名**目录**，程序启动会检测并修掉 |

### 常用命令

```bash
docker compose logs -f bot          # 跟 Bot 输出
docker compose restart bot          # 改完 .env 手动重启
tail -f data/logs/bot.log           # 应用日志
docker compose down                 # 停止并移除容器（数据保留在 ./data）
docker compose up -d --build        # 代码变更后重新部署
```

> 对话历史、向量库、日志都在宿主机 `./data`，`docker compose down` 不会丢。

---

## 📁 目录结构

```
xianyu_rag_agent/
├── main.py                     # Bot 主进程（WebSocket + 消息处理 + 命令轮询）
├── XianyuAgent.py              # 多专家 Agent 引擎（路由 / RAG 注入 / 动态温度）
├── XianyuApis.py               # 闲鱼 HTTP API 封装（Token / 商品信息）
├── context_manager.py          # SQLite 上下文管理（消息/商品/买家/RAG元数据/命令队列）
├── xianyu_rag_agent/           # RAG 知识库模块
│   └── rag/
│       ├── store.py            #   ChromaDB 封装（含元数据更新、维度检测）
│       ├── chunker.py          #   切块（空行分段 + 短段合并 + 滑动窗口）
│       ├── embedder.py         #   Embedding 后端（在线 API / 本地 ONNX）
│       ├── retriever.py        #   混合召回 + 入库 + 改绑定 + 缓存失效
│       ├── lexical.py          #   中文字符级词法索引
│       └── cli.py              #   命令行工具
├── web/                        # 可视化平台
│   ├── app.py                  #   FastAPI 入口（静态资源 + SPA 兜底）
│   ├── auth.py                 #   平台账号（PBKDF2 + 首启引导）
│   ├── security.py             #   require_auth 鉴权依赖（HMAC 令牌）
│   ├── xianyu_accounts.py      #   闲鱼多账号存储与切换
│   ├── deps.py                 #   共享依赖（单例管理 + RAG 热重建）
│   ├── selftest.py             #   模型 / 向量 / Cookie 连通性自检
│   ├── routers/                #   API 路由
│   │   ├── auth.py             #     登录 / 改密 / 当前用户
│   │   ├── accounts.py         #     账号增删改查 / 启用 / 探活
│   │   ├── conversations.py    #     会话列表 / 详情 / 人工回复 / 模式切换
│   │   ├── rag.py              #     知识库 CRUD / 检索测试 / 改绑定 / 分块
│   │   ├── dashboard.py        #     统计接口
│   │   ├── prompts.py          #     提示词读写
│   │   ├── config.py           #     .env 在线配置 + 自检
│   │   └── logs.py             #     日志读取 / 下载 / 清空
│   └── static/                 #   原生 ESM 前端（零依赖、零构建）
│       ├── index.html          #     登录页 + 侧边栏框架
│       ├── css/app.css
│       └── js/
│           ├── app.js          #     登录守卫 + hash 路由
│           ├── api.js          #     API 客户端（自动带令牌、401 登出）
│           ├── util.js         #     DOM / 时间 / 图标 / 弹窗
│           └── views/          #     chat / account / knowledge / system / logs
├── prompts/                    # 四个专家的提示词模板
├── utils/                      # 签名 / Cookie / 解密 / 日志配置
├── scripts/verify_rag.py       # RAG 链路回归自检
├── data/                       # 运行时数据（SQLite + Chroma + logs）
├── Dockerfile
├── docker-compose.yml
└── requirements.txt
```

---

## 🔧 提示词自定义

`prompts/` 下的四个文件对应四个专家：

| 文件 | 专家 | 职责 |
|------|------|------|
| `classify_prompt.txt` | 意图分类器 | 判断消息归属 price / tech / default / no_reply |
| `price_prompt.txt` | 议价专家 | 阶梯让步策略，守价格底线 |
| `tech_prompt.txt` | 技术专家 | 参数解读 + RAG 知识注入 |
| `default_prompt.txt` | 客服专家 | 物流 / 售后 / 日常咨询 |

也可以直接在网页 **「系统与 AI → 提示词」** 里改，保存后约 10 秒热更新，不用重启。

> 注意：`default_prompt` 里若有「具体服务细节以商品描述为准」这类表述，会与知识库注入打架。注入块已显式声明优先级，但改提示词时最好别再强化「以详情页为准」。

---

## 🔎 相关关键词

闲鱼自动回复 · 闲鱼客服助手 · 闲鱼自动发货 · 闲鱼机器人 · 闲鱼卖家工具 · 闲鱼多账号管理 · 二手电商客服 · 智能客服系统 · 客服机器人开源 · RAG 知识库问答 · 检索增强生成 · 多智能体 Agent · WebSocket 实时消息 · FastAPI · ChromaDB · 本地私有化部署 · Goofish · Idle Fish

---

## English

**Xianyu RAG Agent** — an open-source AI customer-service agent for Xianyu (Idle Fish), the Chinese second-hand marketplace.

Xianyu sellers share the same three problems: nobody answers inquiries at 3 AM, replies depend entirely on personal experience, and when something goes wrong the only debugging tool is scrolling terminal logs. This project wires those into one closed loop:

1. **Take over the conversation** — subscribes to Xianyu IM over a WebSocket long connection, so new messages arrive within a second and missed history is back-filled after a reconnect.
2. **Decide how to answer** — keyword rules plus LLM intent classification route each message to one of several expert agents (bargaining / technical / support).
3. **Answer with evidence** — technical and after-sales questions are first retrieved against a per-store knowledge base (ChromaDB), and the matched chunks are injected into the prompt by priority, so every claim traces back to a document.

It also ships a web admin console where you can see *how knowledge gets added, why a reply was worded that way, and what the process is actually doing*, plus one-command Docker deployment.

`Python` `FastAPI` `WebSocket` `RAG` `ChromaDB` `Multi-Agent` `Docker` `MIT`

---

## 📄 License

[MIT License](./LICENSE) © 2026 XiaoCai-dev

可自由商用、修改、再分发，保留版权声明即可。
