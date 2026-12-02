"""多设备统一时间轴：由服务端决定「每台设备什么时候开始收到音频」

为什么需要这一层
----------------
设备是自己来拉流的，但「什么时候收到播放指令」由小米云端排队决定：
同一句下发并发出去，几台同型号音箱实际开始拿流的时间能差 0.2～1 秒。
差半秒在各屋放背景音乐无所谓，同一个房间里几只吸顶一起响就成了回声。

对齐办法（不改传输、不依赖设备支持 seek）
----------------------------------------
组播时在每条播放地址后面挂 `?sync=<放行时刻>`，服务端收到请求后压着不回，
到点再把这一批请求一起放行。同型号设备的「放行 → 出声」延迟几乎相同，
放行时刻对齐了，出声时刻也就对齐了。

残留误差是这一步的离散度（同型号预计几十毫秒），而不是原来的几百毫秒。

播放头（playhead）的口径
------------------------
播放头代表「组里典型的一台此刻听到第几秒」：
    pos(t) = base + (t - release_at - lat_ref)
`lat_ref` 取组内各台延迟的中位数。这样 a 台设备只要满足
    start = pos(release_at) + (lat_i - lat_ref)
它出声时听到的内容就正好落在播放头上，误差只剩延迟估计本身的噪声。

一台上设备的延迟怎么来
----------------------
设备回报的进度是「它自己这一路流里的秒数」，所以
    出声时刻 ≈ 查询时刻 - 流内进度
    lat_i ≈ 出声时刻 - 放行时刻
单次测量受云端状态上报的滞后影响，取中位数抵抗抖动。
"""
import asyncio
import json
import logging
import os
import statistics
import tempfile
import threading
import time

log = logging.getLogger("sync")

DEFAULT_PATH = "./conf/sync.json"
SAMPLE_KEEP = 9              # 每台设备只留最近 9 个延迟样本


def pos_at(base, release_at, at, lat_ref=0.0):
    """播放头：`at` 时刻组里听到第几秒（秒，可能为负，调用方自己 clamp）"""
    return float(base) + (float(at) - float(release_at) - float(lat_ref))


def start_for(base, release_at, at, lat_i=0.0, lat_ref=0.0):
    """某台设备在 `at` 被放行时，音频内容应该从第几秒开始

    推导：这台在 `at` 拿到流，真正出声是 `at + lat_i`；那时组里应该听到
    `pos(at + lat_i)`，所以起点就该取这个值。lat_i == lat_ref 时退化成
    「播放头在它出声那一刻的位置」，也正是最常见的情形。
    """
    return max(0.0, pos_at(base, release_at, float(at) + float(lat_i), lat_ref))


def err_ms(dev_pos, expect_pos):
    """偏移：正数=这台跑到前面去了，负数=落在后面（毫秒）"""
    return int(round((float(dev_pos) - float(expect_pos)) * 1000.0))


def lat_ms(audible_at, release_at):
    """由「出声时刻」反推延迟（毫秒），负值当 0 处理"""
    return max(0.0, (float(audible_at) - float(release_at)) * 1000.0)


def need_fix(err, bad_ms, fixes, max_fixes=2):
    """要不要对这台动手。返回 (yes, 原因)

    纠偏是「把这台重推一遍」，会有一声断点，所以只在明显跑偏时做：
    阈值默认 400 毫秒（同房间能听出来的量级），且每首最多修 2 次。
    """
    if fixes >= max_fixes:
        return False, "本首已修 %d 次" % fixes
    if abs(int(err)) < int(bad_ms):
        return False, "偏移 %dms 在容差内" % int(err)
    return True, "偏移 %dms 超阈值 %dms" % (int(err), int(bad_ms))


class Timeline:
    """组共享的播放头。一组一曲一条，切歌重开一条。"""

    def __init__(self, base=0.0, release_at=None, lat_ref=0.0):
        self.base = float(base)
        self.release_at = float(release_at if release_at is not None else time.time())
        self.lat_ref = float(lat_ref)

    def pos(self, at=None):
        return pos_at(self.base, self.release_at, at if at is not None else time.time(),
                      self.lat_ref)

    def start_for(self, lat_i=0.0, at=None):
        return start_for(self.base, self.release_at,
                         at if at is not None else self.release_at,
                         lat_i, self.lat_ref)

    def dump(self):
        return {"base": round(self.base, 3),
                "release_at": round(self.release_at, 3),
                "lat_ref": int(self.lat_ref),
                "pos": int(round(self.pos()))}


