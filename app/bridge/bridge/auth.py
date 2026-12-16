"""小米账号认证与会话

token 来源有三个，优先级从高到低：
  1. conf/.mi.token（WebUI 扫码登录 / 之前登录留下）
  2. conf/auth.json（长期根凭据：passToken/userId/deviceId，只增不删）
  3. 账号密码登录（备用；小米风控严格时容易失败）

只要 token 里已有 micoapi 的 serviceToken 就直接用，**不要每次启动都 login()**。

—— 掉线根因（2026-11-05 定位，对照 hanxi/xiaomusic 的 auth.json 方案）——
小米在 `serviceLogin` 给出 location 之后，是靠那次 **带 clientSign 的 GET 回调**
下发凭据的，并且会在这次响应的 Set-Cookie 里**轮换 passToken**。
miservice 的 `_securityTokenService` 只从里面取了 `serviceToken`，把新的 passToken
丢了；下一次续期还用旧的 passToken，服务端一律回 70016「登录验证失败」。
更糟的是 miservice 的 `login()` 一旦在 `self.token["passToken"] = resp["passToken"]`
抛 KeyError，就会 `self.token = None; save_token()` 把文件删掉，我们再用 .bak 把
**已经作废的旧 passToken** 还原回来 —— 从此每次续期都 70016，只能重新扫码。

所以这里做三件事，缺一不可：
  1. 登录/续期时把回调响应的 Set-Cookie 全收下，轮换后的 passToken 立刻落盘；
  2. 另存一份 auth.json 根凭据（xiaomusic 同款），miservice 碰不到它；
  3. 失败后不再用 .bak 无条件覆盖，避免把刚轮换的新凭据冲掉。
"""
import asyncio
import base64
import hashlib
import json
import logging
import os
import random
import shutil
import time
from urllib.parse import quote

from aiohttp import ClientSession
from miservice import MiAccount, MiNAService

log = logging.getLogger("auth")

SID = "micoapi"

# micoapi 的 serviceToken 服务端只有 24 小时有效期。旧版每 12 小时强制续一次，
# 等于每天多两次"服务端可能轮换 passToken、我们又可能抓不到"的赌博，越续越掉。
# 2026-11-25 改成按需续期：
#   ① 探活拿到 401/403 才续；② 或 serviceToken 超龄（> TTL - MARGIN）才续。
SERVICE_TOKEN_TTL = 24 * 3600
REFRESH_MARGIN = 3600
REFRESH_FIRST = 600           # 启动后等 10 分钟再开始巡检，避开启动登录
REFRESH_MIN_GAP = 3600        # 401 触发的补救续期，最短间隔 1 小时
PROBE_EVERY = 900             # 每 15 分钟探一次活
DEAD_AFTER = 3                # 同一份 passToken 被拒 3 次即拉黑，不再重试
BACKUP_KEEP = 5               # 已轮换掉的根凭据，留最近 5 份给下一个进程冷启动

# 固定设备指纹（2026-12-16）：miservice 每次 serviceLogin 都随机换 UA，
# 扫码登录那边也是每次随机。passToken 是绑设备指纹的长期凭据，指纹一直
# 漂移只会招风控、缩短它的寿命。这里与 mi_login._ua() 用同一个固定串，
# 让扫码签发、续期、mina 请求看起来始终是同一台设备。
FIXED_UA = (
    "Android-15-11.0.701-Xiaomi-23046RP50C-OS2.0.212.0.VMYCNXM-"
    "A3F90C1E7B4D28F6A1C05E93B7D42F86C19A5E07-CN-"
    "5E81B3D7A09C42F68D1E5B307A9C4F62-C47A09E2B65D183F9A02C7E54B8D3160-"
    "SmartHome-MI_APP_STORE-"
    "71D5A8C03F96B24E6A1D807C3F95B2E48A6C01D7|"
    "E209B7D41A85C63F0D92E7B518A4C06F3D81A295|xK9pQ2mZ8vL4nR7t-64"
)


class _FixedUA:
    """顶替 miservice 的 fake_useragent：.random 永远返回同一个 UA"""

    @property
    def random(self):
        return FIXED_UA


