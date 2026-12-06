"""闲鱼 Cookie 接口续期。

移植自上游 `cookie_renew_api_service` 的接口续期部分，改用同步 requests
（本项目依赖里没有 aiohttp，且续期是低频操作，不值得为它引入新依赖）。

三个接口按顺序调用，每一步的 Set-Cookie 都合并进 Cookie 再传给下一步：
    1. hasLogin.do          登录态确认，下发 sgcookie / tracknick / csg / unb
    2. silentHasLogin.do    短登录续期
    3. setLoginSettings.do  长登录续期（havana_lgc2_77，有效期约 30 天）

**只有第 3 步返回了有效 Set-Cookie 才算续期成功**。这是上游的判定口径，
理由很实在：前两步刷新的是短会话，长登录 token 没续上，过几小时照样掉。
"""

from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import requests
from loguru import logger

from utils.xianyu_utils import trans_cookies

from .cookie_store import CookieStore

_HAS_LOGIN_WEB_URL = "https://passport.goofish.com/newlogin/hasLogin.do"
_SILENT_HAS_LOGIN_URL = "https://passport.goofish.com/newlogin/silentHasLogin.do"
_SET_LOGIN_SETTINGS_URL = "https://passport.goofish.com/ac/account/setLoginSettings.do"

_TIMEOUT = 20
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)


@dataclass
class RenewResult:
    """续期结果。"""

    success: bool
    new_cookies_str: str
    updated_names: List[str] = field(default_factory=list)
    method: str = "none"          # api | none
    message: str = ""
    long_login_refreshed: bool = False
    details: str = ""


def _set_cookie_headers(resp: requests.Response) -> List[str]:
    """取全部 Set-Cookie 头。

    不能用 `resp.headers.get("Set-Cookie")`：多个 Set-Cookie 会被 urllib3 用逗号
    拼成一个字符串，而 Expires 属性里本身就含逗号，拆出来是错的。
    """
    try:
        return list(resp.raw.headers.getlist("Set-Cookie"))
    except Exception:
        raw = resp.headers.get("Set-Cookie")
        return [raw] if raw else []


