"""听歌数据统计：每次起播落一行事件，页面按天/周/月聚合

和 playlog 的分工：那边是「最近播过什么」的合并清单（同一首只留一条、
只记最后一次时间），用户能翻能点；这里要的是**每一次**起播的时间点，
才能算趋势、时段分布和 Top 榜，所以单开一份 append-only 事件流。

存 conf/playstats.jsonl，一行一个 JSON。保留最近 max 条（默认 5000），
超了重写成最近 keep 条（默认 4000）—— 一次起播约 150 字节，5000 条
约 750KB，够放一年多，没必要上 sqlite。

收听时长是**估算**：一次起播记到下一次起播之间的间隔，与曲目时长取小。
用户听完一首 = 间隔≈时长，中途切歌 = 间隔就是真实收听秒数。最后一首
按「到现在」算，所以正在听的那首也会计入。
"""
import json
import logging
import os
import tempfile
import threading
import time

log = logging.getLogger("stats")

DEFAULT_PATH = "./conf/playstats.jsonl"
MAX_EVENTS = 5000
KEEP_EVENTS = 4000
DEFAULT_DUR = 240          # 拿不到时长时的兜底秒数（在线曲目取链前常见）


def _ev(track, why=""):
    """把一次起播压成一行事件；字段名尽量短，5000 行也只是几百 KB"""
    try:
        name = str(getattr(track, "name", "") or "")
        if not name:
            return None
        online = bool(getattr(track, "online", False))
        return {"ts": int(time.time()),
                "tid": str(getattr(track, "tid", "") or ""),
                "n": name[:80],
                "a": str(getattr(track, "artist", "") or "")[:60],
                "on": 1 if online else 0,
                "pv": str(getattr(track, "provider", "") or "")[:12] if online else "",
                "d": int(getattr(track, "dur", 0) or 0),
                "w": str(why or "")[:24]}
    except Exception as e:                       # noqa: BLE001
        log.debug("统计事件组装失败：%s", e)
        return None


def _secs_of(e):
    d = int(e.get("d") or 0)
    return d if d > 0 else DEFAULT_DUR


def listened(events, now=None):
    """给每条事件补上「听了多久」（秒），返回新列表

    纯函数，方便单测：按时间升序，用相邻起播的间隔估，和曲目时长取小。
    间隔为负（时钟回拨、并发写）按 0 处理；超过 6 小时也按曲目时长算，
    那是隔了一夜再听，不是一首歌放了六小时。
    """
    now = int(now or time.time())
    ev = sorted([e for e in events if e.get("ts")], key=lambda x: int(x["ts"]))
    out = []
    for i, e in enumerate(ev):
        # 导入的历史（sd=1）没有真实起播间隔可用 —— 它的 ts 是最后一次
        # 播放的时刻，拿相邻两条去减只会得到几十秒，页面上就出现「听了
        # 4 秒」这种明显不对的数。这类直接按曲目时长算。
        if e.get("sd"):
            out.append(dict(e, heard=_secs_of(e)))
            continue
        nxt = int(ev[i + 1]["ts"]) if i + 1 < len(ev) else now
        gap = max(0, nxt - int(e["ts"]))
        if gap > 6 * 3600:
            gap = _secs_of(e)
        out.append(dict(e, heard=min(_secs_of(e), gap)))
    return out


def _fmt_date(ts, fmt="%Y-%m-%d"):
    return time.strftime(fmt, time.localtime(int(ts)))


