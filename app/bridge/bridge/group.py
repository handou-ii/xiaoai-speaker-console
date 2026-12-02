"""音响组：把几台音箱编成一组，一起播放、一起控制

为什么要单开一层：现有的播放器是「一台一套」，每台自己计时、自己切歌。
多台同时起播时，各自计时几十秒就开始错位，一首歌唱完能差出十几秒。
所以组播必须有个统一的时间轴 —— 由一个组控制器持有队列与游标，
到点统一切歌、统一广播控制，各台只负责出声。

组本身落 conf/groups.json（跟着 conf 卷持久化，重装不丢）。

同步精度：不做服务端时间轴对齐，靠「并发下发 + 统一驱动」。
同型号、同一局域网实测起播音差在几百毫秒内，多只吸顶音箱覆盖同一空间
听不出来；真要做左右声道才需要 ?sync= 那套补偿。
"""
import asyncio
import json
import logging
import os
import tempfile
import threading
import time
import uuid

from .player import tail_grace
from .sync import SyncManager

log = logging.getLogger("group")

DEFAULT_PATH = "./conf/groups.json"


def _brief(g):
    return {"id": g.get("id") or "",
            "name": g.get("name") or "",
            "members": list(g.get("members") or []),
            "volume": int(g.get("volume") or 0),
            "created_at": int(g.get("created_at") or 0)}


