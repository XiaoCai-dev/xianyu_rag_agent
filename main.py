import base64
import json
import asyncio
import time
import os
import signal
import sqlite3
from datetime import datetime
import websockets
from loguru import logger
from dotenv import load_dotenv, set_key
from XianyuApis import XianyuApis
import sys
import random


from utils.xianyu_utils import generate_mid, generate_uuid, trans_cookies, generate_device_id, decrypt
from utils.env_file import ensure_env_file, resolve_env_path
from utils.logger_setup import setup_logging
from XianyuAgent import XianyuReplyBot
from context_manager import ChatContextManager
from xianyu_login import LoginGuard, get_cookie_store


def _in_docker() -> bool:
    """判断是否运行在容器中（决定重启策略：容器交给 restart 策略，本地自己 execv）。"""
    return os.path.exists("/.dockerenv") or os.getenv("RUNNING_IN_DOCKER") == "1"


# 退出标志：收到 SIGTERM/SIGINT 后置位，用于跳过「等 5 秒重连」
_SHUTTING_DOWN = {"flag": False}


def _install_signal_handlers():
    """注册退出信号处理。

    必要性：容器里 `python main.py` 就是 PID 1，而 Linux 内核对 PID 1 采用
    「默认处置的信号一律忽略」的策略——不注册 handler 的话 `docker stop` 只能
    等满 10 秒宽限期再被 SIGKILL，进程没有机会优雅退出。注册 handler 后信号才会真正送达。
    """
    def _stop(signum, _frame):
        _SHUTTING_DOWN["flag"] = True
        logger.warning(f"收到退出信号 {signum}（SIGTERM=15 / SIGINT=2），进程即将结束")
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _stop)
    try:
        signal.signal(signal.SIGINT, _stop)
    except ValueError:
        # 非主线程调用时会抛错，忽略即可
        pass


