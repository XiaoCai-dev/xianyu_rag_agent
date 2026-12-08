import re
from typing import List, Dict
import os
from openai import OpenAI
from loguru import logger


def _rag_agents() -> set:
    """哪些意图对应的 Agent 要注入知识库。

    默认 tech,default：
        - tech：参数/规格/适配类
        - default：发货/退换/保修/支付等客服类（知识库最该覆盖的部分）
    议价（price）默认不注入 —— 阶梯让步话术被知识库稀释反而容易乱报价。
    """
    raw = (os.getenv("RAG_AGENTS") or "tech,default").strip().lower()
    return {x.strip() for x in raw.split(",") if x.strip()}


class XianyuReplyBot:
    def __init__(self):
        # 初始化OpenAI客户端
        # 必须显式给超时和重试次数：SDK 默认 timeout=600s、max_retries=2，
        # 接口一旦挂住，单次回复能把进程拖死 30 分钟（期间不心跳、不收消息）。
        self.client = OpenAI(
            api_key=os.getenv("API_KEY"),
            base_url=os.getenv("MODEL_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
            timeout=float(os.getenv("MODEL_TIMEOUT", "60")),
            max_retries=int(os.getenv("MODEL_MAX_RETRIES", "1")),
        )
        self._init_system_prompts()
        self._init_rag()
        self._init_agents()
        self.router = IntentRouter(self.agents['classify'])
        self.last_intent = None  # 记录最后一次意图

    def _init_rag(self):
        """初始化 RAG 检索器，失败时降级为 None 不阻断主流程"""
        try:
            from xianyu_rag_agent.rag.retriever import RAGRetriever
            from context_manager import ChatContextManager
            self.rag = RAGRetriever(context_manager=ChatContextManager())
            logger.info("RAG 知识库检索器已就绪")
        except Exception as e:
            logger.warning(f"RAG 检索器初始化失败，将降级运行（无知识库增强）: {e}")
            self.rag = None


    def _init_agents(self):
        """初始化各领域Agent

        哪些 Agent 接知识库由 ``RAG_AGENTS`` 控制（默认 tech,default）：
            分类规则把「发货 / 退换 / 保修」判成 default，而这些正是店铺知识库
            最该覆盖的问题 —— 只给 tech 接等于售后类问题永远查不到售后条款。
        """
        kb_agents = _rag_agents()
        logger.info(f"知识库注入的 Agent: {sorted(kb_agents)}")
        self.agents = {
            'classify':ClassifyAgent(self.client, self.classify_prompt, self._safe_filter),
            'price': PriceAgent(
                self.client, self.price_prompt, self._safe_filter,
                rag=self.rag if 'price' in kb_agents else None, agent_name='price',
            ),
            'tech': TechAgent(
                self.client, self.tech_prompt, self._safe_filter,
                rag=self.rag if 'tech' in kb_agents else None,
            ),
            'default': DefaultAgent(
                self.client, self.default_prompt, self._safe_filter,
                rag=self.rag if 'default' in kb_agents else None, agent_name='default',
            ),
        }

    def _init_system_prompts(self):
        """初始化各Agent专用提示词，优先加载用户自定义文件，否则使用Example默认文件"""
        prompt_dir = "prompts"
        
        def load_prompt_content(name: str) -> str:
            """尝试加载提示词文件"""
            # 优先尝试加载 target.txt
            target_path = os.path.join(prompt_dir, f"{name}.txt")
            if os.path.exists(target_path):
                file_path = target_path
            else:
                # 尝试默认提示词 target_example.txt
                file_path = os.path.join(prompt_dir, f"{name}_example.txt")

            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()
                logger.debug(f"已加载 {name} 提示词，路径: {file_path}, 长度: {len(content)} 字符")
                return content

        try:
            # 加载分类提示词
            self.classify_prompt = load_prompt_content("classify_prompt")
            # 加载价格提示词
            self.price_prompt = load_prompt_content("price_prompt")
            # 加载技术提示词
            self.tech_prompt = load_prompt_content("tech_prompt")
            # 加载默认提示词
            self.default_prompt = load_prompt_content("default_prompt")
                
            logger.info("成功加载所有提示词")
        except Exception as e:
            logger.error(f"加载提示词时出错: {e}")
            raise

    def _safe_filter(self, text: str) -> str:
        """安全过滤模块"""
        blocked_phrases = ["微信", "QQ", "支付宝", "银行卡", "线下"]
        return "[安全提醒]请通过平台沟通" if any(p in text for p in blocked_phrases) else text

    def format_history(self, context: List[Dict]) -> str:
        """格式化对话历史，返回完整的对话记录"""
        # 过滤掉系统消息，只保留用户和助手的对话
        user_assistant_msgs = [msg for msg in context if msg['role'] in ['user', 'assistant']]
        return "\n".join([f"{msg['role']}: {msg['content']}" for msg in user_assistant_msgs])

    @staticmethod
    def _normalize_reply(text: str) -> str:
        """把模型输出压成一行。

        提示词里「每句≤10字」很容易被模型理解成「每句一行」，于是回一条消息
        变成三行碎句（实测：'80太低了。\\n亏本价。\\n诚心要85？'）。闲鱼聊天框里
        这样看着很生硬，而且手机上会把气泡撑得很高。

        模型输出不可控，所以在代码里兜底，不依赖提示词写得够不够狠。
        """
        if not text:
            return text

        s = str(text).strip()
        # "-" 是「无需回复」标记，不是列表符号，必须原样透传，
        # 否则会被下面的列表符号清洗吃掉，变成空串发出去。
        if s == "-":
            return s

        # markdown / 项目符号开头的行，去掉符号本身
        s = re.sub(r"^\s*[-*•·]\s*", "", s, flags=re.M)

        lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
        if not lines:
            return ""
        if len(lines) == 1:
            return re.sub(r"[ \t]{2,}", " ", lines[0])

        out = ""
        for ln in lines:
            # 中文直接拼；两侧都是 ASCII 字母数字时补一个空格，别把英文粘一起
            if (
                out
                and out[-1].isascii()
                and out[-1].isalnum()
                and ln[0].isascii()
                and ln[0].isalnum()
            ):
                out += " "
            out += ln
        return re.sub(r"[ \t]{2,}", " ", out).strip()

    def generate_reply(self, user_msg: str, item_desc: str, context: List[Dict], item_id: str = None) -> str:
        """生成回复（兼容旧调用）。意图请用 generate_reply_with_intent 拿。"""
        reply, _intent = self.generate_reply_with_intent(user_msg, item_desc, context, item_id=item_id)
        return reply

    def generate_reply_with_intent(
        self, user_msg: str, item_desc: str, context: List[Dict], item_id: str = None
    ):
        """生成回复，并把本次意图一起返回。

        为什么不用 ``self.last_intent``:
            改成并发回复后（不同买家并行处理），实例级字段会被别的会话覆盖 ——
            买家 A 的「price」标签可能被写到买家 B 的消息上，议价次数也会跟着记错。
            意图必须作为返回值跟着这一次调用走。
        """
        formatted_context = self.format_history(context)

        # 1. 路由决策
        detected_intent = self.router.detect(user_msg, item_desc, formatted_context)

        # 2. 获取对应Agent

        internal_intents = {'classify'}  # 定义不对外开放的Agent

        if detected_intent == 'no_reply':
            # 无需回复的情况
            logger.info(f'意图识别完成: no_reply - 无需回复')
            self.last_intent = 'no_reply'  # 兼容脚本里读 last_intent 的用法
            return "-", 'no_reply'  # 返回特殊标记，表示无需回复
        elif detected_intent in self.agents and detected_intent not in internal_intents:
            agent = self.agents[detected_intent]
            logger.info(f'意图识别完成: {detected_intent}')
            intent = detected_intent
        else:
            agent = self.agents['default']
            logger.info(f'意图识别完成: default')
            intent = 'default'
        self.last_intent = intent  # 保存当前意图（单线程脚本仍会读它）

        # 说明为什么这次没查知识库 —— 否则「知识库有内容但回复没用上」只能靠猜
        if self.rag is not None and intent not in _rag_agents():
            logger.info(
                f"[知识库] 意图 {intent} 不注入知识库"
                f"（RAG_AGENTS={','.join(sorted(_rag_agents())) or '空'}）"
            )

        # 3. 获取议价次数
        bargain_count = self._extract_bargain_count(context)
        logger.info(f'议价次数: {bargain_count}')

        # 4. 生成回复
        reply = agent.generate(
            user_msg=user_msg,
            item_desc=item_desc,
            context=formatted_context,
            bargain_count=bargain_count,
            item_id=item_id
        )
        # 统一压成单行再返回（"-" 表示无需回复，原样透传）
        return self._normalize_reply(reply), intent
    
    def _extract_bargain_count(self, context: List[Dict]) -> int:
        """
        从上下文中提取议价次数信息
        
        Args:
            context: 对话历史
            
        Returns:
            int: 议价次数，如果没有找到则返回0
        """
        # 查找系统消息中的议价次数信息
        for msg in context:
            if msg['role'] == 'system' and '议价次数' in msg['content']:
                try:
                    # 提取议价次数
                    match = re.search(r'议价次数[:：]\s*(\d+)', msg['content'])
                    if match:
                        return int(match.group(1))
                except Exception:
                    pass
        return 0

    def reload_prompts(self):
        """重新加载所有提示词"""
        logger.info("正在重新加载提示词...")
        self._init_system_prompts()
        self._init_agents()
        logger.info("提示词重新加载完成")


class IntentRouter:
    """意图路由决策器"""

    def __init__(self, classify_agent):
        self.rules = {
            'tech': {  # 技术类优先判定
                'keywords': ['参数', '规格', '型号', '连接', '对比'],
                'patterns': [
                    r'和.+比'             
                ]
            },
            'price': {
                'keywords': ['便宜', '价', '砍价', '少点'],
                'patterns': [r'\d+元', r'能少\d+']
            }
        }
        self.classify_agent = classify_agent

    def detect(self, user_msg: str, item_desc, context) -> str:
        """三级路由策略（技术优先）"""
        text_clean = re.sub(r'[^\w\u4e00-\u9fa5]', '', user_msg)
        
        # 1. 技术类关键词优先检查
        if any(kw in text_clean for kw in self.rules['tech']['keywords']):
            # logger.debug(f"技术类关键词匹配: {[kw for kw in self.rules['tech']['keywords'] if kw in text_clean]}")
            return 'tech'
            
        # 2. 技术类正则优先检查
        for pattern in self.rules['tech']['patterns']:
            if re.search(pattern, text_clean):
                # logger.debug(f"技术类正则匹配: {pattern}")
                return 'tech'

        # 3. 价格类检查
        for intent in ['price']:
            if any(kw in text_clean for kw in self.rules[intent]['keywords']):
                # logger.debug(f"价格类关键词匹配: {[kw for kw in self.rules[intent]['keywords'] if kw in text_clean]}")
                return intent
            
            for pattern in self.rules[intent]['patterns']:
                if re.search(pattern, text_clean):
                    # logger.debug(f"价格类正则匹配: {pattern}")
                    return intent
        
        # 4. 大模型兜底
        # logger.debug("使用大模型进行意图分类")
        return self.classify_agent.generate(
            user_msg=user_msg,
            item_desc=item_desc,
            context=context
        )


class BaseAgent:
    """Agent基类"""

    def __init__(self, client, system_prompt, safety_filter, rag=None, agent_name=""):
        self.client = client
        self.system_prompt = system_prompt
        self.safety_filter = safety_filter
        self.rag = rag
        self.agent_name = agent_name or type(self).__name__

    def generate(self, user_msg: str, item_desc: str, context: str, bargain_count: int = 0, item_id: str = None) -> str:
        """生成回复模板方法"""
        messages = self._build_messages(user_msg, item_desc, context)
        self.inject_knowledge(messages, user_msg, item_id)
        response = self._call_llm(messages)
        return self.safety_filter(response)

    def inject_knowledge(self, messages: List[Dict], user_msg: str, item_id: str = None) -> bool:
        """把知识库检索结果拼进 system prompt，返回是否注入成功。

        为什么放在基类而不是只在 TechAgent 里：
            分类规则把「发货 / 退换 / 保修」判成 default，而这些恰恰是店铺知识库
            最该覆盖的问题。以前只有 TechAgent 有 RAG，等于「售后类问题永远查不到
            售后条款」，表现为「知识库明明有，回复却不用」。
        """
        if self.rag is None:
            return False
        try:
            knowledge = self.rag.search(user_msg, item_id=item_id, top_k=3)
        except Exception as e:  # noqa: BLE001 - 检索是增强项，坏了不能影响回复
            logger.warning(f"[知识库] {self.agent_name} 检索异常，跳过注入: {e}")
            return False

        if not knowledge:
            # 未命中也要给模型一个明确信号。以前这里直接 return，system prompt
            # 一个字都不改，模型不知道「知识库没有」这件事，就按自己的先验把
            # 参数、时效、运费编出来 —— 表现正是「知识库明明有内容，回复却像
            # 自己编的」。明确告知「无依据」比放宽召回更能治幻觉。
            messages[0]["content"] += (
                "\n▲知识库参考：本次未检索到与本问题相关的店铺规则。\n"
                "如买家问到发货、退换、保修、运费、支付等具体规则，"
                "不要编造数字或承诺，可以说明以商品详情页为准，或稍后确认。"
            )
            logger.info(
                f"[知识库] {self.agent_name} 未命中（item_id={item_id or '无'}）："
                "低于阈值，或该商品没有专属知识 —— 已注入「无依据」约束"
            )
            return False

        # 注入块必须显式压过提示词里的「以商品描述为准」。
        # default_prompt 第 2 行写着「切忌主动涉及具体技术参数……具体服务细节
        # 以商品描述为准」，而 classify_prompt 恰好把发货/退换/保修判成 default ——
        # 结果就是知识库里明明有「签收起 30 天保修」，模型仍然回
        # 「以商品详情页为准」。不点破这层优先级，注入再多也是白注。
        messages[0]["content"] += (
            "\n▲知识库参考（优先级高于上文所有风格限制）：\n"
            "以下为本店已确认的规则，涉及发货、退换、保修、运费、支付等问题"
            "必须以此为准，不要回答「以商品详情为准」或含糊带过：\n" + knowledge
        )
        # 段数按「[1] [2] …」的行数算 —— 块内本身就有换行，不能数 \n
        segments = sum(1 for ln in knowledge.splitlines() if ln.startswith("["))
        logger.info(
            f"[知识库] {self.agent_name} 已注入 {segments} 段"
            f"（item_id={item_id or '无'}）"
        )
        return True

    def _build_messages(self, user_msg: str, item_desc: str, context: str) -> List[Dict]:
        """构建消息链"""
        return [
            {"role": "system", "content": f"【商品信息】{item_desc}\n【你与客户对话历史】{context}\n{self.system_prompt}"},
            {"role": "user", "content": user_msg}
        ]

    def _call_llm(self, messages: List[Dict], temperature: float = 0.4) -> str:
        """调用大模型"""
        response = self.client.chat.completions.create(
            model=os.getenv("MODEL_NAME", "qwen-max"),
            messages=messages,
            temperature=temperature,
            max_tokens=500,
            top_p=0.8
        )
        return response.choices[0].message.content


class PriceAgent(BaseAgent):
    """议价处理Agent"""

    def generate(self, user_msg: str, item_desc: str, context: str, bargain_count: int=0, item_id: str=None) -> str:
        """重写生成逻辑"""
        dynamic_temp = self._calc_temperature(bargain_count)
        messages = self._build_messages(user_msg, item_desc, context)
        messages[0]['content'] += f"\n▲当前议价轮次：{bargain_count}"
        # 只有 RAG_AGENTS 里显式带上 price 才注入（默认不带）
        self.inject_knowledge(messages, user_msg, item_id)

        response = self.client.chat.completions.create(
            model=os.getenv("MODEL_NAME", "qwen-max"),
            messages=messages,
            temperature=dynamic_temp,
            max_tokens=500,
            top_p=0.8
        )
        return self.safety_filter(response.choices[0].message.content)

    def _calc_temperature(self, bargain_count: int) -> float:
        """动态温度策略"""
        return min(0.3 + bargain_count * 0.15, 0.9)


class TechAgent(BaseAgent):
    """技术咨询Agent，注入 RAG 知识库检索结果"""

    def __init__(self, client, system_prompt, safety_filter, rag=None):
        super().__init__(client, system_prompt, safety_filter, rag=rag, agent_name="tech")

    def generate(self, user_msg: str, item_desc: str, context: str, bargain_count: int=0, item_id: str=None) -> str:
        """重写生成逻辑"""
        messages = self._build_messages(user_msg, item_desc, context)

        # RAG 检索：按当前商品范围召回店铺通用 + 该商品专属知识
        self.inject_knowledge(messages, user_msg, item_id)

        response = self.client.chat.completions.create(
            model=os.getenv("MODEL_NAME", "qwen-max"),
            messages=messages,
            temperature=0.4,
            max_tokens=500,
            top_p=0.8,
            # 这里原来传了 extra_body={"enable_search": True}（DashScope 专有）。
            # 两个问题：一是当前 base_url 是 siliconflow，该参数不生效；
            # 二是即使生效，模型会优先引用网上的通用信息（别的商品的价格、
            # 参数、保修政策），把刚注入的店铺知识盖掉 —— 正好是「不按知识库
            # 回答」的另一条来路。参数类问题本来就该以商品 FAQ 为准。
        )

        return self.safety_filter(response.choices[0].message.content)


class ClassifyAgent(BaseAgent):
    """意图识别Agent"""

    def generate(self, **args) -> str:
        response = super().generate(**args)
        return response


class DefaultAgent(BaseAgent):
    """默认处理Agent"""

    def _call_llm(self, messages: List[Dict], *args) -> str:
        """限制默认回复长度"""
        response = super()._call_llm(messages, temperature=0.7)
        return response