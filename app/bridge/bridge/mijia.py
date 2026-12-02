"""米家设备：用控制台自己的 xiaomiio 通道直连，不依赖第二个服务

为什么不用 mijiaAPI / mijia-mcp：那套要单独部署一个容器、单独扫码登录、
还要维护第二份凭据。控制台本来就有一份能用的 xiaomiio 凭据（唤醒那条
`5-5 小爱同学 0` 就是走它），MIoT 的读写动作同一个通道就能做：

  * 设备清单  → MiIOService.device_list("full")
  * 规格定义  → MiIOService.miot_spec(type=model)，按 model 缓存
  * 读属性    → miot_get_props(did, [(siid, piid), ...])  返回与入参等长的值表
  * 写属性    → miot_set_props(did, [(siid, piid, value)]) 返回与入参等长的 code 表
  * 执行动作  → miot_action(did, (siid, aiid), args)       返回 code

所以这里不碰账号、不扫码：凭据就是控制台已经登录的那份。

两处硬限制，别指望这里能做：
  * 米家 App 里的「手动场景」走不了 miot 接口（那是米家服务端的编排），
    要一次动多台设备，只能让模型逐个调 mi_set。
  * 属性名取自 miot-spec 的中文描述（on 这类英文名同时保留在 en 里）。
    中文口语经 PROP_ALIAS 归一，模型填中文名或英文名都认。
"""
import asyncio
import logging
import time

log = logging.getLogger("mijia")

SID = "xiaomiio"       # 与唤醒通道同一个 sid，共用同一份 token
TIMEOUT = 8.0          # 米家接口偶发卡顿，超过 8 秒就放弃这一轮
DEV_TTL = 60           # 设备清单缓存 60 秒，别每次开灯都拉一遍全屋
ROOM_TTL = 600         # 房间归属只在家里改，缓存 10 分钟
SPEC_TTL = 6 * 3600    # 规格定义基本不变，缓存 6 小时

# 口语说法 → miot 属性名。只做别名映射，判断交给模型：
# 它拿到 mi_state 返回的属性表（含英文名、类型、当前值）后自己选。
PROP_ALIAS = {
    "开关": "on", "电源": "on", "开灯": "on", "关灯": "on", "通电": "on",
    "亮度": "brightness", "明暗": "brightness",
    "色温": "color-temperature", "颜色": "color",
    "温度": "target-temperature", "目标温度": "target-temperature",
    "风速": "fan-level", "风量": "fan-level", "风力": "fan-level",
    "模式": "mode", "湿度": "relative-humidity",
}

_TRUE = ("true", "1", "on", "开", "打开", "开启", "是", "yes", "亮", "通电")
_FALSE = ("false", "0", "off", "关", "关闭", "关掉", "否", "no", "灭", "断电")