class XianyuLive:
    def __init__(self, cookies_str):
        self.xianyu = XianyuApis()
        self.base_url = 'wss://wss-goofish.dingtalk.com/'
        # Cookie 以 .env 为单一真源：启动时读一次，之后每次建连/刷新前重新比对，
        # 避免沿用启动快照导致「续期成功了但重连带的是旧 Cookie」
        self.cookie_store = get_cookie_store()
        self.cookies_str = self.cookie_store.load() or cookies_str
        self.cookies = trans_cookies(self.cookies_str)
        self.xianyu.session.cookies.update(self.cookies)  # 直接使用 session.cookies.update
        self.myid = self.cookies.get('unb') or self.cookie_store.unb()
        self.device_id = generate_device_id(self.myid)
        # guard 需要通过 apis.device_id 复用同一个设备指纹
        self.xianyu.device_id = self.device_id
        self.login_guard = LoginGuard(self.xianyu, store=self.cookie_store, account_id=self.myid)
        self.context_manager = ChatContextManager()
        
        # 心跳相关配置
        self.heartbeat_interval = int(os.getenv("HEARTBEAT_INTERVAL", "15"))  # 心跳间隔，默认15秒
        self.heartbeat_timeout = int(os.getenv("HEARTBEAT_TIMEOUT", "5"))     # 心跳超时，默认5秒
        self.last_heartbeat_time = 0
        self.last_heartbeat_response = 0
        # 判活基准：最后一次收到**任何**帧的时间（心跳响应 / 推送 / RPC 响应）。
        # 闲鱼会选择性不响应应用层心跳，只看心跳会误杀活连接。
        self.last_activity = 0
        # 连续这么久没收到任何数据才判死。心跳 15s 一次，等于容忍连丢 6 次。
        self.heartbeat_idle_timeout = int(os.getenv("HEARTBEAT_IDLE_TIMEOUT", "90"))
        self.heartbeat_task = None
        self.ws = None
        
        # Token刷新相关配置
        self.token_refresh_interval = int(os.getenv("TOKEN_REFRESH_INTERVAL", "3600"))  # Token刷新间隔，默认1小时
        self.token_retry_interval = int(os.getenv("TOKEN_RETRY_INTERVAL", "300"))       # Token重试间隔，默认5分钟
        self.last_token_refresh_time = 0
        self.current_token = None
        self.token_refresh_task = None
        self.connection_restart_flag = False  # 连接重启标志
        # 重连退避：Cookie 失效 / 风控这类不可自愈的故障，固定 5 秒重试会
        # 变成对闲鱼接口的持续冲击，反而加重风控。这里指数退避到 5 分钟。
        self._reconnect_delay = 5
        self._RECONNECT_DELAY_MAX = 300
        
        # 人工接管相关配置
        self.manual_mode_conversations = set()  # 存储处于人工接管模式的会话ID
        self.manual_mode_timeout = int(os.getenv("MANUAL_MODE_TIMEOUT", "3600"))  # 人工接管超时时间，默认1小时
        self.manual_mode_timestamps = {}  # 记录进入人工模式的时间

        # 买家资料（昵称/头像）查询节流：user_id -> (最近查询时间, 是否成功)
        # 头像是单独调 mtop 接口拿的，不做节流会被每条消息打一次
        self._contact_fetch_at = {}
        self.CONTACT_TTL = int(os.getenv("CONTACT_TTL", "86400"))      # 成功后 24h 不再查
        self.CONTACT_RETRY = int(os.getenv("CONTACT_RETRY", "600"))    # 失败后 10 分钟再试

        # 主动请求的等待表：mid -> Future。
        # 闲鱼 IM 是「发一帧、等一帧」的请求响应模型，响应靠 headers.mid 对上号。
        self._pending = {}
        # 上次历史同步时间（进程内限流，避免断线重连反复拉接口被风控）
        # 原来是 3600 秒：断线期间买家发的消息，重连后要等满 1 小时才补拉，
        # 表现为「网页端永远缺这一段」。重连本身已有指数退避，60 秒足够安全。
        self._synced_at = 0

        # ---- 回复并发控制 ----
        # 收包循环不再直接 await handle_message：一条慢回复（LLM 60s + 重试、
        # 向量接口慢）会把整个循环卡住 —— 期间 ACK 发不出、last_activity 不刷新，
        # 90 秒后心跳把活连接判死，回复还没发出去连接就断了。
        # 改成「同会话串行、跨会话并行」的任务派发。
        self._reply_tasks = set()        # 持有任务引用，避免被 GC 回收
        self._chat_locks = {}            # chat_id -> [Lock, 引用计数]
        self._inflight = 0               # 正在处理的回复数（心跳判活用）
        self.reply_concurrency = int(os.getenv("REPLY_CONCURRENCY", "3"))
        self._reply_sem = asyncio.Semaphore(max(1, self.reply_concurrency))
        # 有回复在跑时，容忍多久收不到任何帧（回复卡死也不能永远不重连）
        self._inflight_grace = int(os.getenv("INFLIGHT_GRACE", "600"))
        self.SYNC_INTERVAL = int(os.getenv("SYNC_INTERVAL", "60"))
        
        # 消息过期时间配置
        self.message_expire_time = int(os.getenv("MESSAGE_EXPIRE_TIME", "300000"))  # 消息过期时间，默认5分钟
        
        # 人工接管关键词，从环境变量读取
        self.toggle_keywords = os.getenv("TOGGLE_KEYWORDS", "。")
        
        # 模拟人工输入配置
        self.simulate_human_typing = os.getenv("SIMULATE_HUMAN_TYPING", "False").lower() == "true"

    async def refresh_token(self):
        """刷新token。

        走 LoginGuard 的决策链：先直接取，取不到再判断是不是 Session 过期，
        是则先做接口续期再取一次。任何情况下都**不再退出进程** ——
        失败只记状态，由主循环按分类间隔重试（风控类不计入禁用计数）。
        """
        try:
            logger.info("开始刷新token...")
            # guard 内部是同步 requests，放线程里跑避免阻塞事件循环
            outcome = await asyncio.to_thread(self.login_guard.ensure_token)

            if outcome.ok:
                self.current_token = outcome.token
                self.last_token_refresh_time = time.time()
                # 续期可能改写了 .env，这里同步内存快照，保证下次建连带新 Cookie
                latest = self.login_guard.current_cookies()
                if latest and latest != self.cookies_str:
                    self.cookies_str = latest
                    self.cookies = trans_cookies(latest)
                suffix = "（已续期 Cookie）" if outcome.renewed else ""
                logger.info(f"Token刷新成功{suffix}")
                return outcome.token

            logger.warning(f"Token刷新未成功: {outcome.status} - {outcome.message}")
            return None

        except Exception as e:
            logger.error(f"Token刷新异常: {str(e)}")
            return None

    async def token_refresh_loop(self):
        """Token刷新循环"""
        while True:
            try:
                current_time = time.time()
                
                # 检查是否需要刷新token
                if current_time - self.last_token_refresh_time >= self.token_refresh_interval:
                    logger.info("Token即将过期，准备刷新...")
                    
                    new_token = await self.refresh_token()
                    if new_token:
                        logger.info("Token刷新成功，准备重新建立连接...")
                        # 设置连接重启标志
                        self.connection_restart_flag = True
                        # 关闭当前WebSocket连接，触发重连
                        if self.ws:
                            await self.ws.close()
                        break
                    else:
                        logger.error("Token刷新失败，将在{}分钟后重试".format(self.token_retry_interval // 60))
                        await asyncio.sleep(self.token_retry_interval)  # 使用配置的重试间隔
                        continue
                
                # 每分钟检查一次
                await asyncio.sleep(60)
                
            except Exception as e:
                logger.error(f"Token刷新循环出错: {e}")
                await asyncio.sleep(60)

    async def control_loop(self):
        """控制命令队列轮询：执行可视化平台下发的命令（热更新等）。"""
        poll_interval = int(os.getenv("CONTROL_POLL_INTERVAL") or "10")
        while True:
            try:
                pending = self.context_manager.fetch_pending_controls(limit=5)
                for cmd in pending:
                    await self._execute_control(cmd)
            except Exception as e:
                logger.error(f"控制命令轮询出错: {e}")
            await asyncio.sleep(poll_interval)

    async def _execute_control(self, cmd):
        """执行单条控制命令并回写结果。"""
        command = cmd.get("command")
        cmd_id = cmd.get("id")
        logger.info(f"收到控制命令: {command} (id={cmd_id})")
        try:
            if command == "reload_prompts":
                bot.reload_prompts()
                self.context_manager.ack_control(cmd_id, "done", "prompts reloaded")
            elif command == "restart_bot":
                self.context_manager.ack_control(cmd_id, "done", "restarting")
                logger.warning("收到重启命令，bot 进程即将重启以加载新配置...")
                await asyncio.sleep(0.5)
                logger.info(f"控制命令执行完成: {command}（进程即将退出，由新实例继续）")
                await self._restart_process()
                return
            elif command == "send_message":
                await self._handle_manual_send(cmd_id, cmd.get("payload"), cmd.get("created_at"))
            else:
                self.context_manager.ack_control(cmd_id, "unknown", f"unknown command: {command}")
            logger.info(f"控制命令执行完成: {command}")
        except Exception as e:
            logger.error(f"控制命令执行失败: {command}: {e}")
            self.context_manager.ack_control(cmd_id, "error", str(e))

    async def _handle_manual_send(self, cmd_id, raw_payload, created_at=None):
        """网页端人工回复：通过现有 websocket 通道发出去，并切人工接管。"""
        # 过期保护：Bot 掉线期间网页端发的消息会堆在队列里，
        # 一旦重连成功就把几小时前的旧话一次性吐出去 —— 这是绝对不能发生的。
        # 超过 5 分钟的直接作废，宁可让人重发。
        if created_at:
            try:
                age = (datetime.now() - datetime.fromisoformat(created_at)).total_seconds()
                if age > 300:
                    logger.warning(f"人工回复命令已过期（{int(age)} 秒），丢弃不发送")
                    self.context_manager.ack_control(
                        cmd_id, "expired", f"命令已过期 {int(age)} 秒，未发送"
                    )
                    return
            except (ValueError, TypeError):
                pass

        try:
            payload = json.loads(raw_payload) if isinstance(raw_payload, str) else (raw_payload or {})
        except json.JSONDecodeError:
            self.context_manager.ack_control(cmd_id, "error", "payload 不是合法 JSON")
            return

        chat_id = str(payload.get("chat_id") or "").strip()
        to_id = str(payload.get("user_id") or "").strip()
        text = (payload.get("text") or "").strip()

        if not (chat_id and to_id and text):
            self.context_manager.ack_control(cmd_id, "error", "缺少 chat_id / user_id / text")
            return

        if self.ws is None:
            self.context_manager.ack_control(cmd_id, "error", "websocket 未连接，消息未发送")
            return

        try:
            await self.send_msg(self.ws, chat_id, to_id, text)
        except Exception as e:  # noqa: BLE001
            # 发送失败不重试：闲鱼对高频发送敏感，重试容易触发风控
            logger.error(f"人工回复发送失败: {e}")
            self.context_manager.ack_control(cmd_id, "error", f"发送失败: {e}")
            return

        # 人工一开口就接管该会话，避免 Bot 紧跟着再补一句
        self.enter_manual_mode(chat_id)

        item_id = str(payload.get("item_id") or "").strip() or self._latest_item_id(chat_id)
        if item_id:
            self.context_manager.add_message_by_chat(
                chat_id, self.myid, item_id, "assistant", text
            )
        else:
            logger.warning(f"会话 {chat_id} 找不到 item_id，人工回复未落库")

        logger.info(f"人工回复已发送 (会话: {chat_id}, 买家: {to_id}): {text}")
        self.context_manager.ack_control(cmd_id, "done", "sent")

    def _latest_item_id(self, chat_id):
        """取该会话最近一条消息的 item_id（messages.item_id 非空约束）。"""
        try:
            conn = sqlite3.connect(self.context_manager.db_path)
            cursor = conn.cursor()
            cursor.execute(
                "SELECT item_id FROM messages WHERE chat_id=? AND item_id IS NOT NULL "
                "ORDER BY id DESC LIMIT 1",
                (chat_id,),
            )
            row = cursor.fetchone()
            conn.close()
            return row[0] if row else ""
        except Exception as e:  # noqa: BLE001
            logger.error(f"查询会话 item_id 失败: {e}")
            return ""

    async def _refresh_contact(self, user_id, chat_id):
        """补齐买家头像与完整昵称。

        消息体里只有 ``reminderTitle``（昵称），**没有头像**；头像必须单独调
        ``mtop.taobao.idlemessage.pc.user.query``（sessionId 传会话 ID）。
        用内存 TTL 节流：成功 24h 内不再查，失败 10 分钟后才重试，
        否则每条消息都打一次接口会被限流。
        """
        now = time.time()
        cached = self._contact_fetch_at.get(user_id)
        if cached:
            last_at, ok = cached
            ttl = self.CONTACT_TTL if ok else self.CONTACT_RETRY
            if now - last_at < ttl:
                return

        try:
            # get_user_info 是同步 requests 调用，扔到线程池避免卡住事件循环
            info = await asyncio.to_thread(self.xianyu.get_user_info, chat_id)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"查询买家信息失败 user={user_id} cid={chat_id}: {e}")
            self._contact_fetch_at[user_id] = (now, False)
            return

        if not info:
            self._contact_fetch_at[user_id] = (now, False)
            return

        self.context_manager.upsert_contact(
            user_id, nickname=info.get('nick'), avatar_url=info.get('avatar')
        )
        self._contact_fetch_at[user_id] = (now, True)

    async def _request(self, build_fn, timeout=15):
        """发一帧请求并等对应 mid 的响应。

        闲鱼 IM 没有 HTTP 那种一问一答的语义，得自己按 ``headers.mid`` 配对。
        响应在 main() 的收包循环里由 ``_resolve_pending`` 交回来。
        """
        if self.ws is None:
            raise RuntimeError("websocket 未连接")

        mid, frame = build_fn()
        fut = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        try:
            # send 本身也要限时：连接半死时对端不 ACK，TCP 发送缓冲会满，
            # send 会无限挂起，把心跳和收包一起拖死（实测卡过 15 分钟）。
            await asyncio.wait_for(self.ws.send(json.dumps(frame)), timeout=timeout)
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(mid, None)

    def _resolve_pending(self, message_data):
        """收包时先看看是不是我们主动请求的响应，是就唤醒等待方。"""
        try:
            mid = (message_data.get("headers") or {}).get("mid")
        except AttributeError:
            return False
        if not mid:
            return False
        fut = self._pending.pop(mid, None)
        if fut is None or fut.done():
            return False
        fut.set_result(message_data)
        return True

    async def get_conversations(self, start_timestamp=None, limit=20):
        """拉会话列表（`/r/Conversation/listNewestPagination`）。

        首页传 MAX_SAFE_INTEGER，翻页传上一页返回的 nextCursor。
        """
        if start_timestamp is None:
            start_timestamp = 9007199254740991

        body = {}
        for attempt in range(3):
            def _build(ts=start_timestamp):
                mid = generate_mid()
                return mid, {
                    "lwp": "/r/Conversation/listNewestPagination",
                    "headers": {"mid": mid},
                    "body": [ts, limit],
                }

            resp = await self._request(_build)
            body = resp.get("body", {}) or {}

            # 400600001 是流控，退避后重试（查询幂等，可以安全重发）
            if isinstance(body, dict) and str(body.get("code")) == "400600001":
                wait_sec = (attempt + 1) * 2
                logger.warning(f"会话列表被流控，{wait_sec} 秒后重试（{attempt + 1}/3）")
                await asyncio.sleep(wait_sec)
                continue
            return body
        return body

    async def get_messages(self, cid, start_timestamp=None, limit=20):
        """拉某个会话的历史消息（`/r/MessageManager/listUserMessages`）。"""
        if start_timestamp is None:
            start_timestamp = 9007199254740991
        full_cid = cid if "@goofish" in cid else f"{cid}@goofish"

        def _build():
            mid = generate_mid()
            return mid, {
                "lwp": "/r/MessageManager/listUserMessages",
                "headers": {"mid": mid},
                "body": [full_cid, False, start_timestamp, limit, False],
            }

        resp = await self._request(_build)
        return resp.get("body", {}) or {}

    @staticmethod
    def _dump_im_sample(name, payload):
        """把 IM 接口的原始响应留一份，字段名以真实结构为准，不靠猜。"""
        try:
            log_dir = os.getenv("LOG_DIR", "data/logs")
            path = os.path.join(log_dir, f"im_sample_{name}.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            logger.info(f"IM 响应样本已保存: {path}")
        except Exception as e:  # noqa: BLE001
            logger.debug(f"保存 IM 样本失败: {e}")

    async def sync_history(self, conversation_limit=10, message_limit=20):
        """连上后拉一次会话列表与历史消息。

        闲鱼网页端能看到的历史，我们这边也得有 —— 否则界面永远只有
        bot 上线之后的消息，看起来就像「没同步」。
        """
        await asyncio.sleep(3)

        # 进程内限流：断线重连时不要反复拉，一小时一次够了
        if time.time() - self._synced_at < self.SYNC_INTERVAL:
            logger.debug("距上次历史同步不足 1 小时，跳过")
            return
        self._synced_at = time.time()

        try:
            conv_body = await self.get_conversations(limit=conversation_limit)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"同步会话列表失败: {e}")
            return

        self._dump_im_sample("conversations", conv_body)
        keys = list(conv_body.keys()) if isinstance(conv_body, dict) else type(conv_body).__name__
        logger.info(f"会话列表同步返回 keys={keys}")

        convs = []
        if isinstance(conv_body, dict):
            for key in ("userConvs", "conversations", "convList", "conversationList"):
                value = conv_body.get(key)
                if isinstance(value, list):
                    convs = value
                    break

        if not convs:
            logger.warning("会话列表为空或结构未识别，已保存样本供排查")
            return

        logger.info(f"会话列表同步到 {len(convs)} 个会话，开始拉历史消息")
        for idx, conv in enumerate(convs):
            if idx:
                await asyncio.sleep(0.3)  # 防流控
            cid = self._extract_cid(conv)
            if not cid:
                continue
            # 顺手把会话里的买家昵称记下来（头像仍要走 user.query）
            self._save_conversation_contact(conv)
            try:
                msg_body = await self.get_messages(cid, limit=message_limit)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"拉取会话 {cid} 历史失败: {e}")
                continue
            if idx == 0:
                self._dump_im_sample("messages", msg_body)
            self._save_history(cid, msg_body)

    # 系统提示类消息的 reminderTitle 不是买家昵称，不能写进 contacts
    INVALID_NICKS = {
        "交易消息", "系统消息", "卡片消息", "消息",
        "我完成了评价", "对方完成了评价", "快给ta一个评价吧～",
        "卖家已发货", "买家已付款", "买家已确认收货", "等待您发货",
        "超时未付款，系统关闭了订单", "卖家已取消交易",
    }

    def _save_conversation_contact(self, conv):
        """从会话摘要里补买家昵称。

        买家 uid 优先取 reminderUrl 里的 peerUserId —— 因为 lastMessage 可能是
        卖家自己发的，那时 senderUserId 就是本店账号，取它会把昵称记到自己头上。
        """
        try:
            node = conv.get("singleChatUserConversation") or conv
            msg = ((node.get("lastMessage") or {}).get("message")) or {}
            ext = msg.get("extension") or {}

            nick = (ext.get("reminderTitle") or "").strip()
            # 系统提示的 reminderTitle 是「交易消息」「快给ta一个评价吧～」这类，
            # 当成昵称写进去会污染 contacts
            if not nick or nick in self.INVALID_NICKS or nick.isdigit():
                return

            url = ext.get("reminderUrl") or ""

            uid = ""
            if "peerUserId=" in url:
                uid = url.split("peerUserId=")[1].split("&")[0]
            if not uid:
                uid = str(ext.get("senderUserId") or "")

            if uid and uid != str(self.myid):
                self.context_manager.upsert_contact(uid, nickname=nick)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"解析会话买家信息失败: {e}")

    @staticmethod
    def _extract_cid(conv):
        """从会话对象里取会话 ID。

        真实结构（18:31 抓的样本）：
            conv["singleChatUserConversation"]["lastMessage"]["message"]["cid"]
            值形如 "69950150364@goofish"
        顶层没有 cid 字段，所以不能直接 conv.get("cid")。
        """
        if not isinstance(conv, dict):
            return ""

        node = conv.get("singleChatUserConversation") or conv

        # 系统/官方会话：pairFirst 是 "0@goofish"，没有真实聊天对象。
        # 这类会话（交易消息、小助手之类）不该进聊天列表。
        sys_conv = node.get("singleChatConversation") or {}
        if str(sys_conv.get("pairFirst") or "").startswith("0@"):
            return ""
        if str((sys_conv.get("extension") or {}).get("extUserType") or "") == "10":
            return ""

        for path in (
            ("lastMessage", "message", "cid"),
            ("singleChatConversation", "cid"),
            ("cid",),
            ("conversationId",),
        ):
            cur = node
            for key in path:
                if isinstance(cur, dict) and key in cur:
                    cur = cur[key]
                else:
                    cur = None
                    break
            if cur:
                return str(cur).split("@")[0]
        return ""

    def _save_history(self, cid, body):
        """把历史消息落库。

        真实结构（18:32 抓的样本）：
            item["message"]["extension"]["reminderContent"]  消息文本
            item["message"]["extension"]["senderUserId"]     发送者
            item["message"]["extension"]["reminderUrl"]      含 itemId
            item["message"]["createAt"]                      毫秒时间戳
        """
        if not isinstance(body, dict):
            logger.debug(f"会话 {cid} 历史响应不是 dict")
            return

        msgs = None
        for key in ("userMessageModels", "messages", "messageList", "msgList"):
            value = body.get(key)
            if isinstance(value, list):
                msgs = value
                break

        if not msgs:
            logger.debug(f"会话 {cid} 历史消息结构未识别: keys={list(body.keys())}")
            return

        # 接口返回倒序（最新在前），反转成正序，保证插入顺序和真实对话一致
        msgs = list(reversed(msgs))

        saved = 0
        for item in msgs:
            parsed = self._parse_history_message(item)
            if not parsed:
                continue
            # 去重完全交给 add_history_message（按 chat_id + timestamp + content 判重）。
            # 这里原来有个「timestamp >= 最老消息就跳过」的预过滤，本意是省一次查询，
            # 结果把断线期间的新消息全扔了：实时推送收不到 → 靠重连补拉 → 补拉又被
            # 这个条件挡掉，网页端就永远缺这一段（实测 20:28 的「你好」就是这么丢的）。
            if self.context_manager.add_history_message(
                cid,
                parsed["user_id"],
                parsed["item_id"],
                parsed["role"],
                parsed["content"],
                parsed["timestamp"],
            ):
                saved += 1

        logger.info(f"会话 {cid} 拉回 {len(msgs)} 条历史，新增 {saved} 条")

    def _parse_history_message(self, item):
        """把一条 IM 历史消息解析成落库用的结构，解析不了返回 None。"""
        try:
            msg = (item or {}).get("message") or {}
            ext = msg.get("extension") or {}

            content = (ext.get("reminderContent") or "").strip()
            if not content:
                return None

            sender = str(ext.get("senderUserId") or "")
            if not sender:
                sender = str((msg.get("sender") or {}).get("uid") or "").split("@")[0]

            role = "assistant" if sender and sender == str(self.myid) else "user"

            created = msg.get("createAt")
            if created:
                timestamp = datetime.fromtimestamp(int(created) / 1000).isoformat()
            else:
                timestamp = datetime.now().isoformat()

            item_id = "unknown"
            url = ext.get("reminderUrl") or ""
            if "itemId=" in url:
                candidate = url.split("itemId=")[1].split("&")[0]
                if candidate:
                    item_id = candidate

            return {
                "user_id": sender or (str(self.myid) if role == "assistant" else "unknown"),
                "item_id": item_id,
                "role": role,
                "content": content,
                "timestamp": timestamp,
            }
        except Exception as e:  # noqa: BLE001
            logger.debug(f"解析历史消息失败: {e}")
            return None

    async def _restart_process(self):
        """重启 bot 进程：容器内退出交给 restart 策略，本地则原地 execv 重启。"""
        logger.info("日志已落盘，开始重启进程")

        if _in_docker():
            # 注意：容器里的本进程就是 PID 1，Linux 对 PID 1 的默认信号处置是「忽略」，
            # 因此 os.kill(SIGTERM) 不会让它退出（早期实现踩过这个坑：命令 ack 成 done，
            # 但容器 StartCount 不变、配置从未生效）。这里直接退出进程，
            # 由 compose 的 `restart: always` 拉起新实例——该策略对任何退出码都会重启。
            logger.info("容器环境：退出当前进程，由 restart: always 拉起新实例")
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception:  # noqa: BLE001
                pass
            os._exit(0)

        # 本地运行：用同一个解释器重新执行入口脚本，配置由 .env 重新加载
        try:
            python = sys.executable
            argv = [python, os.path.abspath(sys.argv[0])] + sys.argv[1:]
            logger.info(f"本地就地重启: {' '.join(argv)}")
            sys.stdout.flush()
            sys.stderr.flush()
            os.execv(python, argv)
        except Exception as e:
            logger.error(f"就地重启失败，进程退出: {e}")
            os._exit(0)

    async def send_msg(self, ws, cid, toid, text):
        text = {
            "contentType": 1,
            "text": {
                "text": text
            }
        }
        text_base64 = str(base64.b64encode(json.dumps(text).encode('utf-8')), 'utf-8')
        msg = {
            "lwp": "/r/MessageSend/sendByReceiverScope",
            "headers": {
                "mid": generate_mid()
            },
            "body": [
                {
                    "uuid": generate_uuid(),
                    "cid": f"{cid}@goofish",
                    "conversationType": 1,
                    "content": {
                        "contentType": 101,
                        "custom": {
                            "type": 1,
                            "data": text_base64
                        }
                    },
                    "redPointPolicy": 0,
                    "extension": {
                        "extJson": "{}"
                    },
                    "ctx": {
                        "appVersion": "1.0",
                        "platform": "web"
                    },
                    "mtags": {},
                    "msgReadStatusSetting": 1
                },
                {
                    "actualReceivers": [
                        f"{toid}@goofish",
                        f"{self.myid}@goofish"
                    ]
                }
            ]
        }
        await self._safe_send(ws, json.dumps(msg), timeout=15, label="发送消息")

    async def init(self, ws):
        # 如果没有token或者token过期，获取新token
        if not self.current_token or (time.time() - self.last_token_refresh_time) >= self.token_refresh_interval:
            logger.info("获取初始token...")
            await self.refresh_token()
        
        if not self.current_token:
            logger.error("无法获取有效token，初始化失败")
            raise Exception("Token获取失败")
            
        msg = {
            "lwp": "/reg",
            "headers": {
                "cache-header": "app-key token ua wv",
                "app-key": "444e9908a51d1cb236a27862abc769c9",
                "token": self.current_token,
                "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36 DingTalk(2.1.5) OS(Windows/10) Browser(Chrome/133.0.0.0) DingWeb/2.1.5 IMPaaS DingWeb/2.1.5",
                "dt": "j",
                "wv": "im:3,au:3,sy:6",
                "sync": "0,0;0;0;",
                "did": self.device_id,
                "mid": generate_mid()
            }
        }
        await self._safe_send(ws, json.dumps(msg), timeout=15, label="连接注册")
        # 等待一段时间，确保连接注册完成
        await asyncio.sleep(1)
        msg = {"lwp": "/r/SyncStatus/ackDiff", "headers": {"mid": "5701741704675979 0"}, "body": [
            {"pipeline": "sync", "tooLong2Tag": "PNM,1", "channel": "sync", "topic": "sync", "highPts": 0,
             "pts": int(time.time() * 1000) * 1000, "seq": 0, "timestamp": int(time.time() * 1000)}]}
        await self._safe_send(ws, json.dumps(msg), timeout=15, label="同步状态确认")
        logger.info('连接注册完成')

    def is_chat_message(self, message):
        """判断是否为用户聊天消息"""
        try:
            return (
                isinstance(message, dict) 
                and "1" in message 
                and isinstance(message["1"], dict)  # 确保是字典类型
                and "10" in message["1"]
                and isinstance(message["1"]["10"], dict)  # 确保是字典类型
                and "reminderContent" in message["1"]["10"]
            )
        except Exception:
            return False

    def is_sync_package(self, message_data):
        """判断是否为同步包消息"""
        try:
            return (
                isinstance(message_data, dict)
                and "body" in message_data
                and "syncPushPackage" in message_data["body"]
                and "data" in message_data["body"]["syncPushPackage"]
                and len(message_data["body"]["syncPushPackage"]["data"]) > 0
            )
        except Exception:
            return False

    def is_typing_status(self, message):
        """判断是否为用户正在输入状态消息"""
        try:
            return (
                isinstance(message, dict)
                and "1" in message
                and isinstance(message["1"], list)
                and len(message["1"]) > 0
                and isinstance(message["1"][0], dict)
                and "1" in message["1"][0]
                and isinstance(message["1"][0]["1"], str)
                and "@goofish" in message["1"][0]["1"]
            )
        except Exception:
            return False

    def is_system_message(self, message):
        """判断是否为系统消息"""
        try:
            return (
                isinstance(message, dict)
                and "3" in message
                and isinstance(message["3"], dict)
                and "needPush" in message["3"]
                and message["3"]["needPush"] == "false"
            )
        except Exception:
            return False
    
    def is_bracket_system_message(self, message):
        """检查是否为带中括号的系统消息"""
        try:
            if not message or not isinstance(message, str):
                return False
            
            clean_message = message.strip()
            # 检查是否以 [ 开头，以 ] 结尾
            if clean_message.startswith('[') and clean_message.endswith(']'):
                logger.debug(f"检测到系统消息: {clean_message}")
                return True
            return False
        except Exception as e:
            logger.error(f"检查系统消息失败: {e}")
            return False

    def check_toggle_keywords(self, message):
        """检查消息是否包含切换关键词"""
        message_stripped = message.strip()
        return message_stripped in self.toggle_keywords

    def is_manual_mode(self, chat_id):
        """检查特定会话是否处于人工接管模式。

        以 chat_modes 表为真源：web 进程人工发消息后会把会话置为 manual，
        Bot 必须立刻看到。以前只用内存 set，进程重启就丢、web 也读不到。
        """
        if not chat_id:
            return False

        info = self.context_manager.get_chat_mode_info(chat_id)
        if info.get('mode') != 'manual':
            return False

        # 超时自动释放：人工忘了点「恢复自动」时，会话不至于永久不回复
        updated_at = info.get('updated_at')
        if updated_at:
            try:
                last = datetime.fromisoformat(updated_at).timestamp()
                if time.time() - last > self.manual_mode_timeout:
                    logger.info(f"会话 {chat_id} 人工接管超时，自动恢复自动回复")
                    self.exit_manual_mode(chat_id)
                    return False
            except (ValueError, TypeError):
                pass

        return True

    def enter_manual_mode(self, chat_id):
        """进入人工接管模式（落库，跨进程可见）"""
        self.manual_mode_conversations.add(chat_id)
        self.manual_mode_timestamps[chat_id] = time.time()
        self.context_manager.set_chat_mode(chat_id, 'manual')

    def exit_manual_mode(self, chat_id):
        """退出人工接管模式（落库）"""
        self.manual_mode_conversations.discard(chat_id)
        if chat_id in self.manual_mode_timestamps:
            del self.manual_mode_timestamps[chat_id]
        self.context_manager.set_chat_mode(chat_id, 'auto')

    def toggle_manual_mode(self, chat_id):
        """切换人工接管模式"""
        if self.is_manual_mode(chat_id):
            self.exit_manual_mode(chat_id)
            return "auto"
        else:
            self.enter_manual_mode(chat_id)
            return "manual"
    
    def format_price(self, price):
        """
        处理逻辑：标准化价格（分转元）
        """
        try:
            return round(float(price) / 100, 2)
        except (ValueError, TypeError):
            # 遇到 None 或脏数据，默认返回 0
            return 0.0
    
    def build_item_description(self, item_info):
        """构建商品描述"""
        
        # 处理 SKU 列表
        clean_skus = []
        raw_sku_list = item_info.get('skuList', [])
        
        for sku in raw_sku_list:
            # 提取规格文本
            specs = [p['valueText'] for p in sku.get('propertyList', []) if p.get('valueText')]
            spec_text = " ".join(specs) if specs else "默认规格"
            
            clean_skus.append({
                "spec": spec_text,
                "price": self.format_price(sku.get('price', 0)),
                "stock": sku.get('quantity', 0)
            })

        # 获取价格
        valid_prices = [s['price'] for s in clean_skus if s['price'] > 0]
        
        if valid_prices:
            min_price = min(valid_prices)
            max_price = max(valid_prices)
            if min_price == max_price:
                price_display = f"¥{min_price}"
            else:
                price_display = f"¥{min_price} - ¥{max_price}" # 价格区间
        else:
            # 如果没有SKU价格，回退使用商品主价格
            main_price = round(float(item_info.get('soldPrice', 0)), 2)
            price_display = f"¥{main_price}"

        summary = {
            "title": item_info.get('title', ''),
            "desc": item_info.get('desc', ''),
            "price_range": price_display,
            "total_stock": item_info.get('quantity', 0),
            "sku_details": clean_skus
        }

        return json.dumps(summary, ensure_ascii=False)

    async def handle_message(self, message_data, websocket):
        """处理所有类型的消息"""
        try:

            try:
                message = message_data
                ack = {
                    "code": 200,
                    "headers": {
                        "mid": message["headers"]["mid"] if "mid" in message["headers"] else generate_mid(),
                        "sid": message["headers"]["sid"] if "sid" in message["headers"] else '',
                    }
                }
                if 'app-key' in message["headers"]:
                    ack["headers"]["app-key"] = message["headers"]["app-key"]
                if 'ua' in message["headers"]:
                    ack["headers"]["ua"] = message["headers"]["ua"]
                if 'dt' in message["headers"]:
                    ack["headers"]["dt"] = message["headers"]["dt"]
                await self._safe_send(websocket, json.dumps(ack), timeout=10, label="消息ACK")
            except Exception:
                pass

            # 如果不是同步包消息，直接返回
            if not self.is_sync_package(message_data):
                return

            # 获取并解密数据
            sync_data = message_data["body"]["syncPushPackage"]["data"][0]
            
            # 检查是否有必要的字段
            if "data" not in sync_data:
                logger.debug("同步包中无data字段")
                return

            # 解密数据
            try:
                data = sync_data["data"]
                try:
                    data = base64.b64decode(data).decode("utf-8")
                    data = json.loads(data)
                    if self.is_chat_message(data):
                        # 明文推送的聊天消息。以前这里直接 return，
                        # 等于把买家新消息整条吞掉：不落库、不回复、界面也看不到。
                        logger.warning("收到明文推送的聊天消息，按正常流程继续处理")
                        message = data
                    else:
                        logger.debug("无需解密且非聊天消息，忽略")
                        return
                except Exception:
                    decrypted_data = decrypt(data)
                    message = json.loads(decrypted_data)
            except Exception as e:
                logger.error(f"消息解密失败: {e}")
                return

            try:
                # 判断是否为订单消息,需要自行编写付款后的逻辑
                if message['3']['redReminder'] == '等待买家付款':
                    user_id = message['1'].split('@')[0]
                    user_url = f'https://www.goofish.com/personal?userId={user_id}'
                    logger.info(f'等待买家 {user_url} 付款')
                    return
                elif message['3']['redReminder'] == '交易关闭':
                    user_id = message['1'].split('@')[0]
                    user_url = f'https://www.goofish.com/personal?userId={user_id}'
                    logger.info(f'买家 {user_url} 交易关闭')
                    return
                elif message['3']['redReminder'] == '等待卖家发货':
                    user_id = message['1'].split('@')[0]
                    user_url = f'https://www.goofish.com/personal?userId={user_id}'
                    logger.info(f'交易成功 {user_url} 等待卖家发货')
                    return

            except:
                pass

            # 判断消息类型
            if self.is_typing_status(message):
                logger.debug("用户正在输入")
                return
            elif not self.is_chat_message(message):
                logger.debug("其他非聊天消息")
                logger.debug(f"原始消息: {message}")
                return

            # 处理聊天消息
            create_time = int(message["1"]["5"])
            send_user_name = message["1"]["10"]["reminderTitle"]
            send_user_id = message["1"]["10"]["senderUserId"]
            send_message = message["1"]["10"]["reminderContent"]

            # 昵称先从消息体拿（零成本，且 reminderTitle 就是对方昵称）
            if send_user_id and send_user_id != self.myid:
                self.context_manager.upsert_contact(send_user_id, nickname=send_user_name)

            # 时效性验证（过滤5分钟前消息）
            if (time.time() * 1000 - create_time) > self.message_expire_time:
                logger.debug("过期消息丢弃")
                return
                
            # 获取商品ID和会话ID
            url_info = message["1"]["10"]["reminderUrl"]
            item_id = url_info.split("itemId=")[1].split("&")[0] if "itemId=" in url_info else None
            chat_id = message["1"]["2"].split('@')[0]

            # 头像在消息体里没有，得单独查（带 TTL，避免每条消息都打接口）
            if send_user_id and send_user_id != self.myid and chat_id:
                await self._refresh_contact(send_user_id, chat_id)
            
            if not item_id:
                logger.warning("无法获取商品ID")
                return

            # 检查是否为卖家（自己）发送的控制命令
            if send_user_id == self.myid:
                logger.debug("检测到卖家消息，检查是否为控制命令")
                
                # 检查切换命令
                if self.check_toggle_keywords(send_message):
                    mode = self.toggle_manual_mode(chat_id)
                    if mode == "manual":
                        logger.info(f"🔴 已接管会话 {chat_id} (商品: {item_id})")
                    else:
                        logger.info(f"🟢 已恢复会话 {chat_id} 的自动回复 (商品: {item_id})")
                    return
                
                # 记录卖家人工回复
                self.context_manager.add_message_by_chat(chat_id, self.myid, item_id, "assistant", send_message)
                logger.info(f"卖家人工回复 (会话: {chat_id}, 商品: {item_id}): {send_message}")
                return
            
            logger.info(f"用户: {send_user_name} (ID: {send_user_id}), 商品: {item_id}, 会话: {chat_id}, 消息: {send_message}")

            # 买家消息先落库。后面每个分支（人工接管 / 系统消息 / 商品信息拉取失败 /
            # 无需回复）都可能提前 return，等到生成回复之后再存就晚了 ——
            # 之前「你好」那条就是这么丢的：商品接口被风控，整条消息没进库，
            # 网页端自然什么都看不到。
            # 时间戳用 IM 的 createAt，和历史同步保持同一基准，否则同一条消息会重复。
            try:
                msg_ts = datetime.fromtimestamp(create_time / 1000).isoformat()
            except (ValueError, OSError, OverflowError):
                msg_ts = None
            self.context_manager.add_message_by_chat(
                chat_id, send_user_id, item_id, "user", send_message, timestamp=msg_ts
            )

            # 如果当前会话处于人工接管模式，不进行自动回复
            if self.is_manual_mode(chat_id):
                logger.info(f"🔴 会话 {chat_id} 处于人工接管模式，跳过自动回复")
                return
            # 检查是否为带中括号的系统消息
            if self.is_bracket_system_message(send_message):
                logger.info(f"检测到系统消息：'{send_message}'，跳过自动回复")
                return
            if self.is_system_message(message):
                logger.debug("系统消息，跳过处理")
                return
            # 有真实买家消息进来 → 进入 Cookie 静默期。
            # 正在聊天时刷新 Cookie 容易触发风控，宁可等会话冷下来再动。
            self.login_guard.mark_message()

            # 从数据库中获取商品信息，如果不存在则从API获取并保存
            item_info = self.context_manager.get_item_info(item_id)
            if not item_info:
                logger.info(f"从API获取商品信息: {item_id}")
                # 同步 requests 调用，扔线程池，别卡住收包和心跳
                api_result = await asyncio.to_thread(self.xianyu.get_item_info, item_id)
                if isinstance(api_result, dict) and 'data' in api_result and 'itemDO' in api_result['data']:
                    item_info = api_result['data']['itemDO']
                    # 保存商品信息到数据库
                    self.context_manager.save_item_info(item_id, item_info)
                else:
                    # 商品信息只是上下文锦上添花，拿不到也要继续回复。
                    # 这里以前是 return，风控期间等于把整个客服打死。
                    logger.warning(f"获取商品信息失败，降级为无商品描述继续回复: {api_result}")
                    item_info = None
            else:
                logger.info(f"从数据库获取商品信息: {item_id}")

            if item_info:
                item_description = f"当前商品的信息如下：{self.build_item_description(item_info)}"
            else:
                item_description = (
                    "（商品详情暂时获取不到，请只根据买家的提问正常回复，"
                    "不要编造价格、库存、参数等信息）"
                )
            
            # 获取完整的对话上下文
            context = self.context_manager.get_context_by_chat(chat_id)
            # 生成回复
            # generate_reply 内部是同步的 OpenAI 调用，直接 await 不了；
            # 不扔线程池的话，模型接口一慢整个事件循环就停（心跳、收包全停）。
            # 意图随返回值一起拿，不再读实例字段 —— 并发回复时会被别的会话覆盖。
            async with self._reply_sem:
                bot_reply, intent = await asyncio.to_thread(
                    bot.generate_reply_with_intent,
                    send_message,
                    item_description,
                    context=context,
                    item_id=item_id,
                )
            
            # 检查是否需要回复
            # 空串也要拦住：归一化之后模型偶尔会给出只有符号/空白的回复，
            # 直接发出去买家会收到一个空气泡。
            if not bot_reply or bot_reply == "-":
                logger.info(f"[无需回复] 用户 {send_user_name} 的消息被识别为无需回复类型")
                return

            # 买家消息在进函数时就已经落库了，这里不要再存一次（会重复）

            # 检查是否为价格意图，如果是则增加议价次数
            if intent == "price":
                self.context_manager.increment_bargain_count_by_chat(chat_id)
                bargain_count = self.context_manager.get_bargain_count_by_chat(chat_id)
                logger.info(f"用户 {send_user_name} 对商品 {item_id} 的议价次数: {bargain_count}")
            
            # 添加机器人回复到上下文
            self.context_manager.add_message_by_chat(chat_id, self.myid, item_id, "assistant", bot_reply, intent=intent)
            
            logger.info(f"机器人回复: {bot_reply}")
            
            # 模拟人工输入延迟
            if self.simulate_human_typing:
                # 基础延迟 0-1秒 + 每字 0.1-0.3秒
                base_delay = random.uniform(0, 1)
                typing_delay = len(bot_reply) * random.uniform(0.1, 0.3)
                total_delay = base_delay + typing_delay
                # 设置最大延迟上限，防止过长回复等待太久
                total_delay = min(total_delay, 10.0)
                
                logger.info(f"模拟人工输入，延迟发送 {total_delay:.2f} 秒...")
                await asyncio.sleep(total_delay)
                
            await self.send_msg(websocket, chat_id, send_user_id, bot_reply)
            
        except Exception as e:
            logger.error(f"处理消息时发生错误: {str(e)}")
            logger.debug(f"原始消息: {message_data}")

    async def send_heartbeat(self, ws):
        """发送心跳包并等待响应"""
        try:
            heartbeat_mid = generate_mid()
            heartbeat_msg = {
                "lwp": "/!",
                "headers": {
                    "mid": heartbeat_mid
                }
            }
            await asyncio.wait_for(
                ws.send(json.dumps(heartbeat_msg)), timeout=max(self.heartbeat_timeout, 5)
            )
            self.last_heartbeat_time = time.time()
            logger.debug("心跳包已发送")
            return heartbeat_mid
        except asyncio.TimeoutError:
            logger.warning("发送心跳包超时（连接可能已半死）")
            raise
        except Exception as e:
            logger.error(f"发送心跳包失败: {e}")
            raise

    async def _safe_send(self, ws, payload, timeout=10, label="发送"):
        """带超时的发送。

        连接半死时对端不 ACK，TCP 发送缓冲会满，裸 ``await ws.send`` 会无限挂起，
        把心跳和收包一起拖死（实测卡过 15 分钟）。所有出站帧都走这里。
        """
        try:
            await asyncio.wait_for(ws.send(payload), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(f"{label} 超时（{timeout}s），连接可能已半死，主动断开")
            await self._abort_connection()
            raise

    async def _abort_connection(self):
        """直接掐断当前连接，让 main() 的收包循环立刻退出并重连。

        不走 ws.close()：对端半死时 close() 可能「成功」返回但连接实际没断，
        主收包循环会一直挂到服务端自己超时 —— 实测 21:38:05 判定失效后，
        直到 21:53:11 才真正断开，中间 15 分钟消息全丢。
        """
        ws = self.ws
        if ws is None:
            return

        transport = getattr(ws, "transport", None)
        if transport is not None:
            try:
                transport.abort()
                logger.info("已强制断开底层连接（transport.abort）")
                return
            except Exception as e:  # noqa: BLE001
                logger.debug(f"abort transport 失败（忽略）: {e}")

        # 拿不到 transport 才退回优雅关闭
        try:
            await asyncio.wait_for(ws.close(), timeout=3)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"优雅关闭连接失败（忽略）: {e}")

    # ------------------------------------------------------------------
    # 消息派发：同会话串行、跨会话并行
    # ------------------------------------------------------------------
    def _spawn_reply_task(self, message_data, websocket):
        """把一条消息派发成独立任务，不让慢回复堵住收包循环。"""
        task = asyncio.create_task(self._dispatch_message(message_data, websocket))
        self._reply_tasks.add(task)
        task.add_done_callback(self._on_reply_done)

    def _on_reply_done(self, task):
        self._reply_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc:
            logger.error(f"回复任务异常: {type(exc).__name__}: {exc}")

    async def _dispatch_message(self, message_data, websocket):
        """按会话加锁后处理消息。

        同一买家的消息必须按顺序处理（否则议价轮次、上下文都会乱），
        不同买家之间互不等待 —— 这是「不排队」和「不乱序」的折中。
        """
        chat_id = ""
        try:
            chat_id = str((message_data.get("1") or {}).get("2", "")).split("@")[0]
        except Exception:  # noqa: BLE001 - 解析不出就用空 key，不影响处理
            chat_id = ""

        entry = self._chat_locks.get(chat_id)
        if entry is None:
            entry = [asyncio.Lock(), 0]
            self._chat_locks[chat_id] = entry
        entry[1] += 1

        self._inflight += 1
        try:
            async with entry[0]:
                await self.handle_message(message_data, websocket)
        finally:
            self._inflight -= 1
            entry[1] -= 1
            # 没有排队等待者就回收，避免 chat_id 无限堆积
            if entry[1] == 0 and not entry[0].locked():
                self._chat_locks.pop(chat_id, None)

    async def heartbeat_loop(self, ws):
        """心跳维护循环。

        判活看的是「多久没收到任何数据」，不是「心跳有没有被响应」。

        实测闲鱼服务端会**选择性不响应应用层心跳**（`{"lwp": "/!"}`），但推送照常来：
        21:53:18 建连后心跳有响应，21:53:48 那次就没响应了，而同一时间段内
        22:39:34 还正常收到了已读回执推送。只盯心跳会把活连接误判成死的，
        一断一重连、每次重连又打 11 个接口，反而把自己推进服务端限流。
        """
        while True:
            try:
                current_time = time.time()

                # 检查是否需要发送心跳
                if current_time - self.last_heartbeat_time >= self.heartbeat_interval:
                    await self.send_heartbeat(ws)

                idle = current_time - self.last_activity
                # 有回复任务在跑时连接其实是活的，只是暂时没有新帧进来：
                # 这时按 90 秒掐断，正在生成的那条回复就永远发不出去了。
                # 所以放宽到 _inflight_grace（默认 600s）—— 但不能无限容忍，
                # 回复线程卡死时仍要靠这条兜底重连。
                limit = self.heartbeat_idle_timeout
                if self._inflight > 0:
                    limit = max(limit, self._inflight_grace)
                if idle > limit:
                    logger.warning(
                        f"连接空闲 {idle:.0f}s 未收到任何数据（心跳/推送/RPC 响应），"
                        f"判定失效，主动重连（处理中回复 {self._inflight} 条）"
                    )
                    await self._abort_connection()
                    break

                await asyncio.sleep(1)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"心跳循环出错: {e}")
                await self._abort_connection()
                break

    async def handle_heartbeat_response(self, message_data):
        """处理心跳响应"""
        try:
            if (
                isinstance(message_data, dict)
                and "headers" in message_data
                and "mid" in message_data["headers"]
                and "code" in message_data
                and message_data["code"] == 200
            ):
                self.last_heartbeat_response = time.time()
                logger.debug("收到心跳响应")
                return True
        except Exception as e:
            logger.error(f"处理心跳响应出错: {e}")
        return False

    async def main(self):
        while True:
            try:
                # 重置连接重启标志
                self.connection_restart_flag = False

                # 建连前重新加载 Cookie：.env 可能已被接口续期或网页「配置管理」改过。
                # 改造前这里直接用启动快照 self.cookies_str，续期后重连仍带旧凭证，
                # 表现为「日志说续期成功，账号照样掉线」。
                latest_cookies = self.login_guard.current_cookies()
                if latest_cookies and latest_cookies != self.cookies_str:
                    logger.info("建连前检测到 Cookie 变更，使用最新 Cookie 建立连接")
                    self.cookies_str = latest_cookies
                    self.cookies = trans_cookies(latest_cookies)
                    self.login_guard.reload_cookies(latest_cookies)

                headers = {
                    "Cookie": self.cookies_str,
                    "Host": "wss-goofish.dingtalk.com",
                    "Connection": "Upgrade",
                    "Pragma": "no-cache",
                    "Cache-Control": "no-cache",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
                    "Origin": "https://www.goofish.com",
                    "Accept-Encoding": "gzip, deflate, br, zstd",
                    "Accept-Language": "zh-CN,zh;q=0.9",
                }

                async with websockets.connect(self.base_url, extra_headers=headers) as websocket:
                    self.ws = websocket
                    await self.init(websocket)

                    # 连上了就说明凭证可用，退避计数归零
                    if self._reconnect_delay != 5:
                        logger.info("连接已恢复，重连退避重置为 5 秒")
                        self._reconnect_delay = 5

                    # 初始化心跳时间
                    self.last_heartbeat_time = time.time()
                    self.last_heartbeat_response = time.time()
                    self.last_activity = time.time()
                    
                    # 启动心跳任务
                    self.heartbeat_task = asyncio.create_task(self.heartbeat_loop(websocket))
                    
                    # 启动token刷新任务
                    self.token_refresh_task = asyncio.create_task(self.token_refresh_loop())

                    # 启动控制命令轮询任务
                    self.control_task = asyncio.create_task(self.control_loop())

                    # 连上后同步一次历史（会话列表 + 最近消息），
                    # 让网页端能看到 bot 上线之前就在平台上的对话
                    self.sync_task = asyncio.create_task(self.sync_history())

                    while True:
                        try:
                            # 收包也要有超时：心跳协程的 abort 万一失效（比如拿不到
                            # transport），这里还有一道兜底，不会一直挂到服务端超时。
                            # 有回复在跑时放宽同样的额度，否则慢回复会被这里先掐断。
                            recv_timeout = self.heartbeat_idle_timeout + 30
                            if self._inflight > 0:
                                recv_timeout = max(recv_timeout, self._inflight_grace)
                            message = await asyncio.wait_for(
                                websocket.recv(),
                                timeout=recv_timeout,
                            )
                        except asyncio.TimeoutError:
                            logger.warning("收包超时，连接已失效，主动重连")
                            await self._abort_connection()
                            break

                        # 收到任何一帧（心跳响应 / 推送 / RPC 响应）都算连接活着
                        self.last_activity = time.time()

                        try:
                            # 检查是否需要重启连接
                            if self.connection_restart_flag:
                                logger.info("检测到连接重启标志，准备重新建立连接...")
                                break
                                
                            message_data = json.loads(message)

                            # 发送通用ACK响应（先回，避免服务端重发）
                            if "headers" in message_data and "mid" in message_data["headers"]:
                                ack = {
                                    "code": 200,
                                    "headers": {
                                        "mid": message_data["headers"]["mid"],
                                        "sid": message_data["headers"].get("sid", "")
                                    }
                                }
                                # 复制其他可能的header字段
                                for key in ["app-key", "ua", "dt"]:
                                    if key in message_data["headers"]:
                                        ack["headers"][key] = message_data["headers"][key]
                                await self._safe_send(websocket, json.dumps(ack), timeout=10, label="收包ACK")

                            # 主动请求的响应必须优先认领：
                            # 它同样带 code=200 + headers.mid，会被
                            # handle_heartbeat_response 当成心跳包吃掉，
                            # 那样 RPC 就永远等不到结果（表现为 15 秒超时）。
                            if self._resolve_pending(message_data):
                                continue

                            # 处理心跳响应
                            if await self.handle_heartbeat_response(message_data):
                                continue

                            # 处理其他消息：派发成任务，别让慢回复堵住收包循环
                            self._spawn_reply_task(message_data, websocket)
                                
                        except json.JSONDecodeError:
                            logger.error("消息解析失败")
                        except Exception as e:
                            logger.error(f"处理消息时发生错误: {str(e)}")
                            logger.debug(f"原始消息: {message}")

            except websockets.exceptions.ConnectionClosed as e:
                # 带上 code：1006=异常断开（网络层），1000/1001=对端正常关闭，
                # 之前只有一句「已关闭」，根本看不出是谁先动的手。
                logger.warning(f"WebSocket连接已关闭: code={e.code} reason={e.reason!r}")
                
            except Exception as e:
                logger.error(f"连接发生错误: {e}")
                
            finally:
                # 清理任务
                if self.heartbeat_task:
                    self.heartbeat_task.cancel()
                    try:
                        await self.heartbeat_task
                    except asyncio.CancelledError:
                        pass
                        
                if self.token_refresh_task:
                    self.token_refresh_task.cancel()
                    try:
                        await self.token_refresh_task
                    except asyncio.CancelledError:
                        pass

                if getattr(self, "control_task", None):
                    self.control_task.cancel()
                    try:
                        await self.control_task
                    except asyncio.CancelledError:
                        pass

                # 历史同步任务也要收掉：卡在 ws.send 上的那个协程如果不取消，
                # 重连后会再起一个，两个协程抢同一份 _pending / _synced_at。
                if getattr(self, "sync_task", None):
                    self.sync_task.cancel()
                    try:
                        await self.sync_task
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        pass

                # 旧连接已不可用，必须清掉，否则 _request 会往死连接上写
                self.ws = None

                # 如果是主动重启，立即重连；否则按指数退避等待
                if self.connection_restart_flag:
                    logger.info("主动重启连接，立即重连...")
                    self._reconnect_delay = 5
                elif _SHUTTING_DOWN["flag"]:
                    logger.info("进程正在退出，不再重连")
                else:
                    delay = self._reconnect_delay
                    logger.info(f"等待 {delay} 秒后重连...（连续失败会逐步延长，最长 {self._RECONNECT_DELAY_MAX} 秒）")
                    await asyncio.sleep(delay)
                    self._reconnect_delay = min(delay * 2, self._RECONNECT_DELAY_MAX)



