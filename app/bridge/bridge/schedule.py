"""定时：到点让它自己动

用户的原话是「定时功能」——实际要覆盖三类：
  * 每天固定时刻（闹钟式）：每天 7:00 放每日推荐；
  * 只此一次（延时式）：40 分钟后停止播放；
  * 定点做设备动作：每天 7:30 执行「起床」场景。

为什么不用系统 crontab：容器里没有 cron，而且任务要能被语音和网页同时增删；
一个 asyncio 循环（15 秒一跳）+ 一份 JSON 就够了，重启后按落盘时间重算，
不依赖进程活着的时长。

判断「该不该跑」只看两个量：本次周期的起点时刻、上次跑的时刻。
  daily —— 起点 = 今天/昨天的 HH:MM（按现在时间取最近一个已过的）；
  once  —— 起点 = 建任务时算好的绝对时间戳。
now ≥ 起点 且 last_run < 起点 → 跑一次。这条规则天然幂等：同一个周期
无论循环跳多少次都只跑一条，也能正确跨天。
"""
import asyncio
import json
import logging
import os
import tempfile
import threading
import time

log = logging.getLogger("schedule")

DEFAULT_PATH = "./conf/schedules.json"
MAX_JOBS = 40
TICK = 15.0             # 循环间隔（秒）
ONCE_GRACE = 300        # 一次性任务错过超过 5 分钟就不补了（起床闹钟 8 点补没意义）
BUSY_WAIT = 300         # 正在处理语音指令时最多等 5 分钟再执行

ACTION_TYPES = ("play", "stop", "pause", "resume", "next", "prev", "mode", "scene", "say", "volume")
PLAY_TARGETS = ("daily", "playlist", "local", "online", "history")


def _now_hhmm():
    return time.strftime("%H:%M")


def parse_hhmm(s):
    """'7:00' / '07:00' / '7：00' → (7, 0)；不合法返回 None"""
    t = str(s or "").strip().replace("：", ":").replace(".", ":")
    if not t:
        return None
    parts = t.split(":")
    try:
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 0
    except (ValueError, IndexError):
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h, m


def today_ts(hhmm, base=None):
    """今天该时刻的时间戳；base 给定时按那天的年月日算"""
    hm = parse_hhmm(hhmm)
    if not hm:
        return None
    ref = time.localtime(base or time.time())
    return time.mktime((ref.tm_year, ref.tm_mon, ref.tm_mday,
                        hm[0], hm[1], 0, 0, 0, -1))


def cycle_start(job, now=None):
    """这个任务在本轮周期里的起点时刻"""
    now = now or time.time()
    if job.get("kind") == "once":
        try:
            return float(job.get("ts") or 0)
        except (TypeError, ValueError):
            return 0.0
    ts = today_ts(job.get("at"), now)
    if ts is None:
        return 0.0
    if ts > now:                       # 今天这个点还没到 → 上一轮是昨天
        ts2 = today_ts(job.get("at"), now - 86400)
        return ts2 or 0.0
    return ts


def when_text(job):
    if job.get("kind") == "once":
        ts = float(job.get("ts") or 0)
        if not ts:
            return "—"
        t = time.localtime(ts)
        now = time.localtime()
        if (t.tm_year, t.tm_yday) == (now.tm_year, now.tm_yday):
            return "今天 " + time.strftime("%H:%M", t)
        return time.strftime("%m-%d %H:%M", t)
    return str(job.get("at") or "—")


