#!/usr/bin/env python3
"""小爱音响控制台 · Hub 后端

只用标准库，不依赖任何 pip 包，避免在 NAS 上装环境。

职责：
  1. 提供静态页面（app/ui）
  2. 反向代理到本机各应用端口，前端因此不用处理跨域
  3. 探测应用是否在线
"""
import gzip
import hashlib
import hmac
import http.client
import json
import os
import platform
import posixpath
import secrets
import socket
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import (parse_qs, parse_qsl, quote, unquote, urlparse,
                          urlsplit)

VERSION = "1.6.10"

PORT = int(os.environ.get("HUB_PORT") or 8900)
# 桌面 iframe 走平台网关时挂在 /app/xiaoai-console/ 前缀下；直连端口则挂在 /
GATEWAY_PREFIX = "/app/xiaoai-console"
# 网关套接字：应用根目录/xiaoai-console.sock（ui/config 的 gatewaySocket 指向它）
SOCK = os.environ.get("HUB_SOCK") or os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "xiaoai-console.sock"))
UI_DIR = os.path.abspath(os.environ.get("HUB_UI")
                         or os.path.join(os.path.dirname(__file__), "..", "ui"))
DATA_DIR = os.path.abspath(os.environ.get("HUB_DATA")
                           or os.path.join(os.path.dirname(__file__), "..", "..", "var"))
ETC_DIR = os.path.abspath(os.environ.get("HUB_ETC")
                          or os.path.join(os.path.dirname(__file__), "..", "..", "etc"))

# 小爱音箱桥接服务
BRIDGE_DEFAULT = os.environ.get("HUB_BRIDGE") or "http://127.0.0.1:8790"


# ---------- 飞牛音乐本地反代 ----------
# 桥接跑在容器里，看不到宿主机的 Unix socket 与音乐库，所以由这里转一层。
# 只接受回环与 Docker 私网来源，避免把整库音频暴露到局域网。
FN_DB = os.environ.get("FN_DB") or \
    "/usr/local/apps/@appdata/trim.music/db/music.db"
FN_SOCK = os.environ.get("FN_SOCK") or "/var/run/trim_music.socket"
FN_HOST = os.environ.get("FN_HOST") or "127.0.0.1:5666"
FN_API = "/music/api/v1"
_fn_state = {"tok": "", "at": 0.0}
_fn_lock = threading.Lock()


