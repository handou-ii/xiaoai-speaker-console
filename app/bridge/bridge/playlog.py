"""播放历史：这颗音箱到底放过哪些歌

和 memory.py 的 play_event 不是一回事：那边的数据是「偏好证据」，只记本地曲、
会被衰减、也刻意不含在线曲目（否则网易推荐会污染「你常听」）。这里要的是
**用户能翻、能点着重播的清单**，在线曲目同样算，所以单开一份。

存 conf/playlog.json，最多 200 条，同一首合并成一条（移到最前、次数 +1）。
播放器只在**换曲**时调 add：同一首被看门狗抢回来、拖动进度续播都不算新的一次，
否则一首卡住的歌能在列表里刷出十条。
"""
import json
import logging
import os
import tempfile
import threading
import time

log = logging.getLogger("playlog")

DEFAULT_PATH = "./conf/playlog.json"
MAX_ITEMS = 200


def _brief(d):
    """给页面/模型看的一行，字段与在线搜索行对齐，省得前端两套渲染"""
    return {"tid": d.get("tid") or "",
            "name": d.get("name") or "",
            "artist": d.get("artist") or "",
            "online": bool(d.get("online")),
            "sid": d.get("sid") or "",
            "provider": d.get("provider") or "",
            "dur": int(d.get("dur") or 0),
            "ts": int(d.get("ts") or 0),
            "plays": int(d.get("plays") or 1)}


def when_text(ts):
    """人话时间：今天只给时分，昨天说「昨天」，更早给月日"""
    if not ts:
        return ""
    now = time.localtime()
    t = time.localtime(ts)
    if (t.tm_year, t.tm_yday) == (now.tm_year, now.tm_yday):
        return time.strftime("%H:%M", t)
    if (t.tm_year, t.tm_yday) == (now.tm_year, now.tm_yday - 1):
        return "昨天 " + time.strftime("%H:%M", t)
    if t.tm_year == now.tm_year:
        return time.strftime("%m-%d %H:%M", t)
    return time.strftime("%Y-%m-%d", t)


class PlayLog:
    def __init__(self, cfg):
        s = (cfg.get("playlog") or {}) if cfg else {}
        try:
            self.path = cfg.abspath(str(s.get("file") or DEFAULT_PATH)) if cfg else DEFAULT_PATH
        except Exception:                            # noqa: BLE001
            self.path = DEFAULT_PATH
        self.limit = int(s.get("max") or MAX_ITEMS)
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
                return [x for x in d if isinstance(x, dict) and x.get("name")][:self.limit]
        except FileNotFoundError:
            return []
        except Exception as e:                       # noqa: BLE001
            log.warning("播放历史读取失败（%s），这次从空开始", e)
        return []

    def _save(self):
        d = os.path.dirname(self.path) or "."
        try:
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".playlog.", dir=d)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"items": self._items}, f, ensure_ascii=False, indent=1)
                f.write("\n")
            os.replace(tmp, self.path)
        except Exception as e:                       # noqa: BLE001
            log.warning("播放历史写入失败：%s", e)

    # ---------- 写入 ----------
    def add(self, track, why=""):
        """记一次起播。track 可以是本地 Track 或 OnlineTrack"""
        try:
            tid = str(getattr(track, "tid", "") or "")
            if not tid:
                return None
            online = bool(getattr(track, "online", False))
            rec = {"tid": tid,
                   "name": str(getattr(track, "name", "") or ""),
                   "artist": str(getattr(track, "artist", "") or ""),
                   "online": online,
                   "sid": str(getattr(track, "sid", "") or "") if online else "",
                   "provider": str(getattr(track, "provider", "") or "") if online else "",
                   "dur": int(getattr(track, "dur", 0) or 0) if online else 0,
                   "ts": int(time.time()),
                   "plays": 1,
                   "why": str(why or "")[:40]}
        except Exception as e:                       # noqa: BLE001
            log.debug("播放历史组装失败：%s", e)
            return None
        with self._lock:
            old = None
            rest = []
            for it in self._items:
                if it.get("tid") == tid:
                    old = it
                else:
                    rest.append(it)
            if old:
                rec["plays"] = int(old.get("plays") or 1) + 1
                # 时长偶尔第一次拿不到（在线要等取链才有），沿用上次的
                rec["dur"] = rec["dur"] or int(old.get("dur") or 0)
            self._items = [rec] + rest
            if len(self._items) > self.limit:
                self._items = self._items[:self.limit]
            self._save()
        return _brief(rec)

    def clear(self):
        with self._lock:
            n = len(self._items)
            self._items = []
            self._save()
        return n

    def forget(self, tid):
        with self._lock:
            before = len(self._items)
            self._items = [x for x in self._items if x.get("tid") != tid]
            if len(self._items) != before:
                self._save()
        return before - len(self._items)

    # ---------- 读取 ----------
    def items(self, limit=50):
        with self._lock:
            rows = list(self._items)[:max(1, min(int(limit or 50), self.limit))]
        return [_brief(x) for x in rows]

    def get(self, tid):
        tid = str(tid or "")
        with self._lock:
            for it in self._items:
                if it.get("tid") == tid:
                    return dict(it)
        return None

    def last(self):
        with self._lock:
            return dict(self._items[0]) if self._items else None

    def count(self):
        with self._lock:
            return len(self._items)

    def find_name(self, word):
        """按歌名/歌手找一条（给「放上次那首」之外的说法用，如「放上次的周杰伦」）"""
        w = str(word or "").strip().lower()
        if not w:
            return None
        with self._lock:
            for it in self._items[:40]:
                if w in str(it.get("name") or "").lower() \
                        or w in str(it.get("artist") or "").lower():
                    return dict(it)
        return None