class Auth:
    # ---------- 失效凭据黑名单 ----------
    # 一旦同一个 passToken 被小米判 70016，它就永久没用了。继续拿它去登录
    # 只会：a) 刷接口触发风控；b) 掩盖真实状态（让人以为还在自动续期）。
    # 所以记进 conf/.mi.dead.json，按指纹比对，永不复活。
    def _dead_path(self):
        return os.path.join(os.path.dirname(self.token_path), ".mi.dead.json")

    @staticmethod
    def _fp(text):
        return hashlib.sha1(str(text or "").encode()).hexdigest()[:12]

    def _dead_load(self):
        try:
            with open(self._dead_path(), encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _dead_save(self, d):
        try:
            path = self._dead_path()
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except OSError as e:
            log.warning("写失效凭据表失败：%s", e)

    def _dead_count(self, pass_token):
        if not pass_token:
            return 0
        return int(self._dead_load().get(self._fp(pass_token), {}).get("n", 0))

    def _is_dead(self, pass_token):
        if not pass_token:
            return False
        return self._dead_count(pass_token) >= DEAD_AFTER

    def _mark_dead(self, pass_token, why=""):
        """记一次失效；达到 DEAD_AFTER 次就永久拉黑"""
        if not pass_token:
            return False
        fp = self._fp(pass_token)
        d = self._dead_load()
        rec = d.get(fp) or {}
        rec["n"] = int(rec.get("n", 0)) + 1
        rec["at"] = int(time.time())
        rec["why"] = str(why)[:120]
        d[fp] = rec
        self._dead_save(d)
        if rec["n"] >= DEAD_AFTER:
            log.error("passToken %s 连续被拒 %d 次，已列入黑名单，不再用于续期",
                      fp, rec["n"])
        return rec["n"] >= DEAD_AFTER

    def _mark_alive(self, pass_token):
        """登录成功：把这个指纹的失败计数清掉"""
        if not pass_token:
            return
        fp = self._fp(pass_token)
        d = self._dead_load()
        if fp in d:
            d.pop(fp, None)
            self._dead_save(d)

    def __init__(self, cfg):
        self.cfg = cfg
        self.session = None
        self.account = None
        self.mina = None
        self.token_path = cfg.abspath(cfg.mi.get("token_store") or "./conf/.mi.token")
        # 登录熔断：失败多次后冷却，避免每轮轮询都去撞小米风控
        self._login_fail_count = 0
        self._login_block_until = 0.0
        self.last_auth_error = ""
        self._refresh_task = None
        self._refresh_block_until = 0.0
        self.last_refresh_ok = 0
        self._last_auth_ok = 0      # 上次登录/续期成功的时间
        self._last_rotate_at = 0    # 上次抓到 passToken 轮换的时间
        self.refresh_needs_login = False
        # 登录单飞锁（2026-12-16）：巡检续期、401 补救、监听重连、请求被拒
        # 重登四条路以前能同时进 _try_login，共用一个 cookie jar 还互相
        # clear()，轮换 cookie 可能在半路被清掉，存下的旧 passToken 随即
        # 被小米判 70016。所有登录/续期/扫码重载统一过这把锁。
        self._login_lock = asyncio.Lock()
        self._login_owner = None    # 当前持锁的 task，防同任务重入死锁

    async def start(self):
        self.session = ClientSession()
        os.makedirs(os.path.dirname(self.token_path), exist_ok=True)
        self._new_account()

        if self.has_service_token:
            log.info("复用已有 serviceToken（跳过登录），userId=%s", self.user_id)
            # A token file can outlive the service-side 24-hour validity while
            # the container is stopped.  Probe once at startup, and refresh
            # immediately when it answers 401/403 instead of waiting ten
            # minutes for the periodic loop.
            self.mina = MiNAService(self.account)
            try:
                await self._check_online()
                if self.has_service_token:
                    self.last_auth_error = ""
                    self._login_fail_count = 0
                    self._last_auth_ok = int(time.time())
            except Exception as e:
                log.warning("启动认证探活失败（保留本地凭据）：%s", e)
        else:
            log.info("没有可用 serviceToken，尝试登录一次")
            if not await self._try_login():
                # 不再抛异常退出：退出会导致容器反复重启、WebUI 也跟着没了，
                # 用户连"扫码登录"的入口都打不开。降级运行，让 WebUI 可用。
                log.error("小米账号未登录，语音链路不可用。"
                          "处理办法：打开 WebUI → 账号 → 扫码登录。")
            else:
                self._last_auth_ok = int(time.time())

        # Verify the actual device endpoint.  The refresh probe can mark an
        # expired passToken as an error even while serviceToken still works.
        if self.has_service_token:
            try:
                await MiNAService(self.account).device_list()
                self.last_auth_error = ""
                self._login_fail_count = 0
                self._last_auth_ok = int(time.time())
            except Exception as e:
                log.warning("启动设备探活失败：%s", str(e)[:120])

        self.mina = MiNAService(self.account)
        self._start_refresher()
        return self

    # ---------- serviceToken 自动续期 ----------
    def _start_refresher(self):
        if self._refresh_task and not self._refresh_task.done():
            return
        try:
            self._refresh_task = asyncio.create_task(self._refresh_loop())
        except RuntimeError:                   # 没有事件循环（脚本模式）就跳过
            self._refresh_task = None

    async def _refresh_loop(self):
        await asyncio.sleep(REFRESH_FIRST)
        while True:
            try:
                if not self.has_service_token:
                    await self.ensure_login()
                elif (self._token_age() >= SERVICE_TOKEN_TTL - REFRESH_MARGIN
                      or (self._last_auth_ok and time.time() - self._last_auth_ok
                          >= SERVICE_TOKEN_TTL - REFRESH_MARGIN)):
                    await self._refresh_once("serviceToken 超龄")
                else:
                    await self._check_online()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("认证后台巡检异常：%s", e)
            await asyncio.sleep(PROBE_EVERY)

    async def _needs_refresh(self):
        """只在 serviceToken 快到期时才主动续，续一次就少一次轮换风险"""
        if not self.has_service_token:
            return False
        return self._token_age() >= SERVICE_TOKEN_TTL - REFRESH_MARGIN

    def _token_age(self):
        """serviceToken 用了多久（秒）；没有 saveTime 就退回文件 mtime"""
        ts = (self.token or {}).get("saveTime")
        if isinstance(ts, (int, float)) and ts > 1e12:
            return max(0.0, time.time() - ts / 1000.0)
        try:
            return max(0.0, time.time() - os.stat(self.token_path).st_mtime)
        except OSError:
            return 0.0

    async def _probe_once(self):
        """调一次 device_list：401 才续期；已拉黑的凭据直接不探，避免刷接口"""
        pt = str((self.token or {}).get("passToken") or "")
        if pt and self._is_dead(pt):
            # The device token can still be usable while passToken is dead.
            # Only refresh when the actual device API rejects it.
            pt = ""
        try:
            await self.mina.device_list()
        except Exception as e:
            msg = str(e)
            if "401" in msg or "403" in msg or "Unauthorized" in msg:
                log.warning("巡检发现 token 已失效（401），尝试续期")
                await self._refresh_once("巡检 401")
            # 其它异常（网络抖动）不管

    async def _refresh_once(self, why=""):
        """用 passToken 静默换一个新的 serviceToken（不重启、不掉线）"""
        root = self._root_token()
        tok = self.token if isinstance(self.token, dict) else {}
        pt = str(tok.get("passToken") or root.get("passToken") or "")
        if not pt:
            log.info("跳过续期（%s）：没有 passToken，需要扫码登录", why)
            return False
        if self._is_dead(pt) and (not root.get("passToken")
                                  or self._is_dead(root.get("passToken"))):
            log.warning("跳过续期（%s）：passToken 已失效且无备用凭据，等扫码登录", why)
            self.last_auth_error = "passToken 已失效，需要扫码登录"
            self.refresh_needs_login = True
            return False
        before = self.service_token
        ok = await self._try_login()
        # _try_login 失败时可能已经重建了 account，mina 必须一起换掉，
        # 否则后续请求还挂在那个 token 被清空的老对象上。
        try:
            self.mina = MiNAService(self.account)
        except Exception:
            pass
        if ok:
            self.last_refresh_ok = int(time.time())
            changed = self.service_token != before
            # 两种结果分开写。旧日志是「续期成功（请求被拒）」——括号里是
            # 触发原因、不是结果，读日志的人根本分不清成没成（2026-11-29 实测）。
            if changed:
                log.info("serviceToken 续期成功（触发原因：%s），已换新 token，"
                         "有效期约 %d 小时", why or "手动",
                         (SERVICE_TOKEN_TTL - REFRESH_MARGIN) // 3600)
            else:
                log.warning("serviceToken 续期接口受理了，但 token 没变（触发原因：%s）。"
                            "若随后仍报 401，说明凭据已经失效，需要扫码登录",
                            why or "手动")
        else:
            log.warning("serviceToken 续期失败（触发原因：%s）：%s",
                        why, self.last_auth_error)
        return ok

    def kick_refresh(self, why="请求被拒"):
        """401 时的补救：异步补一次续期，不阻塞当前请求"""
        if time.time() < self._refresh_block_until:
            return
        self._refresh_block_until = time.time() + REFRESH_MIN_GAP
        try:
            asyncio.create_task(self._refresh_once(why))
        except RuntimeError:
            pass

    def _new_account(self):
        # 先修文件、再构造 MiAccount：MiAccount 构造时就会读 token，
        # 顺序反了的话第一次判断 has_service_token 仍然为假，会白跑一次登录。
        self._normalize_token_file()
        self.account = MiAccount(
            self.session,
            self.cfg.mi.get("account", ""),
            self.cfg.mi.get("password", ""),
            self.token_path,
        )
        # 固定 UA：miservice 每次 serviceLogin 都随机换，见 FIXED_UA 注释
        self.account.ua = _FixedUA()
        self.account.now_ua = FIXED_UA
        self._normalize_token()
        self._adopt_root()          # auth.json 里有、.mi.token 里没有的字段补齐
        # Local token rotation is authoritative here.  miservice's own login
        # path drops serviceToken when code 0 omits passToken; do not expose it
        # to normal device requests.
        self._wrap_login()
        self._protect_token_file()
        self._patch_mi_request()

    # ---------- 对 miservice 的两处压制 ----------
    # miservice.miaccount 里有两段危险逻辑：
    #   mi_request: `if (token and sid in token) or await self.login(sid)`  → 每个请求都可能同步登录
    #                `if status == 401: self.token = None; 递归重试`        → 一次 401 把内存 token 清空
    #   login:       失败时 `self.token = None` + `save_token()`            → 把磁盘 token 也写空
    # 三者叠加 = 一次 401 之后，每个请求都触发一次必定失败的登录，永不恢复
    # （2026-10-28 19:14 起 6.5 小时刷了 3 万条，就是这条链）。这里逐个按住。

    def _wrap_login(self):
        """给 account.login 套一层：有 token 就不登，冷却期内直接返回 False"""
        if getattr(self.account, "_xb_login_wrapped", False):
            return
        real = self.account.login
        auth = self

        async def patched(sid, *a, **kw):
            # 已经有可用 token 时，miservice 不该再登（否则等于每请求一次登录）
            if auth.has_service_token:
                return True
            if time.time() < auth._login_block_until:
                return False                      # 冷却中：不发请求、不写文件、不打日志
            return await auth._try_login(sid)

        # Never invoke miservice.login through a device request.  It rotates
        # serviceToken and can erase the token file before our callback code
        # saves the refreshed credential.
        self.account.login = patched
        self.account._xb_login_wrapped = True
        self._real_login = real

    def _patch_mi_request(self):
        """401 之后 miservice 会把 token 置 None，这里按黑名单补回来"""
        if getattr(self.account, "_xb_req_wrapped", False):
            return
        real = self.account.mi_request
        auth = self

        async def patched(sid, url, data, headers, relogin=True):
            try:
                return await real(sid, url, data, headers, relogin)
            except Exception:
                if not auth.has_service_token:
                    # miservice 已把 token 清成 None：只从 auth.json 补，
                    # 且补的是「没被拉黑」的那份；补不上就让登录逻辑接手
                    auth._restore_from_root()
                # token 还在但服务端说不行，多半是 24 小时到期：拿 passToken 换新的
                auth.kick_refresh("请求被拒")
                raise

        self.account.mi_request = patched
        self.account._xb_req_wrapped = True

    def _protect_token_file(self):
        """Stop miservice's unconditional cleanup from deleting our credential."""
        store = getattr(self.account, "token_store", None)
        if not store or getattr(store, "_xb_protected", False):
            return
        real = store.save_token

        async def protected(token=None):
            if token:
                await real(token)
            else:
                log.warning("已拦截 miservice 清空凭据文件的请求")

        store.save_token = protected
        store._xb_protected = True

    async def _check_online(self):
        """Probe the actual device API while keeping the local token authoritative."""
        await self._probe_once()
        if self.has_service_token:
            try:
                await MiNAService(self.account).device_list()
                self.last_auth_error = ""
                self._login_fail_count = 0
            except Exception:
                pass

    # ---------- 根凭据 ----------
    def _root_candidates(self):
        """只认 auth.json。.mi.token.bak 不再作为恢复源：
        它在 _try_login 里是把「当前」文件复制过去的，永远等于当前值，
        拿它恢复等于把刚失效的凭据再塞回内存 —— 2026-11-25 实测这样刷了 918 次
        「已从 .mi.token.bak 恢复内存 token」，把熔断整个绕过。"""
        return [os.path.join(os.path.dirname(self.token_path), "auth.json")]

    def _restore_from_root(self):
        """从 auth.json 恢复内存 token（含 micoapi 键），返回是否恢复成功"""
        for path in self._root_candidates():
            try:
                with open(path, encoding="utf-8") as f:
                    d = json.load(f)
            except (OSError, ValueError):
                continue
            if not isinstance(d, dict):
                continue
            if not d.get(SID):
                st, ss = d.get("serviceToken"), d.get("ssecurity")
                if isinstance(st, str) and st and isinstance(ss, str) and ss:
                    d[SID] = [ss, st]
                else:
                    continue
            pt = str(d.get("passToken") or "")
            if pt and self._is_dead(pt):
                log.info("auth.json 的 passToken 已失效（黑名单），不再恢复")
                continue
            self.account.token = d
            log.info("已从 %s 恢复内存 token", os.path.basename(path))
            return True
        return False

    def _normalize_token_file(self):
        """磁盘上的「扁平」token 就地补成 miservice 结构（幂等）"""
        try:
            with open(self.token_path, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict) or raw.get(SID):
            return
        st, ss = raw.get("serviceToken"), raw.get("ssecurity")
        if not (isinstance(st, str) and st and isinstance(ss, str) and ss):
            return
        raw[SID] = [ss, st]
        try:
            tmp = self.token_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(raw, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.token_path)
            log.info("已把扁平 token 规范化为 miservice 格式（文件）")
        except OSError as e:
            log.warning("规范化 token 失败：%s", e)

    def _normalize_token(self):
        """把「扁平」token 补成 miservice 要的结构。

        有些来源（XiaoMusic 导出、早期脚本）把 serviceToken/ssecurity 直接放在顶层，
        没有 `micoapi: [ssecurity, serviceToken]` 这个键。这种情况下 has_service_token
        永远为假，于是每轮轮询都去登录一次 —— 2026-10-29 就是这样刷了 3 万条报错。
        """
        t = self.account.token
        if not isinstance(t, dict) or t.get(SID):
            return
        st, ss = t.get("serviceToken"), t.get("ssecurity")
        if isinstance(st, str) and st and isinstance(ss, str) and ss:
            t[SID] = [ss, st]
            try:
                self.account.token_store.save_token(t)
                log.info("已把扁平 token 规范化为 miservice 格式（补 %s 键）", SID)
            except Exception as e:
                log.warning("规范化 token 落盘失败：%s", e)

    async def reload(self):
        """扫码登录写入新 token 后热生效，不用重启容器

        与登录/续期共用单飞锁：续期正拿旧凭据跑到一半时扫码重载换掉
        account 对象，两边会互相覆盖 token。
        """
        if self._login_owner is asyncio.current_task():
            return await self._reload_locked()
        async with self._login_lock:
            self._login_owner = asyncio.current_task()
            try:
                return await self._reload_locked()
            finally:
                self._login_owner = None

    async def _reload_locked(self):
        self._new_account()
        self.mina = MiNAService(self.account)
        pt = str((self.account.token or {}).get("passToken") or "")
        if self.has_service_token:
            # 扫码意味着拿到了一份全新的凭据：旧的失败计数/冷却/黑名单都要清，
            # 否则 status() 还会因为历史 last_auth_error 继续报「未登录」。
            self._login_fail_count = 0
            self._login_block_until = 0.0
            self.last_auth_error = ""
            self.refresh_needs_login = False
            self._last_auth_ok = int(time.time())
            self._mark_alive(pt)
            # 扫码写文件走的是 mi_login._save_token，不经过 _persist，
            # 所以这里补一次同步，否则 mijia 那边永远收不到新凭据。
            root = self._root_token()
            if root.get("passToken"):
                self._share_to_mijia(root, self.token or {})
        log.info("认证已重载，userId=%s 有 serviceToken=%s",
                 self.user_id, self.has_service_token)
        return self.has_service_token

    async def login_password(self, account, password):
        """账号密码登录（备用通道）。成功后写回配置，便于下次自动续期。"""
        if not account or not password:
            return {"ok": False, "error": "账号和密码都要填"}
        self.cfg.set("mi", "account", value=account)
        self.cfg.set("mi", "password", value=password)
        self.cfg.save()

        self._new_account()
        # 强制走账号密码流程，不要拿旧 token 短路
        self.account.token = {"deviceId": "".join(
            random.choices("0123456789ABCDEF", k=16))}
        ok = await self.account.login(SID)
        if not ok:
            self.mina = MiNAService(self.account) if self.has_service_token else self.mina
            return {"ok": False,
                    "error": "登录失败：多为小米风控（滑块/短信验证）。建议改用扫码登录。"}
        self.mina = MiNAService(self.account)
        self._last_auth_ok = int(time.time())
        self._mark_alive(str((self.account.token or {}).get("passToken") or ""))
        return {"ok": True, "user_id": self.user_id}

    # ---------- 信息 ----------
    @property
    def has_service_token(self):
        t = self.account.token if self.account else None
        return bool(t and isinstance(t.get(SID), (list, tuple)) and len(t[SID]) > 1
                    and t[SID][1])

    def status(self):
        """给 WebUI 用的登录态摘要（不暴露 token 本体）"""
        st = os.stat(self.token_path) if os.path.isfile(self.token_path) else None
        pt = str((self.token or {}).get("passToken") or "")
        dead = bool(pt) and self._is_dead(pt)
        # A rejected refresh credential does not invalidate an otherwise usable
        # device serviceToken.  Keep both facts visible: account access is
        # ready while refresh_needs_login tells the user to scan before expiry.
        refresh_needs_login = (self.refresh_needs_login or dead
                               or not self.has_service_token)
        # passToken is the refresh credential; serviceToken is the active API
        # credential.  Keep the former warning independent from availability.
        _ok = self.has_service_token and not (
            self.last_auth_error and not refresh_needs_login)
        if self.has_service_token and refresh_needs_login:
            _ok = True
        auth_error = ("" if _ok else (self.last_auth_error
                      or ("passToken 已失效，需要扫码登录" if dead
                          else "登录态已失效，请扫码登录")))
        if _ok and refresh_needs_login:
            auth_error = "设备当前可用；账号续期凭据已失效，请在 serviceToken 到期前重新登录"
        return {
            "logged_in": _ok,
            "needs_login": not _ok,
            "auth_error": auth_error,
            "login_retry_in": max(0, int(self._login_block_until - time.time())),
            "user_id": self.user_id,
            "account": self.cfg.mi.get("account", ""),
            "has_password": bool(self.cfg.mi.get("password")),
            "token_path": self.token_path,
            "token_updated": int(st.st_mtime) if st else 0,
            "pass_token_fp": self._fp(pt) if pt else "",
            "pass_token_dead": dead,
            "refresh_needs_login": refresh_needs_login,
            "pass_token_fail_count": self._dead_count(pt),
            "service_token_age_h": round(self._token_age() / 3600.0, 1),
            "last_auth_ok": int(self._last_auth_ok),
            "last_rotate_at": int(self._last_rotate_at),
            "dead_token_count": len(self._dead_load()),
            "device_id": self.cfg.device.get("device_id", ""),
            "sid": SID,
        }

    @property
    def token(self):
        return self.account.token if self.account else None

    @property
    def user_id(self):
        t = self.token or {}
        return str(t.get("userId", ""))

    @property
    def service_token(self):
        t = self.token or {}
        pair = t.get(SID)
        return pair[1] if isinstance(pair, (list, tuple)) and len(pair) > 1 else ""

    def conversation_cookies(self, device_id):
        return {
            "deviceId": device_id,
            "serviceToken": self.service_token,
            "userId": self.user_id,
        }

    async def ensure_login(self):
        """没有 serviceToken 才尝试登录，且失败后要冷却。

        原来的写法是「没有 token 就 login()」，但监听循环 0.6 秒一轮：
        小米一旦要求验证码（87001），就会变成每 0.6 秒撞一次、每次打一条 ERROR +
        traceback，而且 miservice 登录失败会把 token 置 None 并写空文件。
        2026-10-28 19:14 起刷了 3 万条、15MB 日志，凭据也被清掉。
        """
        if self.has_service_token:
            return True

        now = time.time()
        if now < self._login_block_until:
            return False                       # 冷却中，安静跳过

        ok = await self._try_login()
        return ok

    def _root_token(self):
        """auth.json 里的长期凭据（passToken/userId/deviceId/cUserId），只读，永不写回缓存"""
        path = os.path.join(os.path.dirname(self.token_path), "auth.json")
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            return {}
        if not isinstance(d, dict):
            return {}
        return {k: d[k] for k in
                ("passToken", "userId", "deviceId", "cUserId") if d.get(k)}

    def _credential_candidates(self):
        """Return root credentials newest first, without putting secrets in logs.

        The server rotates passToken during refresh.  If a process dies while
        `.mi.token` still holds the previous serviceToken, auth.json holds one
        newer credential; older retained credentials provide the next fallback
        when a network response was lost after rotation.
        """
        paths = [os.path.join(os.path.dirname(self.token_path), "auth.json")]
        bakdir = os.path.join(os.path.dirname(self.token_path), "auth-history")
        try:
            names = sorted(os.listdir(bakdir), reverse=True)
        except OSError:
            names = []
        paths.extend(os.path.join(bakdir, n) for n in names[:BACKUP_KEEP + 2])
        out = []
        seen = set()
        for path in paths:
            try:
                with open(path, encoding="utf-8") as f:
                    d = json.load(f)
            except (OSError, ValueError):
                continue
            if not isinstance(d, dict):
                continue
            pt = str(d.get("passToken") or "")
            if not pt or pt in seen or self._is_dead(pt):
                continue
            seen.add(pt)
            rec = {k: d[k] for k in
                   ("passToken", "userId", "deviceId", "cUserId") if d.get(k)}
            rec["_source"] = path
            out.append(rec)
        return out

    def _next_root(self, avoid=""):
        """Pick the newest non-dead credential different from ``avoid``."""
        for rec in self._credential_candidates():
            if rec.get("passToken") != avoid:
                return rec
        return {}

    async def _mi_login(self, sid=SID):
        """自己走一遍 serviceLogin，绕开 miservice 的 KeyError 和丢 cookie

        三个关键点：
        1. miservice 里 self.token["passToken"] = resp["passToken"]，小米在
           「passToken 无需轮换」时不返回该字段 → KeyError → 判成登录失败。
        2. miservice 的 _securityTokenService 只读 r.cookies["serviceToken"]，
           把同一次响应里 Set-Cookie 的**新 passToken / cUserId** 全丢了。
        3. 上面两步叠加：新 passToken 没落盘，下次还用旧的 → 70016。

        2026-11-25 补：passToken 轮换除了回调的 Set-Cookie，还可能出现在
        serviceLogin 响应体里（passToken 字段）或 serviceLogin 的 Set-Cookie
        里。三处都扫，指纹一变就记日志并立即落盘。

        返回 (state, detail)，state 属于 {"ok", "need_password", "fail"}。
        """
        acc = self.account
        if not isinstance(acc.token, dict):
            acc.token = {}
        tok = acc.token
        tok.setdefault("deviceId", "".join(random.choices("0123456789ABCDEF", k=16)))
        old_pt = str(tok.get("passToken") or "")

        # 登录前清一次 cookie jar：上一轮 401 残留的 serviceToken/cUserId
        # 会盖在回调响应上，xiaomusic 的 _patch_account 也是这么干的
        try:
            acc.session.cookie_jar.clear()
        except Exception:
            pass

        resp = await acc._serviceLogin(f"serviceLogin?sid={sid}&_json=true")
        # serviceLogin 响应的 Set-Cookie 只落在 cookie jar 里（miservice 不
        # 返回）。登录前刚清过 jar，此刻 jar 里的就是这一跳种下的，先快照，
        # 后面回调每一跳的新值再覆盖它——顺序即新旧，最新者胜。
        jar = {}
        try:
            for c in acc.session.cookie_jar:
                jar[c.key] = c.value
        except Exception:
            pass
        code = resp.get("code")
        if code != 0:
            # 70016 = passToken 被服务端判死。必须记账，否则会无限重试
            if str(code) == "70016" and old_pt:
                self._mark_dead(old_pt,
                                "70016 " + str(resp.get("description", ""))[:60])
            return "need_password", f"code={code} {resp.get('description', '')}".strip()
        if not (resp.get("location") and resp.get("nonce") and resp.get("ssecurity")):
            return "fail", "响应缺少 location/nonce/ssecurity"

        tok["userId"] = resp.get("userId") or tok.get("userId")
        rotated = False
        # 位置 1：serviceLogin 响应体里的 passToken
        if resp.get("passToken") and resp["passToken"] != tok.get("passToken"):
            tok["passToken"] = resp["passToken"]
            rotated = True

        ssecurity = resp["ssecurity"]
        nsec = "nonce=" + str(resp["nonce"]) + "&" + ssecurity
        sign = base64.b64encode(hashlib.sha1(nsec.encode()).digest()).decode()
        location = resp["location"]
        # 位置 2：回调每一跳的 Set-Cookie（含 clientSign 的 GET）。
        # 旧实现只读最终响应的 r.cookies，再用 setdefault 从 cookie jar
        # 补——中间重定向跳种下的新 passToken 可能被 jar 里的旧值盖住，
        # 这正是"轮换从没抓到过"的嫌疑点（2026-12-16）。现在按
        # history（旧→新）+ 最终响应顺序逐跳覆盖，最新者胜。
        url = location + ("&" if "?" in location else "?") + "clientSign=" + quote(sign)
        service_token = ""
        try:
            async with acc.session.get(url) as r:
                for resp_hop in list(r.history) + [r]:
                    for key, morsel in resp_hop.cookies.items():
                        jar[key] = (morsel.value if hasattr(morsel, "value")
                                    else str(morsel))
                if jar.get("serviceToken"):
                    service_token = jar["serviceToken"]
                else:                                  # 少数情况下走 body
                    text = await r.text()
                    service_token = (text.strip()
                                     if text.strip() and len(text) < 512 else "")
        except Exception as e:
            log.warning("取 serviceToken 回调异常：%s", e)
            service_token = ""
        # cookie jar 兜底：只补前面没收到的键，绝不覆盖已收到的新值
        try:
            for c in acc.session.cookie_jar:
                jar.setdefault(c.key, c.value)
        except Exception:
            pass
        # 只记 cookie 名不记值：下次再掉线时能直接看出小米到底下发了什么
        log.info("续期回调 cookie：%s", ",".join(sorted(jar)) or "无")
        if not service_token:
            return "fail", "回调里没有 serviceToken"

        # 位置 3：把 jar 里轮换后的 passToken / cUserId 收下
        for k in ("passToken", "cUserId", "userId", "yetAnotherServiceToken"):
            v = jar.get(k) or ""
            if not v:
                continue
            if k == "passToken" and v == old_pt and tok.get(k) not in ("", v):
                # jar 里是旧值回声，响应体已经给了新值，别把轮换冲掉
                continue
            if k == "userId":
                tok["userId"] = v
            elif tok.get(k) != v:
                if k == "passToken":
                    rotated = True
                tok[k] = v
        if rotated:
            self._last_rotate_at = int(time.time())
            log.info("小米轮换了 passToken（%s → %s），已立即落盘",
                     self._fp(old_pt), self._fp(tok.get("passToken")))

        tok[sid] = (ssecurity, service_token)
        tok["saveTime"] = int(time.time() * 1000)
        acc.token = tok
        # 成功点就在这里，顺手把登录态标记干净（scanner/续期两条路都会经过）
        self._last_auth_ok = int(time.time())
        self._login_fail_count = 0
        self._persist(tok)
        return "ok", ""

    # ---------- 落盘 ----------
    def _persist(self, tok):
        """原子写 .mi.token + auth.json（根凭据，只增不删）+ 同步给 mijia-mcp"""
        dirname = os.path.dirname(self.token_path)
        try:
            tmp = self.token_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(tok, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.token_path)
            try:
                os.chmod(self.token_path, 0o600)
            except OSError:
                pass
        except OSError as e:
            log.warning("写 .mi.token 失败：%s", e)

        root = {k: tok.get(k) for k in
                ("passToken", "userId", "deviceId", "cUserId", "saveTime") if tok.get(k)}
        if not root.get("passToken"):
            return
        path = os.path.join(dirname, "auth.json")
        try:
            try:
                with open(path, encoding="utf-8") as f:
                    old = json.load(f)
                if isinstance(old, dict):
                    old_pt = str(old.get("passToken") or "")
                    new_pt = str(root.get("passToken") or "")
                    if old_pt and old_pt != new_pt:
                        hist = os.path.join(dirname, "auth-history")
                        os.makedirs(hist, exist_ok=True)
                        stamp = time.strftime("%Y%m%d-%H%M%S")
                        hpath = os.path.join(
                            hist, "auth-%s-%s.json" % (stamp, self._fp(old_pt)))
                        tmp_old = hpath + ".tmp"
                        with open(tmp_old, "w", encoding="utf-8") as f:
                            json.dump(old, f, ensure_ascii=False, indent=2)
                        os.replace(tmp_old, hpath)
                        try:
                            os.chmod(hpath, 0o600)
                        except OSError:
                            pass
                        olds = sorted(os.listdir(hist), reverse=True)
                        for name in olds[BACKUP_KEEP:]:
                            try:
                                os.remove(os.path.join(hist, name))
                            except OSError:
                                pass
                    root = {**old, **root}
            except (OSError, ValueError):
                pass
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(root, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except OSError as e:
            log.warning("写 auth.json 失败：%s", e)

        self._share_to_mijia(root, tok)

    def _share_to_mijia(self, root, tok):
        """把新 passToken 交给 mijia-mcp，让它自己去换自己的 serviceToken。

        为什么不直接写它的 auth.json：
          ① bridge 对 /vol1/1000/工作台/mijia-mcp/data 是只读挂载，写不了；
          ② 两边 sid 不同（bridge 是 micoapi，mijia 是 mijia），serviceToken
             互不通用，硬塞过去只会让它的 mijia 接口 401，反而砸掉现有 15 台设备；
          ③ mijia 只需要 passToken 就能在 serviceToken 失效时自己续。
        所以这里只推送 passToken 这一个账号级字段，由它自己完成换取。
        """
        base = str(self.cfg.mi.get("share_mijia_url") or "").strip()
        pt = str(root.get("passToken") or "")
        if not base or not pt:
            return
        if self._is_dead(pt):
            return
        payload = json.dumps({
            "passToken": pt,
            "userId": root.get("userId"),
            "cUserId": root.get("cUserId"),
        })
        try:
            asyncio.create_task(self._push_mijia(base.rstrip("/") + "/api/adopt", payload))
        except RuntimeError:
            pass

    async def _push_mijia(self, url, payload):
        """后台推送，失败只记日志 —— 绝不能因为同步失败影响自己的登录"""
        try:
            async with self.session.post(
                    url, data=payload,
                    headers={"Content-Type": "application/json"},
                    timeout=10) as resp:
                body = (await resp.text())[:200]
                status = resp.status
        except Exception as e:
            # mijia-mcp 早就不部署了（能力已并进控制台本体，见 mijia.py），
            # 但 config 里残留的 share_mijia_url 还在，于是每次 token 续期都
            # 刷一条 WARNING（2026-11-28 18:59 实测）。这里只警告一次，
            # 之后再失败降成 debug，别把日志淹掉。
            if not getattr(self, "_share_warned", False):
                self._share_warned = True
                log.warning("推送凭据给 mijia-mcp 失败（只提示一次）：%s: %s"
                            "；不需要这个服务就把 config 里的"
                            " mi.share_mijia_url 删掉",
                            type(e).__name__, str(e)[:100])
            else:
                log.debug("推送凭据给 mijia-mcp 仍失败：%s", type(e).__name__)
            return
        if status == 200:
            log.info("已把 passToken 交给 mijia-mcp（%s）", body)
        else:
            log.warning("mijia-mcp 拒收凭据（%s）：%s", status, body)

    def _adopt_root(self, force=False):
        """把 auth.json 的长期凭据并进内存 token；force 时以文件为准

        返回是否真的换了 passToken（用于「服务端说 70016，换份凭据再试一次」）。
        """
        root = self._root_token()
        if not root:
            return False
        t = self.account.token if isinstance(self.account.token, dict) else {}
        changed = False
        for k, v in root.items():
            if force or not t.get(k):
                if k == "passToken" and t.get(k) and t.get(k) != v:
                    changed = True
                t[k] = v
        self.account.token = t
        return changed

    async def _try_login(self, sid=SID):
        """登录单飞入口（2026-12-16）：同一时刻只允许一轮登录/续期。

        排队等锁的调用如果发现等锁期间已经有人续成功，直接复用结果，
        不再多跑一轮 serviceLogin——每多跑一轮就多一次轮换风险。
        同一 task 重入（续期中途探活触发 relogin）直接返回 False，
        避免自锁死。
        """
        task = asyncio.current_task()
        if self._login_owner is task:
            log.debug("登录重入已拦截（同一 task）")
            return False
        queued_at = time.time()
        async with self._login_lock:
            if (self._last_auth_ok > queued_at and self.has_service_token):
                log.info("等锁期间已有人续期成功，跳过重复登录")
                return True
            self._login_owner = task
            try:
                return await self._try_login_locked(sid)
            finally:
                self._login_owner = None

    async def _try_login_locked(self, sid=SID):
        """尝试登录一次（持锁调用，见 _try_login）

        2026-11-25 起不再写 .mi.token.bak：它的作用是「内存被清空时兜底」，
        但这个文件永远等于当前值（每次进来就是 cp 当前文件），根本救不回旧凭据，
        反而在 401 循环里被反复塞回内存、绕过熔断。改成黑名单 + auth.json。
        """
        self._adopt_root()

        pt = str((self.account.token or {}).get("passToken") or "")
        if pt and self._is_dead(pt):
            # 换根凭据里另一份没被拉黑的再试。旧实现调用 force=True，
            # auth.json 恰是同一份已失效值时会把黑名单凭据又覆盖回来，
            # 然后下面直接返回 False，连 retention 历史都走不到。
            rec = self._next_root(avoid=pt)
            if rec:
                self.account.token = {
                    k: v for k, v in rec.items() if not k.startswith("_")}
                pt = str(rec.get("passToken") or "")
                log.info("当前 passToken 已拉黑，改用历史根凭据")
            if pt and self._is_dead(pt):
                self.last_auth_error = "passToken 已失效（黑名单），需要扫码登录"
                self.refresh_needs_login = True
                self._login_fail_count += 1
                self._login_block_until = time.time() + 3600
                log.warning("跳过登录：passToken 已拉黑，等扫码")
                return False

        state, why = "fail", ""
        try:
            state, why = await self._mi_login(sid)
        except Exception as e:                 # 网络异常等，兜一层
            state, why = "fail", f"{type(e).__name__}: {e}"

        if state == "need_password" and self._adopt_root(force=True):
            # 内存里的 passToken 可能比 auth.json 旧，用文件里的再试一次
            pt2 = str((self.account.token or {}).get("passToken") or "")
            if pt2 and pt2 != pt and not self._is_dead(pt2):
                log.info("passToken 被拒，改用 auth.json 里的凭据重试")
                try:
                    state, why = await self._mi_login(sid)
                except Exception as e:
                    state, why = "fail", f"{type(e).__name__}: {e}"

        # One refresh answer can be lost after the server has already rotated
        # the credential.  Try each retained non-dead root once in order rather
        # than repeatedly hammering the same rejected passToken.
        if state == "need_password":
            tried = {str((self.account.token or {}).get("passToken") or "")}
            for rec in self._credential_candidates():
                pt = rec.get("passToken") or ""
                if not pt or pt in tried:
                    continue
                tried.add(pt)
                try:
                    self.account.token = {
                        k: v for k, v in rec.items() if not k.startswith("_")}
                    state, why = await self._mi_login(sid)
                except Exception as e:
                    state, why = "fail", f"{type(e).__name__}: {e}"
                if state != "need_password":
                    break

        if state == "need_password":
            # 免密通道被拒（passToken 失效 / 需要验证），有账号密码才退到密码登录
            if self.cfg.mi.get("account") and self.cfg.mi.get("password"):
                try:
                    real = getattr(self, "_real_login", None) or self.account.login
                    ok_pwd = await real(sid)
                    state = "ok" if ok_pwd else "fail"
                    why = "" if ok_pwd else "账号密码登录失败"
                except Exception as e:
                    state, why = "fail", f"{type(e).__name__}: {e}"
            else:
                why = "passToken 已失效，且未配置账号密码，只能扫码登录"

        ok = state == "ok"
        if not ok and why:
            self.last_auth_error = why
            log.warning("免密登录未通过：%s", why)

        if ok:
            self._login_fail_count = 0
            self._login_block_until = 0.0
            self.last_auth_error = ""
            self._last_auth_ok = int(time.time())
            self._mark_alive(str((self.account.token or {}).get("passToken") or ""))
            log.info("小米登录成功 userId=%s", self.user_id)
            return True

        # A rejected passToken only blocks refresh; it does not prove the
        # existing serviceToken is invalid.  Keep serving device requests and
        # let the real API probe decide whether the account is still usable.
        if self.has_service_token:
            try:
                # The wrapper retains the old auth_error after the underlying
                # request has succeeded; test the raw client instead.
                raw_mina = MiNAService(self.account)
                await raw_mina.device_list()
                self.last_auth_error = ""
                self._login_fail_count = 0
                log.info("passToken 续期被拒，但现有 serviceToken 仍可用")
                return True
            except Exception:
                pass

        self._login_fail_count += 1
        # 只有「miservice 把内存 token 清空了」才需要兜底还原，且只从 auth.json
        if not isinstance(self.account.token, dict) or not self.account.token:
            if self._restore_from_root():
                log.info("内存 token 被清空，已从 auth.json 还原")

        if self._login_fail_count >= 3:
            self._login_block_until = time.time() + 1800
            self.last_auth_error = f"登录连续失败，已暂停 30 分钟（{why or '原因未知'}）"
            log.error("小米登录连续失败 %d 次，暂停 30 分钟：%s。请在 WebUI 重新扫码登录。",
                      self._login_fail_count, why or "原因未知")
        else:
            self._login_block_until = time.time() + 300
            self.last_auth_error = why or "登录失败"
            log.warning("小米登录失败（第 %d 次）：%s。300 秒内不再重试。",
                        self._login_fail_count, why or "原因未知")
        return False

    async def device_list(self):
        return await self.mina.device_list()

    async def close(self):
        if self.session:
            await self.session.close()
