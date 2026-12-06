import json
import time
import os
import re
import sys

import requests
from loguru import logger
from utils.xianyu_utils import generate_sign


class XianyuApis:
    def __init__(self):
        self.url = 'https://h5api.m.goofish.com/h5/mtop.taobao.idlemessage.pc.login.token/1.0/'
        self.session = requests.Session()
        # 最近一次取 Token 失败的原因（供 xianyu_login.guard 判断是否 Session 过期）
        self.last_token_error = ""
        # 失败时是否直接退出进程；guard 调用时传 False 改为返回 None
        self._allow_exit = True
        # 商品信息获取失败冷却：item_id -> 冷却截止时间戳。
        # 风控期间每条消息都重打接口，只会把账号越打越黑。
        self._item_fail_until = {}
        self.ITEM_FAIL_COOLDOWN = int(os.getenv("ITEM_FAIL_COOLDOWN", "300"))
        self.session.headers.update({
            'accept': 'application/json',
            'accept-language': 'zh-CN,zh;q=0.9',
            'cache-control': 'no-cache',
            'origin': 'https://www.goofish.com',
            'pragma': 'no-cache',
            'priority': 'u=1, i',
            'referer': 'https://www.goofish.com/',
            'sec-ch-ua': '"Not(A:Brand";v="99", "Google Chrome";v="133", "Chromium";v="133"',
            'sec-ch-ua-mobile': '?0',
            'sec-ch-ua-platform': '"Windows"',
            'sec-fetch-dest': 'empty',
            'sec-fetch-mode': 'cors',
            'sec-fetch-site': 'same-site',
            'user-agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36',
        })
        
    def _cookie_value(self, name, default=''):
        """安全取单个 cookie 值。

        ``RequestsCookieJar.get()`` 在 jar 里存在同名 cookie（不同 domain/path）
        时会抛 ``CookieConflictError: There are multiple cookies with name, '_m_h5_tk'``。
        闲鱼的 Set-Cookie 经常同时下发 ``.goofish.com`` 和 ``.taobao.com`` 两份
        ``_m_h5_tk``，而取 token 那几行都写在 try 外面 —— 一旦重复，异常直接冒到
        handle_message，整条买家消息处理被打断：不回复、也不报业务错误。
        """
        jar = self.session.cookies
        try:
            value = jar.get(name)
            if value is not None:
                return value
            return default
        except Exception:  # noqa: BLE001 —— 同名冲突
            pass

        # 冲突时取 jar 里最后一条（最新值），顺手把重复清掉，避免后面每次请求都炸
        latest = None
        for cookie in jar:
            if cookie.name == name:
                latest = cookie.value
        if latest is not None:
            self.clear_duplicate_cookies()
            return latest
        return default

    def clear_duplicate_cookies(self):
        """清理重复的cookies"""
        # 创建一个新的CookieJar
        new_jar = requests.cookies.RequestsCookieJar()
        
        # 记录已经添加过的cookie名称
        added_cookies = set()
        
        # 按照cookies列表的逆序遍历（最新的通常在后面）
        cookie_list = list(self.session.cookies)
        cookie_list.reverse()
        
        for cookie in cookie_list:
            # 如果这个cookie名称还没有添加过，就添加到新jar中
            if cookie.name not in added_cookies:
                new_jar.set_cookie(cookie)
                added_cookies.add(cookie.name)
                
        # 替换session的cookies
        self.session.cookies = new_jar
        
        # 更新完cookies后，更新.env文件
        self.update_env_cookies()
        
    def update_env_cookies(self):
        """把当前 session 的 Cookie 写回 .env 的 COOKIES_STR。

        改造说明（对应 xianyu_login 的「Cookie 单一真源」约定）:
            改造前这里是裸 ``open(..., 'w')`` 直写 —— 非原子，Bot 进程按 mtime
            读 .env 时可能读到半截内容，一次断电/并发就是 Cookie 全损。
            现在统一走 ``CookieStore.save``：tmp + ``os.replace`` 原子替换，
            并且和 web 端切换账号共用同一条写入路径。

        顺序处理:
            ``clear_duplicate_cookies`` 会把 jar 逆序重排，导致「值没变、顺序变了」。
            这里以 .env 现有顺序为骨架合并，避免每次登录检查都触发无谓重写。
        """
        try:
            cookie_str = '; '.join([f"{cookie.name}={cookie.value}" for cookie in self.session.cookies])
            if not cookie_str:
                logger.warning("session 中没有 Cookie，跳过写回 .env")
                return

            # 函数内延迟导入：xianyu_login.guard 会反向 import 本模块，顶层导入会成环
            from utils.xianyu_utils import merge_cookies_preserving_order
            from xianyu_login import get_cookie_store

            store = get_cookie_store()
            merged = merge_cookies_preserving_order(store.load(), cookie_str)
            if store.save(merged, reason="会话 Cookie 同步"):
                logger.debug("已更新.env文件中的COOKIES_STR")
            else:
                logger.debug(".env 中 COOKIES_STR 无实质变化，跳过写入")
        except Exception as e:
            logger.warning(f"更新.env文件失败: {str(e)}")
        
    def hasLogin(self, retry_count=0):
        """调用hasLogin.do接口进行登录状态检查"""
        if retry_count >= 2:
            logger.error("Login检查失败，重试次数过多")
            return False
            
        try:
            url = 'https://passport.goofish.com/newlogin/hasLogin.do'
            params = {
                'appName': 'xianyu',
                'fromSite': '77'
            }
            data = {
                'hid': self.session.cookies.get('unb', ''),
                'ltl': 'true',
                'appName': 'xianyu',
                'appEntrance': 'web',
                '_csrf_token': self.session.cookies.get('XSRF-TOKEN', ''),
                'umidToken': '',
                'hsiz': self.session.cookies.get('cookie2', ''),
                'bizParams': 'taobaoBizLoginFrom=web',
                'mainPage': 'false',
                'isMobile': 'false',
                'lang': 'zh_CN',
                'returnUrl': '',
                'fromSite': '77',
                'isIframe': 'true',
                'documentReferer': 'https://www.goofish.com/',
                'defaultView': 'hasLogin',
                'umidTag': 'SERVER',
                'deviceId': self.session.cookies.get('cna', '')
            }
            
            response = self.session.post(url, params=params, data=data)
            res_json = response.json()
            
            if res_json.get('content', {}).get('success'):
                logger.debug("Login成功")
                # 清理和更新cookies
                self.clear_duplicate_cookies()
                return True
            else:
                logger.warning(f"Login失败: {res_json}")
                time.sleep(0.5)
                return self.hasLogin(retry_count + 1)
                
        except Exception as e:
            logger.error(f"Login请求异常: {str(e)}")
            time.sleep(0.5)
            return self.hasLogin(retry_count + 1)

    def _abort(self, message: str):
        """终止流程：允许退出时杀进程，否则返回 None 交给上层决策。

        改造前这里一律 sys.exit(1)，导致 Cookie 一失效进程就死，容器靠
        restart 策略拉起 —— 风控期间会变成「启动→请求→被杀」的循环。
        """
        self.last_token_error = self.last_token_error or message
        if self._allow_exit:
            logger.error(message)
            sys.exit(1)
        logger.error(f"{message}（调用方已关闭退出，交由上层重试）")
        return None

    def get_token(self, device_id, retry_count=0, allow_exit=True, relogin_count=0):
        self._allow_exit = allow_exit
        if retry_count >= 2:  # 最多重试3次
            logger.warning("获取token失败，尝试重新登陆")
            # 防死循环：hasLogin 只验证 passport 层登录态，可能成功而 IM Token 依然取不到
            # （Session过期）。此时若无条件重登并重置 retry_count，会变成每秒一轮的无限
            # 请求，既打爆接口又会加剧风控。这里限制最多重登 2 次就放弃。
            if relogin_count >= 2:
                logger.error(
                    f"重新登录 {relogin_count} 次后仍无法获取 IM Token —— "
                    "登录态在 passport 层有效，但 mtop 会话已过期"
                )
                return self._abort(
                    "🔴 重新登录后仍拿不到 IM Token，请重新复制 Cookie"
                    "（需在闲鱼网页版点开「消息」并过掉滑块）"
                )
            if self.hasLogin():
                logger.info(f"重新登录成功，重新尝试获取token（第 {relogin_count + 1} 次）")
                return self.get_token(
                    device_id, 0, allow_exit=allow_exit, relogin_count=relogin_count + 1
                )
            else:
                logger.error("重新登录失败，Cookie已失效")
                return self._abort("🔴 请更新 .env 中的 COOKIES_STR 后重试")

        params = {
            'jsv': '2.7.2',
            'appKey': '34839810',
            't': str(int(time.time()) * 1000),
            'sign': '',
            'v': '1.0',
            'type': 'originaljson',
            'accountSite': 'xianyu',
            'dataType': 'json',
            'timeout': '20000',
            'api': 'mtop.taobao.idlemessage.pc.login.token',
            'sessionOption': 'AutoLoginOnly',
            'spm_cnt': 'a21ybx.im.0.0',
            "spm_pre": "a21ybx.item.want.1.14ad3da6ALVq3n",
            "log_id": "14ad3da6ALVq3n"
        }
        data_val = '{"appKey":"444e9908a51d1cb236a27862abc769c9","deviceId":"' + device_id + '"}'
        data = {
            'data': data_val,
        }
        headers = {
            "Host": "h5api.m.goofish.com",
            "sec-ch-ua-platform": "\"Windows\"",
            "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36",
            "accept": "application/json",
            "sec-ch-ua": "\"Chromium\";v=\"146\", \"Not-A.Brand\";v=\"24\", \"Google Chrome\";v=\"146\"",
            "content-type": "application/x-www-form-urlencoded",
            "sec-ch-ua-mobile": "?0",
            "origin": "https://www.goofish.com",
            "sec-fetch-site": "same-site",
            "sec-fetch-mode": "cors",
            "sec-fetch-dest": "empty",
            "referer": "https://www.goofish.com/",
            "accept-language": "en,zh-CN;q=0.9,zh;q=0.8,zh-TW;q=0.7,ja;q=0.6",
            "priority": "u=1, i"
        }
        # 简单获取token，信任cookies已清理干净
        token = self._cookie_value('_m_h5_tk', '').split('_')[0]
        
        sign = generate_sign(params['t'], token, data_val)
        params['sign'] = sign
        
        try:
            response = self.session.post('https://h5api.m.goofish.com/h5/mtop.taobao.idlemessage.pc.login.token/1.0/', headers=headers, params=params, data=data)
            res_json = response.json()
            
            if isinstance(res_json, dict):
                ret_value = res_json.get('ret', [])
                # 检查ret是否包含成功信息
                if not any('SUCCESS::调用成功' in ret for ret in ret_value):
                    # 检测风控/限流错误
                    error_msg = str(ret_value)
                    self.last_token_error = error_msg
                    if 'RGV587_ERROR' in error_msg or '被挤爆啦' in error_msg:
                        logger.error(f"❌ 触发风控: {ret_value}")
                        logger.error("🔴 系统目前无法自动解决，请进入闲鱼网页版-点击消息-过滑块-复制最新的Cookie")

                        # 非交互环境（容器 / nohup / systemd）没有 stdin，input() 会抛 EOFError，
                        # 被外层 except 捕获后又重置 retry_count 重试，实测会以约 2 次/秒
                        # 死循环打接口（既刷爆日志又加重风控）。这种情况直接退出，
                        # 交给容器 restart 策略（每次重启只发少量请求），人工换 Cookie 后重启即可。
                        if not self._allow_exit or not (sys.stdin and sys.stdin.isatty()):
                            logger.error("🔴 非交互环境无法输入新 Cookie")
                            return self._abort(
                                "🔴 触发风控且无法自动处理，请更新 COOKIES_STR 后重试"
                            )

                        # 获取用户输入的新Cookie
                        print("\n" + "="*50)
                        new_cookie_str = input("请输入新的Cookie字符串 (复制浏览器中的完整cookie，直接回车则退出程序): ").strip()
                        print("="*50 + "\n")
                        
                        if new_cookie_str:
                            try:
                                # 解析cookie字符串并更新session
                                from http.cookies import SimpleCookie
                                cookie = SimpleCookie()
                                cookie.load(new_cookie_str)
                                
                                # 清空旧cookie并设置新cookie
                                self.session.cookies.clear()
                                for key, morsel in cookie.items():
                                    self.session.cookies.set(key, morsel.value, domain='.goofish.com')
                                
                                logger.success("✅ Cookie已更新，正在尝试重连...")
                                # 同步更新到.env文件
                                self.update_env_cookies()
                                
                                # 立即重试
                                return self.get_token(device_id, 0, allow_exit=allow_exit)
                            except Exception as e:
                                logger.error(f"Cookie解析失败: {e}")
                                return self._abort("🔴 Cookie 解析失败，请检查格式后重试")
                        else:
                            logger.info("用户取消输入")
                            return self._abort("🔴 用户取消输入新 Cookie")

                    logger.warning(f"Token API调用失败，错误信息: {ret_value}")
                    # 处理响应中的Set-Cookie
                    if 'Set-Cookie' in response.headers:
                        logger.debug("检测到Set-Cookie，更新cookie")  # 降级为DEBUG并简化
                        self.clear_duplicate_cookies()
                    time.sleep(0.5)
                    return self.get_token(device_id, retry_count + 1, allow_exit=allow_exit)
                else:
                    logger.info("Token获取成功")
                    return res_json
            else:
                logger.error(f"Token API返回格式异常: {res_json}")
                return self.get_token(device_id, retry_count + 1, allow_exit=allow_exit)
                
        except Exception as e:
            logger.error(f"Token API请求异常: {str(e)}")
            time.sleep(0.5)
            return self.get_token(device_id, retry_count + 1, allow_exit=allow_exit)

    # ------------------------------------------------------------------
    # 买家资料（昵称 / 头像）
    # ------------------------------------------------------------------
    USER_QUERY_API = 'mtop.taobao.idlemessage.pc.user.query'
    USER_QUERY_URL = f'https://h5api.m.goofish.com/h5/{USER_QUERY_API}/4.0/'

    def get_user_info(self, cid, is_owner=False):
        """查询会话对方的真实昵称与头像。

        闲鱼 IM 的消息包里只有 ``reminderTitle``（昵称），**不带头像**；
        头像必须单独走 ``mtop.taobao.idlemessage.pc.user.query``，
        而且 ``sessionId`` 传的是**会话 ID（cid）**，不是用户 ID —— 这点很容易搞错。

        参数:
            cid: 会话 ID（main.py 里 message["1"]["2"] 去掉 @ 后缀的那段）
            is_owner: True 查卖家自己，False 查买家

        返回:
            {"avatar": "https://...", "nick": "昵称"} 或 None
        """
        params = {
            'jsv': '2.7.2',
            'appKey': '34839810',
            't': str(int(time.time() * 1000)),
            'sign': '',
            'v': '4.0',
            'type': 'originaljson',
            'accountSite': 'xianyu',
            'dataType': 'json',
            'timeout': '20000',
            'api': self.USER_QUERY_API,
            'sessionOption': 'AutoLoginOnly',
            'spm_cnt': 'a21ybx.im.0.0',
            'spm_pre': 'a21ybx.home.sidebar.2.4c053da6MpVe1m',
            'log_id': '4c053da6MpVe1m',
        }

        data_val = json.dumps(
            {
                'type': 0,
                'sessionType': 1,
                'sessionId': str(cid),
                'isOwner': bool(is_owner),
            },
            separators=(',', ':'),
        )

        token = self._cookie_value('_m_h5_tk', '').split('_')[0]
        params['sign'] = generate_sign(params['t'], token, data_val)

        try:
            response = self.session.post(
                self.USER_QUERY_URL, params=params, data={'data': data_val}
            )
            res_json = response.json()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"查询用户信息请求异常: {e}")
            return None

        if not isinstance(res_json, dict):
            logger.warning(f"查询用户信息返回格式异常: {res_json}")
            return None

        ret = res_json.get('ret') or []
        ret_str = ret[0] if ret else ''

        if 'SUCCESS' in ret_str:
            info = (res_json.get('data') or {}).get('userInfo') or {}
            logo = info.get('logo') or ''
            nick = info.get('nick') or ''
            if logo or nick:
                logger.debug(f"用户信息获取成功 cid={cid} nick={nick}")
                return {'avatar': logo, 'nick': nick}
            return None

        # 令牌过期：闲鱼返回值里 TOKEN_EXPIRED 被拼成了 TOKEN_EXOIRED，两种都认。
        # 这里不递归重试 —— 由上层按 TTL 决定何时再查，避免每条消息都打接口。
        if 'TOKEN_EXOIRED' in ret_str or 'TOKEN_EXPIRED' in ret_str:
            logger.debug(f"查询用户信息令牌过期 cid={cid}")
            return None

        logger.warning(f"查询用户信息失败 cid={cid}: {ret_str}")
        return None

    def get_item_info(self, item_id, retry_count=0):
        """获取商品信息，自动处理token失效的情况。

        风控类错误直接放弃、不重试，并给该商品加一段冷却期 ——
        风控期间 2 秒内连打 3 次只会让风控更重，而且每条消息都重打一遍。
        """
        # 冷却中：直接返回失败，不打接口
        until = self._item_fail_until.get(item_id)
        if until and time.time() < until:
            logger.debug(f"商品 {item_id} 处于获取失败冷却期，跳过")
            return {"error": "商品信息获取冷却中"}

        if retry_count >= 3:  # 最多重试3次
            logger.error("获取商品信息失败，重试次数过多")
            self._item_fail_until[item_id] = time.time() + self.ITEM_FAIL_COOLDOWN
            return {"error": "获取商品信息失败，重试次数过多"}
            
        params = {
            'jsv': '2.7.2',
            'appKey': '34839810',
            't': str(int(time.time()) * 1000),
            'sign': '',
            'v': '1.0',
            'type': 'originaljson',
            'accountSite': 'xianyu',
            'dataType': 'json',
            'timeout': '20000',
            'api': 'mtop.taobao.idle.pc.detail',
            'sessionOption': 'AutoLoginOnly',
            'spm_cnt': 'a21ybx.im.0.0',
        }
        
        data_val = '{"itemId":"' + item_id + '"}'
        data = {
            'data': data_val,
        }
        
        # 简单获取token，信任cookies已清理干净
        token = self._cookie_value('_m_h5_tk', '').split('_')[0]
        
        sign = generate_sign(params['t'], token, data_val)
        params['sign'] = sign
        
        try:
            response = self.session.post(
                'https://h5api.m.goofish.com/h5/mtop.taobao.idle.pc.detail/1.0/', 
                params=params, 
                data=data
            )
            
            res_json = response.json()
            # 检查返回状态
            if isinstance(res_json, dict):
                ret_value = res_json.get('ret', [])
                # 检查ret是否包含成功信息
                if not any('SUCCESS::调用成功' in ret for ret in ret_value):
                    ret_str = ' '.join(str(r) for r in ret_value)
                    # 风控 / 滑块：重试没有意义，只会加重风控，直接放弃并冷却
                    if 'FAIL_SYS_USER_VALIDATE' in ret_str or 'RGV587' in ret_str:
                        logger.warning(
                            f"商品信息接口触发风控，放弃获取并冷却 "
                            f"{self.ITEM_FAIL_COOLDOWN} 秒: {ret_value}"
                        )
                        self._item_fail_until[item_id] = time.time() + self.ITEM_FAIL_COOLDOWN
                        return {"error": "商品信息接口触发风控"}
                    logger.warning(f"商品信息API调用失败，错误信息: {ret_value}")
                    # 处理响应中的Set-Cookie
                    if 'Set-Cookie' in response.headers:
                        logger.debug("检测到Set-Cookie，更新cookie")
                        self.clear_duplicate_cookies()
                    time.sleep(0.5)
                    return self.get_item_info(item_id, retry_count + 1)
                else:
                    logger.debug(f"商品信息获取成功: {item_id}")
                    self._item_fail_until.pop(item_id, None)
                    return res_json
            else:
                logger.error(f"商品信息API返回格式异常: {res_json}")
                return self.get_item_info(item_id, retry_count + 1)
                
        except Exception as e:
            logger.error(f"商品信息API请求异常: {str(e)}")
            time.sleep(0.5)
            return self.get_item_info(item_id, retry_count + 1)
