"""监听小爱对话记录

轮询 userprofile.mina.mi.com 的 conversation 接口，拿到最新一条对话。
注意：记录里已带 answers[0].tts.text，说明它是在小爱把回答生成完之后才写入的，
所以拿到 query 时小爱已经在开口了 —— 这是残句的根因，无法通过优化本模块消除。
"""
import asyncio
import json
import logging
import time

log = logging.getLogger("listen")

LATEST_ASK_API = (
    "https://userprofile.mina.mi.com/device_profile/v2/conversation"
    "?source=dialogu&hardware={hardware}&timestamp={ts}&limit=2"
)


class AuthError(Exception):
    """小米登录态失效（400/401/403）。要退避，不能按普通异常处理。"""


class ConversationListener:
    def __init__(self, auth, cfg, device=None):
        """device 不传就用 cfg.device（单设备兼容）。

        多设备时由 main 为每台设备各建一个实例，各自维护 last_ts。
        """
        self.auth = auth
        self.cfg = cfg
        dev = device or cfg.device
        self.device_id = dev.get("device_id", "")
        self.hardware = dev.get("hardware", "")
        self.name = dev.get("name", "") or self.device_id
        self.poll_sec = float(cfg.listen.get("poll_sec", 0.3))
        # 会话期间的快轮询：这几秒里用户正要开口，记录一出现就得处理；
        # 平时用 poll_sec 放宽，避免每秒七八次撞小米云（其限流阈值未公开）。
        # fast_when 由 main 注入，返回 True 时用 fast_sec。
        self.fast_sec = float(cfg.listen.get("fast_poll_sec", 0.12))
        self.fast_when = None
        self.last_ts = int(time.time() * 1000)
        self._running = False
        self.auth_failed = False       # 给 WebUI 显示"需要重新扫码"
        self._fail = 0                 # 连续失败次数
        self._auth_hits = 0            # 连续 401/403 次数（只用于控制日志与提示）

    def _url(self):
        return LATEST_ASK_API.format(
            hardware=self.hardware, ts=int(time.time() * 1000)
        )

    async def _fetch_once(self):
        """返回最新记录 dict 或 None；鉴权失效抛 AuthError 让主循环退避"""
        await self.auth.ensure_login()
        cookies = self.auth.conversation_cookies(self.device_id)
        async with self.auth.session.get(
            self._url(), cookies=cookies, timeout=10
        ) as r:
            if r.status in (401, 403):
                self._auth_hits += 1
                # 每次 401 都打一条会把日志刷成噪声（2026-12-09 实测 10 连发，
                # 每 20 秒一条），只在首次与每 10 次时提示。
                if self._auth_hits == 1 or self._auth_hits % 10 == 0:
                    log.warning("401/403（连续第 %d 次），尝试重新登录", self._auth_hits)
                await self.auth.ensure_login()
                raise AuthError(f"HTTP {r.status}")
            if r.status != 200:
                if r.status in (400, 401, 403):
                    # 400 是 token 失效时小米的真实返回，跟 401 一样处理
                    raise AuthError(f"HTTP {r.status}")
                log.warning("对话接口返回 %s", r.status)
                return None
            payload = await r.json(content_type=None)

        raw = payload.get("data")
        if not raw:
            return None
        try:
            records = json.loads(raw).get("records") or []
        except (TypeError, ValueError):
            log.warning("记录解析失败: %r", str(raw)[:200])
            return None
        if not records:
            return None

        rec = records[0]
        answer = ""
        answers = rec.get("answers") or []
        if answers:
            answer = ((answers[0] or {}).get("tts") or {}).get("text", "").strip()
        return {
            "time": rec.get("time") or 0,
            "query": (rec.get("query") or "").strip(),
            "answer": answer,
            # 多设备下靠这个字段把指令送回发声的那台，不能靠全局配置
            "device_id": self.device_id,
            "device_name": self.name,
        }

    async def run(self, on_command):
        """主循环：发现新记录就回调 on_command(record)"""
        self._running = True
        log.info(
            "开始监听 [%s] device=%s hardware=%s 间隔=%.2fs",
            self.name,
            self.device_id,
            self.hardware,
            self.poll_sec,
        )
        while self._running:
            delay = self._delay()
            try:
                rec = await self._fetch_once()
                if rec and rec["time"] > self.last_ts:
                    self.last_ts = rec["time"]
                    # 这个 lag 是「小米写好记录」到「我们拿到」的差，只含轮询间隔与
                    # 接口往返。小爱先开口的那一段在记录写入之前，压不掉，也不在这里。
                    lag = max(0, int(time.time() * 1000) - int(rec["time"]))
                    log.info("新指令 [%s][%s] %s（距记录 %dms）",
                             self.name, rec["time"], rec["query"], lag)
                    # 不 await：让回调并发跑，避免阻塞下一次轮询
                    asyncio.create_task(self._safe_handle(on_command, rec))
                if self._fail:
                    log.info("轮询恢复（此前连续失败 %d 次）", self._fail)
                    self._fail = 0
                    self._auth_hits = 0
                    self.auth_failed = False
            except asyncio.CancelledError:
                self._running = False
                raise
            except AuthError as e:
                # 登录态失效：指数退避，别每 0.6 秒撞一次小米。
                # 原来的写法把指数卡在 min(_fail, 6)，delay 上限实际只有
                # 19.2 秒（0.3 × 64），退避形同虚设 —— 2026-12-09 实测
                # 17:12–17:15 每 20 秒重登一次、连撞 10 次。改成按次数翻倍、
                # 上限 5 分钟，给小米侧留出解除限流的时间。
                self._fail += 1
                self.auth_failed = True
                delay = min(300.0, max(2.0, 2.0 * (2 ** min(self._fail, 8))))
                if self._fail == 1:
                    log.warning("对话接口鉴权失效（%s），开始退避：下次 %.0fs 后重试。"
                                "需要在 WebUI 重新扫码登录。", e, delay)
                elif self._fail in (5, 20, 60):
                    log.warning("鉴权仍未恢复（连续 %d 次），当前间隔 %.0fs",
                                self._fail, delay)
            except Exception as e:
                self._fail += 1
                if self._fail <= 3:
                    log.warning("轮询异常: %s", e)
                delay = min(60.0, max(self.poll_sec, 2.0 * (2 ** min(self._fail, 5))))
            await asyncio.sleep(delay)

    def _delay(self):
        """本轮轮询后睡多久。会话里收紧到 fast_sec，其余时间用 poll_sec。

        实测（2026-11-20 22:20「让小笨蛋暂停播放」）：云端记录在识别完成时
        就已写好，控制台 344ms 拿到，其中 300ms 是这 0.3 秒的轮询间隔。
        收紧到 0.12 秒能把这段压到 ~120ms。
        """
        try:
            if self.fast_when is not None and self.fast_when():
                return self.fast_sec
        except Exception:
            pass
        return self.poll_sec

    @staticmethod
    async def _safe_handle(cb, rec):
        try:
            await cb(rec)
        except Exception:
            log.exception("处理指令失败")

    def stop(self):
        self._running = False