def action_text(a):
    a = a or {}
    typ = a.get("type") or "play"
    if typ == "play":
        tgt = a.get("target") or "local"
        if tgt == "daily":
            what = "每日推荐"
        elif tgt == "playlist":
            what = "歌单「%s」" % (a.get("name") or "我喜欢的音乐")
        elif tgt == "history":
            what = "上次那首"
        elif tgt == "online":
            what = "在线搜「%s」" % (a.get("query") or "")
        else:
            what = "本地「%s」" % (a.get("query") or "全部")
        vol = a.get("volume")
        return "播放 %s%s" % (what, "（音量 %d）" % int(vol) if vol else "")
    if typ == "stop":
        return "停止播放"
    if typ == "pause":
        return "暂停播放"
    if typ == "resume":
        return "继续播放"
    if typ == "next":
        return "下一首"
    if typ == "prev":
        return "上一首"
    if typ == "mode":
        return "播放模式：%s" % ({"seq": "顺序", "shuffle": "随机", "loop": "单曲循环"}.get(a.get("mode"), a.get("mode") or "顺序"))
    if typ == "scene":
        return "执行场景「%s」" % (a.get("phrase") or "")
    if typ == "say":
        return "播报「%s」" % (a.get("text") or "")
    if typ == "volume":
        return "音量调到 %s" % (a.get("volume") or "—")
    return typ


def _brief(job):
    return {"id": job.get("id") or "",
            "kind": job.get("kind") or "daily",
            "at": job.get("at") or "",
            "ts": int(float(job.get("ts") or 0)),
            "when": when_text(job),
            "action": job.get("action") or {},
            "do": action_text(job.get("action")),
            "say": job.get("say") or "",
            "enabled": bool(job.get("enabled", True)),
            "runs": int(job.get("runs") or 0),
            "last": int(job.get("last") or 0),
            "last_ok": bool(job.get("last_ok", True)),
            "last_note": job.get("last_note") or "",
            "missed": bool(job.get("missed"))}


