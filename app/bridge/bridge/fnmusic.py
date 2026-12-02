"""飞牛音乐接入（HTTP 客户端）

bridge 跑在容器里，看不到宿主机的飞牛音乐 Unix socket 与音乐库，所以真正
的读取由控制台服务（hub，8900）的 /fnapi/* 完成，这里只发 HTTP 请求。

控制台侧不实现任何平台的加密与账号存取：music-token 由 hub 从 music.db
只读取用，本模块不接触凭据，也不需要配置任何账号密码。
"""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("fnmusic")

BASE = os.environ.get("FN_API_BASE",
                      "http://host.docker.internal:8900/fnapi")
PROVIDER = "fn"
LABEL = "飞牛音乐"


class FnUnavailable(Exception):
    """飞牛音乐不可用（没装、没令牌、socket 不通）"""


class FnMusic:
    def __init__(self, port=8790, base=None):
        self.port = int(port)
        self.base = (base or BASE).rstrip("/")
        self._last_state = None

    # ---------- 底层 ----------

    def _get(self, path, timeout=30):
        url = self.base + path
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                detail = json.loads(e.read() or b"{}")
            except Exception:                        # noqa: BLE001
                detail = {}
            why = detail.get("error") or ("HTTP %s" % e.code)
            raise FnUnavailable(why)
        except Exception as e:                       # noqa: BLE001
            raise FnUnavailable("连不上控制台服务（%s）" % type(e).__name__)

    # ---------- 状态 ----------

    def account(self):
        """能不能用：只要能列出歌单就算就绪（hub 会先查令牌）"""
        try:
            d = self._get("/playlist/list", timeout=12)
        except FnUnavailable as e:
            return {"logged": False, "nickname": "", "userId": "",
                    "reason": str(e)}
        if d.get("data") is None and d.get("code") not in (0, None):
            return {"logged": False, "nickname": "", "userId": "",
                    "reason": "飞牛音乐返回异常"}
        return {"logged": True, "nickname": LABEL, "userId": "local",
                "reason": ""}

    # ---------- 行映射 ----------

    @staticmethod
    def _split_title(title):
        t = str(title or "未知曲目")
        m = re.match(r"^\[([^\]]+)\]\s*(.*)$", t)
        if m:
            return m.group(1), (m.group(2) or "未知曲目")
        return "", t

    def _row(self, item):
        tag, title = self._split_title(item.get("title"))
        artists = item.get("artists") or []
        album = item.get("album") or {}
        ms = item.get("duration") or 0
        try:
            sec = int(round(int(ms) / 1000.0)) if ms else 0
        except (TypeError, ValueError):
            sec = 0
        return {
            "id": str(item.get("guid") or ""),
            "name": title,
            "artist": "/".join((a.get("name") or "") for a in artists
                               if a.get("name")) or "未知歌手",
            "album": (album.get("name") or "") if isinstance(album, dict) else "",
            "duration": sec,
            "provider": PROVIDER,
            "online": bool(tag),
            "source": tag,
        }

    # ---------- 搜索 ----------

    def search(self, q, limit=30):
        q = (q or "").strip()
        if not q:
            return []
        try:
            limit = max(1, min(200, int(limit or 30)))
        except (TypeError, ValueError):
            limit = 30
        path = "/search/track?q=%s&page=1&limit=%d" % (urllib.parse.quote(q), limit)
        try:
            d = self._get(path, timeout=40)
        except FnUnavailable as e:
            log.warning("飞牛搜索不可用：%s", e)
            return []
        rows = ((d.get("data") or {}).get("list")) or []
        out = [self._row(t) for t in rows if t.get("guid")]
        log.info("飞牛搜索「%s」%d 条（在线 %d）", q[:20], len(out),
                 sum(1 for r in out if r["online"]))
        return out

    # ---------- 歌单 ----------

    def playlists(self):
        try:
            d = self._get("/playlist/list", timeout=20)
        except FnUnavailable as e:
            log.warning("取飞牛歌单失败：%s", e)
            return []
        rows = ((d.get("data") or {}).get("list")) or []
        out = []
        for p in rows:
            gid = str(p.get("guid") or "")
            cnt = p.get("trackCount")
            if cnt is None and len(out) < 40:
                # 飞牛只给「每日推荐」这类在线歌单带 trackCount，用户自建的
                # 歌单这个字段直接缺失（2026-12-01 实测「纯音乐」「周杰伦」
                # 都是 None）。不补的话界面上每个歌单都显示 0 首，看着像
                # 「歌单没同步」。这里现场数一次，歌单数量有限，代价可接受。
                try:
                    cnt = len(self.playlist_tracks(gid))
                except Exception:                   # noqa: BLE001
                    cnt = 0
            out.append({
                "id": gid,
                "name": p.get("name") or "未命名歌单",
                "count": cnt or 0,
                "daily": bool(p.get("isDaily")),
                "provider": PROVIDER,
            })
        return out

    def playlist_tracks(self, pid):
        pid = str(pid or "").strip()
        if not pid:
            return []
        try:
            d = self._get("/tracks?playlist=" + urllib.parse.quote(pid),
                          timeout=25)
        except FnUnavailable as e:
            log.warning("取歌单曲目失败：%s", e)
            return []
        return d.get("tracks") or []

    def daily(self, force=False):
        for p in self.playlists():
            if p.get("daily"):
                return self.playlist_tracks(p["id"])
        return []

    # ---------- 取流 ----------

    # ---------- 曲库分类（专辑 / 歌手 / 风格 / 最近 / 收藏 / 全部） ----------

    def lib(self, what, params=None):
        """分类读数：hub 侧直接读飞牛自己的 music.db，这里只管转发。

        飞牛的 /track/list 不认 albumGuid / artistGuid / genreGuid，
        传什么都回全库，所以筛选一律走 hub 的 /fnlib/*。
        """
        root = self.base[:-len("/fnapi")] if self.base.endswith("/fnapi") else self.base
        q = urllib.parse.urlencode(
            {k: v for k, v in (params or {}).items() if v not in (None, "")})
        url = root + "/fnlib/" + str(what or "albums") + (("?" + q) if q else "")
        try:
            with urllib.request.urlopen(url, timeout=25) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                detail = json.loads(e.read() or b"{}")
            except Exception:                        # noqa: BLE001
                detail = {}
            raise FnUnavailable(detail.get("error") or ("HTTP %s" % e.code))
        except Exception as e:                       # noqa: BLE001
            raise FnUnavailable("连不上控制台服务（%s）" % type(e).__name__)

    def _probe(self, sid):
        """探一次上游的类型与长度。

        飞牛吐的是原始文件（flac/mp3/m4a），格式判断错了转流层会用
        -c copy 把 flac 塞进 mp3 容器，设备直接播不出来。
        """
        url = "%s/stream?guid=%s" % (self.base, urllib.parse.quote(sid, safe=""))
        try:
            req = urllib.request.Request(url, method="HEAD")
            with urllib.request.urlopen(req, timeout=10) as r:
                return (r.headers.get("Content-Type") or "",
                        int(r.headers.get("Content-Length") or 0))
        except Exception:                            # noqa: BLE001
            return "", 0

    def local_file(self, sid):
        """库内曲目 -> 磁盘真实文件；音源扩展搜来的在线结果返回 None

        飞牛只给扫进库的文件登记 audio_file.path，在线搜索结果没有这条记录，
        所以这个查询天然就是「这条歌能不能直接读本地文件」的判据
        （2026-12-01 实测：库内曲目 ok:true 带 path/suffix/size；音源结果
        ok:false「库里没有这条曲目」）。
        """
        sid = str(sid or "").strip()
        if not sid:
            return None
        try:
            d = self._get("/path?guid=" + urllib.parse.quote(sid, safe=""),
                          timeout=8)
        except FnUnavailable:
            return None
        if not d.get("ok"):
            return None
        fp = str(d.get("path") or "")
        if not fp:
            return None
        return {"path": fp, "suffix": str(d.get("suffix") or ""),
                "size": int(d.get("size") or 0),
                # 查到记录但磁盘上没文件（目录重组后飞牛没重扫）：调用方据此
                # 直接跳过这一首，别把地址推给设备让设备去撞 404。
                "exists": bool(d.get("exists")) and not d.get("deleted")}

    def song_url(self, sid):
        sid = str(sid or "").strip()
        if not sid:
            return None
        ctype, size = self._probe(sid)
        low = ctype.lower()
        if "flac" in low:
            kind = "flac"
        elif "mp4" in low or "m4a" in low or "aac" in low:
            kind = "m4a"
        elif "wav" in low:
            kind = "wav"
        else:
            kind = "mp3"
        return {
            "url": "%s/stream?guid=%s" % (self.base,
                                          urllib.parse.quote(sid, safe="")),
            "type": kind,
            "ctype": ctype or "audio/mpeg",
            "size": size,
            "fn": True,
        }