class LatencyStore:
    """每台设备「放行 → 出声」的实测延迟，落 conf/sync.json 跨重启保留"""

    def __init__(self, cfg=None, path=None):
        self.cfg = cfg
        self.path = path or DEFAULT_PATH
        if cfg is not None and path is None:
            try:
                s = cfg.get("group") or {}
                sy = s.get("sync") or {}
                self.path = cfg.abspath(str(sy.get("file") or DEFAULT_PATH))
            except Exception:                        # noqa: BLE001
                self.path = DEFAULT_PATH
        self._lock = threading.Lock()
        self._data = self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                return {str(k): [float(x) for x in (v or [])][-SAMPLE_KEEP:]
                        for k, v in (d.get("lat") or {}).items()}
        except FileNotFoundError:
            return {}
        except Exception as e:                       # noqa: BLE001
            log.warning("延迟样本读取失败（%s），从空开始", e)
        return {}

    def _save_locked(self):
        d = os.path.dirname(self.path) or "."
        try:
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".sync.", dir=d)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"lat": self._data}, f, ensure_ascii=False, indent=1)
                f.write("\n")
            os.replace(tmp, self.path)
        except Exception as e:                       # noqa: BLE001
            log.warning("延迟样本写入失败：%s", e)

    def add(self, did, value):
        """记一个样本（毫秒）。异常值直接丢：>4 秒的延迟不是延迟，是重连。"""
        v = float(value)
        if not (0.0 <= v <= 4000.0):
            return
        did = str(did)
        with self._lock:
            s = self._data.setdefault(did, [])
            s.append(round(v, 1))
            del s[:-SAMPLE_KEEP]
            self._save_locked()

    def get(self, did, default=0.0):
        with self._lock:
            s = list(self._data.get(str(did)) or [])
        return float(statistics.median(s)) if s else float(default)

    def known(self, did):
        with self._lock:
            return bool(self._data.get(str(did)))

    def dump(self):
        with self._lock:
            return {k: int(round(statistics.median(v))) if v else 0
                    for k, v in self._data.items()}


class Gate:
    """服务端放行闸门：设备来拿流时先压住，到点一起放

    上限 `max_hold`（默认 8 秒）：设备等太久会自己断流，
    宁可晚一点对齐也不要让某台直接播不出来。
    """

    def __init__(self, cfg=None):
        self.max_hold = 8.0
        self.early_log = True
        if cfg is not None:
            try:
                sy = ((cfg.get("group") or {}).get("sync") or {})
                self.max_hold = float(sy.get("max_hold_sec") or 8.0)
            except Exception:                        # noqa: BLE001
                pass
        self.stat = {"held": 0, "late": 0, "max_wait_ms": 0, "max_late_ms": 0}

    async def hold(self, release_at, name=""):
        """压到 release_at 再返回。返回本次的实际等待/迟到毫秒。"""
        if not release_at:
            return {"waited_ms": 0, "late_ms": 0, "clamped": False}
        now = time.time()
        wait = float(release_at) - now
        clamped = False
        if wait <= 0:
            late = int(round(-wait * 1000))
            self.stat["late"] += 1
            self.stat["max_late_ms"] = max(self.stat["max_late_ms"], late)
            if self.early_log and late > 300:
                log.info("同步闸门：%s 晚到 %dms（已直接放行）", name or "设备", late)
            return {"waited_ms": 0, "late_ms": late, "clamped": False}
        if wait > self.max_hold:
            wait = self.max_hold
            clamped = True
        ms = int(round(wait * 1000))
        self.stat["held"] += 1
        self.stat["max_wait_ms"] = max(self.stat["max_wait_ms"], ms)
        log.info("同步闸门：%s 压 %dms 后放行", name or "设备", ms)
        await asyncio.sleep(wait)
        return {"waited_ms": ms, "late_ms": 0, "clamped": clamped}


