"""播放队列与状态机

agent 只负责"点火"（play_local），后续逐首推进由这里维持，
所以 speaker_play_local 必须立即返回，不能等播完。
"""
import asyncio
import logging
import os
import random
import time

from . import online as online_mod
from .audio import duration_of

log = logging.getLogger("player")

# 切歌余量（秒）：计时器按「音频时长 + 余量」到点切下一首。
#
# 余量不是保险丝，而是**设备起播缓冲的补偿**。设备收到 URL 后要先缓冲一截
# 才开始出声，所以「推流时刻 + 音频时长」比设备真的放完要早一截；余量给不
# 够就是「上一首还有几秒就没了」。
#
# 在线歌（网易 320kbps、4.5MB / 115.8 秒）2026-11-20 实测：从推流到设备报
# 播放结束用了 122.1 秒，比音频本身长 6.3 秒。原先统一只给 0.8 秒，于是每首
# 都被提前约 5.5 秒切走。这里按实测取 7.5 秒（缓冲 6.3 + 1.2 余量）。
#
# 本地文件不能跟着放大：NAS 直出小文件，设备几乎边下边播（6 秒静音 36KB 只
# 差 0.55 秒）。给 7.5 秒会让每首之间白白静默六七秒，所以两种音源分开取值。
# 0.8 秒在 2026-12-01 20:11 实听仍有约 1 秒空档（0.8 余量 + 推流前 stop 的
# 0.2 秒等待），压到 0.15：宁可结尾切早一丁点，也不要可听见的静默。
ONLINE_TAIL_GRACE = 7.5
LOCAL_TAIL_GRACE = 0.15


def tail_grace(is_online):
    return ONLINE_TAIL_GRACE if is_online else LOCAL_TAIL_GRACE