def check_and_complete_env():
    """检查并补全关键环境变量"""
    # 定义关键变量及其默认无效值（占位符）
    critical_vars = {
        "API_KEY": "默认使用通义千问,apikey通过百炼模型平台获取",
        "COOKIES_STR": "your_cookies_here"
    }
    
    env_path = resolve_env_path()
    updated = False
    
    for key, placeholder in critical_vars.items():
        curr_val = os.getenv(key)
        
        # 如果变量未设置，或者值等于占位符
        if not curr_val or curr_val == placeholder:
            # 非交互环境（后台运行/容器/被 web 重启）无法 input，直接报错退出
            if not sys.stdin.isatty():
                logger.error(
                    f"配置项 [{key}] 未设置或仍为占位符，且当前为非交互环境无法输入。"
                    f"请先在网页「配置管理」或 .env 中填好再启动。"
                )
                raise SystemExit(1)
            logger.warning(f"配置项 [{key}] 未设置或为默认值，请输入")
            while True:
                val = input(f"请输入 {key}: ").strip()
                if val:
                    # 更新当前环境
                    os.environ[key] = val
                    
                    # 尝试持久化到 .env
                    try:
                        ensure_env_file(env_path)
                        set_key(env_path, key, val)
                        updated = True
                    except Exception as e:
                        logger.warning(f"无法自动写入.env文件，请手动保存: {e}")
                    break
                else:
                    print(f"{key} 不能为空，请重新输入")
    
    if updated:
        logger.info("新的配置已保存/更新至 .env 文件中")


if __name__ == '__main__':
    # 加载环境变量（.env 缺失或被 Docker 建成目录时先修好）
    env_path = ensure_env_file()
    load_dotenv(env_path)
    example_path = os.path.join(os.path.dirname(env_path), ".env.example")
    if os.path.exists(example_path):
        load_dotenv(example_path)  # 不会覆盖已存在的变量

    # 统一日志：控制台 + 文件（网页「运行日志」页面读取该文件）
    log_path = setup_logging("bot")
    logger.info(f"日志级别设置为: {os.getenv('LOG_LEVEL', 'INFO').upper()}")
    logger.info(f"日志文件: {log_path}")

    # 注册信号处理（容器内本进程是 PID 1，不注册 handler 会收不到 docker stop）
    _install_signal_handlers()

    # 交互式检查并补全配置
    check_and_complete_env()
    logger.info("配置检查通过")

    cookies_str = os.getenv("COOKIES_STR")
    bot = XianyuReplyBot()
    xianyuLive = XianyuLive(cookies_str)
    logger.info("初始化完成，开始连接闲鱼 IM ...")
    # 常驻进程
    try:
        asyncio.run(xianyuLive.main())
    except (KeyboardInterrupt, SystemExit):
        logger.warning("bot 进程已退出")