def _fn_ts(raw):
    """2026-12-31 03:43:04.754+08:00 → unix 秒（服务器即本地时区）"""
    s = str(raw or "").strip()[:19]
    try:
        return time.mktime(time.strptime(s, "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return 0.0


def _fn_token(refresh=False):
    with _fn_lock:
        if not refresh and _fn_state["tok"] and time.time() - _fn_state["at"] < 300:
            return _fn_state["tok"]
        tok = ""
        try:
            import sqlite3
            con = sqlite3.connect("file:%s?mode=ro" % FN_DB, uri=True, timeout=5)
            try:
                con.execute("PRAGMA query_only=1")
                rows = con.execute(
                    "select token, expired_at from user_token "
                    "order by id desc limit 30").fetchall()
            finally:
                con.close()
            now = time.time()
            best = 0.0
            for t, exp in rows:
                ts = _fn_ts(exp)
                if ts > now and ts > best:
                    best, tok = ts, t
        except Exception as e:
            log("读飞牛令牌失败: %s" % e)
        _fn_state["tok"] = tok
        _fn_state["at"] = time.time()
        return tok


def _fn_conn(timeout=30):
    class _C(http.client.HTTPConnection):
        def connect(self):
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(self.timeout)
            s.connect(FN_SOCK)
            self.sock = s

    return _C(FN_HOST, timeout=timeout)


def _fn_get(path, timeout=25):
    conn = _fn_conn(timeout)
    try:
        conn.request("GET", path, headers={
            "Host": FN_HOST, "Cookie": "music-token=" + _fn_token()})
        r = conn.getresponse()
        return r.status, r.getheader("Content-Type"), r.read()
    finally:
        conn.close()


def _fn_db_tracks(pid):
    import sqlite3
    sql = """
        select t.guid, t.title, t.duration_ms, al.name, group_concat(ar.name, '/')
          from playlist_track pt
          join track t on t.id = pt.track_id
          join audio_file a on a.id = t.audio_file_id
           and coalesce(a.is_physical_file_deleted, 0) = 0
          left join album al on al.id = t.album_id
          left join track_artist ta on ta.track_id = t.id
          left join artist ar on ar.id = ta.artist_id
         where pt.playlist_id = (select id from playlist where guid = ?)
         group by t.id
         order by pt.id
    """
    con = sqlite3.connect("file:%s?mode=ro" % FN_DB, uri=True, timeout=5)
    try:
        con.execute("PRAGMA query_only=1")
        rows = con.execute(sql, (pid,)).fetchall()
    finally:
        con.close()
    out = []
    for guid, title, ms, album, artists in rows:
        out.append({
            "id": str(guid or ""),
            "name": title or "未知曲目",
            "artist": (artists or "").replace(",", "/") or "未知歌手",
            "album": album or "",
            "duration": int(round((ms or 0) / 1000.0)),
            "provider": "fn",
            "online": False,
            "source": "",
        })
    return out

# ---------------- 飞牛音乐：音乐库分类读数 ----------------
# 飞牛的 /track/list 不认 albumGuid / artistGuid / genreGuid（传什么都回全库），
# 所以分类筛选一律直接读它自己的 music.db，只读打开、不写。

_FN_ARTISTS = ("(select group_concat(ar.name, '/') from track_artist ta "
               "join artist ar on ar.id = ta.artist_id where ta.track_id = t.id)")

# 飞牛给每条 audio_file 维护了「物理文件已删除」标记：目录被重组、文件被移走
# 之后，库里的记录仍指向旧路径，飞牛会把这个字段置 1。2026-12-01 实测全库
# 4155 条中 2172 条标记为 1，抽查 150 条文件确实全部不存在；标记为 0 的抽查
# 150 条全部存在 —— 这个标记是准的，曲库视图一律只列还在磁盘上的曲目。
_FN_ALIVE = ("t.audio_file_id in (select id from audio_file "
             "where coalesce(is_physical_file_deleted, 0) = 0)")


_PL_CNT = {}                 # guid -> [取到时间, 真实曲目数]
_PL_CNT_LOCK = threading.Lock()
_PL_CNT_LOADED = [False]
_PL_CNT_TTL = 900.0          # 秒；歌单内容变化不频繁，15 分钟内复用
_PL_REF = [False]            # 后台补数是否在跑


def _pl_cnt_file():
    return os.path.join(DATA_DIR, "fn_playlist_count.json")


def _pl_cnt_load():
    """把上次算好的计数读进来，重启后不用再逐个问飞牛"""
    if _PL_CNT_LOADED[0]:
        return
    _PL_CNT_LOADED[0] = True
    try:
        with open(_pl_cnt_file(), encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            for k, v in d.items():
                if isinstance(v, list) and len(v) == 2:
                    _PL_CNT[str(k)] = [float(v[0]), int(v[1] or 0)]
    except Exception:                              # noqa: BLE001
        pass


def _pl_cnt_save():
    with _PL_CNT_LOCK:
        data = dict(_PL_CNT)
    tmp = _pl_cnt_file() + ".tmp"
    try:
        os.makedirs(os.path.dirname(tmp), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, _pl_cnt_file())
    except Exception as e:                         # noqa: BLE001
        log("保存歌单计数失败: %s" % e)


def _fn_playlist_total(guid):
    """歌单真实曲目数：详情接口的 data.total

    飞牛的 /playlist/list 里 trackCount 是旧值（2026-12-03 实测「主线回忆」
    报 62，详情接口 total 是 117；「支线回忆」115 对 144），界面直接显示
    这个数就会和飞牛自己的界面不一致，所以以详情接口为准。
    """
    try:
        st, _ct, body = _fn_get(
            FN_API + "/track/playlist-detail/list?playlistGuid="
            + quote(str(guid or ""), safe="") + "&page=1", timeout=20)
        if st != 200:
            return None
        d = json.loads(body.decode("utf-8", "replace") or "{}")
        return int((d.get("data") or {}).get("total") or 0)
    except Exception:                              # noqa: BLE001
        return None


def _pl_cnt_apply(items):
    """先用缓存替换 trackCount，过期的交给后台补，请求本身不等飞牛"""
    _pl_cnt_load()
    now = time.time()
    stale = []
    for p in items:
        gid = str(p.get("guid") or "")
        with _PL_CNT_LOCK:
            hit = _PL_CNT.get(gid)
        if hit and hit[1]:
            p["trackCount"] = hit[1]
        if not hit or now - hit[0] >= _PL_CNT_TTL:
            stale.append(gid)
    if stale:
        _pl_cnt_refresh(stale)


def _pl_cnt_refresh(guids):
    """后台逐个补数

    飞牛对 Online 歌单的详情是串行算出来的（35 个歌单约 12 秒，并发无收益），
    所以放一个线程按顺序跑，算一个存一个；不占请求线程。
    """
    guids = [g for g in (guids or []) if g]
    if not guids:
        return
    with _PL_CNT_LOCK:
        if _PL_REF[0]:
            return
        _PL_REF[0] = True

    def run():
        try:
            for gid in guids:
                total = _fn_playlist_total(gid)
                if total is None:
                    continue
                with _PL_CNT_LOCK:
                    _PL_CNT[gid] = [time.time(), total]
                _pl_cnt_save()
        finally:
            with _PL_CNT_LOCK:
                _PL_REF[0] = False

    threading.Thread(target=run, daemon=True).start()


def _pl_cnt_warm():
    """启动预热：先拿歌单列表，把过期或缺的计数丢给后台补"""
    _pl_cnt_load()
    try:
        st, _ct, body = _fn_get(FN_API + "/playlist/list", timeout=20)
        if st != 200:
            return
        d = json.loads(body.decode("utf-8", "replace") or "{}")
        rows = ((d.get("data") or {}).get("list")) or []
    except Exception as e:                         # noqa: BLE001
        log("预热歌单计数失败: %s" % e)
        return
    now = time.time()
    stale = []
    for p in rows:
        gid = str(p.get("guid") or "")
        if not gid.startswith("online:"):
            continue
        with _PL_CNT_LOCK:
            hit = _PL_CNT.get(gid)
        if not hit or now - hit[0] >= _PL_CNT_TTL:
            stale.append(gid)
    log("歌单计数预热：%d 个待补" % len(stale))
    _pl_cnt_refresh(stale)


def _fn_virtual_tracks(pid):
    """虚拟歌单的曲目（每日推荐、音源扩展生成的网络歌单）

    这类歌单在 music.db 里没有 playlist_track 行 —— 曲目是扩展运行时生成的，
    所以查库只能拿到空。飞牛前端用的是 /track/playlist-detail/list，
    这里照抄同一条路；返回的 audioSpec 里带真实时长（毫秒），
    取它比按文件大小估算准确。

    该接口固定每页 50 条，pageSize / limit 都不生效，只认 page
    （2026-12-03 实测 page=1/2/3 分别是 50/50/17，total=117）。
    只取第一页会让 117 首的歌单只剩 50 首，所以按 page 翻到 total 为止。
    """
    out = []
    total = 0
    page = 1
    while page <= 60:              # 60 页 × 50 = 3000 首，防接口异常时空转
        st, _ct, body = _fn_get(
            FN_API + "/track/playlist-detail/list?playlistGuid="
            + quote(pid, safe="") + "&page=%d" % page)
        if st != 200:
            raise RuntimeError("飞牛返回 HTTP %s" % st)
        d = json.loads(body.decode("utf-8", "replace") or "{}")
        data = d.get("data") or {}
        rows = data.get("list") or []
        if not rows:
            break
        for it in rows:
            spec = it.get("audioSpec") or {}
            try:
                sec = int(round((spec.get("duration") or 0) / 1000.0))
            except (TypeError, ValueError):
                sec = 0
            names = [a.get("name") for a in (it.get("artists") or []) if a.get("name")]
            album = (it.get("album") or {}).get("name") or it.get("albumName") or ""
            out.append({
                "id": str(it.get("guid") or it.get("id") or ""),
                "name": it.get("title") or it.get("name") or "未知曲目",
                "artist": "/".join(names) or it.get("artist") or "未知歌手",
                "album": album,
                "duration": sec,
                "provider": "fn",
                "online": False,
            })
        try:
            total = int(data.get("total") or 0)
        except (TypeError, ValueError):
            total = 0
        if total and len(out) >= total:
            break
        if len(rows) < 50:         # 最后一页不满 50 条
            break
        page += 1
    log("飞牛歌单 %s 取到 %d 首（total=%d，%d 页）" % (pid, len(out), total, page))
    return out


def _fn_q(sql, args=()):
    import sqlite3
    con = sqlite3.connect("file:%s?mode=ro" % FN_DB, uri=True, timeout=10)
    try:
        con.execute("PRAGMA query_only=1")
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def _fn_row_tracks(rows):
    out = []
    for guid, title, ms, album, artists in rows:
        out.append({
            "id": str(guid or ""),
            "name": title or "未知曲目",
            "artist": (artists or "").replace(",", "/") or "未知歌手",
            "album": album or "",
            "duration": int(round((ms or 0) / 1000.0)),
            "provider": "fn",
            "online": False,
        })
    return out


def _fn_lib_albums(kw, page, limit):
    off = (page - 1) * limit
    like = "%" + kw + "%"
    live = ("al.id in (select t.album_id from track t "
            "join audio_file a on a.id = t.audio_file_id "
            "where coalesce(a.is_physical_file_deleted, 0) = 0)")
    total = _fn_q("select count(*) from album al where (? = '' or al.name like ?) "
                  "and " + live, (kw, like))[0][0]
    # 曲目数按 track 实算：album.total_track 有的是空的，直接显示会出一堆「0 首」
    # 只算还在磁盘上的曲目：整张已失效的专辑不列出来，点进去也是空
    rows = _fn_q(
        "select al.id, al.guid, al.name, count(t.id) "
        "from album al join track t on t.album_id = al.id "
        "join audio_file a on a.id = t.audio_file_id "
        "and coalesce(a.is_physical_file_deleted, 0) = 0 "
        "where (? = '' or al.name like ?) "
        "group by al.id order by 4 desc, al.name collate nocase limit ? offset ?",
        (kw, like, limit, off))
    ids = [r[0] for r in rows]
    who = {}
    if ids:
        marks = ",".join("?" * len(ids))
        for aid, name in _fn_q(
                "select distinct t.album_id, ar.name from track t "
                "join track_artist ta on ta.track_id = t.id "
                "join artist ar on ar.id = ta.artist_id "
                "where t.album_id in (%s)" % marks, ids):
            if name:
                who.setdefault(aid, []).append(name)
    out = []
    for aid, guid, name, cnt in rows:
        out.append({"id": guid or "", "name": name or "未知专辑",
                    "artist": "/".join(who.get(aid, [])[:2]),
                    "count": int(cnt or 0)})
    return {"list": out, "total": int(total)}


def _fn_lib_artists(kw, page, limit):
    off = (page - 1) * limit
    like = "%" + kw + "%"
    total = _fn_q(
        "select count(*) from artist ar where (? = '' or ar.name like ?) "
        "and exists (select 1 from track_artist ta join track t "
        "on t.id = ta.track_id join audio_file a on a.id = t.audio_file_id "
        "where ta.artist_id = ar.id "
        "and coalesce(a.is_physical_file_deleted, 0) = 0)",
        (kw, like))[0][0]
    rows = _fn_q(
        "select ar.guid, ar.name, count(distinct ta.track_id), "
        "count(distinct t.album_id) "
        "from artist ar "
        "join track_artist ta on ta.artist_id = ar.id "
        "join track t on t.id = ta.track_id "
        "join audio_file a on a.id = t.audio_file_id "
        "and coalesce(a.is_physical_file_deleted, 0) = 0 "
        "where (? = '' or ar.name like ?) "
        "group by ar.id order by 3 desc, ar.name collate nocase limit ? offset ?",
        (kw, like, limit, off))
    return {"list": [{"id": g or "", "name": n or "未知歌手",
                      "count": int(tn or 0), "albums": int(an or 0)}
                     for g, n, tn, an in rows],
            "total": int(total)}


def _fn_lib_genres():
    rows = _fn_q(
        "select g.guid, g.name, count(tg.track_id) from genre g "
        "join track_genre tg on tg.genre_id = g.id "
        "join track t on t.id = tg.track_id "
        "join audio_file a on a.id = t.audio_file_id "
        "and coalesce(a.is_physical_file_deleted, 0) = 0 "
        "group by g.id having count(tg.track_id) > 0 order by 3 desc")
    return {"list": [{"id": g or "", "name": n or "未知风格", "count": int(c or 0)}
                     for g, n, c in rows],
            "total": len(rows)}


def _fn_lib_tracks(kind, guid, page, limit):
    off = (page - 1) * limit
    if kind == "album":
        where = "t.album_id = (select id from album where guid = ?)"
    elif kind == "artist":
        where = ("t.id in (select track_id from track_artist where artist_id = "
                 "(select id from artist where guid = ?))")
    elif kind == "genre":
        where = ("t.id in (select track_id from track_genre where genre_id = "
                 "(select id from genre where guid = ?))")
    elif kind == "favorite":
        where, guid = "t.id in (select track_id from favorite_track)", ""
    elif kind == "all":
        where, guid = "1 = 1", ""
    else:
        where, guid = "0 = 1", ""
    where = where + " and " + _FN_ALIVE
    order = ("t.title collate nocase" if kind == "favorite" else
             "al.name collate nocase, t.disc_no is null, t.disc_no, "
             "t.track_no is null, t.track_no, t.title")
    sql = ("select t.guid, t.title, t.duration_ms, al.name, " + _FN_ARTISTS +
           " from track t left join album al on al.id = t.album_id "
           "where " + where + " order by " + order + " limit ? offset ?")
    total = _fn_q("select count(*) from track t where " + where,
                  (guid,) if guid else ())[0][0]
    rows = _fn_q(sql, ((guid,) if guid else ()) + (limit, off))
    return {"list": _fn_row_tracks(rows), "total": int(total)}


def _fn_lib_recent(page, limit, fav=False):
    off = (page - 1) * limit
    if fav:
        base = ("from favorite_track ph join track t on t.id = ph.track_id "
                "join audio_file a on a.id = t.audio_file_id "
                "and coalesce(a.is_physical_file_deleted, 0) = 0 ")
        order = "ph.updated_at desc"
        total = _fn_q(
            "select count(*) from favorite_track ph join track t "
            "on t.id = ph.track_id join audio_file a "
            "on a.id = t.audio_file_id "
            "and coalesce(a.is_physical_file_deleted, 0) = 0")[0][0]
    else:
        base = ("from play_history ph join track t on t.id = ph.track_id "
                "join audio_file a on a.id = t.audio_file_id "
                "and coalesce(a.is_physical_file_deleted, 0) = 0 ")
        order = "ph.updated_at desc"
        total = _fn_q(
            "select count(distinct t.id) from play_history ph join track t "
            "on t.id = ph.track_id join audio_file a "
            "on a.id = t.audio_file_id "
            "and coalesce(a.is_physical_file_deleted, 0) = 0")[0][0]
    rows = _fn_q(
        "select t.guid, t.title, t.duration_ms, al.name, " + _FN_ARTISTS +
        base + " left join album al on al.id = t.album_id "
        "group by t.id order by " + order + " limit ? offset ?", (limit, off))
    return {"list": _fn_row_tracks(rows), "total": int(total)}


MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


def _fn_track_file(guid):
    """曲目 -> 磁盘上的真实文件

    飞牛音乐不托管音频，曲库的每条记录就是本地的一个文件：
    track.audio_file_id 指向 audio_file.path。这里把真实路径交给
    bridge，由它按文件直接交付，不再经 HTTP 中转一遍。
    """
    import sqlite3
    con = sqlite3.connect("file:%s?mode=ro" % FN_DB, uri=True, timeout=5)
    try:
        row = con.execute(
            "select a.path, a.suffix, a.size, a.is_physical_file_deleted "
            "from track t join audio_file a on a.id=t.audio_file_id "
            "where t.guid=?", (guid,)).fetchone()
    finally:
        con.close()
    if not row:
        return None
    path, suffix, size, gone = row
    ok = bool(path) and os.path.isfile(path) and os.access(path, os.R_OK)
    return {"path": path or "",
            "suffix": str(suffix or "").lower(),
            "size": int(size or 0),
            "exists": ok,
            "deleted": int(gone or 0)}


def log(*a):
    print("[hub]", *a, file=sys.stderr, flush=True)


# ---------------- 更新 ----------------
APPNAME = "xiaoai-console"
UPDATE_REPO = os.environ.get("HUB_UPDATE_REPO") or "handou-ii/xiaoai-speaker-console"
# 只认这些目录里的安装包，避免任意路径被执行。
# 默认只有应用自己的 update 目录；想额外监看自己放安装包的地方，
# 在 ${ETC_DIR}/update.dirs 里一行写一个路径（# 开头为注释），
# 或用环境变量 HUB_UPDATE_DIR 指定（多个用冒号分隔）。这里不写死任何具体路径。
def update_dirs():
    dirs = [os.path.join(ETC_DIR, "update")]
    raw = os.environ.get("HUB_UPDATE_DIR") or ""
    try:
        with open(os.path.join(ETC_DIR, "update.dirs"), encoding="utf-8") as f:
            raw += "\n" + f.read()
    except OSError:
        pass
    for line in raw.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and line not in dirs:
            dirs.append(line)
    return dirs
# 状态与日志放 /tmp：升级要卸载应用，@appconf 下的文件在卸载/重装过程中不可靠
UPDATE_WORK = os.environ.get("HUB_UPDATE_WORK") or "/tmp/xc-update"
UPDATE_STATE = os.path.join(UPDATE_WORK, "state.json")
UPDATE_LOG = os.path.join(UPDATE_WORK, "install.log")


def ver_key(v):
    """"1.5.1" -> (1, 5, 1)；非数字段按 0 处理"""
    parts = []
    for seg in str(v or "").strip().split("."):
        digits = "".join(ch for ch in seg if ch.isdigit())
        parts.append(int(digits or 0))
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def fpk_info(path):
    """读 fpk 外层 manifest，取 appname / version，并带上文件大小与时间"""
    info = {"path": path, "name": os.path.basename(path),
            "size": os.path.getsize(path), "mtime": int(os.path.getmtime(path)),
            "appname": "", "version": "", "valid": False}
    try:
        with tarfile.open(path, "r:gz") as tf:
            f = tf.extractfile("manifest")
            raw = f.read().decode("utf-8", "replace") if f else ""
        meta = {}
        for line in raw.splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, _, v = line.partition("=")
                meta[k.strip()] = v.strip()
        info["appname"] = meta.get("appname", "")
        info["version"] = meta.get("version", "")
        info["valid"] = (info["appname"] == APPNAME and bool(info["version"]))
    except Exception as e:
        info["error"] = type(e).__name__
    return info


def scan_local():
    seen, out = set(), []
    for d in update_dirs():
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            if not n.lower().endswith(".fpk"):
                continue
            p = os.path.join(d, n)
            rp = os.path.realpath(p)
            if rp in seen or not os.path.isfile(rp):
                continue
            seen.add(rp)
            out.append(fpk_info(rp))
    out.sort(key=lambda x: (ver_key(x.get("version")), x.get("mtime") or 0), reverse=True)
    return out


def host_arch():
    """本机架构：arm64 / amd64。hub 跑在 NAS 宿主机上，取到的就是 NAS 的架构"""
    m = (platform.machine() or "").lower()
    if m in ("aarch64", "arm64", "armv8l", "armv7l", "arm"):
        return "arm64"
    return "amd64"


def asset_arch(name):
    """从 release 附件名判断架构；没有架构后缀的按 amd64（历史包都是 x86）"""
    n = (name or "").lower()
    if "arm64" in n or "aarch64" in n:
        return "arm64"
    return "amd64"


def gh_latest(timeout=8):
    """查远端最新版本；私有仓库未授权时返回 404，按不可用处理"""
    url = "https://api.github.com/repos/%s/releases/latest" % UPDATE_REPO
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "xiaoai-console/" + VERSION,
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 404):
            return {"ok": False, "error": "远端未开放（%d）" % e.code}
        return {"ok": False, "error": "远端返回 %d" % e.code}
    except Exception as e:
        return {"ok": False, "error": "%s" % type(e).__name__}
    tag = (d.get("tag_name") or "").lstrip("v")
    fpk = [a for a in (d.get("assets") or [])
           if str(a.get("name") or "").lower().endswith(".fpk")]
    # 必须按本机架构挑包：同一次 release 里 x86 与 arm64 并列，
    # 盲取第一个会让人下到别的架构的包，装上去容器起不来。
    want = host_arch()
    mine = [a for a in fpk if asset_arch(a.get("name")) == want]
    a0 = mine[0] if mine else {}
    return {"ok": True, "latest": tag, "name": d.get("name") or "",
            "url": a0.get("browser_download_url") or "", "size": a0.get("size") or 0,
            # API 资源地址：browser_download_url 走 github.com 直链，
            # 有些网络能开 API 却打不开 github.com；这条带 octet-stream 也能下，
            # 万一前者不通就用它兜底。
            "api_url": a0.get("url") or "",
            "asset": a0.get("name") or "",
            "arch": want,
            "assets": [{"name": a.get("name") or "",
                        "arch": asset_arch(a.get("name"))} for a in fpk],
            "arch_missing": bool(fpk) and not mine,
            "notes": (d.get("body") or "")[:400],
            "has_update": bool(tag) and ver_key(tag) > ver_key(VERSION)}


def download_dir():
    """远端包下载到应用自己的 update 目录：它在受信任目录内，卸载重装也不会被清"""
    d = os.path.join(ETC_DIR, "update")
    os.makedirs(d, exist_ok=True)
    return d


def _safe_name(name):
    """远端文件名只取 basename，且必须是 .fpk，避免拼出奇怪的路径"""
    n = os.path.basename(str(name or "").replace("\\", "/")).strip()
    if not n or not n.lower().endswith(".fpk"):
        return ""
    return n


def _fetch(url, dest, total=0, timeout=60):
    """流式下载并回报进度；先写 .part，成功后再改名，失败不会留下半截文件"""
    tmp = dest + ".part"
    got = 0
    req = urllib.request.Request(url, headers={
        "User-Agent": "xiaoai-console/" + VERSION,
        "Accept": "application/octet-stream"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r, open(tmp, "wb") as f:
            size = total or int(r.headers.get("Content-Length") or 0)
            while True:
                chunk = r.read(262144)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                if size:
                    pct = min(99, int(got * 100 / size))
                    _write_state({"status": "downloading", "current": VERSION,
                                  "target": _DL.get("target", ""),
                                  "got": got, "total": size, "percent": pct,
                                  "started": _DL.get("started", int(time.time()))})
        os.replace(tmp, dest)
        return got
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


# 下载线程要读的几个值：放模块级，避免闭包串到别处
_DL = {}
_DL_LOCK = threading.Lock()


def _download_worker(gh):
    """后台取包 → 校验 → 交给安装线程"""
    target = str(gh.get("latest") or "")
    try:
        name = _safe_name(gh.get("asset")) or ("xiaoai-speaker-console-%s.fpk" % target)
        dest = os.path.join(download_dir(), name)
        urls = [u for u in (gh.get("url"), gh.get("api_url")) if u]
        if not urls:
            raise RuntimeError("远端没有可下载的 fpk 附件")
        last = None
        for i, u in enumerate(urls):
            try:
                log("开始下载 %s（第 %d 个地址）" % (name, i + 1))
                _fetch(u, dest, gh.get("size") or 0)
                last = None
                break
            except Exception as e:
                last = e
                log("下载失败 %s: %s: %s" % (u[:60], type(e).__name__, e))
        if last is not None:
            raise last
        info = fpk_info(dest)
        if not info.get("valid"):
            try:
                os.remove(dest)
            except OSError:
                pass
            raise RuntimeError("下载到的包校验失败（appname/version 不对）")
        if ver_key(info["version"]) != ver_key(target):
            raise RuntimeError("包版本 %s 与发布版本 %s 不一致" % (info["version"], target))
        log("下载完成 %s（%d 字节，版本 %s）" % (name, info["size"], info["version"]))
        _write_state({"status": "installing", "current": VERSION,
                      "target": info["version"], "path": dest,
                      "started": int(time.time())})
        _install_worker(dest, info["version"])
    except Exception as e:
        msg = "%s: %s" % (type(e).__name__, e)
        _write_state({"status": "failed", "target": target, "message": msg,
                      "ts": int(time.time())})
        log("下载更新失败：%s" % msg)


def update_check():
    local = scan_local()
    newer = [x for x in local if x.get("valid") and ver_key(x["version"]) > ver_key(VERSION)]
    gh = gh_latest()
    return {"ok": True, "current": VERSION, "repo": UPDATE_REPO,
            "dirs": update_dirs(), "unsafe_dirs": dir_warnings(),
            "local": local[:10], "newer": newer[:5],
            "best_local": newer[0] if newer else None, "github": gh,
            # 远端有新版且有 fpk 附件 → 界面可以直接「下载并更新」，不必先手动放包
            "can_download": bool(gh.get("ok") and gh.get("has_update")
                                 and (gh.get("url") or gh.get("api_url"))),
            "has_update": bool(newer) or bool(gh.get("has_update")),
            "state": _read_state()}


def _write_state(obj):
    try:
        os.makedirs(UPDATE_WORK, exist_ok=True)
        tmp = UPDATE_STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, UPDATE_STATE)
    except Exception as e:
        log("写更新状态失败: %s" % e)


def _read_state():
    try:
        with open(UPDATE_STATE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"status": "idle"}


def _volume_index():
    """应用装在哪个卷：从 /vol1/@appconf/... 反推 1"""
    for s in ETC_DIR.split(os.sep):
        if len(s) > 3 and s.startswith("vol") and s[3:].isdigit():
            return int(s[3:])
    return 1


def _shq(s):
    """POSIX 单引号转义：值原样交给 shell，不做任何展开"""
    return "'" + str(s).replace("'", "'\\''") + "'"


def _upgrade_script():
    """生成升级脚本。

    安装包路径与版本号一律作为位置参数传入（$1 / $2），不拼进脚本文本。
    拼在双引号里时，文件名带 $(...) 或反引号照样会被 shell 展开，
    等于让「文件名」变成一条命令；改成参数传递就没有这层解释。

    每一步都等真正落地再走下一步，不再用固定 sleep：
    2026-11-09 02:34 那次一键更新就是这样失败的——uninstall 返回 0 但应用还没
    从列表里消失，紧接着 install-fpk 撞上「Application is installed」直接空转，
    版本停在旧号却一路 rc=0，用户只看到「更新完还是旧版」。
    """
    return """#!/bin/sh
set -u
PKG="$1"
VER="$2"
APP=%(app)s
DIR=%(dir)s
LOG=%(log)s
exec >>"$LOG" 2>&1

echo "$(date '+%%F %%T') === 升级 $VER ==="

appcenter-cli stop "$APP"
echo "stop rc=$?"

# 等状态从 running 变成别的：容器退出可能要十几秒
i=0
while [ $i -lt 40 ]; do
    appcenter-cli list 2>/dev/null | grep "$APP" | grep -q running || break
    sleep 1
    i=$((i+1))
done
echo "等待停止 ${i}s"

appcenter-cli uninstall "$APP"
echo "uninstall rc=$?"

# 等它真的从列表里消失，否则 install-fpk 会认为已安装而跳过
i=0
while [ $i -lt 60 ]; do
    appcenter-cli list 2>/dev/null | grep -q "$APP" || break
    sleep 1
    i=$((i+1))
done
echo "等待卸载 ${i}s"

appcenter-cli install-fpk "$PKG" -v %(vol)s
echo "install rc=$?"

# 确认版本真的换成了目标版本
# 注意：manifest 不会留在应用目录里，只能从 appcenter 列表取，
# 取不到再退回读 server/hub.py 里的 VERSION 常量。
got=""
i=0
while [ $i -lt 30 ]; do
    got=$(appcenter-cli list 2>/dev/null | grep "$APP" | awk -F'│' '{print $4}' | tr -d ' ')
    [ -z "$got" ] && got=$(sed -n 's/^VERSION = "\\(.*\\)"$/\\1/p' "$DIR/server/hub.py" 2>/dev/null | head -1)
    [ "$got" = "$VER" ] && break
    sleep 1
    i=$((i+1))
done
echo "装后版本=${got:-空}（目标 $VER）"
if [ "$got" != "$VER" ]; then
    echo "版本没换成目标值，重试一次安装"
    appcenter-cli install-fpk "$PKG" -v %(vol)s
    echo "install retry rc=$?"
    sleep 2
fi

appcenter-cli start "$APP"
echo "start rc=$?"
sleep 3
# start 常报 10500 但进程其实起来了，再拉一次兜底
appcenter-cli start "$APP" >/dev/null 2>&1
echo "$(date '+%%F %%T') === 结束 ==="
""" % {"log": _shq(UPDATE_LOG), "app": _shq(APPNAME),
       "vol": _shq(str(_volume_index())),
       "dir": _shq("/vol%d/@appcenter/%s" % (_volume_index(), APPNAME))}


def dir_warnings():
    """受信任目录里，组或其他用户可写的那些

    一键更新最终是 root 执行包里 cmd/ 的脚本，所以「谁能往这个目录写文件」
    才是真正的安全边界。放在共享盘上的目录要提醒一句。
    """
    out = []
    for d in update_dirs():
        try:
            st = os.stat(d)
        except OSError:
            continue
        if st.st_mode & 0o022:
            out.append(d)
    return out


def _install_worker(path, target):
    # 先把 HTTP 响应送出去，再动应用
    time.sleep(1.5)
    try:
        os.makedirs(UPDATE_WORK, exist_ok=True)
        script = os.path.join(UPDATE_WORK, "upgrade.sh")
        with open(script, "w", encoding="utf-8", newline="\n") as f:
            f.write(_upgrade_script())
        os.chmod(script, 0o755)
        with open(UPDATE_LOG, "a", encoding="utf-8") as lf:
            lf.write("\n")
        # start_new_session：hub 被 stop 掉后脚本继续跑完
        subprocess.Popen(["/bin/sh", script, path, target],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
        log("已启动升级脚本 %s" % script)
    except Exception as e:
        _write_state({"status": "failed", "target": target, "path": path,
                      "message": "%s: %s" % (type(e).__name__, e), "ts": int(time.time())})


def _reconcile_state():
    """进程重启后收敛上一条记录：版本对上才算成功"""
    st = _read_state()
    if st.get("status") == "downloading":
        st.update({"status": "failed", "message": "下载中断（应用重启过）",
                   "finished": int(time.time())})
        _write_state(st)
        log("下载状态收敛：中断")
        return
    if st.get("status") != "installing":
        return
    tgt = str(st.get("target") or "")
    okv = bool(tgt) and ver_key(VERSION) >= ver_key(tgt)
    st.update({"status": "done" if okv else "failed", "now": VERSION,
               "finished": int(time.time())})
    if not okv:
        st["message"] = "升级后版本仍为 %s（目标 %s）" % (VERSION, tgt)
    _write_state(st)
    log("升级状态收敛：%s（当前 %s）" % (st["status"], VERSION))


def update_apply(obj):
    src = str(obj.get("source") or "local")
    if src == "github":
        # 远端发布直接更新：由 NAS 自己把 fpk 取回来再装，不用人先下载再放目录
        with _DL_LOCK:
            if _DL.get("running"):
                return {"ok": False, "error": "已经有一个下载在进行了"}
            gh = gh_latest()
            if not gh.get("ok"):
                return {"ok": False, "error": "查不到远端版本：%s" % (gh.get("error") or "未知")}
            if not gh.get("has_update"):
                return {"ok": False, "error": "远端没有比 v%s 更新的版本" % VERSION}
            if not (gh.get("url") or gh.get("api_url")):
                if gh.get("arch_missing"):
                    return {"ok": False, "error": "远端发布里没有 %s 架构的安装包" % gh.get("arch")}
                return {"ok": False, "error": "远端发布没有 fpk 附件"}
            _DL.clear()
            _DL.update({"running": True, "target": gh.get("latest") or "",
                        "started": int(time.time())})
        _write_state({"status": "downloading", "current": VERSION,
                      "target": gh.get("latest") or "", "got": 0,
                      "total": gh.get("size") or 0, "percent": 0,
                      "started": int(time.time())})

        def run():
            try:
                _download_worker(gh)
            finally:
                with _DL_LOCK:
                    _DL["running"] = False

        threading.Thread(target=run, daemon=True).start()
        log("开始从远端下载 %s" % (gh.get("latest") or ""))
        return {"ok": True, "started": True, "target": gh.get("latest") or "",
                "download": True}
    if src != "local":
        return {"ok": False, "error": "来源只能是 local 或 github"}
    path = os.path.realpath(str(obj.get("path") or ""))
    allowed = [os.path.realpath(d) for d in update_dirs()]
    if not any(path == a or path.startswith(a + os.sep) for a in allowed):
        return {"ok": False, "error": "安装包必须放在受信任目录内"}
    if not os.path.isfile(path):
        return {"ok": False, "error": "安装包不存在"}
    if not path.lower().endswith(".fpk"):
        return {"ok": False, "error": "只接受 .fpk 安装包"}
    info = fpk_info(path)
    if not info.get("valid"):
        return {"ok": False, "error": "安装包校验失败：appname 不是 %s 或 manifest 缺失" % APPNAME}
    if ver_key(info["version"]) <= ver_key(VERSION):
        return {"ok": False, "error": "该包版本 %s 不高于当前 %s" % (info["version"], VERSION)}
    _write_state({"status": "installing", "current": VERSION, "target": info["version"],
                  "path": path, "started": int(time.time())})
    threading.Thread(target=_install_worker,
                     args=(path, info["version"]), daemon=True).start()
    log("开始升级 %s -> %s" % (VERSION, info["version"]))
    return {"ok": True, "started": True, "target": info["version"]}


def update_log_tail(n=60):
    try:
        with open(UPDATE_LOG, encoding="utf-8", errors="replace") as f:
            return "".join(f.readlines()[-n:])
    except Exception:
        return ""


# ---------------- 曲库目录 ----------------
# 容器只挂曲库里配置的那些目录，所以「新增目录」必须由宿主机这边判断路径真不真实：
# 容器里看不见一个刚加上的目录是正常的（还没挂进去），不能当成路径写错。
def _bridge_call(method, path, obj=None):
    body = json.dumps(obj).encode("utf-8") if obj is not None else None
    try:
        st, ct, data, ms = proxy(method, path, body,
                                 {"Content-Type": "application/json"})
    except Exception as e:
        return {"ok": False, "error": "桥接没响应：%s" % type(e).__name__}
    try:
        return json.loads(data.decode("utf-8"))
    except Exception:
        return {"ok": False, "error": "桥接返回格式异常"}


def library_roots():
    r = _bridge_call("GET", "/api/library/roots")
    if not r.get("ok"):
        return r
    return {"ok": True, "roots": r.get("roots") or []}


def library_add(path):
    raw = (path or "").strip()
    if not raw:
        return {"ok": False, "error": "路径为空"}
    if not os.path.isabs(raw):
        return {"ok": False, "error": "请填 NAS 上的绝对路径，例如 /vol1/1000/音乐"}
    p = os.path.realpath(raw).rstrip("/") or "/"
    if not os.path.isdir(p):
        return {"ok": False, "error": "这台 NAS 上找不到目录：%s" % p}
    if not os.access(p, os.R_OK):
        return {"ok": False, "error": "目录存在但没有读权限（用 ACL 授权给运行用户）"}
    r = _bridge_call("POST", "/api/library/roots", {"path": p, "force": True})
    if r.get("ok"):
        # 容器按目录挂载，新目录要重启应用才会挂进去
        r["restart_required"] = bool(r.get("needs_restart"))
    return r


def library_remove(path):
    r = _bridge_call("POST", "/api/library/roots/remove", {"path": path})
    if r.get("ok"):
        r["restart_required"] = True
    return r


def app_restart():
    """重启整个应用（含桥接容器），让新的挂载生效。

    stop 会杀掉 hub 自己，所以脚本必须独立进程跑。
    """
    script = os.path.join(UPDATE_WORK, "restart.sh")
    try:
        os.makedirs(UPDATE_WORK, exist_ok=True)
        with open(script, "w", encoding="utf-8", newline="\n") as f:
            f.write("#!/bin/sh\nsleep 1\nappcenter-cli stop %s\nsleep 3\n"
                    "appcenter-cli start %s\n" % (APPNAME, APPNAME))
        os.chmod(script, 0o755)
        subprocess.Popen(["/bin/sh", script], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True,
                         close_fds=True)
        log("已触发应用重启")
        return {"ok": True, "started": True}
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


# ---------------- 访问保护 ----------------
# 控制台直接监听局域网端口，默认谁都能开。这里做一层口令：
#   * 口令本身只存加盐哈希，cookie 里放的是另生成的随机 token，
#     所以拿到 token 也反推不出口令；
#   * token 额外落一份到桥接容器的 conf 目录，桥接据此做同一套校验，
#     两边共用同一个 cookie（cookie 不区分端口，登录一次两个端口都通）。
# 没有配置口令时保持开放（老用户升级后行为不变），界面上会提示未设防。
AUTH_FILE = os.path.join(ETC_DIR, "access.json")
BRIDGE_CONF = os.path.abspath(os.environ.get("HUB_BRIDGE_CONF")
                              or os.path.join(DATA_DIR, "bridge", "conf"))
COOKIE_NAME = "xc_token"
# 这些路径不做校验：/health 给探活用，音频给音箱自己拉（设备带不了 cookie）
OPEN_PATHS = ("/health", "/media", "/m/", "/audio/", "/fnapi/")

_auth_cache = {"mtime": -1.0, "data": {}}
_fail_lock = threading.Lock()
_fails = {}


def _load_auth():
    """读 access.json；文件没变就不重复解析"""
    try:
        st = os.stat(AUTH_FILE)
    except OSError:
        _auth_cache.update({"mtime": -1.0, "data": {}})
        return {}
    if st.st_mtime != _auth_cache["mtime"]:
        try:
            with open(AUTH_FILE, encoding="utf-8") as f:
                _auth_cache["data"] = json.load(f) or {}
        except Exception:
            _auth_cache["data"] = {}
        _auth_cache["mtime"] = st.st_mtime
    return _auth_cache["data"]


def auth_enabled():
    return bool(_load_auth().get("token"))


def _hash_pw(salt, pw):
    return hashlib.sha256((salt + "|" + pw).encode("utf-8")).hexdigest()


def _write_bridge_token(token):
    """把 token 同步给桥接容器（读不到就当没配，桥接那边会自己降级为开放）"""
    try:
        os.makedirs(BRIDGE_CONF, exist_ok=True)
        p = os.path.join(BRIDGE_CONF, "access.token")
        if token:
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(token + "\n")
            os.replace(tmp, p)
        else:
            try:
                os.remove(p)
            except OSError:
                pass
    except Exception as e:
        log("同步桥接口令失败：%s" % e)


def auth_set(password):
    """设置/清除口令。空字符串 = 关闭保护"""
    password = (password or "").strip()
    _auth_cache["mtime"] = -1.0
    if not password:
        for p in (AUTH_FILE, os.path.join(BRIDGE_CONF, "access.token")):
            try:
                os.remove(p)
            except OSError:
                pass
        _write_bridge_token("")
        log("访问保护已关闭")
        return {"ok": True, "enabled": False}
    if len(password) < 4:
        return {"ok": False, "error": "口令至少 4 位"}
    salt = secrets.token_hex(8)
    token = secrets.token_urlsafe(24)
    obj = {"salt": salt, "hash": _hash_pw(salt, password), "token": token,
           "ts": int(time.time())}
    try:
        os.makedirs(ETC_DIR, exist_ok=True)
        tmp = AUTH_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, AUTH_FILE)
    except Exception as e:
        return {"ok": False, "error": "写入口令文件失败：%s" % e}
    _auth_cache.update({"mtime": -1.0, "data": obj})
    _write_bridge_token(token)
    log("访问保护已开启")
    return {"ok": True, "enabled": True, "token": token}


def auth_check(password, ip):
    """校验口令。同一来源 60 秒内错 5 次就锁一会儿"""
    with _fail_lock:
        now = time.time()
        rec = [t for t in _fails.get(ip, []) if now - t < 60]
        _fails[ip] = rec
        if len(rec) >= 5:
            return {"ok": False, "error": "错误次数过多，请 1 分钟后再试"}
    d = _load_auth()
    if not d.get("hash"):
        return {"ok": False, "error": "未设置口令"}
    if hmac.compare_digest(_hash_pw(d.get("salt", ""), password or ""), d["hash"]):
        with _fail_lock:
            _fails.pop(ip, None)
        return {"ok": True, "token": d.get("token", "")}
    with _fail_lock:
        _fails.setdefault(ip, []).append(now)
    return {"ok": False, "error": "口令不对"}


LOGIN_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<title>小爱音响控制台 · 需要口令</title>
<style>
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
 background:#14120f;color:#e9e2d6;
 font:15px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
.box{width:min(360px,92vw);padding:28px 26px 22px;border:1px solid #2e2a24;border-radius:14px;
 background:#1b1814;box-shadow:0 18px 50px rgba(0,0,0,.45)}
h1{margin:0 0 6px;font-size:17px;font-weight:600;letter-spacing:.02em}
p{margin:0 0 18px;color:#8f867a;font-size:13px}
input{width:100%;padding:10px 12px;border-radius:9px;border:1px solid #38322a;
 background:#12100d;color:#e9e2d6;font-size:15px;outline:none}
input:focus{border-color:#c8892f}
button{margin-top:14px;width:100%;padding:10px;border:0;border-radius:9px;cursor:pointer;
 background:#c8892f;color:#1a1409;font-size:14px;font-weight:600}
button:disabled{opacity:.6;cursor:default}
.err{margin-top:10px;color:#e0705c;font-size:13px;min-height:18px}
.foot{margin-top:16px;color:#6b6459;font-size:12px;text-align:center}
</style></head><body>
<div class="box">
  <h1>小爱音响控制台</h1>
  <p>该设备已开启访问保护，请输入口令。</p>
  <form id="f"><input id="pw" type="password" autocomplete="current-password" autofocus placeholder="访问口令">
  <button id="b" type="submit">进入</button></form>
  <div class="err" id="e"></div>
  <div class="foot">口令在安装本应用的 NAS 上设置</div>
</div>
<script>
var f=document.getElementById('f'),pw=document.getElementById('pw');
var b=document.getElementById('b'),e=document.getElementById('e');
f.onsubmit=function(ev){
  ev.preventDefault();
  b.disabled=true;e.textContent='';
  fetch('api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({password:pw.value})})
   .then(function(r){return r.json()})
   .then(function(d){
     if(d&&d.ok){location.reload();return}
     e.textContent=(d&&d.error)||'登录失败';b.disabled=false;
   })
   .catch(function(){e.textContent='网络错误';b.disabled=false});
};
</script>
</body></html>
"""


# ---------------- 代理 ----------------
def proxy(method, path, body=None, headers=None, timeout=300):
    url = BRIDGE_DEFAULT.rstrip("/") + path
    req = urllib.request.Request(url, data=body, method=method)
    for k in ("Content-Type", "Accept", "Authorization"):
        if headers and headers.get(k):
            req.add_header(k, headers[k])
    # 桥接那侧也要过口令：这里用本机身份替浏览器带上
    tok = _load_auth().get("token")
    if tok:
        req.add_header("X-XC-Token", tok)
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
        return r.status, r.headers.get("Content-Type", "application/json"), data, int((time.time() - t0) * 1000)


def localize(url):
    """把探测地址一律换成本机回环。

    hub 与桥接永远同机部署，但浏览器传来的 url 用的是 LAN IP
    （http://<NAS 的局域网地址>:8790/）。fnOS 的防火墙会把自己访问自己
    LAN IP 的连接吞掉（实测 5s 超时），导致概览卡长期显示「离线」。
    """
    try:
        u = urlsplit(url)
    except Exception:
        return url
    if not u.hostname:
        return url
    try:
        port = u.port
    except ValueError:
        port = None
    if not port:
        return url
    return f"http://127.0.0.1:{port}{u.path or '/'}" + (f"?{u.query}" if u.query else "")


def probe(url, timeout=3.0):
    t0 = time.time()
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read(64)
            return {"ok": r.status < 500, "status": r.status, "ms": int((time.time() - t0) * 1000)}
    except urllib.error.HTTPError as e:
        # 4xx 说明服务活着（只是路径/鉴权问题）；5xx 视为挂了
        return {"ok": e.code < 500, "status": e.code, "ms": int((time.time() - t0) * 1000)}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}",
                "ms": int((time.time() - t0) * 1000)}


class Handler(BaseHTTPRequestHandler):
    server_version = "xiaoai-console/" + VERSION
    protocol_version = "HTTP/1.1"

    # ---------- 工具 ----------
    def address_string(self):
        try:
            return self.client_address[0]
        except Exception:
            return "unix"

    @staticmethod
    def _norm(path):
        """去掉网关前缀 /app/xiaoai-console（网关剥没剥都要兼容）"""
        if path == GATEWAY_PREFIX:
            return "/"
        if path.startswith(GATEWAY_PREFIX + "/"):
            return path[len(GATEWAY_PREFIX):] or "/"
        return path

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if not extra or "Cache-Control" not in extra:
            self.send_header("Cache-Control",
                             "no-store" if ctype.startswith("application/json")
                             else "public, max-age=60")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n > 0 else b""

    def _host(self):
        h = self.headers.get("Host") or ""
        h = h.split(":")[0].strip()
        return h or "127.0.0.1"

    def log_message(self, fmt, *args):
        log("%s - %s" % (self.address_string(), fmt % args))

    # ---------- 访问保护 ----------
    def _cookie_token(self):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE_NAME:
                return v.strip()
        return ""

    def _given_token(self):
        tok = self._cookie_token()
        if tok:
            return tok
        tok = (self.headers.get("X-XC-Token") or "").strip()
        if tok:
            return tok
        q = parse_qs(urlparse(self.path).query)
        return (q.get("token") or [""])[0].strip()

    def _authed(self):
        want = _load_auth().get("token") or ""
        if not want:
            return True
        got = self._given_token()
        return bool(got) and hmac.compare_digest(got, want)

    def _set_cookie(self, token, clear=False):
        if clear or not token:
            c = "%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax" % COOKIE_NAME
        else:
            c = ("%s=%s; Path=/; Max-Age=31536000; HttpOnly; SameSite=Lax"
                 % (COOKIE_NAME, token))
        return {"Set-Cookie": c}

    def _gate(self, p):
        """返回 None 表示放行；否则已经把响应写回去了"""
        if not auth_enabled():
            return False
        if p.startswith(OPEN_PATHS):
            return False
        if self._authed():
            return False
        if p == "/" or p == "/index.html":
            body = LOGIN_PAGE.encode("utf-8")
            self._send(401, body, "text/html; charset=utf-8")
        else:
            self._json(401, {"ok": False, "error": "需要口令", "auth": True})
        return True


    # ---------- 飞牛音乐反代 ----------
    def _fn_peer_ok(self):
        ip = self.address_string()
        if ip in ("127.0.0.1", "::1", "unix"):
            return True
        if ip.startswith("172."):
            try:
                return 16 <= int(ip.split(".")[1]) <= 31
            except ValueError:
                return False
        return False

    # ---------- 飞牛音乐：音乐库分类 ----------
    def _fnlib(self, path, query):
        if not self._fn_peer_ok():
            return self._json(403, {"ok": False, "error": "internal only"})
        if not os.path.isfile(FN_DB):
            return self._json(503, {"ok": False, "error": "飞牛音乐的曲库不在本机"})
        q = dict(parse_qsl(query))
        try:
            page = max(1, int(q.get("page") or 1))
            limit = min(300, max(1, int(q.get("limit") or 60)))
        except ValueError:
            page, limit = 1, 60
        kw = str(q.get("q") or "").strip()
        what = (path or "").strip("/") or "albums"
        try:
            if what == "albums":
                d = _fn_lib_albums(kw, page, limit)
            elif what == "artists":
                d = _fn_lib_artists(kw, page, limit)
            elif what == "genres":
                d = _fn_lib_genres()
            elif what == "recent":
                d = _fn_lib_recent(page, limit)
            elif what == "favorites":
                d = _fn_lib_recent(page, limit, fav=True)
            elif what == "tracks":
                d = _fn_lib_tracks(str(q.get("kind") or "album"),
                                   str(q.get("guid") or ""), page, limit)
            else:
                return self._json(404, {"ok": False, "error": "未知分类"})
        except Exception as e:                       # noqa: BLE001
            return self._json(500, {"ok": False,
                                    "error": "%s: %s" % (type(e).__name__, e)})
        return self._json(200, {"ok": True, "list": d["list"],
                                "total": d.get("total", len(d["list"]))})

    def _fnapi(self, path, query):
        if not self._fn_peer_ok():
            return self._json(403, {"ok": False, "error": "internal only"})
        if path == "/path":
            return self._fn_path(query)
        if not _fn_token():
            return self._json(503, {
                "ok": False,
                "error": "飞牛音乐没有可用令牌，先打开一次飞牛音乐"})
        if path == "/stream":
            return self._fn_stream(query)
        if path == "/tracks":
            q = dict(parse_qsl(query))
            pid = str(q.get("playlist") or "").strip()
            if not pid:
                return self._json(400, {"ok": False, "error": "缺少 playlist"})
            if pid.startswith("online:"):
                try:
                    return self._json(200, {"ok": True,
                                            "tracks": _fn_virtual_tracks(pid)})
                except Exception as e:               # noqa: BLE001
                    return self._json(502, {
                        "ok": False,
                        "error": "取歌单失败：%s" % str(e)[:100]})
            try:
                return self._json(200, {"ok": True, "tracks": _fn_db_tracks(pid)})
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)[:120]})
        if path == "/playlist/list":
            return self._fn_playlist_list(query)
        target = path + ("?" + query if query else "")
        try:
            st, ct, body = _fn_get(FN_API + target)
        except Exception as e:
            return self._json(502, {"ok": False,
                                    "error": "连不上飞牛音乐：%s" % type(e).__name__})
        return self._send(st, body, ct or "application/json; charset=utf-8")

    def _fn_playlist_list(self, query):
        """歌单列表：把 trackCount 校正成详情接口的 total

        控制台界面直接显示这个字段，飞牛的旧值会让「主线回忆」显示 62 首
        而实际有 117 首。只对 online: 开头的在线歌单校正，本地歌单的
        trackCount 是飞牛自己数出来的、准确。
        """
        target = "/playlist/list" + (("?" + query) if query else "")
        try:
            st, ct, body = _fn_get(FN_API + target)
        except Exception as e:                     # noqa: BLE001
            return self._json(502, {"ok": False,
                                    "error": "连不上飞牛音乐：%s" % type(e).__name__})
        if st != 200:
            return self._send(st, body, ct or "application/json; charset=utf-8")
        try:
            d = json.loads(body.decode("utf-8", "replace") or "{}")
            rows = ((d.get("data") or {}).get("list")) or []
        except Exception:                          # noqa: BLE001
            return self._send(st, body, ct or "application/json; charset=utf-8")
        online = [p for p in rows
                  if isinstance(p, dict)
                  and str(p.get("guid") or "").startswith("online:")]
        if online:
            _pl_cnt_apply(online)
        return self._send(200, json.dumps(d, ensure_ascii=False).encode("utf-8"),
                          "application/json; charset=utf-8")

    def _fn_path(self, query):
        q = dict(parse_qsl(query))
        guid = str(q.get("guid") or "").strip()
        if not guid:
            return self._json(400, {"ok": False, "error": "缺少 guid"})
        try:
            r = _fn_track_file(guid)
        except Exception as e:                        # noqa: BLE001
            return self._json(500, {"ok": False, "error": str(e)[:120]})
        if not r:
            return self._json(404, {"ok": False, "error": "库里没有这条曲目"})
        out = {"ok": True}
        out.update(r)
        return self._json(200, out)

    def _fn_stream(self, query):
        q = dict(parse_qsl(query))
        guid = str(q.get("guid") or "").strip()
        if not guid:
            return self._json(400, {"ok": False, "error": "缺少 guid"})
        # 设备播放时会带 Range: bytes=N- 做拖动与结构探测，必须透传给飞牛：
        # 上游回 206 就原样透传状态码与 Content-Range；回 200 说明它不支持，
        # 由 bridge 侧自行丢弃前缀字节兜底。
        _rng = (self.headers.get("Range") or "").strip()
        _h = {"Host": FN_HOST, "Cookie": "music-token=" + _fn_token()}
        if _rng:
            _h["Range"] = _rng
        try:
            conn = _fn_conn(40)
            conn.request("GET",
                         FN_API + "/track/stream?guid=" + quote(guid, safe=""),
                         headers=_h)
            r = conn.getresponse()
        except Exception as e:
            return self._json(502, {"ok": False,
                                    "error": "取流失败：%s" % type(e).__name__})
        try:
            if r.status not in (200, 206):
                return self._json(502, {"ok": False,
                                        "error": "飞牛返回 %s" % r.status})
            self.send_response(r.status)
            self.send_header("Content-Type",
                             r.getheader("Content-Type") or "audio/mpeg")
            self.send_header("Cache-Control", "no-store")
            if r.status == 206:
                _cr = r.getheader("Content-Range")
                if _cr:
                    self.send_header("Content-Range", _cr)
                self.send_header("Accept-Ranges", "bytes")
            clen = r.getheader("Content-Length")
            if clen:
                self.send_header("Content-Length", clen)
            else:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            if self.command != "HEAD":
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        finally:
            conn.close()

    # ---------- 静态 ----------
    # 压缩缓存：{绝对路径: ((mtime_ns, size), 原文, gzip 后的字节)}
    # 页面文件总量不到 300 KB，全量压一遍不到 10ms，按 mtime 命中即可，
    # 不做额外失效逻辑；超过上限直接清空重来。
    _GZ = {}
    _GZ_MAX = 32
    GZ_EXTS = (".html", ".css", ".js", ".json", ".svg", ".txt", ".map", ".ico")
    LONG_CACHE_EXTS = (".css", ".js", ".svg", ".png", ".jpg", ".jpeg", ".webp",
                       ".woff", ".woff2", ".ico")

    def _static(self, path):
        rel = unquote(path).lstrip("/")
        if rel in ("", "/"):
            rel = "index.html"
        # 阻止路径穿越
        rel = posixpath.normpath(rel)
        if rel.startswith("..") or rel.startswith("/"):
            return self._json(404, {"ok": False, "error": "not found"})
        full = os.path.join(UI_DIR, rel)
        if not os.path.isfile(full):
            return self._json(404, {"ok": False, "error": "not found", "path": rel})

        ext = os.path.splitext(full)[1].lower()
        ctype = MIME.get(ext, "application/octet-stream")
        try:
            st = os.stat(full)
        except OSError:
            return self._json(404, {"ok": False, "error": "not found", "path": rel})

        etag = '"%x-%x"' % (st.st_size, int(st.st_mtime))

        # 版本化资源（index.html 里带 ?v=）一年不变；HTML 每次回源校验
        q = parse_qs(urlparse(self.path).query)
        if ext == ".html":
            cache = "no-cache"
        elif q.get("v") or ext in self.LONG_CACHE_EXTS:
            cache = "public, max-age=31536000, immutable"
        else:
            cache = "public, max-age=3600"

        if (self.headers.get("If-None-Match") or "").strip() == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            self.end_headers()
            return

        body = None
        enc = None
        ae = (self.headers.get("Accept-Encoding") or "").lower()
        if ext in self.GZ_EXTS and st.st_size >= 1024 and "gzip" in ae:
            key = (st.st_mtime_ns, st.st_size)
            hit = self._GZ.get(full)
            if hit and hit[0] == key:
                body, raw_len = hit[2], hit[1]
            else:
                with open(full, "rb") as f:
                    raw = f.read()
                body = gzip.compress(raw, 6)
                raw_len = len(raw)
                if len(self._GZ) >= self._GZ_MAX:
                    self._GZ.clear()
                self._GZ[full] = (key, raw_len, body)
            enc = "gzip"

        if body is None:
            with open(full, "rb") as f:
                body = f.read()

        extra = {"ETag": etag, "Vary": "Accept-Encoding", "Cache-Control": cache}
        if enc:
            extra["Content-Encoding"] = enc
        # _send 会按 len(body) 写 Content-Length，压缩后长度自然是对的；
        # 但 RANGE 请求（音频等）走不到这里，不受影响。
        return self._send(200, body, ctype, extra)

    # ---------- 路由 ----------
    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urlparse(self.path)
        p = self._norm(u.path)

        if self._gate(p):
            return

        if p == "/health":
            return self._json(200, {"ok": True, "version": VERSION})

        if p == "/api/auth/status":
            return self._json(200, {"ok": True, "enabled": auth_enabled(),
                                    "authed": self._authed()})

        if p == "/api/hub/meta":
            return self._json(200, {
                "ok": True, "version": VERSION,
                "host": self._host(), "port": PORT,
                "bridge": BRIDGE_DEFAULT,
                "auth": auth_enabled(),
            })

        if p == "/api/update/check":
            try:
                return self._json(200, update_check())
            except Exception as e:
                return self._json(500, {"ok": False, "error": "%s: %s" % (type(e).__name__, e)})

        if p == "/api/update/state":
            return self._json(200, {"ok": True, "current": VERSION, "state": _read_state()})

        if p == "/api/update/log":
            return self._json(200, {"ok": True, "log": update_log_tail()})

        if p == "/api/library/roots":
            try:
                return self._json(200, library_roots())
            except Exception as e:
                return self._json(500, {"ok": False, "error": "%s: %s" % (type(e).__name__, e)})

        if p.startswith("/fnlib/"):
            return self._fnlib(p[len("/fnlib"):], u.query)

        if p.startswith("/fnapi/"):
            return self._fnapi(p[len("/fnapi"):], u.query)

        if p.startswith("/proxy/bridge"):
            path = p[len("/proxy/bridge"):] or "/"
            if u.query:
                path += "?" + u.query
            try:
                st, ct, data, ms = proxy("GET", path, None,
                                         {"Content-Type": self.headers.get("Content-Type", "")})
                return self._send(st, data, ct, {"X-Proxy-Ms": str(ms)})
            except urllib.error.HTTPError as e:
                return self._send(e.code, e.read(), e.headers.get("Content-Type", "application/json"))
            except Exception as e:
                return self._json(502, {"ok": False, "error": f"小爱音箱桥接服务连不上：{type(e).__name__}"})

        return self._static(p)

    def do_POST(self):
        u = urlparse(self.path)
        p = self._norm(u.path)
        raw = self._body()

        # 登录必须放在口令校验之前，否则永远进不去
        if p == "/api/auth/login":
            try:
                obj = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                obj = {}
            r = auth_check(str(obj.get("password") or ""), self.address_string())
            if not r.get("ok"):
                return self._json(401, r)
            # 桥接（8790）先被打开时，会把口令转发到这里校验，
            # 再拿返回的 token 自己下发同一枚 cookie，所以这里要带上
            return self._send(200,
                              json.dumps({"ok": True, "token": r.get("token", "")}).encode("utf-8"),
                              "application/json; charset=utf-8",
                              self._set_cookie(r.get("token", "")))

        if self._gate(p):
            return

        if p == "/api/auth/save":
            try:
                obj = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                obj = {}
            r = auth_set(str(obj.get("password") or ""))
            if not r.get("ok"):
                return self._json(400, r)
            body = {k: v for k, v in r.items() if k != "token"}
            return self._send(200, json.dumps(body, ensure_ascii=False).encode("utf-8"),
                              "application/json; charset=utf-8",
                              self._set_cookie(r.get("token", ""), clear=not r.get("enabled")))

        if p == "/api/library/roots":
            try:
                obj = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                obj = {}
            act = str(obj.get("action") or "add")
            try:
                res = library_remove(obj.get("path")) if act == "remove" \
                    else library_add(obj.get("path"))
            except Exception as e:
                res = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
            return self._json(200 if res.get("ok") else 400, res)

        if p == "/api/app/restart":
            return self._json(200, app_restart())

        if p == "/api/probe":
            try:
                obj = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                obj = {}
            url = str(obj.get("url") or "").strip()
            if not url:
                url = BRIDGE_DEFAULT
            return self._json(200, probe(localize(url)))

        if p == "/api/update/apply":
            try:
                obj = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                obj = {}
            try:
                res = update_apply(obj)
            except Exception as e:
                res = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
            return self._json(200 if res.get("ok") else 400, res)

        if p.startswith("/proxy/bridge"):
            path = p[len("/proxy/bridge"):] or "/"
            if u.query:
                path += "?" + u.query
            try:
                st, ct, data, ms = proxy("POST", path, raw,
                                         {"Content-Type": self.headers.get("Content-Type", "application/json")})
                return self._send(st, data, ct, {"X-Proxy-Ms": str(ms)})
            except urllib.error.HTTPError as e:
                return self._send(e.code, e.read(), e.headers.get("Content-Type", "application/json"))
            except Exception as e:
                return self._json(502, {"ok": False, "error": f"小爱音箱桥接服务连不上：{type(e).__name__}"})

        return self._json(404, {"ok": False, "error": "not found"})


class UnixHTTPServer(ThreadingHTTPServer):
    """在 unix 套接字上提供 HTTP，供平台网关转发 /app/xiaoai-console/ 进来"""
    address_family = socket.AF_UNIX

    def server_bind(self):
        try:
            os.unlink(self.server_address)
        except OSError:
            pass
        self.socket.bind(self.server_address)
        try:
            os.chmod(self.server_address, 0o666)
        except OSError:
            pass
        self.server_address = self.socket.getsockname()
        self.server_name = "localhost"
        self.server_port = 0


def main():
    for d in (DATA_DIR, ETC_DIR):
        try:
            os.makedirs(d, exist_ok=True)
        except Exception as e:
            log("创建目录失败 %s: %s" % (d, e))

    log("UI_DIR=%s" % UI_DIR)
    log("ETC_DIR=%s" % ETC_DIR)
    log("BRIDGE=%s" % BRIDGE_DEFAULT)

    try:
        _reconcile_state()
    except Exception as e:
        log("收敛升级状态失败: %s" % e)

    try:
        _pl_cnt_warm()
    except Exception as e:                         # noqa: BLE001
        log("预热歌单计数异常: %s" % e)

    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    httpd.daemon_threads = True

    try:
        os.makedirs(os.path.dirname(SOCK), exist_ok=True)
        usock = UnixHTTPServer(SOCK, Handler)
        usock.daemon_threads = True
        threading.Thread(target=usock.serve_forever, daemon=True).start()
        log("listening on unix:%s" % SOCK)
    except Exception as e:
        log("unix 套接字不可用（仅 TCP）：", e)

    log("listening on 0.0.0.0:%d" % PORT)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
