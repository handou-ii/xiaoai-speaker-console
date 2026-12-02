"""在线曲目的数据结构（不含任何平台实现）

2026-12-01 起控制台改为接入飞牛音乐，这里原先的 weapi/eapi 加密、扫码
登录、cookie 落盘与各平台取链实现整块删除，只保留播放器与历史记录需要
的纯数据部分：曲目对象、行转换、匹配函数。

控制台从此不实现任何平台的协议，也不再保存任何账号凭据。
"""
import re


def _norm_text(s):
    """比较用的归一化：去掉空白与常见标点、统一小写"""
    s = str(s or "").lower()
    return re.sub(r"[\s\-_·・.,，。()（）\[\]【】!！?？'\"“”‘’]", "", s)


def _cloud_key(s):
    """云盘匹配用的归一化：在 _norm_text 之上再丢掉括号里的版本说明"""
    s = str(s or "").lower().replace("（", "(").replace("）", ")")
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]|【[^】]*】", "", s)
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", s)


def best_match(query, rows):
    """在搜索结果里找「最佳匹配」；找不到返回 None。

    判定条件：歌名归一化后与查询词互为包含。不做模糊打分 ——
    打分必然要靠阈值调参，调不准就是随机播错歌，比不播更糟。
    """
    q = _norm_text(query)
    qk = _cloud_key(query)
    if not q:
        return None

    def _name_hit(row):
        name = row.get("name")
        n = _norm_text(name)
        if not n:
            return False
        if n in q or q in n:
            return True
        # 「老牛 (Live)」这类带版本后缀的歌名，归一化后与「周深唱的老牛」
        # 不互为子串，会被整条漏掉，于是周深版根本进不了候选集
        # （2026-12-02 16:22 实测）。用 _cloud_key 去掉括号里的版本说明
        # 再比一次。
        k = _cloud_key(name)
        return bool(k and k in qk)

    hits = [r for r in rows if _name_hit(r)]
    if not hits:
        return None
    # 只比歌名会把「周深唱的老牛」播成刘柳松的《老牛》（2026-12-02 16:08
    # 实测）。查询里点了歌手就只认这位歌手的版本：候选的 artist 拆成单人后
    # 出现在查询里即算点名；一个都没点名才退回取第一条。
    def _arts(row):
        a = str(row.get("artist") or "")
        return [_norm_text(x) for x in re.split(r"[/&,、;；]", a) if _norm_text(x)]

    named = set()
    for r in rows:
        for a in _arts(r):
            if a and a in q:
                named.add(a)
    if named:
        only = [r for r in hits if any(a in named for a in _arts(r))]
        return only[0] if only else None
    # 「老牛 live」这种点名了版本的说法：同名的几个版本里优先带这个版本词的
    # （2026-12-02 16:24 实测，不筛就会播录音室版）。
    for w in ("live", "现场", "伴奏", "翻唱", "纯音乐", "remix", "dj"):
        if w in q:
            same = [r for r in hits if w in _norm_text(r.get("name"))]
            if same:
                return same[0]
    return hits[0]


def pick_playlist(playlists, name=""):
    """按名字挑歌单，返回 {"hit": 歌单或 None, "matches": [...], "all": [...]}"""
    want = _norm_text(name)
    allp = list(playlists or [])
    if not want:
        return {"hit": allp[0] if len(allp) == 1 else None,
                "matches": [], "all": allp}
    exact = [p for p in allp if _norm_text(p.get("name")) == want]
    if exact:
        return {"hit": exact[0], "matches": exact, "all": allp}
    part = [p for p in allp
            if want in _norm_text(p.get("name"))
            or _norm_text(p.get("name")) in want]
    return {"hit": part[0] if len(part) == 1 else None,
            "matches": part, "all": allp}


class OnlineTrack:
    """在线曲目，字段与 music.Track 对齐，方便同一个队列混放。

    唯一的区别是 path 为空 —— 播放器靠 `online` 这个标记决定走哪条取流
    路径，不去碰 Track（它用 __slots__，也不能凭空加字段）。
    """

    __slots__ = ("sid", "name", "artist", "album", "dur", "tid", "path",
                 "genre", "online", "provider", "ext", "local_path", "source")

    def __init__(self, sid, name, artist="", album="", dur=0, provider="fn"):
        self.sid = str(sid)
        self.name = name or "未知曲目"
        self.artist = artist or ""
        self.album = album or ""
        self.dur = int(round(float(dur or 0)))
        # tid 带平台前缀，队列里混放时靠它去重
        self.provider = provider or "fn"
        self.tid = "on" + self.provider + ":" + self.sid
        self.path = ""
        self.genre = ""
        self.online = True
        # 真实音频后缀（.flac/.mp3/.m4a/.wav）：小爱按 URL 后缀选解码器，
        # 后缀与数据不一致时它连上却不读（实测 Send-Q 积压 2.8MB 挂死）。
        # 起播前由播放器探测上游 Content-Type 填进来。
        self.ext = ""
        # 飞牛库内曲目就是磁盘上的那个文件：起播前查到真实路径就填这里，
        # 播放器据此改走本地曲库端点（/m/），与本地曲目同一套取流逻辑。
        # 音源扩展搜来的在线结果查不到路径，保持为空，继续走 /on/ 代理。
        self.local_path = ""
        # 飞牛的来源标记（如 dl-kuwo）：只用于日志排查，不参与取流决策
        self.source = ""

    def as_dict(self):
        return {"id": self.tid, "name": self.name, "artist": self.artist,
                "album": self.album, "genre": "", "online": True,
                "sid": self.sid, "provider": self.provider}

    def __str__(self):
        return f"{self.artist} - {self.name}" if self.artist else self.name

    @property
    def pretty(self):
        return self.name


def track_from_row(row, provider="fn"):
    """搜索结果 / 歌单行 → OnlineTrack

    provider 决定之后用哪条取流通道：row 里带了就用 row 的，没带按调用
    方给的默认值。这个字段必须一路带到播放器，丢了就不知道该问谁要流。
    """
    prov = str((row or {}).get("provider") or provider or "fn")
    t = OnlineTrack(row.get("id"), row.get("name"),
                    row.get("artist") or "", row.get("album") or "",
                    row.get("duration") or 0, provider=prov)
    # 飞牛把「扫进库的本地曲目」与「音源扩展的在线结果」分开标了：后者标题
    # 带 [来源] 前缀，_row 已剥成 online=True / source="dl-kuwo"。这里只把
    # 来源留着打日志 —— 真正决定走哪条取流通道的是 local_path（能不能在
    # 飞牛库里查到磁盘文件），因为歌单行不一定带来源标记。
    t.source = str((row or {}).get("source") or "")
    return t


class NoSource(Exception):
    """这首歌没有可用音源（多为版权缺失），再试也没用"""