class Schedules:
    def __init__(self, cfg):
        s = (cfg.get("schedules") or {}) if cfg else {}
        try:
            self.path = cfg.abspath(str(s.get("file") or DEFAULT_PATH)) if cfg else DEFAULT_PATH
        except Exception:                            # noqa: BLE001
            self.path = DEFAULT_PATH
        self._lock = threading.Lock()
        self._items = self._load()

    # ---------- 落盘 ----------
    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                d = d.get("items")
            if isinstance(d, list):
                return [x for x in d if isinstance(x, dict) and x.get("id")]
        except FileNotFoundError:
            return []
        except Exception as e:                       # noqa: BLE001
            log.warning("定时表读取失败（%s），这次从空开始", e)
        return []

    def _save(self):
        d = os.path.dirname(self.path) or "."
        try:
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".schedules.", dir=d)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"items": self._items}, f, ensure_ascii=False, indent=1)
                f.write("\n")
            os.replace(tmp, self.path)
        except Exception as e:                       # noqa: BLE001
            log.warning("定时表写入失败：%s", e)

    # ---------- 增删改 ----------
    def add(self, kind, at, action, say="", date="", minutes=0, enabled=True):
        """建一条任务。kind = daily / once；once 用 date+at 或 minutes 相对时间"""
        kind = "once" if str(kind or "").lower() in ("once", "one", "一次", "仅一次") else "daily"
        act = dict(action or {})
        if not act.get("type"):
            act["type"] = "play"
        if act["type"] not in ACTION_TYPES:
            return {"ok": False, "error": "不认识的动作类型：%s" % act["type"]}
        if act["type"] == "play":
            tgt = str(act.get("target") or "local")
            if tgt not in PLAY_TARGETS:
                return {"ok": False, "error": "不认识的播放来源：%s" % tgt}
            act["target"] = tgt
            if tgt == "online" and not str(act.get("query") or "").strip():
                return {"ok": False, "error": "要播什么没说（query 为空）"}
        if act["type"] == "scene" and not str(act.get("phrase") or "").strip():
            return {"ok": False, "error": "要执行哪个场景没说"}
        if act["type"] in ("say", "volume") and not (act.get("text") or act.get("volume")):
            return {"ok": False, "error": "要播报什么 / 音量多少没说"}

        if kind == "once":
            if minutes:
                try:
                    ts = time.time() + max(1, int(minutes)) * 60
                except (TypeError, ValueError):
                    return {"ok": False, "error": "分钟数不对"}
            else:
                ts = None
                if date:
                    try:
                        y, m, d = [int(x) for x in str(date).replace("/", "-").split("-")]
                        hm = parse_hhmm(at)
                        if not hm:
                            return {"ok": False, "error": "时间格式不对，要 HH:MM"}
                        ts = time.mktime((y, m, d, hm[0], hm[1], 0, 0, 0, -1))
                    except (TypeError, ValueError):
                        return {"ok": False, "error": "日期格式不对，要 YYYY-MM-DD"}
                else:
                    ts = today_ts(at)
                    if ts is None:
                        return {"ok": False, "error": "时间格式不对，要 HH:MM"}
                    if ts <= time.time():        # 今天已经过了 → 明天这个点
                        ts += 86400
            if ts <= time.time() - 60:
                return {"ok": False, "error": "这个时间已经过去了"}
            at_text = time.strftime("%H:%M", time.localtime(ts))
        else:
            if parse_hhmm(at) is None:
                return {"ok": False, "error": "时间格式不对，要 HH:MM"}
            at_text = str(at).strip().replace("：", ":")
            ts = 0

        with self._lock:
            if len(self._items) >= MAX_JOBS:
                return {"ok": False, "error": "定时任务最多 %d 条，先删几条" % MAX_JOBS}
            job = {"id": "j%d" % (int(time.time() * 1000) % 100000000),
                   "kind": kind, "at": at_text, "ts": float(ts or 0),
                   "action": act, "say": str(say or "")[:120],
                   "enabled": bool(enabled), "runs": 0,
                   # last 从「建任务的这一刻」起算，不是 0：
                   # 用 0 会让「今天还没到的那个点」被当成「上一轮没跑」，
                   # 建完立刻执行一次（07:00 建的 07:30 任务 07:00 就放歌）。
                   "last": int(time.time()),
                   "last_ok": True, "last_note": "", "missed": False,
                   "created": int(time.time())}
            self._items.append(job)
            self._items.sort(key=lambda x: (x.get("kind") != "daily",
                                            cycle_start(x) or 9e18))
            self._save()
        return {"ok": True, "job": _brief(job)}

    def remove(self, key):
        key = str(key or "").strip()
        with self._lock:
            for i, it in enumerate(self._items):
                if key and (it.get("id") == key or key in when_text(it)
                            or key in action_text(it.get("action"))):
                    gone = self._items.pop(i)
                    self._save()
                    return {"ok": True, "removed": _brief(gone)}
        return {"ok": False, "error": "没有找到这条定时",
                "items": [_brief(x) for x in self.all()]}

    def toggle(self, key, enabled=None):
        key = str(key or "").strip()
        with self._lock:
            for it in self._items:
                if it.get("id") == key:
                    it["enabled"] = (not it.get("enabled", True)) if enabled is None \
                        else bool(enabled)
                    self._save()
                    return {"ok": True, "job": _brief(it)}
        return {"ok": False, "error": "没有这条定时"}

    def get(self, key):
        key = str(key or "").strip()
        with self._lock:
            for it in self._items:
                if it.get("id") == key:
                    return dict(it)
        return None

    def all(self):
        with self._lock:
            return [dict(x) for x in self._items]

    def briefs(self):
        """给页面：按「接下来什么时候跑」排好序，每天的排在前面"""
        with self._lock:
            items = [dict(x) for x in self._items]
        items.sort(key=lambda x: (x.get("kind") != "daily",
                                  cycle_start(x) or 9e18))
        return [_brief(x) for x in items]

    def count(self):
        with self._lock:
            return len(self._items)

    # ---------- 到点判断 ----------
    def due(self, now=None):
        """返回这一跳该跑的任务（不改状态，由 mark 记账）"""
        now = now or time.time()
        out = []
        dirty = False
        with self._lock:
            for it in self._items:
                if not it.get("enabled", True) or it.get("missed"):
                    continue
                st = cycle_start(it, now)
                if not st:
                    continue
                if now < st:
                    continue
                if float(it.get("last") or 0) >= st:
                    continue
                if it.get("kind") == "once" and now - st > ONCE_GRACE:
                    it["missed"] = True
                    it["last_note"] = "错过了（超过 %d 分钟没补）" % (ONCE_GRACE // 60)
                    dirty = True
                    continue
                one = dict(it)
                # 把「这一轮从哪一刻算起」带出去：记账时用它，
                # 而不是「跑完的那一刻」。否则执行慢一点（播报+取链十几秒）
                # 或者时钟往回拨，last 会落在起点之前，同一轮被反复触发。
                one["_start"] = st
                out.append(one)
            if dirty:
                self._save()
        return out

    def mark(self, job_id, ok=True, note="", start=0):
        with self._lock:
            for it in self._items:
                if it.get("id") == job_id:
                    # 取两者较大值：start 是这一轮的起点，time() 是跑完的时刻。
                    # 正常情况两者相差几秒；时钟回拨时用 start 兜住，不重跑。
                    it["last"] = max(time.time(), float(start or 0))
                    it["runs"] = int(it.get("runs") or 0) + 1
                    it["last_ok"] = bool(ok)
                    it["last_note"] = str(note or "")[:80]
                    if it.get("kind") == "once":
                        # 一次性任务跑完就闭嘴：留着一条「已执行」比自动消失更好懂
                        it["enabled"] = False
                    self._save()
                    return _brief(it)
        return None

    def miss(self, job_id, note=""):
        with self._lock:
            for it in self._items:
                if it.get("id") == job_id:
                    it["missed"] = True
                    it["last_note"] = str(note or "没跑成")[:80]
                    self._save()
                    return True
        return False


class Scheduler:
    """挂在 Bridge 上的后台循环"""

    def __init__(self, bridge):
        self.bridge = bridge
        self.table = bridge.schedules
        self._task = None
        self._lock = asyncio.Lock()
        self._busy_since = 0.0
        self._last_tick = 0.0

    def start(self):
        if self._task and not self._task.done():
            return self._task
        self._task = asyncio.create_task(self._loop())
        return self._task

    def stop(self):
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None

    async def _loop(self):
        log.info("定时器启动，%d 条任务，每 %.0f 秒检查一次",
                 self.table.count(), TICK)
        await asyncio.sleep(5)          # 等启动流程（登录、曲库）先就位
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:           # noqa: BLE001
                log.exception("定时检查出错（不影响下一跳）")
            await asyncio.sleep(TICK)

    async def tick(self, now=None):
        jobs = self.table.due(now)
        if not jobs:
            return []
        done = []
        async with self._lock:
            for job in jobs:
                r = await self.run_job(job)
                done.append({"id": job.get("id"), "ok": r.get("ok"),
                             "note": r.get("note") or ""})
        return done

    async def run_job(self, job):
        """执行一条任务。忙（正在跟人对话）就等，不硬抢通道。"""
        br = self.bridge
        if getattr(br, "_busy", False):
            if not self._busy_since:
                self._busy_since = time.time()
            elif time.time() - self._busy_since > BUSY_WAIT:
                self._busy_since = 0.0
                self.table.miss(job.get("id"), "一直占线，这次没执行")
                return {"ok": False, "note": "占线超时"}
            return {"ok": False, "note": "占线，稍后重试"}
        self._busy_since = 0.0

        act = job.get("action") or {}
        typ = act.get("type") or "play"
        say = str(job.get("say") or "").strip()
        note = ""
        ok = True
        try:
            # 场景的播报由 _run_scene 自己说（它知道哪些动作成了、
            # 该念什么句子）。这里再念一遍就成了「起床啦」+「好的，窗帘开了」
            # 两句，同一条定时没必要说两次。
            if say and typ != "scene":
                await br.speaker.say(say)
            if typ == "play":
                r = await self._play(act)
                ok = bool(r.get("ok"))
                note = r.get("note") or r.get("error") or ""
                if not ok:
                    log.warning("定时播放没成：%s", note)
            elif typ == "stop":
                await br.player.stop("定时停止")
                note = "已停止播放"
            elif typ == "pause":
                await br.player.pause("定时暂停")
                note = "已暂停"
            elif typ == "resume":
                r = await br.player.resume("定时继续")
                ok = bool((r or {}).get("ok", True)) if isinstance(r, dict) else True
                note = "已继续播放"
            elif typ == "next":
                await br.player.next()
                note = "下一首"
            elif typ == "prev":
                await br.player.prev()
                note = "上一首"
            elif typ == "mode":
                await br.player.set_mode(act.get("mode") or "seq")
                note = "模式已切换"
            elif typ == "scene":
                sc = br.scenes.get(act.get("phrase"))
                if not sc:
                    ok, note = False, "没有叫「%s」的场景" % act.get("phrase")
                else:
                    r = await br._run_scene(sc, str(act.get("phrase")),
                                            speak=bool(say))
                    ok = bool(r.get("ok"))
                    note = "、".join(list(r.get("done") or [])[:3]) or "执行了"
            elif typ == "say":
                # 动作本身就是「说一句话」，文本在 act.text；job.say 是「执行前
                # 先念一句」，两者可以同时存在（先说一句、再念提醒）
                txt = str(act.get("text") or "").strip()
                if txt and txt != say:
                    await br.speaker.say(txt)
                note = "播报完成"
            elif typ == "volume":
                await br.speaker.set_volume(int(act.get("volume") or 0))
                note = "音量 %s" % act.get("volume")
        except Exception as e:                       # noqa: BLE001
            log.exception("定时任务执行失败：%s", job.get("id"))
            ok, note = False, "%s: %s" % (type(e).__name__, str(e)[:60])

        self.table.mark(job.get("id"), ok, note, job.get("_start") or 0)
        log.info("定时执行「%s」→ %s（%s）", action_text(act),
                 "成功" if ok else "失败", note or "-")
        if typ != "say" and not say:
            # 没让播报就别出声：定时关灯半夜突然说话比不执行更烦
            pass
        return {"ok": ok, "note": note}

    async def _play(self, act):
        br = self.bridge
        tgt = act.get("target") or "local"
        vol = act.get("volume")
        if vol:
            try:
                await br.speaker.set_volume(int(vol))
            except Exception as e:                   # noqa: BLE001
                log.warning("定时调音量失败：%s", str(e)[:60])

        if tgt == "daily":
            from .llmtools import online_daily
            r = await online_daily(br, act.get("mode") or "seq")
            return {"ok": bool(r.get("ok")), "note": "每日推荐 %s 首" % r.get("count", ""),
                    "error": r.get("error")}
        if tgt == "playlist":
            from .llmtools import online_playlist
            r = await online_playlist(br, str(act.get("name") or ""),
                                      act.get("mode") or "seq")
            return {"ok": bool(r.get("ok")),
                    "note": "歌单「%s」%s 首" % (act.get("name") or "我喜欢的音乐", r.get("count", "")),
                    "error": r.get("error") or r.get("spoken")}
        if tgt == "history":
            it = br.playlog.last() if getattr(br, "playlog", None) else None
            if not it:
                return {"ok": False, "error": "还没有播放历史"}
            r = await br.player.play_logged(it)
            return {"ok": bool(r.get("ok")), "note": "上次那首：%s" % it.get("name"),
                    "error": r.get("error")}
        if tgt == "online":
            from .llmtools import online_search_play
            r = await online_search_play(br, act.get("query"),
                                         int(act.get("limit") or 5),
                                         act.get("mode") or "seq")
            return {"ok": bool(r.get("ok")), "note": "在线：%s" % act.get("query"),
                    "error": r.get("error")}
        r = await br.player.play_local(str(act.get("query") or ""),
                                       act.get("mode") or "shuffle",
                                       int(act.get("limit") or 30))
        return {"ok": bool(r.get("ok")),
                "note": "本地：%s" % (r.get("now") or act.get("query")),
                "error": r.get("error")}
