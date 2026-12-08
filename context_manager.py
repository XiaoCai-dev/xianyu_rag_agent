import sqlite3
import os
import json
from datetime import datetime
from loguru import logger


class ChatContextManager:
    """
    聊天上下文管理器
    
    负责存储和检索用户与商品之间的对话历史，使用SQLite数据库进行持久化存储。
    支持按会话ID检索对话历史，以及议价次数统计。
    """
    
    def __init__(self, max_history=100, db_path=None):
        """
        初始化聊天上下文管理器

        Args:
            max_history: 每个对话保留的最大消息数
            db_path: SQLite数据库文件路径（默认读 CHAT_DB_PATH 环境变量，兜底 data/chat_history.db）
        """
        if db_path is None:
            db_path = os.getenv("CHAT_DB_PATH", "data/chat_history.db")
        self.max_history = max_history
        self.db_path = db_path
        self._init_db()
        
    def _init_db(self):
        """初始化数据库表结构"""
        # 确保数据库目录存在
        db_dir = os.path.dirname(self.db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)
            
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        # 创建消息表
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            item_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            chat_id TEXT
        )
        ''')
        
        # 检查是否需要添加chat_id字段（兼容旧数据库）
        cursor.execute("PRAGMA table_info(messages)")
        columns = [column[1] for column in cursor.fetchall()]
        if 'chat_id' not in columns:
            cursor.execute('ALTER TABLE messages ADD COLUMN chat_id TEXT')
            logger.info("已为messages表添加chat_id字段")
        if 'intent' not in columns:
            cursor.execute('ALTER TABLE messages ADD COLUMN intent TEXT')
            logger.info("已为messages表添加intent字段")

        # 创建索引以加速查询
        cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_user_item ON messages (user_id, item_id)
        ''')
        
        cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_chat_id ON messages (chat_id)
        ''')
        
        cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_timestamp ON messages (timestamp)
        ''')
        
        # 创建基于会话ID的议价次数表
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS chat_bargain_counts (
            chat_id TEXT PRIMARY KEY,
            count INTEGER DEFAULT 0,
            last_updated DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        ''')
        
        # 创建商品信息表
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS items (
            item_id TEXT PRIMARY KEY,
            data TEXT NOT NULL,
            price REAL,
            description TEXT,
            last_updated DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        ''')

        # RAG 知识库文档元数据表
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS rag_documents (
            doc_id TEXT PRIMARY KEY,
            title TEXT,
            scope TEXT NOT NULL DEFAULT 'shop',
            item_id TEXT,
            source TEXT NOT NULL DEFAULT 'manual_upload',
            chunk_count INTEGER DEFAULT 0,
            status TEXT DEFAULT 'active',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        ''')
        cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_rag_scope ON rag_documents (scope)
        ''')
        cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_rag_item ON rag_documents (item_id)
        ''')

        # 进程间控制命令队列（可视化平台 -> 主进程）
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS control_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            command TEXT NOT NULL,
            payload TEXT,
            status TEXT DEFAULT 'pending',
            result TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            executed_at DATETIME
        )
        ''')
        cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_control_status ON control_queue (status)
        ''')

        # 买家身份档案：昵称与头像由 IM 消息里的 reminderTitle / 用户信息接口填充。
        # 单独成表而不是塞进 messages，避免同一个人每条消息重复存一份。
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS contacts (
            user_id TEXT PRIMARY KEY,
            nickname TEXT,
            avatar_url TEXT,
            last_seen DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        ''')

        # 会话模式：auto（Bot 自动回复）/ manual（人工接管）。
        # 以前只存在 XianyuLive.manual_mode_conversations 内存 set 里，
        # 进程重启就丢，web 进程也读不到。落库后两个进程共享同一份状态。
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS chat_modes (
            chat_id TEXT PRIMARY KEY,
            mode TEXT NOT NULL DEFAULT 'auto',
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        ''')

        conn.commit()
        conn.close()
        logger.info(f"聊天历史数据库初始化完成: {self.db_path}")
        

            
    def save_item_info(self, item_id, item_data):
        """
        保存商品信息到数据库
        
        Args:
            item_id: 商品ID
            item_data: 商品信息字典
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        try:
            # 从商品数据中提取有用信息
            price = float(item_data.get('soldPrice', 0))
            description = item_data.get('desc', '')
            
            # 将整个商品数据转换为JSON字符串
            data_json = json.dumps(item_data, ensure_ascii=False)
            
            cursor.execute(
                """
                INSERT INTO items (item_id, data, price, description, last_updated) 
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(item_id) 
                DO UPDATE SET data = ?, price = ?, description = ?, last_updated = ?
                """,
                (
                    item_id, data_json, price, description, datetime.now().isoformat(),
                    data_json, price, description, datetime.now().isoformat()
                )
            )
            
            conn.commit()
            logger.debug(f"商品信息已保存: {item_id}")
        except Exception as e:
            logger.error(f"保存商品信息时出错: {e}")
            conn.rollback()
        finally:
            conn.close()
    
    def get_item_info(self, item_id):
        """
        从数据库获取商品信息
        
        Args:
            item_id: 商品ID
            
        Returns:
            dict: 商品信息字典，如果不存在返回None
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        try:
            cursor.execute(
                "SELECT data FROM items WHERE item_id = ?",
                (item_id,)
            )
            
            result = cursor.fetchone()
            if result:
                return json.loads(result[0])
            return None
        except Exception as e:
            logger.error(f"获取商品信息时出错: {e}")
            return None
        finally:
            conn.close()

    def add_message_by_chat(self, chat_id, user_id, item_id, role, content, intent=None, timestamp=None):
        """
        基于会话ID添加新消息到对话历史
        
        Args:
            chat_id: 会话ID
            user_id: 用户ID (用户消息存真实user_id，助手消息存卖家ID)
            item_id: 商品ID
            role: 消息角色 (user/assistant)
            content: 消息内容
            intent: 意图标签(仅assistant消息记录，用于仪表盘统计)
            timestamp: 消息发生时间（ISO 字符串）。不传则用当前时间。
                实时消息要传 IM 给的 createAt，否则和从历史同步回来的同一条消息
                时间基准不一致，去重会失效。
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        try:
            msg_ts = timestamp or datetime.now().isoformat()
            # 同一条消息可能既走实时推送、又被重连后的历史补拉捞到。
            # 补拉那边（add_history_message）有精确去重，这里也加一道，
            # 否则「先补拉、后收到推送」会把同一条消息插两遍。
            cursor.execute(
                "SELECT 1 FROM messages WHERE chat_id=? AND timestamp=? AND content=? LIMIT 1",
                (str(chat_id), msg_ts, content),
            )
            if cursor.fetchone():
                return
            # 同上：容忍几十毫秒的时间戳漂移（本地 now() vs IM createAt）
            cursor.execute(
                "SELECT 1 FROM messages WHERE chat_id=? AND role=? AND content=? "
                "AND timestamp IS NOT NULL AND ? IS NOT NULL "
                "AND ABS(strftime('%s', timestamp) - strftime('%s', ?)) <= 10 LIMIT 1",
                (str(chat_id), role, content, msg_ts, msg_ts),
            )
            if cursor.fetchone():
                return

            # 插入新消息，使用chat_id作为额外标识
            cursor.execute(
                "INSERT INTO messages (user_id, item_id, role, content, timestamp, chat_id, intent) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    user_id,
                    item_id,
                    role,
                    content,
                    msg_ts,
                    chat_id,
                    intent,
                )
            )
            
            # 检查是否需要清理旧消息（基于chat_id）
            cursor.execute(
                """
                SELECT id FROM messages 
                WHERE chat_id = ? 
                ORDER BY timestamp DESC 
                LIMIT ?, 1
                """, 
                (chat_id, self.max_history)
            )
            
            oldest_to_keep = cursor.fetchone()
            if oldest_to_keep:
                cursor.execute(
                    "DELETE FROM messages WHERE chat_id = ? AND id < ?",
                    (chat_id, oldest_to_keep[0])
                )
            
            conn.commit()
        except Exception as e:
            logger.error(f"添加消息到数据库时出错: {e}")
            conn.rollback()
        finally:
            conn.close()

    def get_context_by_chat(self, chat_id):
        """
        基于会话ID获取对话历史
        
        Args:
            chat_id: 会话ID
            
        Returns:
            list: 包含对话历史的列表
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        try:
            cursor.execute(
                """
                SELECT role, content FROM messages 
                WHERE chat_id = ? 
                ORDER BY timestamp ASC
                LIMIT ?
                """, 
                (chat_id, self.max_history)
            )
            
            messages = [{"role": role, "content": content} for role, content in cursor.fetchall()]
            
            # 获取议价次数并添加到上下文中
            bargain_count = self.get_bargain_count_by_chat(chat_id)
            if bargain_count > 0:
                messages.append({
                    "role": "system", 
                    "content": f"议价次数: {bargain_count}"
                })
            
        except Exception as e:
            logger.error(f"获取对话历史时出错: {e}")
            messages = []
        finally:
            conn.close()
        
        return messages

    def increment_bargain_count_by_chat(self, chat_id):
        """
        基于会话ID增加议价次数
        
        Args:
            chat_id: 会话ID
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        try:
            # 使用UPSERT语法直接基于chat_id增加议价次数
            cursor.execute(
                """
                INSERT INTO chat_bargain_counts (chat_id, count, last_updated)
                VALUES (?, 1, ?)
                ON CONFLICT(chat_id) 
                DO UPDATE SET count = count + 1, last_updated = ?
                """,
                (chat_id, datetime.now().isoformat(), datetime.now().isoformat())
            )
            
            conn.commit()
            logger.debug(f"会话 {chat_id} 议价次数已增加")
        except Exception as e:
            logger.error(f"增加议价次数时出错: {e}")
            conn.rollback()
        finally:
            conn.close()

    def get_bargain_count_by_chat(self, chat_id):
        """
        基于会话ID获取议价次数
        
        Args:
            chat_id: 会话ID
            
        Returns:
            int: 议价次数
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        try:
            cursor.execute(
                "SELECT count FROM chat_bargain_counts WHERE chat_id = ?",
                (chat_id,)
            )

            result = cursor.fetchone()
            return result[0] if result else 0
        except Exception as e:
            logger.error(f"获取议价次数时出错: {e}")
            return 0
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # RAG 知识库文档元数据 CRUD
    # ------------------------------------------------------------------
    def add_rag_document(self, title, scope, item_id, source, chunk_count):
        """登记一条 RAG 文档记录，返回 doc_id。"""
        import uuid
        doc_id = uuid.uuid4().hex
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        try:
            cursor.execute(
                """INSERT INTO rag_documents (doc_id, title, scope, item_id, source, chunk_count, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'active', ?)""",
                (doc_id, title, scope, item_id, source, chunk_count, datetime.now().isoformat()),
            )
            conn.commit()
            logger.debug(f"RAG 文档登记: doc_id={doc_id}, title={title}, chunks={chunk_count}")
            return doc_id
        except Exception as e:
            logger.error(f"登记 RAG 文档时出错: {e}")
            conn.rollback()
            return doc_id
        finally:
            conn.close()

    def list_rag_documents(self, scope=None, item_id=None):
        """列出 RAG 文档记录，可按 scope/item_id 过滤。"""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        try:
            sql = "SELECT * FROM rag_documents WHERE status='active'"
            params = []
            if scope:
                sql += " AND scope=?"
                params.append(scope)
            if item_id:
                sql += " AND item_id=?"
                params.append(item_id)
            sql += " ORDER BY created_at DESC"
            cursor.execute(sql, params)
            return [dict(row) for row in cursor.fetchall()]
        except Exception as e:
            logger.error(f"列出 RAG 文档时出错: {e}")
            return []
        finally:
            conn.close()

    def delete_rag_document(self, doc_id):
        """软删除 RAG 文档记录（置 status=deleted）。"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        try:
            cursor.execute(
                "UPDATE rag_documents SET status='deleted' WHERE doc_id=?",
                (doc_id,),
            )
            conn.commit()
        except Exception as e:
            logger.error(f"删除 RAG 文档时出错: {e}")
            conn.rollback()
        finally:
            conn.close()

    def update_rag_document_binding(self, doc_id, scope=None, item_id=None):
        """改文档的绑定范围（scope / item_id），不动内容与向量。

        闲鱼商品下架重发会换 item_id，知识库还绑在旧 ID 上时，新链接的会话
        永远检索不到（``_build_where`` 只放 scope=shop 或本商品）。以前只能
        删了重传，会重算向量、还可能改变切块 —— 只是换绑定没必要动内容。

        Returns:
            bool: 是否真的更新到了记录。
        """
        sets, params = [], []
        if scope:
            sets.append("scope=?")
            params.append(scope)
        if item_id is not None:
            sets.append("item_id=?")
            params.append(item_id or None)
        if not sets:
            return False

        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        try:
            cursor.execute(
                f"UPDATE rag_documents SET {', '.join(sets)} WHERE doc_id=? AND status='active'",
                (*params, doc_id),
            )
            conn.commit()
            ok = cursor.rowcount > 0
            if not ok:
                logger.warning(f"改绑定时没找到活跃文档: doc_id={doc_id}")
            return ok
        except Exception as e:
            logger.error(f"改文档绑定时出错: {e}")
            conn.rollback()
            return False
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 进程间控制命令队列（可视化平台写，主进程读并执行）
    # ------------------------------------------------------------------
    def enqueue_control(self, command, payload=None):
        """写入一条控制命令，返回命令 id。"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        try:
            cursor.execute(
                "INSERT INTO control_queue (command, payload, status, created_at) VALUES (?, ?, 'pending', ?)",
                (command, json.dumps(payload, ensure_ascii=False) if payload else None, datetime.now().isoformat()),
            )
            conn.commit()
            return cursor.lastrowid
        except Exception as e:
            logger.error(f"写入控制命令时出错: {e}")
            conn.rollback()
            return None
        finally:
            conn.close()

    def fetch_pending_controls(self, limit=10):
        """拉取待执行命令。"""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT * FROM control_queue WHERE status='pending' ORDER BY created_at ASC LIMIT ?",
                (limit,),
            )
            return [dict(row) for row in cursor.fetchall()]
        except Exception as e:
            logger.error(f"拉取控制命令时出错: {e}")
            return []
        finally:
            conn.close()

    def ack_control(self, control_id, status='done', result=None):
        """回写命令执行结果。"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        try:
            cursor.execute(
                "UPDATE control_queue SET status=?, result=?, executed_at=? WHERE id=?",
                (status, result, datetime.now().isoformat(), control_id),
            )
            conn.commit()
        except Exception as e:
            logger.error(f"回写控制命令时出错: {e}")
            conn.rollback()
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 买家身份档案（昵称 / 头像）
    # ------------------------------------------------------------------
    def upsert_contact(self, user_id, nickname=None, avatar_url=None):
        """记录买家昵称与头像。

        只覆盖「本次拿到了非空值」的字段：闲鱼不同消息类型带的字段不一致，
        有的包只有 reminderTitle 没有头像，不能用空串把已有头像冲掉。
        """
        if not user_id:
            return
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                INSERT INTO contacts (user_id, nickname, avatar_url, last_seen)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    nickname = COALESCE(NULLIF(excluded.nickname, ''), contacts.nickname),
                    avatar_url = COALESCE(NULLIF(excluded.avatar_url, ''), contacts.avatar_url),
                    last_seen = excluded.last_seen
                """,
                (
                    str(user_id),
                    (nickname or '').strip(),
                    (avatar_url or '').strip(),
                    datetime.now().isoformat(),
                ),
            )
            conn.commit()
        except Exception as e:
            logger.error(f"写入买家档案时出错: {e}")
            conn.rollback()
        finally:
            conn.close()

    def get_contact(self, user_id):
        """读取单个买家档案，返回 dict 或 None。"""
        if not user_id:
            return None
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT * FROM contacts WHERE user_id = ?", (str(user_id),))
            row = cursor.fetchone()
            return dict(row) if row else None
        except Exception as e:
            logger.error(f"读取买家档案时出错: {e}")
            return None
        finally:
            conn.close()

    def get_contacts(self, user_ids):
        """批量读取买家档案，返回 {user_id: {nickname, avatar_url}}。"""
        ids = [str(u) for u in (user_ids or []) if u]
        if not ids:
            return {}
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        try:
            placeholders = ','.join('?' * len(ids))
            cursor.execute(
                f"SELECT user_id, nickname, avatar_url FROM contacts WHERE user_id IN ({placeholders})",
                ids,
            )
            return {row["user_id"]: dict(row) for row in cursor.fetchall()}
        except Exception as e:
            logger.error(f"批量读取买家档案时出错: {e}")
            return {}
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 会话模式（auto 自动回复 / manual 人工接管）
    # ------------------------------------------------------------------
    def set_chat_mode(self, chat_id, mode):
        """设置会话模式。mode 仅接受 auto / manual，其余值按 auto 处理。"""
        if not chat_id:
            return
        mode = 'manual' if mode == 'manual' else 'auto'
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                INSERT INTO chat_modes (chat_id, mode, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    mode = excluded.mode, updated_at = excluded.updated_at
                """,
                (str(chat_id), mode, datetime.now().isoformat()),
            )
            conn.commit()
        except Exception as e:
            logger.error(f"写入会话模式时出错: {e}")
            conn.rollback()
        finally:
            conn.close()

    def get_chat_mode(self, chat_id):
        """读取会话模式，缺省 auto。"""
        if not chat_id:
            return 'auto'
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT mode FROM chat_modes WHERE chat_id = ?", (str(chat_id),))
            row = cursor.fetchone()
            return row[0] if row else 'auto'
        except Exception as e:
            logger.error(f"读取会话模式时出错: {e}")
            return 'auto'
        finally:
            conn.close()

    def get_chat_mode_info(self, chat_id):
        """读取会话模式及其最近变更时间，返回 {'mode': ..., 'updated_at': ...}。"""
        if not chat_id:
            return {'mode': 'auto', 'updated_at': None}
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT mode, updated_at FROM chat_modes WHERE chat_id = ?", (str(chat_id),)
            )
            row = cursor.fetchone()
            return dict(row) if row else {'mode': 'auto', 'updated_at': None}
        except Exception as e:
            logger.error(f"读取会话模式详情时出错: {e}")
            return {'mode': 'auto', 'updated_at': None}
        finally:
            conn.close()

    def get_chat_modes(self, chat_ids):
        """批量读取会话模式，返回 {chat_id: mode}，未记录的不出现在结果里。"""
        ids = [str(c) for c in (chat_ids or []) if c]
        if not ids:
            return {}
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        try:
            placeholders = ','.join('?' * len(ids))
            cursor.execute(
                f"SELECT chat_id, mode FROM chat_modes WHERE chat_id IN ({placeholders})",
                ids,
            )
            return {row[0]: row[1] for row in cursor.fetchall()}
        except Exception as e:
            logger.error(f"批量读取会话模式时出错: {e}")
            return {}
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 历史消息补全（从 IM 拉回来的旧消息）
    # ------------------------------------------------------------------
    def get_oldest_message_ts(self, chat_id):
        """该会话最早一条消息的时间戳，作为历史补全的边界。

        实时消息永远是最新的，所以同步历史时只补比这个时间更早的，
        天然不会和已入库的实时消息重复。
        """
        if not chat_id:
            return None
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT MIN(timestamp) FROM messages WHERE chat_id = ?", (str(chat_id),)
            )
            row = cursor.fetchone()
            return row[0] if row and row[0] else None
        except Exception as e:
            logger.error(f"查询会话最早消息时间出错: {e}")
            return None
        finally:
            conn.close()

    def add_history_message(self, chat_id, user_id, item_id, role, content, timestamp):
        """插入一条历史消息，已存在则跳过。

        不复用 add_message_by_chat：那个会按 max_history 裁剪旧消息，
        补历史时把刚补进来的又删掉就白干了。
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT 1 FROM messages WHERE chat_id=? AND timestamp=? AND content=? LIMIT 1",
                (str(chat_id), timestamp, content),
            )
            if cursor.fetchone():
                return False
            # 精确匹配挡不住「实时 + 补拉」的重复：实时消息用本地 datetime.now()，
            # 补拉用 IM 的 createAt，两者能差几十毫秒（实测 20:57:47.500 vs .614）。
            # 同角色、同内容、10 秒内视为同一条；买家真连发两句同样的话间隔远超 10 秒。
            cursor.execute(
                "SELECT 1 FROM messages WHERE chat_id=? AND role=? AND content=? "
                "AND timestamp IS NOT NULL AND ? IS NOT NULL "
                "AND ABS(strftime('%s', timestamp) - strftime('%s', ?)) <= 10 LIMIT 1",
                (str(chat_id), role, content, timestamp, timestamp),
            )
            if cursor.fetchone():
                return False
            cursor.execute(
                "INSERT INTO messages (user_id, item_id, role, content, timestamp, chat_id, intent) "
                "VALUES (?, ?, ?, ?, ?, ?, NULL)",
                (user_id, item_id, role, content, timestamp, str(chat_id)),
            )
            conn.commit()
            return True
        except Exception as e:
            logger.error(f"写入历史消息出错: {e}")
            conn.rollback()
            return False
        finally:
            conn.close()

    def get_manual_chat_ids(self):
        """列出所有处于人工接管状态的会话，供 Bot 启动时重建内存态。"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT chat_id FROM chat_modes WHERE mode = 'manual'")
            return [row[0] for row in cursor.fetchall()]
        except Exception as e:
            logger.error(f"读取人工接管会话时出错: {e}")
            return []
        finally:
            conn.close()