class Mijia:
    def __init__(self, auth, cfg=None):
        self.auth = auth
        self.cfg = cfg
        self._specs = {}          # model -> (properties, actions, at)
        self._devs = []
        self._devs_at = 0.0
        self._rooms_map = None    # did -> 房间名，None 表示还没取过
        self._rooms_at = 0.0
        self._block_until = 0.0
        self._block_fp = ""
        self.last_error = ""

    def __repr__(self):
        return "<Mijia via %s>" % SID

    # ---------- 凭据 ----------
    def _svc(self):
        from miservice import MiIOService
        return MiIOService(self.auth.account)

    def _has_token(self):
        tok = (getattr(self.auth, "token", None) or {})
        pair = tok.get(SID)
        return bool(isinstance(pair, (list, tuple)) and len(pair) > 1 and pair[1])

    def _cred_fp(self):
        """凭据指纹：saveTime + passToken 尾 8 位。重新扫码换了凭据，指纹就变"""
        t = (getattr(self.auth, "token", None) or {})
        return "%s:%s" % (t.get("saveTime") or 0,
                          str(t.get("passToken") or "")[-8:])

    async def _ensure(self):
        """xiaomiio 凭据没了就换一次；换不到不反复试，免得把账号顶进风控"""
        if self._has_token():
            return True
        fp = self._cred_fp()
        if fp != self._block_fp:      # 冷却期内重新扫码换了凭据 → 立刻放行，不等 30 分钟
            self._block_until = 0.0
            self._block_fp = fp
        if time.time() < self._block_until:
            return False
        try:
            ok = await self.auth._try_login(SID)
        except Exception as e:                       # noqa: BLE001
            ok = False
            self.last_error = "%s: %s" % (type(e).__name__, str(e)[:100])
        if not ok:
            self._block_until = time.time() + 1800
            self._block_fp = self._cred_fp()
            self.last_error = self.last_error or "换 xiaomiio 凭据失败"
            log.warning("米家通道拿不到凭据（%s），30 分钟内不再试", self.last_error)
        return bool(ok)

    async def _call(self, fn, *a, timeout=None, **kw):
        """统一兜超时与异常。timeout 默认 8 秒，规格那条要拉整张表，给宽一些"""
        if not await self._ensure():
            return {"ok": False,
                    "error": self.last_error or "小米凭据过期，需要重新扫码登录"}
        limit = float(timeout or TIMEOUT)
        try:
            data = await asyncio.wait_for(fn(*a, **kw), timeout=limit)
            return {"ok": True, "data": data}
        except asyncio.TimeoutError:
            return {"ok": False, "error": "米家接口 %.0f 秒没回" % limit}
        except Exception as e:                       # noqa: BLE001
            return {"ok": False,
                    "error": "%s: %s" % (type(e).__name__, str(e)[:100])}

    # ---------- 读 ----------
    async def _room_map(self):
        """did → 房间名。

        米家 device_list 不带房间字段，房间归属只在家务接口
        `/homeroom/gethome` 的 homelist[].roomlist[].dids 里。
        取不到就沿用上一次的映射（或空表），不影响设备清单本身。
        """
        now = time.time()
        if self._rooms_map is not None and now - self._rooms_at < ROOM_TTL:
            return self._rooms_map
        r = await self._call(
            self._svc().miio_request, "/homeroom/gethome",
            {"limit": 300, "fetch_share": True, "fetch_share_dev": True},
            timeout=12)
        if not r.get("ok"):
            log.info("取房间归属失败：%s", r.get("error"))
            return self._rooms_map or {}
        m = {}
        for home in ((r.get("data") or {}).get("homelist") or []):
            for rm in (home.get("roomlist") or []):
                name = str(rm.get("name") or "").strip()
                if not name:
                    continue
                for did in (rm.get("dids") or []):
                    m[str(did)] = name
        self._rooms_map, self._rooms_at = m, now
        return m

    async def devices(self, force=False):
        if not force and self._devs and time.time() - self._devs_at < DEV_TTL:
            return {"ok": True, "items": self._devs}
        r = await self._call(self._svc().device_list, "full")
        if not r.get("ok"):
            return r
        rooms = await self._room_map()
        items = []
        for d in r["data"] or []:
            if not isinstance(d, dict) or not d.get("did"):
                continue
            items.append({
                "did": str(d.get("did")),
                "name": str(d.get("name") or ""),
                "model": str(d.get("model") or ""),
                # 米家回的是 isOnline；只有部分接口用 online，两个都认
                "online": bool(d.get("isOnline") or d.get("online")),
                "room": str(d.get("room_name") or d.get("room")
                            or rooms.get(str(d.get("did"))) or ""),
            })
        self._devs, self._devs_at = items, time.time()
        return {"ok": True, "items": items}

    def aliases(self):
        """用户自定义的设备别名，配置在 config.json 的 `mijia.aliases`：

            "mijia": {"aliases": {"卫生间的灯": "浴霸", "客厅的灯": "日光灯"}}

        为什么需要：米家 device_list 没有房间字段（`room` 恒空），
        「打开卫生间的灯」在设备名里根本对不上，模型只能瞎猜一次、猜不中
        就回「没听明白」（2026-11-28 18:14 实测，第一次失败第二次才猜中）。
        有了别名表，口语直接映射到真实设备名，一次就中。
        """
        a = self.cfg.get("mijia", "aliases", default=None) if self.cfg else None
        if not isinstance(a, dict):
            return {}
        return {str(k).strip(): str(v).strip()
                for k, v in a.items() if str(k).strip() and str(v).strip()}

    async def find(self, word):
        """用户原话 → (设备, 候选说明)。候非空而设备为空 = 名字太模糊。"""
        r = await self.devices()
        if not r.get("ok"):
            return None, r
        w = (word or "").strip()
        ali = self.aliases()
        if w in ali:
            w = ali[w]
        else:
            # 口语常带语气与房间：「帮我把卫生间的灯打开」里嵌着别名
            for k in sorted(ali, key=len, reverse=True):
                if k in w:
                    w = ali[k]
                    break
        dev, cands = self.pick(r["items"], w)
        if dev is not None:
            return dev, None
        if cands:
            return None, {"ok": False,
                          "error": "「%s」对得上好几台，需要说得更具体" % word,
                          "candidates": cands}
        # 没对上时把**全部**设备名给模型（以前只给前 12 个，家里有 14 台就漏了），
        # 并明确告诉它「没有房间信息」，让它从名字里挑，而不是反复换词重试。
        return None, {"ok": False,
                      "error": "家里没有叫「%s」的设备" % word,
                      "devices": [d["name"] for d in r["items"]],
                      "note": "米家接口没有房间信息，设备只能按名字对。"
                              "上面是全部设备名，挑最接近的那台再调一次；"
                              "拿不准就用一句话问用户是哪一台，不要反复猜。"}

    async def spec(self, model):
        """按型号取规格：属性（siid/piid/类型/可写）与动作（siid/aiid）

        miservice 的 miot_spec 不传 format 时回的是文本 DSL（不是 JSON），
        传 "json" 才回结构化的 services/properties —— 这里必须显式要 json。
        """
        hit = self._specs.get(model)
        if hit and time.time() - hit[2] < SPEC_TTL:
            return {"ok": True, "properties": hit[0], "actions": hit[1]}
        r = await self._call(self._svc().miot_spec, model, "json", timeout=15)
        if not r.get("ok"):
            return r
        spec = r["data"] or {}
        if not isinstance(spec, dict) or not spec.get("services"):
            return {"ok": False,
                    "error": "查不到「%s」的规格定义" % model}
        props, acts = self._norm(spec)
        self._specs[model] = (props, acts, time.time())
        return {"ok": True, "properties": props, "actions": acts}

    @staticmethod
    def _slug(node):
        """urn 里的英文名段：urn:miot-spec-v2:property:on:000…:xxx → on

        注意名称在第 4 段（下标 3），第 3 段恒为 property / action / service。
        """
        typ = str((node or {}).get("type") or "")
        parts = typ.split(":")
        return parts[3] if len(parts) >= 4 else ""

    @classmethod
    def _label(cls, node):
        """显示名：优先 miot-spec 的 comment（恒中文），再去掉英文描述，最后退回 urn 名"""
        com = str((node or {}).get("comment") or "").strip()
        if com:
            return com
        desc = str((node or {}).get("description") or "").strip()
        if desc:
            return desc
        return cls._slug(node)

    @classmethod
    def _norm(cls, spec):
        props, acts = [], []
        for sv in (spec or {}).get("services") or []:
            siid = sv.get("iid")
            if not isinstance(siid, int):
                continue
            for p in sv.get("properties") or []:
                acc = [str(x).lower() for x in (p.get("access") or [])]
                props.append({
                    "siid": siid, "piid": p.get("iid"),
                    "name": cls._label(p),
                    "en": cls._slug(p),
                    "type": str(p.get("format") or ""),
                    "rw": ("rw" if "write" in acc
                           else ("r" if "read" in acc else "")),
                    "options": [{"value": v.get("value"),
                                 "zh": str(v.get("description") or "")}
                                for v in (p.get("value-list") or [])],
                    "range": p.get("value-range"),
                })
            for a in sv.get("actions") or []:
                acts.append({"siid": siid, "aiid": a.get("iid"),
                             "name": cls._label(a), "en": cls._slug(a)})
        return props, acts

    async def read(self, did, props):
        """读一批属性，返回 {属性名: 值}"""
        iids = [(p["siid"], p["piid"]) for p in props]
        if not iids:
            return {"ok": True, "values": {}}
        r = await self._call(self._svc().miot_get_props, did, iids)
        if not r.get("ok"):
            return r
        vals = {}
        for p, v in zip(props, r["data"] or []):
            vals[p["name"]] = v
        return {"ok": True, "values": vals}

    # ---------- 写 ----------
    async def _read_one(self, did, siid, piid):
        """单读一个属性，失败给 None（回读校验用，不该因为它中断流程）"""
        r = await self._call(self._svc().miot_get_props, did, [(siid, piid)],
                             timeout=5)
        if not r.get("ok"):
            return None
        data = r.get("data") or []
        return data[0] if data else None

    @staticmethod
    def _same(now, want):
        """回读值 vs 目标值。uint8 的 1/0 与 bool 的 True/False 要能对上"""
        if isinstance(want, bool):
            return bool(now) == want
        if isinstance(want, (int, float)):
            try:
                return abs(float(now) - float(want)) < 1e-6
            except (TypeError, ValueError):
                return False
        return str(now) == str(want)

    async def write(self, did, siid, piid, value):
        """写一个属性，以回读为准

        实测 lemesh 那批开关（日光灯/浴霸/大灯/床头插座）云端一律回 code 1，
        但灯确实会亮 —— code 1 在它们身上表示「已下发到网关」，不是失败。
        反过来，只看 code 0 也不保险（有的设备回 0 但状态没变）。
        所以统一按回读的结果判定，code 只用来补错误信息。
        """
        r = await self._call(self._svc().miot_set_props,
                             did, [(siid, piid, value)])
        if not r.get("ok"):
            return r
        codes = r["data"] or []
        code = codes[0] if codes else None
        # 回读间隔：0.2/0.8/0.8 → 0.15/0.35/0.7。
        # 实测 lemesh 这批开关经常第一轮回读就已经同步，旧间隔光是等就要
        # 1.8 秒，加上三次云端往返，单次开关拖到 6.6~11.9 秒
        # （2026-11-28 chatlog：打开日光灯 10.4s、打开浴霸 11.9s）。
        # 现在最坏 1.2 秒，命中就走，实际多数在 0.2 秒内返回。
        for i, wait in enumerate((0.15, 0.35, 0.7)):
            await asyncio.sleep(wait)
            now = await self._read_one(did, siid, piid)
            if now is None:
                continue
            if self._same(now, value):
                return {"ok": True, "code": code}
        if code == 0:
            return {"ok": True}          # 回执干净，只是回读没跟上
        return {"ok": False,
                "error": "设备没接受这条指令（code %s）" % (code if code is not None else "?")}

    async def do(self, did, siid, aiid, args=None):
        r = await self._call(self._svc().miot_action,
                             did, (siid, aiid), list(args or []))
        if not r.get("ok"):
            return r
        code = r["data"]
        if code == 0:
            return {"ok": True}
        # 同 write：这批设备回 1 但动作确实执行了（实测 toggle 有效）
        if code == 1:
            return {"ok": True, "note": "设备回执延迟，动作已下发"}
        return {"ok": False, "error": "设备没执行这个动作（code %s）" % code}

    # ---------- 定位 ----------
    @staticmethod
    def pick(items, word):
        """先精确同名，再互相包含，多命中优先在线的"""
        w = (word or "").strip()
        if not w:
            return None, []
        pool = [d for d in items if isinstance(d, dict) and d.get("name")]

        exact = [d for d in pool if d["name"] == w]
        if len(exact) == 1:
            return exact[0], []
        if exact:
            on = [d for d in exact if d.get("online")]
            return (on[0], []) if len(on) == 1 else (None, exact)

        part = [d for d in pool if w in d["name"] or d["name"] in w]
        if len(part) == 1:
            return part[0], []
        if part:
            on = [d for d in part if d.get("online")]
            return (on[0], []) if len(on) == 1 else (None, part[:6])
        return None, []

    @staticmethod
    def _hit(node, w):
        """英文名与中文描述都算数：模型可能拿 mi_state 的中文名，也可能直接猜 on"""
        return (w == str(node.get("name") or "").lower()
                or w == str(node.get("en") or "").lower())

    @classmethod
    def pick_prop(cls, props, word):
        w = (word or "").strip().lower()
        if not w:
            return None
        cands = [p for p in props if cls._hit(p, w)]
        if not cands:
            alias = PROP_ALIAS.get(w)
            if alias:
                cands = [p for p in props if cls._hit(p, alias)]
        if not cands:
            # 兜底按片段匹配，只认中文描述，免得 "on" 命中了 "power-on-mode" 之类
            cands = [p for p in props
                     if w and w in str(p.get("name") or "").lower()]
        if not cands:
            return None
        rw = [p for p in cands if "w" in str(p.get("rw") or "")]
        return (rw or cands)[0]

    @classmethod
    def pick_action(cls, acts, word):
        w = (word or "").strip().lower()
        if not w:
            return None
        cands = [x for x in acts if cls._hit(x, w)]
        if not cands:
            cands = [x for x in acts
                     if w in str(x.get("name") or "").lower()]
        return cands[0] if cands else None

    @staticmethod
    def coerce(prop, value):
        """按 miot 的 format 转值；转不了抛 ValueError"""
        t = str((prop or {}).get("type") or "").lower()
        if t == "bool":
            if isinstance(value, bool):
                return value
            s = str(value).strip().lower()
            if s in _TRUE:
                return True
            if s in _FALSE:
                return False
            raise ValueError("这个属性只认开/关，收到的是「%s」" % value)
        if t.startswith("uint") or t.startswith("int"):
            try:
                n = int(float(str(value).strip()))
            except (TypeError, ValueError):
                raise ValueError("这个属性要数字，收到的是「%s」" % value)
            rng = prop.get("range") or []
            if isinstance(rng, list) and len(rng) >= 2:
                n = max(int(rng[0]), min(int(rng[1]), n))
            return n
        return str(value)
