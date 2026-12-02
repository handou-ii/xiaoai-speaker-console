"""把音箱重新叫进聆听状态 —— 会话模式每轮回答完之后都要用。

音频走两套完全不同的通道，别混：

  * **mina（micoapi）** —— 对话记录、ubus 播报、播放控制，控制台一直在用
  * **miio（xiaomiio）** —— 设备动作，`wakeup` 就在这里

miio 要单独换一次 serviceToken（拿 passToken 换，**不发短信**；换不到就是
换不到，绝不能退回短信验证码那一步，否则会把账号顶到风控里）。

`wakeup` 的动作号按型号不同（LX06 是 5-5），这张表跟 xiaogpt 的
HARDWARE_COMMAND_DICT 同源。发出去的内容是 `5-5 小爱同学 0`，
经过 miservice 的 miio_command 解析成 MIoT action。

失败一律不抛异常：拿不到凭据 / 被风控 / 超时，都只是这一轮叫不醒，
用户自己再喊一句「小爱同学」照样能继续 —— 降级不能把正常流程带崩。
"""
import logging
import time

log = logging.getLogger("wakeup")

SID = "xiaomiio"
WAKE_TEXT = "小爱同学"

# hardware -> 唤醒动作 siid-aiid
WAKEUP_ACTION = {
    "LX06": "5-5", "S12": "5-5", "S12A": "5-5", "LX01": "5-5", "L06A": "5-5",
    "LX05A": "5-5", "LX5A": "5-5", "L07A": "5-5",
    "LX04": "5-4", "L05B": "5-4", "L05C": "5-4",
    "L17A": "7-4", "X08E": "7-4", "L15A": "7-4", "X6A": "7-4", "X10A": "7-4",
}
DEFAULT_ACTION = "5-5"

RETRY_AFTER = 300       # 唤醒失败后 5 分钟内不再试
TOKEN_RETRY = 1800      # 换凭据失败后 30 分钟内不再换


class Waker:
    def __init__(self, auth, cfg, device=None):
        d = (device or (cfg.device if cfg else {})) or {}
        self.auth = auth
        self.cfg = cfg
        self.hardware = str(d.get("hardware") or "")
        self.action = WAKEUP_ACTION.get(self.hardware, DEFAULT_ACTION)
        # mi_did 是 miio 的数字 ID（配置里通常没有），device_id 是 mina 的 UUID。
        # 只读 mi_did 的话这里恒为空，_resolve_did 就会退回 cfg.device ——
        # 多设备时每台的唤醒全发给默认那台（2026-11-21 21:28 实测：
        # 对 LX01 说话，LX06 被唤醒应声）。
        self.device_id = str(d.get("device_id") or "").strip()
        self.did = str(d.get("mi_did") or "").strip()

        self.ok_count = 0
        self.fail_count = 0
        self.last_error = ""
        self.last_at = 0.0
        self._block_until = 0.0
        self._token_block_until = 0.0

    # ---------- 内部 ----------
    def _service(self):
        from miservice import MiIOService
        return MiIOService(self.auth.account)

    def _has_token(self):
        tok = (self.auth.token if self.auth else None) or {}
        pair = tok.get(SID)
        return bool(isinstance(pair, (list, tuple)) and len(pair) > 1 and pair[1])

    async def _ensure_token(self):
        if self._has_token():
            return True
        if time.time() < self._token_block_until:
            return False
        log.info("会话模式：换一次 xiaomiio 凭据（唤醒通道用，不发短信）")
        ok = False
        try:
            ok = await self.auth._try_login(SID)
        except Exception as e:                      # noqa: BLE001
            self.last_error = "%s: %s" % (type(e).__name__, str(e)[:120])
        if ok:
            return True
        self._token_block_until = time.time() + TOKEN_RETRY
        log.warning("xiaomiio 凭据没换到（%s），%d 秒内不再尝试；"
                    "会话期间改为每轮喊一次唤醒词",
                    self.last_error or "未知原因", TOKEN_RETRY)
        return False

    async def _resolve_did(self):
        """设备 did。优先配置，其次对话用的设备列表，最后 miio 自己的列表。"""
        if self.did:
            return self.did
        d = (self.cfg.device if self.cfg else {}) or {}
        # 优先用构造时绑定的那台（多设备），没绑才退回全局配置
        want_id = self.device_id or str(d.get("device_id") or "")
        want_name = str(d.get("name") or "")
        devices = []
        try:
            devices = await self.auth.device_list() or []
        except Exception as e:                      # noqa: BLE001
            log.warning("取设备列表失败：%s", e)

        pick = None
        for it in devices:
            if want_id and it.get("deviceID") == want_id:
                pick = it
                break
            if want_name and it.get("name") == want_name:
                pick = it
        if pick is None and len(devices) == 1:
            pick = devices[0]
        did = str((pick or {}).get("miotDID") or "").strip()

        if not did:
            # mina 的设备列表没带 miotDID：拿 miio 的列表按型号对
            try:
                for it in await self._service().device_list() or []:
                    if self.hardware and it.get("model") == self.hardware:
                        did = str(it.get("did") or "")
                        break
            except Exception as e:                  # noqa: BLE001
                log.warning("miio 设备列表失败：%s", e)

        if did:
            self.did = did
        return did

    def _fail(self, why):
        self.fail_count += 1
        self.last_error = str(why)[:160]
        self._block_until = time.time() + RETRY_AFTER
        log.warning("唤醒失败（%s），%d 秒内不再试；这一轮请再喊一次「小爱同学」",
                    self.last_error, RETRY_AFTER)

    # ---------- 对外 ----------
    async def wake(self):
        """叫醒音箱。True = 已经在听；False = 没叫醒，用户得自己喊"""
        if time.time() < self._block_until:
            return False
        if not await self._ensure_token():
            return False
        did = await self._resolve_did()
        if not did:
            self._fail("拿不到设备 did（在配置里补 device.mi_did）")
            return False
        try:
            siid, aiid = (int(x) for x in self.action.split("-"))
        except ValueError:
            self._fail("唤醒动作号写错了：%r" % self.action)
            return False
        try:
            # 等价于 miservice 的 miio_command(did, "5-5 小爱同学 0")：
            # 直接发 MIoT action，少绕一层字符串解析
            res = await self._service().miot_request(
                "action", {"did": did, "siid": siid, "aiid": aiid,
                           "in": [WAKE_TEXT, 1]})
        except Exception as e:                      # noqa: BLE001
            self._fail("%s: %s" % (type(e).__name__, str(e)[:120]))
            return False
        code = res.get("code", -1) if isinstance(res, dict) else -1
        if code == 0:
            self.ok_count += 1
            self.last_error = ""
            self.last_at = time.time()
            log.info("会话模式：已重新唤醒（%s）", self.action)
            return True
        self._fail("设备回 %s" % code)
        return False

    def status(self):
        return {
            "action": self.action,
            "did": self.did,
            "has_token": self._has_token(),
            "ok_count": self.ok_count,
            "fail_count": self.fail_count,
            "last_error": self.last_error,
            "last_at": int(self.last_at),
            "cooldown": max(0, int(self._block_until - time.time())),
        }