class SyncManager:
    """把时间轴、延迟样本、闸门收在一起，供组播与媒体路由共用"""

    def __init__(self, cfg=None):
        self.cfg = cfg
        self.gate = Gate(cfg)
        self.lat = LatencyStore(cfg)
        self._lock = threading.Lock()
        self._devs = {}          # did -> {"start", "release_at", "fixes", "pos_ms", "err_ms"}
        self.timeline = None
        self.pre_roll = 2.0
        self.poll_sec = 10.0
        self.bad_ms = 400
        self.assume_lat_ms = 400.0
        self.correct = True
        if cfg is not None:
            try:
                sy = ((cfg.get("group") or {}).get("sync") or {})
                self.pre_roll = float(sy.get("pre_roll_sec") or 2.0)
                self.poll_sec = float(sy.get("poll_sec") or 10.0)
                self.bad_ms = int(sy.get("fix_ms") or 400)
                self.assume_lat_ms = float(sy.get("assume_lat_ms") or 400)
                self.correct = bool(sy.get("correct", True))
            except Exception:                        # noqa: BLE001
                pass

    # ---------- 开一轮 ----------
    def begin(self, base=0.0, members=(), at=None):
        """开一条新的播放头：`at` 是放行时刻，没给就按 pre_roll 往后推"""
        rel = float(at if at is not None else time.time() + self.pre_roll)
        # 基准延迟取组内已测样本的中位数；没测过就用 assume_lat_ms
        known = [self.lat.get(d, self.assume_lat_ms) for d in members if self.lat.known(d)]
        lat_ref = statistics.median(known) / 1000.0 if known else self.assume_lat_ms / 1000.0
        self.timeline = Timeline(base, rel, lat_ref)
        with self._lock:
            self._devs = {}
        return self.timeline

    def plan(self, did):
        """这台下一次起播该用什么起点（配合 begin 返回的 release_at）"""
        tl = self.timeline
        if tl is None:
            return 0.0
        lat_i = self.lat.get(did, self.assume_lat_ms) / 1000.0
        return tl.start_for(lat_i, tl.release_at)

    def note(self, did, start, release_at):
        did = str(did)
        with self._lock:
            cur = self._devs.setdefault(did, {"fixes": 0})
            cur["start"] = float(start)
            cur["release_at"] = float(release_at)

    def bump_fix(self, did):
        with self._lock:
            self._devs.setdefault(str(did), {"fixes": 0})["fixes"] += 1

    # ---------- 观测 ----------
    def observe(self, did, clip_pos_sec, at=None):
        """喂一次设备回报的流内进度，返回这次的偏移（毫秒）与判定

        clip_pos_sec 是设备报的「这一路流里播到第几秒」，加上它当初的起点
        才是整首里的位置。
        """
        did = str(did)
        now = float(at if at is not None else time.time())
        with self._lock:
            d = dict(self._devs.get(did) or {})
        tl = self.timeline
        if not d or tl is None or clip_pos_sec is None:
            return None
        start = float(d.get("start") or 0.0)
        rel = float(d.get("release_at") or tl.release_at)
        dev_pos = start + float(clip_pos_sec)
        expect = tl.pos(now)
        e = err_ms(dev_pos, expect)
        # 反推这台「放行 → 出声」的延迟：出声时刻 ≈ 查询时刻 - 流内进度
        audible = now - float(clip_pos_sec)
        l = lat_ms(audible, rel)
        if 0 <= l <= 4000:
            self.lat.add(did, l)
        ok, why = need_fix(e, self.bad_ms, int(d.get("fixes") or 0))
        with self._lock:
            cur = self._devs.setdefault(did, {"fixes": 0})
            cur["pos_ms"] = int(round(dev_pos * 1000))
            cur["err_ms"] = e
            cur["lat_ms"] = int(round(l))
            cur["at"] = now
        return {"err_ms": e, "lat_ms": int(round(l)), "fix": ok, "why": why}

    def report(self, names=None):
        names = names or {}
        with self._lock:
            devs = {k: dict(v) for k, v in self._devs.items()}
        out = []
        for did, d in devs.items():
            out.append({"device_id": did,
                        "name": names.get(did) or did,
                        "start": round(float(d.get("start") or 0), 2),
                        "offset_ms": d.get("err_ms"),
                        "lat_ms": d.get("lat_ms") or self.lat.dump().get(did),
                        "fixes": int(d.get("fixes") or 0),
                        "measured_at": int(d.get("at") or 0)})
        out.sort(key=lambda x: abs(x.get("offset_ms") or 0), reverse=True)
        return out

    def reset(self):
        with self._lock:
            self._devs = {}
        self.timeline = None