class CookieRenewer:
    """接口续期器（无状态，可复用）。"""

    def renew(self, cookies_str: str, account_id: str = "") -> RenewResult:
        """执行一次完整接口续期（失败自动重试一次）。"""
        log = f"【续期】{account_id} " if account_id else "【续期】"
        if not cookies_str or not cookies_str.strip():
            return RenewResult(False, cookies_str or "", message="Cookie 为空")

        first = self._renew_once(cookies_str, log)
        if first["long_login_refreshed"]:
            return self._to_result(cookies_str, first, log)

        logger.info(f"{log}长登录未续上，2 秒后重试一次")
        time.sleep(2)
        second = self._renew_once(first["new_cookies_str"] or cookies_str, f"{log}[重试]")
        # 重试以第二次为准，但保留第一次已经合并进来的 Cookie 变更
        if second["new_cookies_str"]:
            return self._to_result(cookies_str, second, log)
        return self._to_result(cookies_str, first, log)

    def _to_result(self, original: str, raw: Dict[str, Any], log: str) -> RenewResult:
        ok = bool(raw["long_login_refreshed"])
        new_str = raw["new_cookies_str"] or original
        changed = self._diff_names(original, new_str)
        if ok:
            logger.info(f"{log}接口续期成功，变更字段: {', '.join(changed) or '无'}")
        else:
            logger.warning(f"{log}接口续期失败: {raw['message']}")
        return RenewResult(
            success=ok,
            new_cookies_str=new_str,
            updated_names=changed,
            method="api" if ok else "none",
            message=raw["message"],
            long_login_refreshed=ok,
            details=raw["details"],
        )

    def _renew_once(self, cookies_str: str, log: str) -> Dict[str, Any]:
        """依次调用三个接口，逐步合并 Set-Cookie。"""
        all_headers: List[str] = []
        current = cookies_str
        details: List[str] = []

        # 1. hasLogin.do
        h1 = self._call_has_login_web(current, log)
        if h1["set_cookie_headers"]:
            all_headers.extend(h1["set_cookie_headers"])
            current, _ = CookieStore.merge(current, h1["set_cookie_headers"])
            details.append(f"hasLogin:{len(h1['set_cookie_headers'])}个Cookie")
        else:
            details.append(f"hasLogin:{h1['message'] or '无Set-Cookie'}")

        # 2. silentHasLogin.do
        h2 = self._call_silent_has_login(current, log)
        if h2["set_cookie_headers"]:
            all_headers.extend(h2["set_cookie_headers"])
            current, _ = CookieStore.merge(current, h2["set_cookie_headers"])
            details.append(f"silentHasLogin:{len(h2['set_cookie_headers'])}个Cookie")
        else:
            details.append(f"silentHasLogin:{h2['message'] or '无Set-Cookie'}")

        # 3. setLoginSettings.do —— 唯一决定成败的一步
        long_login = self._call_set_login_settings(current, log)
        if long_login:
            all_headers.extend(long_login)
            details.append(f"setLoginSettings:{len(long_login)}个Cookie")
        else:
            details.append("setLoginSettings:无Set-Cookie")

        # 4. 所有 Set-Cookie 合并回原始 Cookie（而不是 current，避免丢失中间态）
        merged, _ = CookieStore.merge(cookies_str, all_headers)
        # 兜底：若合并后为空（解析失败），退回 current
        if not merged:
            merged = current

        return {
            "new_cookies_str": merged,
            "long_login_refreshed": bool(long_login),
            "message": "接口续期成功" if long_login else "setLoginSettings 未返回 Set-Cookie",
            "details": " → ".join(details),
        }

    # ---------- 三个接口 ----------
    def _call_has_login_web(self, cookies_str: str, log: str) -> Dict[str, Any]:
        """hasLogin.do：从 Cookie 里取 unb / cookie2 / XSRF-TOKEN / _tb_token_ 作为请求参数。"""
        out: Dict[str, Any] = {"set_cookie_headers": [], "message": ""}
        cookies = trans_cookies(cookies_str)
        hid = cookies.get("unb", "")
        if not hid:
            out["message"] = "Cookie 缺少 unb，跳过"
            logger.info(f"{log}Cookie 缺少 unb，跳过 hasLogin.do")
            return out

        xsrf = cookies.get("XSRF-TOKEN", "")
        hsiz = cookies.get("cookie2", "")
        umid = cookies.get("_uab_collina", "") or cookies.get("cna", "")
        csrf = cookies.get("_tb_token_", "")

        page_trace_id = f"21504{int(time.time() * 1000)}{random.randint(100000, 999999)}"
        headers = {
            "accept": "application/json, text/plain, */*",
            "accept-language": "zh-CN",
            "content-type": "application/x-www-form-urlencoded",
            "sec-ch-ua": '"Chromium";v="145", "Not:A-Brand";v="99"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
            "bx-v": "2.5.31",
            "user-agent": _UA,
            "referer": (
                "https://passport.goofish.com/mini_login.htm?lang=zh_cn&appName=xianyu"
                "&appEntrance=web&styleType=vertical&bizParams=&notLoadSsoView=false"
                f"&notKeepLogin=false&isMobile=false&qrCodeFirst=false&stie=77&rnd={random.random()}"
            ),
            "cookie": cookies_str.replace("\n", "").replace("\r", ""),
        }
        if xsrf:
            headers["x-xsrf-token"] = xsrf

        body = (
            f"hid={hid}&ltl=true&appName=xianyu&appEntrance=web"
            f"&_csrf_token={csrf}&umidToken={umid}&hsiz={hsiz}"
            "&bizParams=taobaoBizLoginFrom%3Dweb%26renderRefer%3D"
            "https%253A%252F%252Fwww.goofish.com%252F"
            "&mainPage=false&isMobile=false&lang=zh_CN&returnUrl="
            "&fromSite=77&isIframe=true"
            "&documentReferer=https%3A%2F%2Fwww.goofish.com%2F"
            "&defaultView=hasLogin&umidTag=SERVER&deviceId="
            f"&pageTraceId={page_trace_id}"
        )

        try:
            resp = requests.post(
                _HAS_LOGIN_WEB_URL,
                params={"appName": "xianyu", "fromSite": "77"},
                data=body,
                headers=headers,
                timeout=_TIMEOUT,
                allow_redirects=False,
            )
            out["set_cookie_headers"] = _set_cookie_headers(resp)
            if resp.status_code not in (200, 302, 303):
                out["message"] = f"HTTP {resp.status_code}"
                return out
            out["message"] = self._business_ok(resp.text, "hasLogin.do")
        except requests.RequestException as e:
            out["message"] = f"网络异常: {e}"
            logger.warning(f"{log}hasLogin.do 网络异常: {e}")
        return out

    def _call_silent_has_login(self, cookies_str: str, log: str) -> Dict[str, Any]:
        """silentHasLogin.do：短登录续期，无 body。"""
        out: Dict[str, Any] = {"set_cookie_headers": [], "message": ""}
        headers = {
            "accept": "*/*",
            "accept-language": "zh-CN,zh;q=0.9",
            "cache-control": "no-cache",
            "pragma": "no-cache",
            "priority": "u=1, i",
            "sec-ch-ua": '"Google Chrome";v="146", "Not=A?Brand";v="8"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Win32"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-site",
            "referer": "https://www.goofish.com/",
            "user-agent": _UA,
            "cookie": cookies_str.replace("\n", "").replace("\r", ""),
        }
        params = {
            "documentReferer": "https://www.goofish.com/",
            "appName": "xianyu",
            "appEntrance": "xianyu_sdkSilent",
            "fromSite": "0",
            "ltl": "true",
        }
        try:
            resp = requests.post(
                _SILENT_HAS_LOGIN_URL,
                params=params,
                headers=headers,
                timeout=_TIMEOUT,
                allow_redirects=False,
            )
            out["set_cookie_headers"] = _set_cookie_headers(resp)
            if resp.status_code not in (200, 302, 303):
                out["message"] = f"HTTP {resp.status_code}"
                return out
            out["message"] = self._business_ok(resp.text, "silentHasLogin.do")
        except requests.RequestException as e:
            out["message"] = f"网络异常: {e}"
            logger.warning(f"{log}silentHasLogin.do 网络异常: {e}")
        return out

    def _call_set_login_settings(self, cookies_str: str, log: str) -> List[str]:
        """setLoginSettings.do：status=0 开启/续期长登录，下发新的 havana_lgc2_77。"""
        headers = {
            "accept": "application/json, text/plain, */*",
            "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
            "content-type": "application/x-www-form-urlencoded",
            "referer": "https://www.goofish.com/",
            "sec-ch-ua": '"Google Chrome";v="146", "Not=A?Brand";v="8"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-site",
            "user-agent": _UA,
            "cookie": cookies_str.replace("\n", "").replace("\r", ""),
        }
        try:
            resp = requests.post(
                _SET_LOGIN_SETTINGS_URL,
                params={"fromSite": "77", "appName": "xianyu", "bizEntrance": "web"},
                data="status=0",
                headers=headers,
                timeout=_TIMEOUT,
                allow_redirects=False,
            )
            raw = _set_cookie_headers(resp)
            # 过滤删除型 Set-Cookie
            valid = [sc for sc in raw if "Max-Age=0" not in sc and "1970" not in sc]
            if valid:
                names = [sc.split(";")[0].split("=", 1)[0].strip() for sc in valid if "=" in sc]
                logger.info(f"{log}长登录续期成功，下发: {', '.join(names)}")
            return valid
        except Exception as e:
            logger.warning(f"{log}setLoginSettings.do 异常（不影响主流程）: {e}")
            return []

    # ---------- 工具 ----------
    @staticmethod
    def _business_ok(text: str, tag: str) -> str:
        """解析业务层 success 字段，仅用于日志。"""
        try:
            payload = json.loads(text) if text else {}
            content = payload.get("content") if isinstance(payload, dict) else None
            if isinstance(content, dict) and content.get("success"):
                return "业务成功"
            if isinstance(content, dict):
                msg = content.get("titleMsg") or content.get("retMsg") or content.get("msg")
                return f"业务失败: {msg}" if msg else "业务失败"
            return "响应非 JSON"
        except Exception:
            return f"{tag} 响应无法解析"

    @staticmethod
    def _diff_names(original: str, new: str) -> List[str]:
        if not new or new == original:
            return []
        try:
            old_map = trans_cookies(original) if original else {}
            new_map = trans_cookies(new) if new else {}
            return [k for k, v in new_map.items() if old_map.get(k) != v]
        except Exception:
            return []


_renewer: Optional[CookieRenewer] = None


def get_renewer() -> CookieRenewer:
    global _renewer
    if _renewer is None:
        _renewer = CookieRenewer()
    return _renewer