class GroupManager:
    """组的增删改 + 组播编排

    players 由组播时从 bridge._ctxs 现取：设备是启动时建的，组是随时改的，
    存引用会把「改完配置没重启」的组播指到旧对象上。
    """

    def __init__(self, bridge):
        self.bridge = bridge
        self.cfg = bridge.cfg
        s = (self.cfg.get("group") or {}) if self.cfg else {}
        try:
            self.path = (self.cfg.abspath(str(s.get("file") or DEFAULT_PATH))
                         if self.cfg else DEFAULT_PATH)
        except Exception:                            # noqa: BLE001
            self.path = DEFAULT_PATH
        self._lock = threading.Lock()
        self._groups = self._load()
        # 统一时间轴：组播开播/切歌时给每条地址挂放行时刻，几台一起出声；
        # 播起来之后靠设备回报的进度算偏移，超阈值才单独纠偏（见 sync.py）。
        self.sync = SyncManager(bridge.cfg)
        self._watch_task = None
        self._no_pos = set()        # 已经说过「这台不报进度」的（设备|曲目）
        # 当前在播的组（同一时刻只让一组在放，否则两台不同组会互相盖）
        self.active = None          # {"id", "tracks", "cursor", "mode", "timer", "why"}
        self.master = None          # 正在驱动计时的 Player
        self._players = []          # 本轮参与组播的 Player

    # ---------- 落盘 ----------
    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                d = d.get("groups")
            if isinstance(d, list):
                return [_brief(g) for g in d
                        if isinstance(g, dict) and g.get("members")]
        except FileNotFoundError:
            return []
        except Exception as e:                       # noqa: BLE001
            log.warning("音响组读取失败（%s），这次从空开始", e)
        return []

    def _save(self):
        d = os.path.dirname(self.path) or "."
        try:
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".groups.", dir=d)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"groups": self._groups}, f, ensure_ascii=False, indent=1)
                f.write("\n")
            os.replace(tmp, self.path)
        except Exception as e:                       # noqa: BLE001
            log.warning("音响组写入失败：%s", e)

    # ---------- 增删改 ----------
    def list(self):
        with self._lock:
            return [dict(g) for g in self._groups]

    def get(self, gid):
        gid = str(gid or "")
        with self._lock:
            for g in self._groups:
                if g["id"] == gid:
                    return dict(g)
        return None

    def resolve(self, word):
        """按组名 / 成员房间名找组，给语音与模型用

        「客厅」「客厅那四台」「客厅的音响」都应落到客厅组：
        先精确匹配组名，再按组名包含，最后看成员设备名是否全在里面。
        """
        w = str(word or "").strip()
        if not w:
            return None
        gs = self.list()
        for g in gs:
            if g["name"] == w:
                return g
        for g in gs:
            if g["name"] and (w in g["name"] or g["name"] in w):
                return g
        ctxs = getattr(self.bridge, "_ctxs", {}) or {}
        for g in gs:
            names = [str((ctxs.get(d) or {}).get("name") or "") for d in g["members"]]
            if any(n and n in w for n in names) and len(names) > 1:
                return g
        return None

    def save(self, data):
        """新增或改名/改成员。返回组对象；校验失败抛 ValueError"""
        if not isinstance(data, dict):
            raise ValueError("参数不对")
        name = str(data.get("name") or "").strip()[:16]
        members = [str(x) for x in (data.get("members") or []) if str(x).strip()]
        # 去重但保留顺序
        seen = set()
        members = [m for m in members if not (m in seen or seen.add(m))]
        if not name:
            raise ValueError("给这组起个名字，比如「客厅」")
        if len(members) < 2:
            raise ValueError("至少选两台音箱才叫组合")
        ctxs = getattr(self.bridge, "_ctxs", {}) or {}
        unknown = [m for m in members if m not in ctxs]
        if unknown:
            raise ValueError("这些设备没在监听列表里：%s" % "、".join(unknown))
        gid = str(data.get("id") or "").strip()
        with self._lock:
            if gid:
                cur = next((g for g in self._groups if g["id"] == gid), None)
                if cur is None:
                    raise ValueError("这组不存在")
                cur.update({"name": name, "members": members})
                if "volume" in data:
                    cur["volume"] = max(0, min(100, int(data.get("volume") or 0)))
                g = dict(cur)
            else:
                for x in self._groups:
                    if x["name"] == name:
                        raise ValueError("已经有叫「%s」的组了" % name)
                g = {"id": "g_" + uuid.uuid4().hex[:8], "name": name,
                     "members": members,
                     "volume": max(0, min(100, int(data.get("volume") or 0))),
                     "created_at": int(time.time())}
                self._groups.append(g)
            self._save()
        log.info("音响组已保存：%s（%d 台）", g["name"], len(g["members"]))
        return dict(g)

    def delete(self, gid):
        with self._lock:
            before = len(self._groups)
            self._groups = [g for g in self._groups if g["id"] != str(gid or "")]
            if len(self._groups) == before:
                return False
            self._save()
        if self.active and self.active.get("id") == gid:
            self.active = None
            self.master = None
        return True

    # ---------- 组播 ----------
    def _ctx_players(self, members):
        """把设备号换成可用的播放器；离线的跳过（不能因为一台没插电整组不响）"""
        ctxs = getattr(self.bridge, "_ctxs", {}) or {}
        out = []
        for did in members:
            c = ctxs.get(did)
            if not c:
                continue
            pl = c.get("player")
            if pl is not None:
                out.append((did, c, pl))
        return out

    async def play(self, target, tracks, mode="seq", why="组播"):
        """target 可以是组 id、组对象，或设备号列表（临时组合）"""
        if isinstance(target, str):
            g = self.get(target) or self.resolve(target)
            members = (g or {}).get("members") or []
            gid = (g or {}).get("id") or ""
            gname = (g or {}).get("name") or target
        elif isinstance(target, dict):
            g = target
            members = g.get("members") or []
            gid = g.get("id") or ""
            gname = g.get("name") or ""
        else:
            members = [str(x) for x in (target or [])]
            gid, gname = "", "临时组合"
        got = self._ctx_players(members)
        if not got:
            return {"ok": False, "error": "这组里没有能用的音箱"}
        if not tracks:
            return {"ok": False, "error": "没有可播放的曲目"}

        await self._halt(keep_queue=False)
        # 主台：先按「当前说话的那台」定，不在组里就用第一台
        cur = getattr(self.bridge, "_cur_did", "") or ""
        master = next((pl for did, _c, pl in got if did == cur), got[0][2])
        self.master = master
        self._players = [pl for _d, _c, pl in got]
        for pl in self._players:
            pl.group = self
            pl.group_follow = (pl is not master)
            # 组播不等播报结束：说话台可能在别的房间，客厅这台没必要跟着等
            pl.defer_play = False
            pl._deferred_start = None
        self.active = {"id": gid, "name": gname, "tracks": list(tracks),
                       "cursor": 0, "mode": mode, "timer": None, "why": why,
                       "members": [d for d, _c, _p in got],
                       "started_at": time.time()}

        # 统一放行时刻：往后推 pre_roll 秒。四条地址都带上这个时刻，
        # 服务端会把各自的取流请求压到那一点一起放行 —— 设备「收到指令」的
        # 时间差被这一步吃掉了，剩下的只有同型号设备缓冲/解码的差异。
        tl = self.sync.begin(0.0, members=[d for d, _c, _p in got])
        rel = tl.release_at
        self.active.update({"release_at": rel, "base": 0.0,
                            "lat_ref": tl.lat_ref})
        log.info("组播对齐：放行时刻 +%.1fs，基准延迟 %.0fms，%d 台",
                 rel - time.time(), tl.lat_ref * 1000, len(got))

        # 并发下发：同一批曲目、同一放行时刻，设备各自缓冲
        res = await asyncio.gather(
            *[self._play_one(pl, 0, "组播开新队列", sync_at=rel)
              for pl in self._players],
            return_exceptions=True)
        for did, _c, pl in got:
            self.sync.note(did, 0.0, rel)
        names = "、".join(c.get("name") or d for d, c, _p in got)
        okn = sum(1 for r in res if isinstance(r, dict) and r.get("ok"))
        log.info("组播「%s」%d 台（%s）：%s", gname, len(self._players), names,
                 tracks[0] if tracks else "")
        self._arm_timer()
        self._start_watch()
        return {"ok": okn > 0, "group": gname, "devices": names,
                "count": okn, "queued": len(tracks),
                "now": str(tracks[0]) if tracks else "", "mode": mode,
                "sync": self.sync_report()}

    def _did_of(self, pl):
        """播放器反查设备号（组播里要按设备记账）"""
        ctxs = getattr(self.bridge, "_ctxs", {}) or {}
        for did, c in ctxs.items():
            if c.get("player") is pl:
                return did
        return ""

    async def _play_one(self, pl, index, why, sync_at=None):
        """让某一台播组队列的第 index 首。不改它的 group 标记。"""
        try:
            pl.queue = list(self.active["tracks"])
            pl.cursor = index
            pl.mode = self.active["mode"]
            pl._paused = False
            pl._speech_paused = False
            pl._resume_at = None
            return await pl._play_current(why=why, sync_at=sync_at)
        except Exception as e:                       # noqa: BLE001
            log.warning("组播下发失败（%s）：%s", getattr(pl, "speaker", None), e)
            return {"ok": False, "error": str(e)}

    async def _play_at(self, index, why):
        self.active["cursor"] = index
        # 切歌等于全体重新起播：重新给一个统一放行时刻。
        # 不重给的话，每台按自己的缓存节奏切，几十秒后又各走各的。
        tl = self.sync.begin(0.0, members=self.active.get("members") or [])
        rel = tl.release_at
        self.active.update({"release_at": rel, "base": 0.0, "lat_ref": tl.lat_ref})
        res = await asyncio.gather(
            *[self._play_one(pl, index, why, sync_at=rel) for pl in self._players],
            return_exceptions=True)
        for pl in self._players:
            did = self._did_of(pl)
            if did:
                self.sync.note(did, 0.0, rel)
        return res

    def _arm_timer(self):
        """由主台的计时器驱动整组切歌

        主台自己也会 _set_timer；这里把它的 timer 换掉会打乱进度记账，
        所以不动主台内部，而是让 Player.next() 在组播时转给本组（见 player.py）。
        """
        return None

    # ---------- 对齐：观察 + 纠偏 ----------
    def _start_watch(self):
        """起一个观察任务：每 poll_sec 读一次各台的真实进度，算偏移"""
        if self._watch_task is not None and not self._watch_task.done():
            return
        try:
            self._watch_task = asyncio.ensure_future(self._watch())
        except RuntimeError:                         # 没有事件循环（单测里）
            self._watch_task = None

    async def _watch(self):
        """轮询各台进度，把偏移记下来；明显跑偏的那台单独重推一次

        为什么只修「明显跑偏」：纠偏是重推一遍，会有一声断点。
        同型号设备靠统一放行时刻已经能对齐到几十毫秒，这里主要是兜底
        「某台被别处打断、卡了一瞬又接上」这类偶然事件。
        """
        try:
            while self.active:
                await asyncio.sleep(max(2.0, self.sync.poll_sec))
                if not self.active:
                    return
                for pl in list(self._players):
                    did = self._did_of(pl)
                    sp = getattr(pl, "speaker", None)
                    if not did or sp is None:
                        continue
                    try:
                        st = await sp.get_state(ttl=0)
                    except Exception:                # noqa: BLE001
                        continue
                    pos = (st or {}).get("position")
                    if (st or {}).get("status") != 1 or pos is None:
                        # 有的固件（如 L06A）给 URL 推流时不回报播放进度，
                        # 这台就只能靠统一放行时刻对齐，偏差测不出来 ——
                        # 说清楚是哪一种，别让人以为是没生效。
                        key = "%s|%s" % (did, self.active.get("cursor"))
                        if key not in self._no_pos:
                            self._no_pos.add(key)
                            log.info("对齐：%s 不报播放进度（status=%s，position=%s），"
                                     "这台只靠放行时刻对齐", did,
                                     (st or {}).get("status"), pos)
                        continue
                    try:
                        r = self.sync.observe(did, float(pos) / 1000.0)
                    except Exception:                # noqa: BLE001
                        r = None
                    if not r:
                        continue
                    log.info("对齐 %s：偏移 %+dms（延迟 %dms）%s", did,
                             r["err_ms"], r["lat_ms"], r["why"])
                    if r["fix"] and self.sync.correct:
                        self.sync.bump_fix(did)
                        await self._realign_one(pl, did, r["why"])
        except asyncio.CancelledError:
            return
        except Exception as e:                       # noqa: BLE001
            log.warning("对齐观察任务结束：%s", str(e)[:120])

    async def _realign_one(self, pl, did, why=""):
        """把一台重推到「按播放头它现在该在的位置」，并单独给它一个放行时刻

        这台会有一声断点，其余几台不受影响 —— 比整组重来代价小得多。
        """
        tl = self.sync.timeline
        if tl is None or not self.active:
            return {"ok": False, "error": "没有播放头"}
        rel = time.time() + self.sync.pre_roll
        lat_i = self.sync.lat.get(did, self.sync.assume_lat_ms) / 1000.0
        start = tl.start_for(lat_i, rel)
        self.sync.note(did, start, rel)
        log.info("对齐纠偏 %s：从 %.1fs 重推（%s）", did, start, why)
        try:
            return await pl._play_current(start=start, why="对齐纠偏", sync_at=rel)
        except Exception as e:                       # noqa: BLE001
            log.warning("对齐纠偏失败 %s：%s", did, str(e)[:100])
            return {"ok": False, "error": str(e)}

    async def realign(self, why="手动重新对齐"):
        """整组按当前播放头重来一遍：给一个新的统一放行时刻"""
        if not self.active:
            return {"ok": False, "error": "没有在播的组"}
        tl = self.sync.timeline
        base = tl.pos() if tl else 0.0
        members = self.active.get("members") or []
        tl2 = self.sync.begin(base, members=members)
        rel = tl2.release_at
        self.active.update({"release_at": rel, "base": base, "lat_ref": tl2.lat_ref})
        res = await asyncio.gather(
            *[self._play_one(pl, int(self.active.get("cursor") or 0), why,
                             sync_at=rel) for pl in self._players],
            return_exceptions=True)
        for pl in self._players:
            did = self._did_of(pl)
            if did:
                self.sync.note(did, base, rel)
        okn = sum(1 for r in res if isinstance(r, dict) and r.get("ok"))
        return {"ok": okn > 0, "devices": okn, "base": round(base, 1),
                "sync": self.sync_report()}

    async def join(self, did):
        """把一台设备中途加进正在播的组：按当前播放头算起点，追上去"""
        if not self.active:
            return {"ok": False, "error": "没有在播的组"}
        tl = self.sync.timeline
        if tl is None:
            return {"ok": False, "error": "没有播放头"}
        got = self._ctx_players([str(did)])
        if not got:
            return {"ok": False, "error": "这台设备不在监听列表里"}
        _d, _c, pl = got[0]
        if pl in self._players:
            return {"ok": True, "already": True}
        tl.lat_ref = tl.lat_ref or (self.sync.assume_lat_ms / 1000.0)
        rel = time.time() + self.sync.pre_roll
        lat_i = self.sync.lat.get(str(did), self.sync.assume_lat_ms) / 1000.0
        start = tl.start_for(lat_i, rel)
        pl.group = self
        pl.group_follow = True
        pl.defer_play = False
        pl._deferred_start = None
        self._players.append(pl)
        idx = int(self.active.get("cursor") or 0)
        self.sync.note(str(did), start, rel)
        r = await self._play_one(pl, idx, "中途加入组播", sync_at=rel)
        if isinstance(self.active.get("members"), list) \
                and str(did) not in self.active["members"]:
            self.active["members"].append(str(did))
        log.info("中途加入组播：%s 从 %.1fs 起播", _c.get("name") or did, start)
        return {"ok": bool((r or {}).get("ok")), "start": round(start, 1),
                "device": _c.get("name") or did}

    async def next(self, reason="组播·切下一首"):
        if not self.active:
            return {"ok": False, "error": "没有在播的组"}
        tracks = self.active["tracks"]
        if not tracks:
            return {"ok": False, "error": "队列为空"}
        if self.master is not None and self.master.memory:
            self.master.memory.record_skip()
        nxt = self.active["cursor"] + 1
        if nxt >= len(tracks):
            if self.active["mode"] in ("shuffle", "loop"):
                nxt = 0
            else:
                return await self.stop("组播播完了")
        await self._play_at(nxt, reason)
        return {"ok": True, "index": nxt + 1, "total": len(tracks),
                "now": str(tracks[nxt])}

    async def prev(self, reason="组播·上一首"):
        if not self.active:
            return {"ok": False, "error": "没有在播的组"}
        if self.master is not None and self.master.memory:
            self.master.memory.record_skip()
        idx = max(0, int(self.active["cursor"]) - 1)
        await self._play_at(idx, reason)
        return {"ok": True, "index": idx + 1,
                "total": len(self.active["tracks"]),
                "now": str(self.active["tracks"][idx])}

    async def _call(self, players, fn, *a, **kw):
        """在「不许转回组控制器」的标记下调每个成员的同一方法

        不摘标记会直接递归：master.pause() → group.pause() → master.pause() …
        只对真正需要的成员调用：已经在暂停的再 resume、没在播的再 pause，
        都会把好好的流冲掉重推。
        """
        if not players:
            return []
        for pl in players:
            pl._group_call = True
        try:
            return await asyncio.gather(*[fn(pl, *a, **kw) for pl in players],
                                        return_exceptions=True)
        finally:
            for pl in players:
                pl._group_call = False

    async def pause(self, reason="组播·暂停"):
        if not self.active:
            return {"ok": False, "error": "没有在播的组"}
        live = [pl for pl in self._players
                if pl.queue and pl.cursor >= 0 and not pl._paused]
        await self._call(live, lambda p, r: p.pause(r, verify=False), reason)
        return {"ok": True, "paused": True, "devices": len(live)}

    async def resume(self, reason="组播·继续"):
        if not self.active:
            return {"ok": False, "error": "没有在播的组"}
        off = [pl for pl in self._players if getattr(pl, "_paused", False)]
        await self._call(off, lambda p, r: p.resume(r), reason)
        return {"ok": True, "resumed": True, "devices": len(off)}

    async def stop(self, reason="组播·停止"):
        await self._halt(keep_queue=False)
        return {"ok": True, "stopped": True, "reason": reason}

    async def _halt(self, keep_queue=False):
        """停掉上一轮组播，并把每台的 group 标记摘掉

        不摘标记的话，下一轮单台播放的 next() 还会转给组控制器，
        表现就是「单独点一台的下一首，所有台一起切」。
        """
        if self._watch_task is not None and not self._watch_task.done():
            self._watch_task.cancel()
        self._watch_task = None
        self.sync.reset()
        for pl in list(self._players or []):
            try:
                pl.group = None
                pl.group_follow = False
            except Exception:                        # noqa: BLE001
                pass
        if not keep_queue:
            for pl in list(self._players or []):
                try:
                    await pl.stop("组播结束")
                except Exception:                    # noqa: BLE001
                    pass
        self._players = []
        self.master = None
        self.active = None

    async def volume(self, gid, value):
        g = self.get(gid)
        if not g:
            return {"ok": False, "error": "这组不存在"}
        v = max(0, min(100, int(value)))
        got = self._ctx_players(g["members"])
        done = 0
        for _did, c, _pl in got:
            sp = c.get("speaker")
            if sp is None:
                continue
            try:
                r = await sp.set_volume(v)
                if r.get("ok"):
                    done += 1
            except Exception:                        # noqa: BLE001
                log.warning("组内音量失败：%s", c.get("name"))
        with self._lock:
            cur = next((x for x in self._groups if x["id"] == g["id"]), None)
            if cur is not None:
                cur["volume"] = v
                self._save()
        return {"ok": done > 0, "volume": v, "devices": done}

    # ---------- 取曲 ----------
    async def pick(self, query, mode="shuffle", limit=20):
        """给组播取一批曲目：本地优先，本地没有再去在线找

        和单台播放器同一口径（本地 pick → 在线 best_match），但不走
        player._online_fallback：那条路会直接把歌推给单台，组播不要那个副作用。
        """
        lib = getattr(self.bridge, "library", None)
        q = str(query or "").strip()
        if not q:
            try:
                return (lib.random_pick(limit) if lib is not None else []), ""
            except Exception:                        # noqa: BLE001
                return [], ""
        try:
            tracks = lib.pick(q, mode, limit) if lib is not None else []
        except Exception:                            # noqa: BLE001
            tracks = []
        if tracks:
            return tracks, ""
        pl = getattr(self.bridge, "player", None)
        eng = ((getattr(pl, "providers", None) or {}).get("netease")
               or getattr(pl, "online", None))
        if eng is None:
            return [], "本地没有「%s」，在线通道也没就绪" % q
        try:
            from . import online as online_mod
            rows = await asyncio.to_thread(eng.search, q, 10)
            hit = online_mod.best_match(q, rows) if rows else None
            if not hit:
                return [], "本地和在线都没找到「%s」" % q
            t = online_mod.track_from_row(hit, "netease")
            return [t], ""
        except Exception as e:                       # noqa: BLE001
            log.warning("组播在线取曲失败：%s", str(e)[:100])
            return [], "在线搜索失败：%s" % str(e)[:60]

    # ---------- 查询 ----------
    def playing(self):
        """当前组播状态，给页面与模型报事实"""
        if not self.active:
            return None
        a = self.active
        tracks = a.get("tracks") or []
        idx = int(a.get("cursor") or 0)
        cur = tracks[idx] if 0 <= idx < len(tracks) else None
        ctxs = getattr(self.bridge, "_ctxs", {}) or {}
        names = [(ctxs.get(d) or {}).get("name") or d for d in a.get("members") or []]
        return {"id": a.get("id"), "name": a.get("name"),
                "playing": bool(self._players),
                "members": names,
                "index": idx + 1, "total": len(tracks),
                "now": str(cur) if cur else "",
                "elapsed": int(self.master._elapsed()) if self.master else 0,
                "dur": int(self.master._dur(cur) or 0) if (self.master and cur) else 0,
                "sync": self.sync_report()}

    def sync_report(self):
        """对齐实况：播放头 + 每台的偏移/延迟/修过几次，给页面和模型看"""
        ctxs = getattr(self.bridge, "_ctxs", {}) or {}
        names = {d: (c.get("name") or d) for d, c in ctxs.items()}
        tl = self.sync.timeline
        devs = self.sync.report(names) if tl else []
        return {"pos": round(tl.pos(), 1) if tl else 0,
                "release_at": round(tl.release_at, 1) if tl else 0,
                "lat_ref_ms": int(round((tl.lat_ref if tl else 0) * 1000)),
                "devices": devs,
                "unmeasured": [d["name"] for d in devs if d.get("offset_ms") is None],
                "gate": dict(self.sync.gate.stat)}

    def of(self, did):
        """这台设备属于哪个在播组（不在组播里返回 None）"""
        if not self.active:
            return None
        if str(did) in (self.active.get("members") or []):
            return self
        return None