class Player:
    def __init__(self, speaker, library, cfg):
        self.speaker = speaker
        self.lib = library
        self.cfg = cfg
        self.queue = []
        self.cursor = -1
        # 开播时的原始顺序。随机模式会把 queue 打乱，切回「顺序」要靠这份
        # 还原，否则随机过一轮之后就再也回不到歌单原序（2026-12-09 修）。
        self._base = []
        self.timer = None
        self._hold_until = 0.0
        self.mode = (cfg.music or {}).get("mode") or "shuffle"
        self.speaking = False
        # 语音轮次里「先别真的推流」：模型常常一边生成回答一边点歌，
        # 歌刚起播一两秒（还在缓冲）就被回答的播报抢走通道，缓冲作废，
        # 播报结束后要重新下整段才能出声 —— 实测这一段就是 20 秒静音
        # （2026-11-19 17:23 对照：先播出声再播报，音乐立刻回来；
        # 刚起播就播报，20 秒才回来）。所以语音轮次里只记下「要播哪首」，
        # 等设备播报完调 /api/resume 时再真正推。
        self.defer_play = False
        self._deferred_start = None
        self._deferred_sync = 0.0
        # 组播对齐：本条流要求服务端在什么时候放行（unix 秒），0 表示不限制
        self._sync_at = 0.0
        self._start_sec = 0
        # 本轮语音是「暂停/停止」这类指令：设备端收尾时别再把歌接回来。
        # 19:14 实测：用户说「不要播放了」，模型答「已经停了」，
        # 音箱收尾看到 paused:true + 本轮按停过，又把歌从 18s 续上了。
        self.hold_after_speech = False
        self._resume_at = None
        self._last_push = 0.0
        self._paused = False
        self._speech_paused = False   # 这次暂停是不是"为了播报"临时按的
        # 有线输入（AUX）模式：电脑走音频线接管音箱时打开。
        # 打开后本机不再自动续播、播报结束也不把音乐接回来 —— 音箱被外部
        # 打断（整点报时、小爱别的应答）后如果立刻 play_by_url 续播，设备会
        # 被按在网络播放通路上，AUX 再也回不去，只能拔插音频线（2026-11-18 复现）。
        self.aux = bool((cfg.music or {}).get("aux_mode", False))
        self.memory = None            # 播放历史与偏好，由 Bridge.start 注入
        self.playlog = None           # 播放清单（用户能翻能点的），同上注入
        self.stats = None             # 听歌统计事件流，同上注入
        self._logged_key = None       # 上一次记进播放清单的是哪首（切曲才记）
        # 音响组：group 指向 GroupManager（在播组播时才有值），
        # group_follow 表示这台只是「跟着放」——不自己计时、不重复记播放历史，
        # 否则四台吸顶会在「最近播放」里给同一首歌刷四条记录。
        self.group = None
        self.group_follow = False
        self._group_call = False      # 组控制器正在调我，别再转回它（防递归）
        self.online = None            # 网易云通道，由 create_app 注入
        self.providers = {}           # 平台名 → 取链器（netease / qq …）
        self._online_misses = 0       # 连续「在线取不到音源」计数，防死循环
        # 看门狗「同一首连续续播仍起不来」的计数。没有它的时候，一条设备
        # 根本拉不到的流会每 25 秒被重推一次、无限循环（2026-12-01 19:18
        # 「飞机场」实测循环了 5 轮，界面上进度条还在走，实际一点声音都没有）。
        self._wd_key = ""
        self._wd_strikes = 0
        # 进度记账（断点续播用）：起播时刻、起播偏移、累计暂停时长、暂停时刻
        self._play_start_at = 0.0
        self._play_start_offset = 0
        self._paused_total = 0.0
        self._pause_at = None
        # 暂缓起播的兜底：置 _deferred_start 的同时就地挂一个任务，等不到
        # 设备端 /api/resume 就自己推。以前只有语音入口的 finally 会挂，
        # 固定指令与手机快捷指令那条路没有 —— 设备漏一次回调，歌就永久挂在
        # 0:00，而看门狗见到 _deferred_start 非空整轮跳过，谁也救不回来
        # （2026-12-01 17:55、18:00 两次实测，进度条都是 0:00 / 3:22）。
        self._deferred_task = None
        self._deferred_at = 0.0

    # ---------- 对外 ----------
    async def play_local(self, query, mode="shuffle", limit=30):
        if not query:
            return {"ok": False, "error": "缺少查询词"}
        tracks = self.lib.pick(query, mode, limit)
        if not tracks:
            # 找不到就重扫一次再试：这样「下载完立刻播」不需要手动重建索引
            # （agent 下载的新文件都在 music.roots 下，重扫就能看到）
            try:
                n = await asyncio.to_thread(self.lib.scan, True)
                log.info("曲库重扫（%d 首）后重试：%s", n, query)
                tracks = self.lib.pick(query, mode, limit)
            except Exception:
                log.exception("重扫曲库失败")
        if not tracks:
            return await self._online_fallback(query, mode, limit)
        await self._start(tracks, mode)
        # 随机模式在 _start 里打乱了队列，报告的「正在播」要取真正起播的那首，
        # 不能拿入参第一首冒充
        first = self.queue[self.cursor] if self.queue else tracks[0]
        return {"ok": True, "queued": len(tracks), "now": str(first),
                "mode": mode, "index": self.cursor + 1}

    async def _online_fallback(self, query, mode, limit):
        """本地一首都没有时的兜底。

        三种档位（config online.fallback）：
          off    —— 照旧报「没找到」；
          smart  —— 在线搜，只有歌名与查询词互为包含才直接播（默认）；
          always —— 同 smart，但本地有时也允许在列表末尾补在线版，本方法不管这条。
        不做模糊打分：打分必然要调阈值，调不准就是随机播错歌，比不播更糟。
        """
        opt = self.cfg.get("online", default={}) or {}
        fallback = (opt or {}).get("fallback") or "smart"
        if fallback == "off" or not self.online:
            return {"ok": False,
                    "error": f"本地没找到与「{query}」匹配的歌曲"}
        try:
            rows = await asyncio.to_thread(self.online.search, query, 10)
        except Exception as e:
            log.warning("在线兜底搜索失败：%s", str(e)[:100])
            return {"ok": False, "error": f"本地没有「{query}」，在线搜索也失败了"}
        if not rows:
            return {"ok": False, "error": f"本地和在线都没找到「{query}」"}
        hit = online_mod.best_match(query, rows)
        if not hit:
            return {"ok": False, "online_only": True, "candidates": rows[:8],
                    "error": "本地没有；在线有 %d 首但没有对得上的" % len(rows)}
        r = await self.play_online([hit], "one")
        if r.get("ok"):
            r["from_online"] = True
            r["candidates"] = rows[:8]
        return r

    async def play_id(self, tid):
        t = self.lib.get(tid)
        if not t:
            return {"ok": False, "error": "曲目不存在"}
        await self._start([t], "one")
        return {"ok": True, "queued": 1, "now": str(t)}

    async def play_logged(self, rec):
        """按「最近播放」里的一条重播。

        本地曲靠 tid 回曲库取；在线曲拿记录里的 sid + provider 重建曲目对象，
        不去重新搜索 —— 重播要的是「就是刚才那首」，搜索可能给出同名的另一版。
        曲库里已经删掉的本地曲如实报错，不静默换一首。
        """
        rec = rec or {}
        tid = str(rec.get("tid") or "")
        if not tid:
            return {"ok": False, "error": "这条记录不完整"}
        self._logged_key = None          # 允许同一首再记一次
        if not rec.get("online"):
            t = self.lib.get(tid)
            if not t:
                return {"ok": False, "error": "这首已经不在曲库里了"}
            await self._start([t], "one")
            return {"ok": True, "queued": 1, "now": str(t)}
        prov = str(rec.get("provider") or "netease")
        sid = str(rec.get("sid") or "")
        if not sid and tid.startswith("on"):
            # tid 形如 on<sid>（网易）或 onqq:<mid>（QQ），前缀就是 "on"
            sid = tid[2:] if prov == "netease" else tid.split(":", 1)[-1]
        if not sid:
            return {"ok": False, "error": "这条在线记录缺曲目号"}
        t = online_mod.track_from_row(
            {"id": sid, "name": rec.get("name"), "artist": rec.get("artist"),
             "provider": prov, "duration": rec.get("dur") or 0}, prov)
        await self._start([t], "one")
        return {"ok": True, "queued": 1, "now": str(t), "online": True}

    async def start_tracks(self, tracks, mode="seq"):
        """直接拿一批曲目开播（路由层已经把检索做完了）"""
        if not tracks:
            return {"ok": False, "error": "没有可播放的曲目"}
        await self._start(list(tracks), mode)
        first = self.queue[self.cursor] if self.queue else tracks[0]
        return {"ok": True, "queued": len(tracks), "now": str(first),
                "mode": mode, "index": self.cursor + 1}

    async def play_online(self, rows, mode="seq"):
        """在线歌单 / 搜索结果整批开播。

        曲目先进队列，播放器按时长逐首推进 —— 不再是「推一首就设个定时停」，
        这样 next / prev / 队列展示对在线歌同样有效。
        """
        if not self.online:
            return {"ok": False, "error": "在线通道未就绪"}
        if not rows:
            return {"ok": False, "error": "这批里没有可播放的曲目"}
        provider = str((rows[0] or {}).get("provider") or "netease")
        tracks = [online_mod.track_from_row(r, provider)
                  for r in rows if r.get("id")]
        if not tracks:
            return {"ok": False, "error": "这批里没有可播放的曲目"}
        # 打乱统一交给 _start（随机模式起播即打乱队列）。这里以前自己 shuffle，
        # 把「原始顺序」也一起打乱了，切回顺序模式时没有原序可还原
        # （2026-12-09 修：随机只影响播放顺序，不该毁掉歌单原序）。
        await self._start(tracks, mode)
        first = self.queue[self.cursor] if self.queue else tracks[0]
        return {"ok": True, "queued": len(tracks), "now": str(first),
                "mode": mode, "online": True, "provider": provider}

    def engine_for(self, track):
        """按曲目来源拿对应平台的取链器

        `self.online` 是网易云（老字段，很多地方还在读），
        `self.providers` 是多平台表。取不到指定平台时退回网易云，
        保持单平台时期的行为不变。
        """
        prov = getattr(track, "provider", "") or "netease"
        return ((getattr(self, "providers", None) or {}).get(prov)
                or self.online)

    async def set_aux(self, on):
        """切有线输入（AUX）模式；打开时顺手把在播的队列停住。

        只写配置 + 改一个标记，不碰设备：真正要做的"不抢"发生在看门狗和
        播报恢复两处。打开时若队列还在播，先暂停（记位置），否则那首歌会
        一直推下去，等于开关白按。
        """
        self.aux = bool(on)
        self.cfg.set("music", "aux_mode", value=self.aux)
        self.cfg.save()
        stopped = None
        if self.aux and self.queue and not self._paused:
            r = await self.pause("有线输入模式", verify=False)
            stopped = r.get("index")
        log.info("有线输入模式 → %s%s", "开" if self.aux else "关",
                 ("（已暂停第 %s 首）" % stopped) if stopped else "")
        return {"ok": True, "aux": self.aux, "paused_index": stopped}

    async def set_mode(self, mode):
        """切换播放模式。seq=顺序（放完停）、shuffle=随机、loop=单曲循环

        光记标志是不够的：切歌取哪一首在 next() 里判断，但队列顺序本身
        不会因此改变，用户点完「随机」看到的「接下来」还是原序、放出来
        也是原序。所以这里要把队列一起处理 —— 切到随机就把当前这首之后
        的曲目打乱，切回顺序就按开播时的原序还原（2026-12-09 修）。
        """
        if mode not in ("seq", "shuffle", "loop", "one"):
            return {"ok": False, "error": f"未知模式 {mode}"}
        prev = self.mode
        self.mode = mode
        playing = 0 <= self.cursor < len(self.queue)
        if mode == "shuffle" and prev != "shuffle" and playing:
            # 只打乱「还没放的」：放到一半突然把已播的几首塞回队列，
            # 「上一首」会跳回很久以前，听着像串台
            rest = self.queue[self.cursor + 1:]
            if len(rest) > 1:
                random.shuffle(rest)
                self.queue[self.cursor + 1:] = rest
        elif mode == "seq" and prev in ("shuffle", "loop") and playing:
            # 按原序还原，并把光标定位回正在放的这首，下一首接它后面的
            cur = self.queue[self.cursor]
            try:
                idx = self._base.index(cur)
            except ValueError:
                idx = None
            if idx is not None:
                self.queue = list(self._base)
                self.cursor = idx
        log.info("播放模式 → %s（队列 %d 首，当前位置 %d）",
                 mode, len(self.queue), self.cursor + 1)
        return {"ok": True, "mode": mode, "index": self.cursor + 1,
                "total": len(self.queue)}

    async def next(self, auto=False):
        """切下一首。

        auto=True 表示「这首自己放完了」，由计时器 / 收尾 / 看门狗触发；
        auto=False 是用户（或模型、快捷指令）明确要求换下一首。两者在
        单曲循环下行为相反：放完了要再来一遍，手动点下一首必须真的换歌，
        否则按钮看着像坏了（2026-12-09 修）。
        """
        if self.group is not None and not self._group_call:
            # 组播时「下一首」是整组的事：只切这一台，其它台还在唱上一首
            return await self.group.next("组播·切下一首")
        if not self.queue:
            return {"ok": False, "error": "队列为空"}
        # 切歌先结算上一首：播够久记「听完」，播得短记「跳过」（负反馈）
        if self.memory:
            self.memory.record_skip()
        self._paused = False
        self._resume_at = None
        if auto and self.mode == "loop" and 0 <= self.cursor < len(self.queue):
            # 单曲循环：光标不动，从头再推这一首
            return await self._play_current(why="单曲循环")
        self.cursor += 1
        if self.cursor >= len(self.queue):
            if self.mode == "shuffle":
                # 随机模式放完一轮：重新打乱整轮再来，避免第二轮还是同一顺序
                if len(self.queue) > 1:
                    random.shuffle(self.queue)
                self.cursor = 0
            else:
                return await self.stop("播完了")
        return await self._play_current(why="切下一首")

    async def prev(self):
        if self.group is not None and not self._group_call:
            return await self.group.prev("组播·上一首")
        if not self.queue:
            return {"ok": False, "error": "队列为空"}
        if self.memory:
            self.memory.record_skip()
        self._paused = False
        self._resume_at = None
        self.cursor = max(0, self.cursor - 1)
        return await self._play_current(why="上一首")

    async def stop(self, reason=""):
        if self.group is not None and not self._group_call:
            # 「停止」在组播里是停整组：只停这一台的话，其它三只还在响
            return await self.group.stop(reason or "组播·停止")
        self._cancel_timer()
        self.queue = []
        self.cursor = -1
        await self.speaker.stop()
        return {"ok": True, "stopped": True, "reason": reason}

    async def jump(self, index):
        """跳到队列第 index 首（0 基）"""
        try:
            index = int(index)
        except (TypeError, ValueError):
            return {"ok": False, "error": "index 不合法"}
        if not (0 <= index < len(self.queue)):
            return {"ok": False, "error": "超出队列范围"}
        if self.memory and index != self.cursor:
            self.memory.record_skip()
        self.cursor = index
        self._paused = False
        self._speech_paused = False
        self._resume_at = None
        return await self._play_current(why="跳到第 %d 首" % (index + 1))

    async def pause(self, reason="暂停", verify=True, preserve_deferred=False):
        """暂停：记住位置，由 resume 续上（小爱不支持 seek，只能从本曲开头重来）

        verify=True 时回读确认真的停了（设备偶发收到 stop 却不执行）；
        播报前的暂停传 False，多等一轮校验只会让开口晚 1.4 秒。

        preserve_deferred=True 时保留「等播报结束再起播」的待放点：那是播报
        自己按的停，不是用户要停。不保留会走成「用假进度续播」——
        2026-11-29 17:13 实测：说了点歌，暂缓点 0s，播报暂停把它清掉，
        播完按计时器算出「已播 2s」，于是从第 2 秒切流，开头两秒没了。
        """
        if self.group is not None and not self._group_call:
            # 组播里「暂停」要整组一起停：只按这一台，另外三只还在唱，
            # 用户听到的就是「说了停没停」
            return await self.group.pause(reason)
        if not self.queue or self.cursor < 0:
            return {"ok": False, "error": "队列为空"}
        # ★ 这条是「用户要求暂停」，不是在为播报让路：必须清掉 _speech_paused。
        # 路径（2026-11-25 17:02 实测）：用户说「暂停播放」→ _run_plan 先在
        # _speak 里 pause_for_speech（置 _speech_paused=True）→ 播报用
        # resume=False 收尾、不消费该标记 → 再执行 action 调到这里，
        # 而此时 _paused 已经是 True，会走下面那条提前返回。
        # 标记不清，之后设备一发 /api/resume（或 12 秒兜底）就走到
        # resume_after_speech，它认为「这次暂停是为播报按的」，把用户要的
        # 暂停又撤销了 —— 表现就是「控制台回了『好』，歌还在响」。
        # 所以必须放在 _paused 提前返回**之前**。
        self._speech_paused = False
        # ★ 还要清掉「待起播」队列：这条指令是用户要停，不是等播报结束再放。
        # resume() 最先看 _deferred_start，只要它非空就直接起播，根本不看
        # _paused —— 所以光清 _speech_paused 还不够。
        # 2026-11-25 17:13 实测：说「暂停播放」后 12 秒兜底把
        # 「播报结束 12 秒仍未收到 resume，兜底起播」打了出来，歌又响了。
        # 播报自己按的停（preserve_deferred）例外：那个待放点必须留着，
        # 否则播完只能按假进度续播，开头的几秒被切掉。
        if not preserve_deferred:
            self._deferred_start = None
        self.defer_play = False
        if self._paused:
            return {"ok": True, "paused": True, "index": self.cursor + 1}
        self._resume_at = self.cursor
        self._paused = True
        self._cancel_timer()
        self._pause_at = time.time()
        if verify:
            await self.speaker.stop_verified()
        else:
            await self.speaker.stop()
        log.info("暂停（%s），待恢复到第 %d 首", reason, self.cursor + 1)
        return {"ok": True, "paused": True, "index": self.cursor + 1}

    async def resume(self, reason=""):
        if self.group is not None and not self._group_call:
            return await self.group.resume(reason or "组播·继续")
        if not self.queue or self.cursor < 0:
            return {"ok": False, "error": "队列为空"}
        # 语音轮次里被暂缓的那一首：设备播报完调到这里，才真正开始推流。
        # 这时歌还没出过声，直接从当初记下的起点推，不需要算 offset。
        if self._deferred_start is not None:
            start = self._deferred_start
            sync_at = getattr(self, "_deferred_sync", 0.0) or None
            self._deferred_start = None
            self._deferred_sync = 0.0
            self._deferred_at = 0.0
            self._cancel_deferred()
            self.defer_play = False
            log.info("播报结束，起播暂缓的曲目（从 %ds）", start)
            return await self._play_current(start=start, why="播报结束起播暂缓",
                                            sync_at=sync_at)
        if not self._paused:
            # 没标记暂停却没在播，通常是被外部停了（整点报时/别处点播），接着放
            sec = await self._resume_offset()
            return await self._play_current(start=sec or 0, why="没在播，接着放")
        if self._resume_at is not None:
            self.cursor = self._resume_at
        self._resume_at = None
        # 把这次暂停的时长记账，再算出该从第几秒接上
        if self._pause_at:
            self._paused_total += time.time() - self._pause_at
            self._pause_at = None
        sec = self._elapsed()
        self._paused = False
        dur = 0
        if 0 <= self.cursor < len(self.queue):
            dur = self._dur(self.queue[self.cursor]) or 0
        if dur and sec >= dur - 3:
            log.info("本曲已播完，直接下一首")
            return await self.next(auto=True)
        await asyncio.sleep(0.3)
        r = await self._play_current(start=sec, why="恢复播放")
        log.info("恢复播放第 %d 首 %s（从 %ds）", self.cursor + 1, reason, sec)
        return r

    async def seek(self, sec):
        """拖到第 sec 秒：设备不支持 seek，等于按新起点重推一次

        暂停状态下拖动保持暂停（重推完立刻停），不要因为拖一下自己响起来。
        """
        if not self.queue or self.cursor < 0:
            return {"ok": False, "error": "队列为空"}
        t = self.queue[self.cursor]
        dur = self._dur(t) or 0
        sec = max(0, int(sec or 0))
        if dur:
            # 留 3 秒余量：拖到末尾等于切下一首，不必推一条只剩 1 秒的流
            if sec >= dur - 3:
                log.info("进度拖到末尾，直接下一首")
                return await self.next(auto=True)
            sec = min(sec, dur - 3)
        was_paused = self._paused
        r = await self._play_current(start=sec, why="拖动进度")
        if was_paused:
            await self.pause("拖动后保持暂停", verify=False)
        log.info("进度拖到 %ds（%s）", sec, t)
        return r

    def queue_list(self):
        out = []
        for i, t in enumerate(self.queue):
            d = t.as_dict()
            d["index"] = i
            d["current"] = i == self.cursor
            out.append(d)
        return out

    def status(self):
        cur = self.queue[self.cursor] if 0 <= self.cursor < len(self.queue) else None
        dur = self._dur(cur) if cur else 0
        return {
            "playing": bool(cur) and not self._paused,
            "paused": self._paused,
            # 本轮是「暂停/停止」指令，设备端收尾不要接回播放
            "hold": self.hold_after_speech,
            # 有线输入模式（界面上的「有线输入」开关）
            "aux": self.aux,
            # 进度条要的两个数：整首时长与本曲已播到第几秒。
            # pos 用本地记账（_elapsed），不取设备回执 —— 我们推的是切片，
            # 设备报的是切片内进度，直接显示会从 0 开始倒着跳。
            "dur": int(dur or 0),
            "pos": self._elapsed() if cur else 0,
            "now": str(cur) if cur else "",
            "title": cur.name if cur else "",
            "artist": cur.artist if cur else "",
            "album": cur.album if cur else "",
            "id": cur.tid if cur else "",
            "index": self.cursor + 1,
            "total": len(self.queue),
            "mode": self.mode,
            "upcoming": [str(t) for t in self.queue[self.cursor + 1:self.cursor + 4]],
        }

    # ---------- 内部 ----------
    async def _start(self, tracks, mode):
        self._cancel_timer()
        # 原始顺序单独留一份：随机模式会把 queue 打乱，切回「顺序」要按这份
        # 还原（set_mode 里用）。随机模式的打乱也统一放在这里，起播就随机。
        self._base = list(tracks)
        self.queue = list(tracks)
        if mode == "shuffle" and len(self.queue) > 1:
            random.shuffle(self.queue)
        self.cursor = 0
        self.mode = mode
        await self._play_current(why="开新队列")

    async def _play_current(self, start=0, why="", sync_at=None):
        """推当前曲。本地与在线走两条取流路径，队列逻辑完全共用。

        start > 0 表示从该秒续播：设备不支持 seek，只能让服务端切一段
        「从第 start 秒开始」的音频再推上去（本地见 webui._clip，
        在线见 webui.online_audio 的 ffmpeg 分支）。

        sync_at > 0 是组播对齐用的「放行时刻」：地址上带 ?sync=，
        服务端压到这之前才给流，几台设备于是同时出声（见 bridge/sync.py）。

        why 是「谁让它推的」：同一首歌一天被重推 4 次时，光看「播放 [1/30]」
        分不清是看门狗抢回来、播报结束兜底、还是用户点了歌。全部调用点都传，
        日志才追得下去（2026-11-29 排查时就是卡在这一步）。
        """
        t = self.queue[self.cursor]
        self._paused = False
        # 起点保留小数：组播对齐要靠亚秒级起点把各台摆到同一位置
        start = max(0.0, round(float(start or 0), 3))
        self._sync_at = float(sync_at or 0.0)
        self._start_sec = start
        # 语音轮次：只记账不推流，等播报结束由 resume 真正起播
        if self.defer_play:
            self._deferred_start = start
            self._deferred_sync = float(sync_at or 0.0)
            # ★ 不计时：这一段一个音符都没出去，时钟一走就变成「已播 N 秒」。
            # 2026-11-29 17:13 实测：暂缓 3 秒后播报，播完 resume 按这个假进度
            # 从第 2 秒切流，歌的开头被吃掉。计时从真正推流那一刻才开始
            # （见下面 _play_start_at = time.time()）。
            self._play_start_at = 0.0
            self._play_start_offset = start
            self._paused_total = 0.0
            self._pause_at = None
            self._deferred_at = time.time()
            self._arm_deferred()
            log.info("播报中，暂缓起播 %s（等播报结束再从 %ds 推）", t, start)
            return {"ok": True, "now": str(t), "index": self.cursor + 1,
                    "total": len(self.queue), "start": start, "deferred": True}
        is_online = getattr(t, "online", False)
        if is_online:
            eng = self.engine_for(t)
            if not eng:
                return await self.stop("在线通道未初始化")
            # 飞牛库内曲目（扫进库的本地文件）先查一次磁盘路径：查到就按
            # 本地曲目播，由 _url 换成 /m/ 端点 —— 与本地曲库同一条取流
            # 路径，转码判定、断点续播切片、Range 语义全部复用，不再另开
            # 一条直出通道。音源扩展搜来的在线结果查不到路径，继续走
            # /on/ 代理转码（2026-12-01 用户确认的架构）。
            lf = None
            probe = getattr(eng, "local_file", None)
            if probe is not None and getattr(t, "provider", "") == "fn":
                try:
                    lf = await asyncio.to_thread(probe, t.sid)
                except Exception:                     # noqa: BLE001
                    log.warning("查本地文件失败：%s", t.sid, exc_info=True)
            if lf and not lf.get("exists", True):
                # 飞牛库里有这条记录、也有路径，但磁盘上文件已经不在了
                # （目录被重组后飞牛没重扫）。以前会把地址推给设备，设备
                # 拉流拿到 404，播放器以为在放、看门狗每轮重推 —— 表现为
                # 「点了没声音、进度条还在走」。这里直接当无音源跳过。
                log.warning("飞牛曲目文件已不在磁盘：%s（%s），跳过",
                            t, lf.get("path"))
                return await self._skip_no_source(t)
            if lf:
                t.local_path = str(lf.get("path") or "")
                _sfx = str(lf.get("suffix") or "").lower()
                t.ext = ("." + _sfx) if _sfx else (getattr(t, "ext", "") or ".mp3")
                log.info("飞牛库内曲目走本地端点：%s（%s）", t, t.local_path)
            else:
                info = await asyncio.to_thread(eng.song_url, t.sid)
                if not info:
                    return await self._skip_no_source(t)
                # 后缀必须与真实格式一致，否则设备不读数据（见 OnlineTrack.ext）
                _kind = str(info.get("type") or "").lower()
                if _kind:
                    t.ext = "." + _kind
                # 歌单里时长缺失时用码率×字节补一个，否则计时器只能拍 200 秒
                if not t.dur and info.get("br") and info.get("size"):
                    t.dur = int(round(info["size"] * 8 / float(info["br"])))
        # 余量按「实际取流路径」算：飞牛库内曲目虽是 online 对象，实际走本地
        # 端点直出（_url 换成 /m/），设备几乎边下边播，不该吃在线那 7.5 秒
        # 缓冲余量，否则每首播完都白静默六七秒才切下一首（2026-12-01 20:04
        # 实测：4:23 的歌进度条走到 4:30 才切）。
        # 飞牛曲目就算不在库内（/on/ 分支），服务端也是先整首 _fn_cache
        # 落盘再 FileResponse 本地交付（日志：on 落盘 X.mp3 N.MB），同样
        # 不需在线缓冲余量。2026-12-02 13:08 实测：186s 起播 191s 的歌
        # 白等了 7.5 秒才切，界面卡在 3:17/3:11 正是这段时间。
        _via_local = ((not is_online) or bool(getattr(t, "local_path", ""))
                      or getattr(t, "provider", "") == "fn")
        url = self._url(t, start, sync_at=sync_at)
        await self.speaker.play_url(url, interrupt=True)
        self._online_misses = 0
        self._last_push = time.time()
        # 进度记账：设备报的 position 是「切片文件内」的进度，不是整首的，
        # 所以续播位置只能靠自己记起播点和累计播放时长来算
        self._play_start_at = time.time()
        self._play_start_offset = start
        self._paused_total = 0.0
        self._pause_at = None
        dur = self._dur(t) or 200
        # 播放记忆：本地曲库的曲目记；飞牛「库内曲目」本质也是磁盘文件，
        # 同样记（memory 表只存 tid/歌名/歌手，不依赖本地索引，飞牛 guid
        # 完全能存）；只有音源扩展搜来的真在线结果不记，别把别人的曲库
        # 混进「你常听 / 再换一首他的」。组播时只有主台记，跟播的不记，
        # 否则同一首歌会刷四条。
        _local_like = _via_local
        if self.memory and _local_like and not self.group_follow:
            self.memory.record_play(t, dur)
        # 续播时剩余时长要扣掉已经播过的部分，否则计时器会拖到下一首
        self._set_timer(max(3.0, dur - start + tail_grace(not _via_local)))
        # 播放清单：换了一首才记。同一首被看门狗抢回来、拖动续播都不算新的一次，
        # 否则一首卡住的歌能在「最近播放」里刷出十几条（和 memory 的分工：
        # 那边记偏好且只认本地曲，这边是给人翻与点播的，在线曲也进）。
        if self.playlog is not None and not self.group_follow:
            key = getattr(t, "tid", "") or str(t)
            if key != self._logged_key:
                self._logged_key = key
                self.playlog.add(t, why)
                # 听歌统计：和播放清单同一个判定点（换曲才记），
                # 但它是 append-only 的事件流，用来算趋势与时段分布。
                # 跟播的那几台不记，否则四台吸顶会给同一首歌刷四条。
                if getattr(self, "stats", None) is not None:
                    self.stats.add(t, why)
        log.info("播放 [%d/%d] %s (%.0fs)%s%s", self.cursor + 1, len(self.queue), t,
                 dur, ("，从 %.1fs 续播" % start) if start else "",
                 ("，来源：%s" % why) if why else "")
        return {"ok": True, "now": str(t), "index": self.cursor + 1,
                "total": len(self.queue), "start": start,
                "online": is_online}

    # ---------- 本地 / 在线两种曲目 ----------
    def _dur(self, t):
        """时长：在线曲目自带，本地曲目现读文件"""
        if getattr(t, "online", False):
            return int(getattr(t, "dur", 0) or 0)
        return duration_of(getattr(t, "path", "")) or 0

    def _url(self, t, start=0, sync_at=None):
        if getattr(t, "online", False):
            base = self.speaker.public_base.rstrip("/")
            prov = getattr(t, "provider", "") or "netease"
            # 飞牛库内曲目 = 磁盘文件，走本地曲库端点 /m/<guid><真实后缀>，
            # 与本地曲目完全同路：转码判定、断点续播（_clip）、Range 交付
            # 都在 short_audio 里，一处实现两处共用。
            if prov == "fn" and getattr(t, "local_path", ""):
                url = "%s/m/%s%s" % (base, t.sid,
                                     getattr(t, "ext", "") or ".mp3")
                qs = []
                if start and float(start) > 0:
                    qs.append("start=%.3f" % float(start))
                if sync_at:
                    qs.append("sync=%.3f" % float(sync_at))
                if qs:
                    url += "?" + "&".join(qs)
                return url
            # 网易沿用老路径（/on/<纯数字>.mp3），其它平台加前缀，
            # 这样已推给设备的旧地址不会失效
            stem = t.sid if prov == "netease" else "%s_%s" % (prov, t.sid)
            url = "%s/on/%s%s" % (base, stem, getattr(t, "ext", "") or ".mp3")
            qs = []
            if start and float(start) > 0:
                qs.append("start=%.3f" % float(start))
            if sync_at:
                qs.append("sync=%.3f" % float(sync_at))
            if qs:
                url += "?" + "&".join(qs)
            return url
        return self.speaker.media_url_for_track(t, start=start, sync_at=sync_at)

    async def _skip_no_source(self, t):
        """在线歌没有音源就跳过；连续 3 首没有就停下并说清楚

        不清空队列硬跳会变成死循环：整张歌单都没版权时，光标转一圈回到原点。
        所以设上限，宁可停下也不空转。
        """
        self._online_misses += 1
        log.warning("在线取不到音源：%s（连续第 %d 首）", t, self._online_misses)
        if self._online_misses >= 3:
            self._online_misses = 0
            return await self.stop("连续 3 首在线歌曲没有可用音源")
        self.cursor += 1
        if self.cursor >= len(self.queue):
            # 与 next() 保持一致：随机模式重新打乱再从头，其余（含单曲循环）
            # 都算放完停下。单曲循环碰上一首没音源的歌，继续绕回去重试没有
            # 意义，交给上面连续 3 首的上限收尾。
            if self.mode == "shuffle":
                if len(self.queue) > 1:
                    random.shuffle(self.queue)
                self.cursor = 0
            else:
                return await self.stop("播完了")
        return await self._play_current(why="跳过无音源")

    def _elapsed(self):
        """当前曲目已播到第几秒；暂停期间不计时

        没真正起播过（暂缓起播还没推流）时 `_play_start_at` 为 0：这时
        返回暂缓起点本身，不能返回 0 —— 中途加入组播的那台是从 42 秒
        起播的，返回 0 会让它播完播报后倒回开头。
        """
        if not self._play_start_at:
            return max(0, int(self._play_start_offset))
        now = self._pause_at or time.time()
        used = (now - self._play_start_at) - self._paused_total
        return max(0, int(self._play_start_offset + used))

    async def _resume_offset(self):
        """被打断时该从第几秒接上；返回 None 表示这首已经播完

        注意别拿设备返回的 position：我们推的是「从第 N 秒切出来的片段」，
        设备报的是片段内进度，直接拿来用会倒退。用本地记账最准。
        """
        t = self.queue[self.cursor] if 0 <= self.cursor < len(self.queue) else None
        dur = (self._dur(t) if t else 0) or 0
        sec = self._elapsed()
        if dur and sec >= dur - 3:
            return None
        return sec

    def _set_timer(self, sec):
        # 组播：只有主台计时，到点由它把整组切走。跟播的几台各建一个定时器，
        # 就是四份表各走各的，几分钟后成四首歌叠在一起。
        if self.group_follow:
            return
        self._cancel_timer()
        self.timer = asyncio.create_task(self._auto_next(sec))

    async def _auto_next(self, sec):
        try:
            await asyncio.sleep(sec)
            await self.next(auto=True)
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("自动下一首异常")

    def _cancel_timer(self):
        if self.timer and not self.timer.done():
            self.timer.cancel()
        self.timer = None

    # ---------- 暂缓起播的兜底 ----------
    def _cancel_deferred(self):
        t = self._deferred_task
        self._deferred_task = None
        if t is None or t.done():
            return
        # 兜底任务自己会调到 resume()，而 resume() 又回来调这里。
        # 不排除「当前任务」就等于让兜底把自己取消掉：cancel 之后紧随的
        # await _play_current 会在那一刻抛 CancelledError，推流做到一半断掉。
        try:
            cur = asyncio.current_task()
        except RuntimeError:
            cur = None
        if t is cur:
            return
        t.cancel()

    def _arm_deferred(self):
        """挂一个「等不到 resume 就自己推」的兜底任务

        设备端播报结束后应当回调 /api/resume，实测 1~2 秒就到；但设备侧
        收尾被插话打断、或整轮没走收尾时，这个回调永远不来。语音入口曾经
        单独写过一份兜底，固定指令 / 手机快捷指令走的是另一条路，没有那段
        代码，于是卡死没人管。这里直接在置 _deferred_start 的地方挂，
        所有入口一视同仁。
        """
        self._cancel_deferred()
        try:
            grace = float((self.cfg.music or {}).get("resume_grace") or 4)
        except (TypeError, ValueError):
            grace = 4.0
        self._deferred_task = asyncio.create_task(self._deferred_guard(grace))

    async def _deferred_guard(self, grace):
        try:
            sp = getattr(self, "speaker", None)
            # 先等这一轮真念完：播报还没结束就推流，歌会被 TTS 抢走通道
            while sp is not None and getattr(sp, "speaking_until", 0.0) > time.time():
                await asyncio.sleep(0.2)
            await asyncio.sleep(grace)
            if self._deferred_start is None:
                return
            # 已经在推了（起播时刻刚写）就别重复推，否则一首歌起两遍
            if self._play_start_at and time.time() - self._play_start_at < 3:
                return
            log.warning("兜底起播：播报结束 %.0f 秒仍未收到 resume，自己推"
                        "（待起播点 %ss）", grace, self._deferred_start)
            await self.resume("（兜底起播）")
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("兜底起播异常")

    async def wait_speech_idle(self, grace=4.0, since=None):
        """等到「播报念完 + grace 秒」才返回，给兜底起播用

        为什么要等：兜底原本从「拿到指令」开始数 4 秒，而应答本身常念到
        5 秒以上，于是歌在播报中途就推了上去（2026-11-29 17:13 实测，
        用户听到「还在说话，歌已经放了几秒」）。
        起点取「开始等的那一刻」与「上一句念完的时刻」里较晚的一个：
        没有播报时按前者算，不会因为很久以前说过一句话就立刻放行。
        """
        t0 = float(since or time.time())
        sp = getattr(self, "speaker", None)
        waited = False
        while sp is not None and getattr(sp, "speaking_until", 0.0) > time.time():
            waited = True
            await asyncio.sleep(0.2)
        now = time.time()
        # 刚等到播报念完：grace 从「念完这一刻」起算，不能从 t0 起算，
        # 否则 grace 全被播报吃掉，等于说完立刻推。
        base = now if waited else t0
        end = getattr(sp, "last_speech_end", 0.0) if sp is not None else 0.0
        # 上一句刚念完（还在 grace 窗口内）也算进起点；很久以前那句不算，
        # 否则每一轮都会因为历史时间戳而立刻放行。
        if end and 0 <= base - end <= float(grace):
            base = end
        left = base + float(grace) - time.time()
        if left > 0:
            await asyncio.sleep(left)

    async def pause_for_speech(self):
        """播报前暂停音乐：记住位置，播完由 resume_after_speech 续上

        注意：如果本来就是用户自己按的暂停（_paused 已为真），这里不要接管，
        否则播报结束后会把用户按下的暂停"恢复"成播放。
        """
        if not self.queue or not (0 <= self.cursor < len(self.queue)):
            return
        if self._paused:
            # 已经在暂停中（可能是上一轮播报留下的）：原样返回，**不要**清标记。
            # 清了标记，后面的 resume_after_speech 就不认得「这次暂停是我们干的」，
            # 会话散了音乐再也接不回来（2026-11-18 15:12 实测）。
            return
        # 先暂停再置标记：pause() 开头会主动清 _speech_paused（那是给
        # 「用户要求暂停」用的，见那段注释），顺序反了标记立刻被清掉，
        # 播完 music 就再也接不回来。
        # preserve_deferred=True：这一轮若刚点了一首还没推流（暂缓起播），
        # 这次暂停只是给播报让路，待放点必须留着 —— 播完要按它从 0s 起播。
        await self.pause("播报", verify=False, preserve_deferred=True)
        self._speech_paused = True

    async def start_deferred(self):
        """Start a speech-deferred queue once without stealing a fresh TTS.

        The normal resume path requires ``_speech_paused``; online playback can
        finish its search while speech is not paused at all.  Handle only the
        deferred queue here and leave an already playing track untouched.
        """
        if self._deferred_start is None:
            return {"ok": False, "skipped": True, "reason": "not deferred"}
        return await self.resume("（在线点歌已完成）")

    async def resume_after_speech(self, force=False):
        """播报结束后恢复音乐（小爱不支持 seek，从头播当前曲）

        只恢复"为播报而暂停"的那次；用户手动暂停的不动 —— 判定依据就是
        _speech_paused 这个标记，它只在 pause_for_speech 真的暂停过**在播**
        队列时才置上，所以「用户自己按的暂停」和「队列本来就停着」都不会
        被这里接回去。

        有线输入模式默认不接回（那条播放路径抢的正是 AUX，见 set_aux）。
        但这条限制只该管「外部把设备抢走之后别再抢回来」那一类收尾；
        用户自己点歌 / 下指令之后的收尾播报必须接回，否则播报一说完歌就
        永远停在原地（2026-11-18 18:27 实测：点汪苏泷，说完「给你放了 20 首」
        就再没响）。所以给主动轮次留 force：绕开 AUX 那一层，其余不变。
        """
        if not self._speech_paused:
            return
        self._speech_paused = False
        if self.aux and not force:
            log.info("有线输入模式：播报结束不接回音乐")
            return
        await self.resume("（播报结束）")

    async def resume_if_we_paused(self):
        """只有「这次暂停是我们为播报按的」才恢复。

        设备端 listen.sh 每轮收尾都会无条件打 /api/resume，而 resume() 本身
        在 _paused=True 时会直接起播 —— 用户刚说「暂停播放」，就被这一下
        撤销了（2026-11-25 17:13 实测：回了「好」，歌还在响）。
        收尾链路一律走这里，别直接调 resume()。
        """
        # 两种情况都必须放行：
        #   ① _speech_paused：播报临时按停的在播队列，播完接回来；
        #   ② _deferred_start：这一轮点了新歌、因「播报中」被暂缓起播。
        # 只判 ① 会把 ② 一起挡掉 —— 新点的歌永远不出声，设备端只看到
        # 「控制台未处理，交本机模型」（2026-11-25 17:18 实测回归）。
        # 而「用户主动暂停」两样都不置位：user pause 走 pause()，
        # 那里会把 _speech_paused 和 _deferred_start 都清掉，所以仍然被正确拦住。
        if self._deferred_start is not None:
            return await self.resume("（播报结束）")
        if not self._speech_paused:
            # ok 必须为 False：设备端 listen.sh 的 resume_music 只要看到
            # "ok": true 就记「接回播放（本轮按停）」，明明什么都没做也在
            # 日志里报成功（2026-11-25 17:27 实测）。这里如实说「没接」。
            return {"ok": False, "skipped": True,
                    "reason": "not speech-paused",
                    "error": "本轮没有为播报暂停过，不需要接回"}
        return await self.resume_after_speech(force=True)

    # ---------- 看门狗 ----------
    def hold(self, seconds=120):
        """指令处理期间先别让看门狗插手

        处理一条指令要十几秒（模型要跑几轮），这期间外部打断会让看门狗
        把上一首拉回来，正好和新播放打架——日志里「自动恢复第 N 首」就是它。
        """
        self._hold_until = time.time() + float(seconds)

    def release(self):
        self._hold_until = 0.0

    async def start_watchdog(self, interval=6, grace=9):
        """外部打断（整点报时、小爱别的应答）会导致流被冲掉，这里负责接上

        interval 是轮询间隔，grace 是「刚推流多久内不检查」——太短会在起播缓冲时误判。
        接上时按设备报的播放位置续播，接不上就从头。
        有线输入模式（self.aux）下整段跳过：这时设备该留给电脑走音频线。

        注意它只负责「被打断后接回」，不负责正常切歌：正常切歌由计时器按
        「时长 + tail_grace()」到点执行。这里频率调高（2 秒）只会让设备缓冲期
        的瞬时 status=0 被当成打断，进而反复续播、跳段（2026-11-20 实测踩到）。
        """
        while True:
            await asyncio.sleep(interval)
            try:
                # 跟播的那几台不跑看门狗：它们一「被打断」就在这里自己 next，
                # 而那台可能只是被拔了电，结果是整组跟着它乱切歌
                if self.group_follow:
                    continue
                if not self.queue or self.cursor < 0 or self._paused:
                    continue
                # 语音轮次里「已点歌但等播报结束再推」：这时 status 是 playing，
                # 设备却还没收到推流，看门狗会当成外部打断抢着续播，反而
                # 把刚排好的起播点冲掉。等 resume 真正推完再看。
                if self._deferred_start is not None:
                    # 兜底任务掉链子时的第二道保险：暂缓超过 45 秒还没推流，
                    # 说明既没等到 resume、兜底也没跑起来，看门狗直接接管，
                    # 别再整轮跳过（2026-12-01 18:00 就是被这一行跳死的）。
                    _at = getattr(self, "_deferred_at", 0.0)
                    if not _at or time.time() - _at < 45:
                        continue
                    log.warning("看门狗：暂缓起播已挂 %.0f 秒仍没推流，接管起播",
                                time.time() - _at)
                    await self.resume("（看门狗接管暂缓）")
                    continue
                if self.aux:
                    # 有线输入模式：设备被外部打断就让它保持安静，不抢回网络播放。
                    # 这里续播一次，设备就离开 AUX 一次，用户还得拔插音频线。
                    continue
                if time.time() < getattr(self, "_hold_until", 0):
                    continue
                if time.time() - self._last_push < grace:
                    continue
                playing = await self.speaker.is_playing()
                if playing is False:
                    pos = await self._resume_offset()
                    if pos is None:
                        log.warning("第 %d 首已播完，直接下一首", self.cursor + 1)
                        await self.next(auto=True)
                    else:
                        # 同一首连续多次「被打断」多半不是真被打断，而是这条
                        # 流设备根本拉不到（文件已删、上游一直 404）。没有上限
                        # 时这里会无限重推：2026-12-01 19:18「飞机场」每 25 秒
                        # 一轮，界面上进度条还在走，实际没有任何声音。
                        cur = self.queue[self.cursor] if self.queue else None
                        key = str(getattr(cur, "tid", "") or self.cursor)
                        if key != self._wd_key:
                            self._wd_key, self._wd_strikes = key, 1
                        else:
                            self._wd_strikes += 1
                        if self._wd_strikes > 5:
                            n = self._wd_strikes
                            self._wd_key, self._wd_strikes = "", 0
                            log.warning("看门狗：同一首连续 %d 次续播都起不来，"
                                        "停止重推（设备拉不到这条流）", n)
                            await self.stop("这首歌一直播不起来，文件可能已不在")
                            continue
                        log.warning("播放被外部打断，第 %d 首从 %ds 续播",
                                    self.cursor + 1, pos)
                        await self._play_current(start=pos, why="看门狗续播")
                else:
                    # 正常在放就清计数，否则「被打断-接上-再打断」几次之后
                    # 会被上面那条上限误判成播不出来
                    self._wd_key, self._wd_strikes = "", 0
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("看门狗异常")