def summarize(events, days=30, now=None):
    """聚合给页面用。纯函数：输入事件列表，输出可直接 json 的 dict"""
    now = int(now or time.time())
    days = max(0, int(days or 0))
    ev = listened(events, now)
    if days:
        since = now - days * 86400
        view = [e for e in ev if int(e["ts"]) >= since]
    else:
        view = ev

    total_plays = len(view)
    total_secs = sum(int(e.get("heard") or 0) for e in view)
    tracks = {}
    artists = {}
    why = {}
    hours = [0] * 24
    online = 0
    daily = {}
    for e in view:
        key = (e.get("n") or "", e.get("a") or "")
        t = tracks.setdefault(key, {"name": key[0], "artist": key[1],
                                    "plays": 0, "secs": 0})
        t["plays"] += 1
        t["secs"] += int(e.get("heard") or 0)
        an = e.get("a") or "未知"
        a = artists.setdefault(an, {"name": an, "plays": 0, "secs": 0, "tracks": set()})
        a["plays"] += 1
        a["secs"] += int(e.get("heard") or 0)
        a["tracks"].add(key)
        w = e.get("w") or "手动点播"
        why[w] = why.get(w, 0) + 1
        hours[time.localtime(int(e["ts"])).tm_hour] += 1
        if e.get("on"):
            online += 1
        d = _fmt_date(e["ts"])
        dd = daily.setdefault(d, {"d": d, "label": d[5:], "plays": 0, "secs": 0})
        dd["plays"] += 1
        dd["secs"] += int(e.get("heard") or 0)

    # 连续补零：趋势图不能因为某天没听就断开
    span = days or (len(daily) and
                    (int(now) - min(int(e["ts"]) for e in ev)) // 86400 + 1) or 30
    span = min(int(span), 366)
    series = []
    for i in range(span - 1, -1, -1):
        key = _fmt_date(now - i * 86400)
        series.append(daily.get(key) or {"d": key, "label": key[5:],
                                         "plays": 0, "secs": 0})

    today_key = _fmt_date(now)
    today = daily.get(today_key) or {"plays": 0, "secs": 0}

    top_tracks = sorted(tracks.values(), key=lambda x: (-x["plays"], -x["secs"]))[:12]
    top_artists = sorted(artists.values(), key=lambda x: (-x["plays"], -x["secs"]))[:10]
    for a in top_artists:
        a["tracks"] = len(a["tracks"])
    why_list = sorted(({"k": k, "plays": v} for k, v in why.items()),
                      key=lambda x: -x["plays"])[:8]

    recent = []
    for e in sorted(view, key=lambda x: -int(x["ts"]))[:20]:
        recent.append({"ts": int(e["ts"]),
                       "name": e.get("n") or "",
                       "artist": e.get("a") or "",
                       "online": bool(e.get("on")),
                       "heard": int(e.get("heard") or 0),
                       "why": e.get("w") or ""})

    return {"ok": True,
            "days": days,
            "from": int(view[0]["ts"]) if view else None,
            "to": now,
            "total": {"plays": total_plays, "secs": total_secs,
                      "tracks": len(tracks), "artists": len(artists)},
            "today": {"plays": int(today.get("plays") or 0),
                      "secs": int(today.get("secs") or 0)},
            "daily": series,
            "hours": hours,
            "top_tracks": top_tracks,
            "top_artists": top_artists,
            "why": why_list,
            "platform": {"online": online, "local": total_plays - online},
            "recent": recent}


class Stats:
    """事件流的读写。读在内存里缓存，写直接追加一行（不怕断电只丢最后一行）"""

    def __init__(self, cfg):
        s = (cfg.get("stats") or {}) if cfg else {}
        try:
            self.path = cfg.abspath(str(s.get("file") or DEFAULT_PATH)) if cfg else DEFAULT_PATH
        except Exception:                        # noqa: BLE001
            self.path = DEFAULT_PATH
        self.max = int(s.get("max") or MAX_EVENTS)
        self.keep = int(s.get("keep") or KEEP_EVENTS)
        self._lock = threading.Lock()
        self._cache = None
        self._lines = 0

    # ---------- 读 ----------
    def events(self):
        with self._lock:
            if self._cache is not None:
                return self._cache
        out = []
        try:
            with open(self.path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        e = json.loads(line)
                    except Exception:            # noqa: BLE001
                        continue                     # 半行（断电）直接跳过
                    if isinstance(e, dict) and e.get("n") and e.get("ts"):
                        out.append(e)
        except FileNotFoundError:
            pass
        except Exception as e:                   # noqa: BLE001
            log.warning("听歌统计读取失败（%s），这次按空处理", e)
        with self._lock:
            self._cache = out
            self._lines = len(out)
        return out

    # ---------- 写 ----------
    def add(self, track, why=""):
        e = _ev(track, why)
        if not e:
            return None
        d = os.path.dirname(self.path) or "."
        with self._lock:
            try:
                os.makedirs(d, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
                self._cache = None               # 下一次读重新解析
                self._lines += 1
                need_trim = self._lines > self.max
            except Exception as ex:              # noqa: BLE001
                log.warning("听歌统计写入失败：%s", ex)
                return None
        if need_trim:
            self._trim()
        return e

    def _trim(self):
        """超过 max 行就重写成最近 keep 行，避免无限长"""
        with self._lock:
            try:
                with open(self.path, encoding="utf-8") as f:
                    lines = [l for l in f if l.strip()]
            except Exception:                    # noqa: BLE001
                return
            if len(lines) <= self.max:
                return
            keep = lines[-self.keep:]
            d = os.path.dirname(self.path) or "."
            try:
                fd, tmp = tempfile.mkstemp(prefix=".playstats.", dir=d)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.writelines(keep)
                os.replace(tmp, self.path)
                self._cache = None
                self._lines = len(keep)
                log.info("听歌统计裁剪：%d → %d 行", len(lines), len(keep))
            except Exception as e:               # noqa: BLE001
                log.warning("听歌统计裁剪失败：%s", e)

    def summary(self, days=30, now=None):
        return summarize(self.events(), days=days, now=now)

    def seed_from(self, items, why="导入历史"):
        """首次启用时把「最近播放」清单导进来当基线

        统计从这一版才开始记，之前听过的只留在 playlog 里。不导会让页面
        一片空白、用户以为功能坏了；导进来每条按它**最后一次播放的时间**
        记一次，不虚构更早的时间点 —— 那种数据宁可少，不要假。
        """
        if not items or self.events():
            return 0
        d = os.path.dirname(self.path) or "."
        n = 0
        try:
            os.makedirs(d, exist_ok=True)
            with self._lock:
                with open(self.path, "a", encoding="utf-8") as f:
                    for it in items:
                        name = str(it.get("name") or "")
                        if not name or not it.get("ts"):
                            continue
                        e = {"ts": int(it["ts"]),
                             "tid": str(it.get("tid") or ""),
                             "n": name[:80],
                             "a": str(it.get("artist") or "")[:60],
                             "on": 1 if it.get("online") else 0,
                             "pv": str(it.get("provider") or "")[:12],
                             "d": int(it.get("dur") or 0),
                             "sd": 1,
                             "w": why}
                        f.write(json.dumps(e, ensure_ascii=False) + "\n")
                        n += 1
                self._cache = None
                self._lines += n
        except Exception as e:                   # noqa: BLE001
            log.warning("导入播放历史失败：%s", e)
            return 0
        if n:
            log.info("听歌统计：导入 %d 条历史作为基线", n)
        return n

    def count(self):
        return len(self.events())
