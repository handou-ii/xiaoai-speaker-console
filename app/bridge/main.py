"""小爱 ↔ 本地曲库 ↔ OpenClaw 语音桥 + WebUI

处理顺序：自定义指令 → 内置指令（本地）→ OpenClaw（只处理 NAS 类问题）。
播放不依赖 OpenClaw，它只是"可选的大脑"。

用法：
    python main.py --config config.json            # 正常监听 + WebUI
    python main.py --config config.json --devices  # 打印设备列表，用于填配置
    python main.py --config config.json --simulate "让小龙虾看一下NAS状态"
"""
import argparse
import asyncio
import contextvars
import logging
import logging.handlers
import os
import pathlib
import re
import time

from aiohttp import web

from bridge.agent import Agent
from bridge.auth import Auth
from bridge.chatlog import ChatLog
from bridge.config import Config
from bridge.history import History
from bridge.listener import ConversationListener
from bridge.llm import Llm
from bridge.memory import Memory
from bridge.tagging import Tagger
from bridge.mi_login import MiLogin
from bridge.music import MusicLibrary
from bridge.group import GroupManager
from bridge.player import Player
from bridge.router import Router
from bridge.rules import WakeMatcher, normalize, strip_device_wake
from bridge.scenes import Scenes
from bridge.playlog import PlayLog
from bridge.stats import Stats
from bridge.schedule import Scheduler, Schedules
from bridge.session import Session, CHAT_SYSTEM, clip_reply, MAX_REPLY_TOKENS
from bridge.speaker import Speaker
from bridge.waker import Waker
from bridge import webui

log = logging.getLogger("main")

BASE_DIR = pathlib.Path(__file__).resolve().parent


def setup_logging(verbose=False, log_file=None):
    level = logging.DEBUG if verbose else logging.INFO
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)-9s %(message)s", "%H:%M:%S")
    root = logging.getLogger()
    root.setLevel(level)
    for h in list(root.handlers):
        root.removeHandler(h)

    stream = logging.StreamHandler()
    stream.setFormatter(fmt)
    root.addHandler(stream)

    if log_file:
        os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)

    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    # miservice 会把每一次 ubus 请求都打成 INFO，看门狗轮询会刷满日志
    logging.getLogger("miservice").setLevel(logging.WARNING)
    # 登录失败时 miservice 会打一条 ERROR + 10 行 traceback。我们自己已经记了
    # 失败次数和冷却，这里只留 CRITICAL，避免再被刷屏（2026-10-29 曾刷 3 万条）。
    logging.getLogger("miservice.miaccount").setLevel(logging.CRITICAL)


# 「当前正在处理哪台设备」必须是**每个请求各一份**。
# 以前用 self._cur 全局变量，页面刷新时并发几个请求（state/queue/history），
# A 设成 LX01、B 不带 dev 就读到 LX01，A 一恢复 B 又看到空 —— 表现就是
# 界面上「正在播放」跳来跳去、和实际不一致（2026-11-22 19:00 实测：
# 不带 dev 的 /api/state 返回了 LX01 的「星座书上」，而 L06A 正在放别的）。
_CUR_CTX = contextvars.ContextVar("xc_cur", default=None)
_CUR_DID_CTX = contextvars.ContextVar("xc_cur_did", default="")

# 去重时丢掉的字符：标点、空格、全角空格。只留汉字字母数字。
_CMD_DROP = str.maketrans("", "", "，。！？、；：,.!?;: 　\"'“”‘’()（）[]【】…~～-—_")


# B 方案开关（2026-11-30）：True = 会话内不再发 5-5 唤醒，只保持压制。
# 13:14 实测：5-5 只让它应一声、并自写一条「小爱同学」记录（唤醒后
# 143~241ms 就到），真实聆听窗口不存在 —— 用户说的话既不进云端 ASR、也不写
# 对话记录。而且每发一次都会重置它自己的多轮状态，连续对话退化成「每轮等它
# 主动问一次」。改成 True 后设备保持原生对话流程，我们只压制、只答话。
# 要恢复老行为把它改回 False。
WAKE_NATIVE = False


class Bridge:
    def __init__(self, cfg):
        self.cfg = cfg
        self.auth = None
        # speaker / player / session / waker / listener 都是 property，
        # 指向「当前设备」的那一套，不能在这里赋值（property 没有 setter）
        self.agent = None
        self.llm = None
        self.library = None
        self.tagger = None
        self.router = None
        self.mi_login = None
        self.memory = None
        self.chatlog = None
        self.history = History()
        self.scenes = Scenes(cfg)
        # 播放清单（用户能翻能点的「最近播放」）与定时任务表。
        # 两者都在这里建、不在 start 里建：WebUI 的只读接口可能在 start 之前
        # 就被请求到（应用刚起来时页面会立刻拉一次），那时也得能返回空列表。
        self.playlog = PlayLog(cfg)
        self.stats = Stats(cfg)
        self.schedules = Schedules(cfg)
        self.scheduler = None
        self.matcher = WakeMatcher(cfg)
        # 每台设备一套 speaker / player / session / waker / listener，互不干扰。
        # 不能共用：speaker 里攥着 hold 循环、音量快照、_audio_gen 代次，
        # 两台共用一个实例会互相掐断（LX01 问话、LX06 开口）。
        self._default_session = Session(cfg)
        self._ctxs = {}            # device_id -> {"speaker", "player", "session", "waker", "listener"}
        # 音响组：多台一起播时由它统一切歌与控制（组配置落 conf/groups.json）。
        # 在 __init__ 建而不是 start 里建：页面可能在 start 之前就来拉组列表。
        self.groups = GroupManager(self)
        self._cur = None           # 当前正在处理哪台设备，handle 期间有效
        self._busy = False
        self._left_paused = False   # 聊天播报把音乐留在暂停上，会话结束要接回
        self._pending = {}         # device_id -> 处理期间来的最新一条（会话里只留最后一句）
        # 去重：设备端 cloud_listen.sh 在「识别刚完成」就推 /api/speech/in，
        # 控制台 listener 又会从云端记录里读到同一句。两边都处理就会播两遍
        # （2026-11-22 19:59 实测「大笨蛋在干嘛」「你好」叠在一起）。
        #
        # 2026-11-28 修：原来记的是**原文**、而且只在那条链路处理完之后才记，
        # 于是「让大聪明暂停播放」（listener）和「暂停播放」（设备端已剥唤醒词）
        # 永远比不相等，两条还同时起跑、谁都还没登记 —— 双双执行，用户听到两声、
        # 音乐被暂停两次。现在改成「归一化键 + 进路由前占位」，见 claim_cmd。
        self._recent_cmds = {}     # 归一化正文 -> 占位时间
        # 跟听窗口：刚喊过名字之后的一小段时间里，接着说不用再喊。
        # device_id -> 截止时间戳。按设备分开，别让一台喊醒后另一台跟着走。
        self._follow_until = {}
        # 没叫名字被跳过的句子：归一化键 -> 时间戳。同一条 30 秒内又说一遍，
        # 说明人确实在叫它，才回一句提示（每句都提示会变成骚扰）。
        self._skip_seen = {}

    # ---------- 跟听窗口 ----------
    def _follow_sec(self):
        """跟听窗口有多长（秒）。listen.followup_sec，配 0 就是不启用"""
        try:
            return max(0.0, float((self.cfg.listen or {}).get("followup_sec", 8)))
        except (TypeError, ValueError):
            return 8.0

    def _in_follow(self):
        """现在是不是还在「刚喊过名字」的跟听窗口内（按设备各算各的）

        设备只在小爱被唤醒后那几秒里把声音送到云端，窗口跟着喊名字的时刻走，
        而不是跟着我们处理完的时刻走 —— 处理慢（模型十几秒）时窗口早过了，
        那一轮 _busy 队列里排着的句子仍按下面 _busy 分支处理，不丢。
        """
        did = self._cur_did or ""
        return time.time() < float(self._follow_until.get(did, 0.0))

    def _note_follow(self, hit):
        """这一轮之后留一小段跟听窗口：接着说的话不必再喊名字"""
        sec = self._follow_sec()
        if not hit or sec <= 0:
            return
        if self.session.active:
            # 会话里本来就不用喊名字，再留窗口只会让退出会话后还继续收话
            return
        self._follow_until[self._cur_did or ""] = time.time() + sec

    async def _repeat_hint(self, text, window=30.0):
        """同一句没叫名字的话在 30 秒内又说一遍：回一句「先喊我一声」

        只在第二遍提示：第一遍就提示等于把所有没喊名字的闲聊都回一句，很吵；
        重复说才说明人确实在叫它。listen.repeat_hint = false 可关掉。
        正在放歌时不提示 —— 为一句提示把歌打断，代价比「没回应」更大。
        """
        if not bool((self.cfg.listen or {}).get("repeat_hint", True)):
            return
        key = self._cmd_key(text)
        if not key:
            return
        now = time.time()
        prev = float(self._skip_seen.get(key, 0.0))
        self._skip_seen[key] = now
        for k in [k for k, v in self._skip_seen.items() if now - v > 120]:
            self._skip_seen.pop(k, None)
        if now - prev > window:
            return
        self._skip_seen.pop(key, None)          # 提示过就重新计数，别连着念
        try:
            if self.player and self.player.status().get("playing"):
                return
        except Exception:
            pass
        self.speaker.start_hold()
        try:
            await asyncio.sleep(0.3)
            await self._speak("要我做的话，先喊我一声", resume=True)
        except Exception:
            log.exception("未命中提示播报失败")
        finally:
            try:
                await self.speaker.release_hold()
            except Exception:
                pass

    # ---------- 按设备取组件 ----------
    def _cmd_key(self, text):
        """去重键：先剥掉自定义唤醒词，再归一化去标点。

        自定义唤醒词（「大聪明」「小笨蛋」）不在 rules.strip_device_wake 里
        —— 那里只认「小爱同学」，其余靠 WakeMatcher 的正则。所以这里按
        matcher 的名单手工剥一次：唤醒词可能带「让/叫/帮我」前缀，允许它
        出现在前 6 个字内，切掉到词尾为止。
        """
        body = str(text or "").strip()
        if not body:
            return ""
        names = list(getattr(getattr(self, "matcher", None), "names", None) or [])
        for n in sorted(names, key=len, reverse=True):
            i = body.find(n)
            if 0 <= i <= 6:
                body = body[i + len(n):]
                break
        body = strip_device_wake(normalize(body)) or normalize(body)
        return body.translate(_CMD_DROP)

    def claim_cmd(self, text, window=8.0, source=""):
        """原子地「查重 + 占位」：同一句话只让一条链路处理。

        去掉唤醒词、标点、空格再比，两条链路送来的同一句就能对上。
        进路由之前就占位，抢不到的那条静默跳过（不播报、不回应），
        避免「同一句执行两遍」。

        为什么要带 source：重复有两种，处理方式相反 ——
          * **不同来源**：设备端推送与云端记录送来的是同一句，必须丢，
            否则播两遍、动作做两遍（2026-11-22 19:59 实测三路声音叠在一起）；
          * **同一来源且没喊唤醒词**：用户把同一句又说了一遍，要放行，
            后面才有机会回一句「先喊我一声」。以前一律丢，于是重复说
            还是没反应（2026-11-29 复盘发现的第二层静默）。
        带唤醒词的同一来源重复仍然丢：那多半是设备端重复推送，不是人想再做一遍。
        窗口不能靠缩短来区分这两件事 —— 8 秒是给慢轮次留的（云端记录常常
        在我们答完之后才出现）。
        """
        key = self._cmd_key(text)
        if not key:
            return True
        now = time.time()
        rec = self._recent_cmds.get(key)
        if rec:
            ts, src = rec if isinstance(rec, tuple) else (rec, "")
            if now - ts < window:
                if source and src and source != src:
                    return False
                if self._has_wake(text):
                    return False
                self._recent_cmds[key] = (now, source or src)
                return True
        self._recent_cmds[key] = (now, source)
        for k, v in list(self._recent_cmds.items()):
            ts = v[0] if isinstance(v, tuple) else v
            if now - ts > 30:
                self._recent_cmds.pop(k, None)
        return True

    def _has_wake(self, text):
        """这句里有没有唤醒词（只判真假，不关心是哪个名字）"""
        try:
            return bool(self.matcher.match(text)[0])
        except Exception:
            return False

    def note_cmd(self, text, source=""):
        """记下刚处理过的指令（处理完再盖一次时间戳，把窗口从「开始」顺延到「结束」）。"""
        key = self._cmd_key(text)
        if not key:
            return
        now = time.time()
        self._recent_cmds[key] = (now, source)
        for k, v in list(self._recent_cmds.items()):
            ts = v[0] if isinstance(v, tuple) else v
            if now - ts > 30:
                self._recent_cmds.pop(k, None)

    def is_dup_cmd(self, text, window=8.0):
        """这条指令是不是另一条链路（设备端 cloud_listen）刚处理过"""
        key = self._cmd_key(text)
        if not key:
            return False
        rec = self._recent_cmds.get(key)
        if not rec:
            return False
        ts = rec[0] if isinstance(rec, tuple) else rec
        return time.time() - ts < window

    @property
    def _cur(self):
        return _CUR_CTX.get()

    @_cur.setter
    def _cur(self, v):
        _CUR_CTX.set(v)

    @property
    def _cur_did(self):
        return _CUR_DID_CTX.get()

    @_cur_did.setter
    def _cur_did(self, v):
        _CUR_DID_CTX.set(v)

    def _ctx(self):
        """当前设备的上下文；不在 handle 里就退回默认（第一台）"""
        if self._cur is not None:
            return self._cur
        did = str(self.cfg.device.get("device_id") or "")
        return self._ctxs.get(did) or (next(iter(self._ctxs.values())) if self._ctxs else None)

    @property
    def session(self):
        c = self._ctx()
        return c["session"] if c else self._default_session

    @property
    def speaker(self):
        c = self._ctx()
        return c["speaker"] if c else None

    @property
    def player(self):
        c = self._ctx()
        return c["player"] if c else None

    @property
    def waker(self):
        c = self._ctx()
        return c["waker"] if c else None

    @property
    def listener(self):
        c = self._ctx()
        return c["listener"] if c else None

    def _device_list(self):
        """要接的设备列表。配了 devices 就用它，否则退回单设备配置"""
        devs = self.cfg.device.get("devices")
        if isinstance(devs, list) and devs:
            out = [d for d in devs if isinstance(d, dict) and d.get("device_id")]
            if out:
                return out
        return [self.cfg.device]

    async def start(self):
        self.auth = await Auth(self.cfg).start()
        self.agent = Agent(self.auth, self.cfg)
        self.llm = Llm(self.cfg)
        self.library = MusicLibrary(self.cfg)
        self.tagger = Tagger(self.cfg, self.library, self.llm)
        # 播放历史与偏好：数据落 conf/memory.db（@appdata，升级不丢）。
        self.memory = Memory(self.cfg)
        # 控制台模型的对话记录：落盘，退出会话不清空、重启也还在。
        self.chatlog = ChatLog(self.cfg)
        # 听歌统计：这一版才开始记，首次启用把「最近播放」导进来当基线，
        # 否则统计页对老用户是一片空白（只导一次：事件流非空就跳过）。
        try:
            self.stats.seed_from(self.playlog.items(200))
        except Exception:
            log.exception("听歌统计基线导入失败，继续启动")
        self.router = Router(self)
        self.mi_login = MiLogin(self.cfg)

        for dev in self._device_list():
            did = str(dev.get("device_id") or "")
            name = dev.get("name") or did
            sp = Speaker(self.auth, self.cfg)
            sp.device_id = did          # 每台绑自己的，别用全局配置
            # 播报前把长回答压成一句口播。agent 侧 system 有 4.7 万字符、
            # 会话堆了 300 多条历史，「不超过60字」会被长回复的示范盖过，
            # 所以在播报口兜一道，不依赖 agent 听不听话。
            sp.shrinker = self.agent.shrink
            pl = Player(sp, self.library, self.cfg)
            pl.memory = self.memory
            pl.playlog = self.playlog
            pl.stats = self.stats
            se = Session(self.cfg)
            se.log = self.chatlog
            wk = Waker(self.auth, self.cfg, dev)
            ls = ConversationListener(self.auth, self.cfg, dev)
            # 会话期间把轮询收紧（0.3s → 0.12s）。注意绑定这台设备自己的
            # session：绑成共享的会让一台进会话把另一台也带快。
            ls.fast_when = (lambda s=se: bool(getattr(s, "active", False)))
            self._ctxs[did] = {
                "speaker": sp, "player": pl, "session": se,
                "waker": wk, "listener": ls,
                "name": name, "hardware": dev.get("hardware") or "",
                # 跨设备点播时认的别名（「迷你音箱」「mini」这种）
                "aliases": dev.get("aliases") or [],
            }

        if not self._ctxs:
            raise RuntimeError("没有可用设备：device.device_id 和 device.devices 都是空的")
        log.info("已装载 %d 台设备：%s", len(self._ctxs),
                 "、".join(c["name"] for c in self._ctxs.values()))
        # 定时器放最后起：它要用的 speaker / player / scenes / playlog 前面都注入完了。
        # 第一跳会等 5 秒，避开启动时的登录与曲库扫描。
        self.scheduler = Scheduler(self)
        self.scheduler.start()
        return self

    async def scan_library(self, force=False):
        n = await asyncio.to_thread(self.library.scan, force)
        if force:
            log.info("曲库已重建：%d 首", n)
        return n

    async def _library_watch(self):
        """曲库目录巡检：发现新文件就重建索引

        为什么需要它：`scan()` 的实现是「内存里已有曲目就直接返回」，
        只有 force=True 才真的重扫。也就是说服务跑着的时候，往音乐目录
        里新放歌永远不会自己出现，只能手动点「重建曲库索引」或重启。
        这里按固定间隔比一次目录指纹（文件数 + 最近修改时间），变了才扫，
        没变几乎不花时间。
        """
        m = self.cfg.music or {}
        interval = float(m.get("watch_interval") or 300)
        if interval <= 0:
            return
        last = None
        while True:
            try:
                snap = await asyncio.to_thread(self.library.snapshot)
                if last is not None and snap != last:
                    log.info("曲库目录有变化（%s → %s），重建索引", last, snap)
                    n = await asyncio.to_thread(self.library.scan, True)
                    log.info("曲库已重建：%d 首", n)
                    snap = await asyncio.to_thread(self.library.snapshot)
                last = snap
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                return
            except Exception as e:
                log.warning("曲库巡检失败：%s", e)
                await asyncio.sleep(interval)

    async def show_devices(self):
        devices = await self.auth.device_list() or []
        print(f"\n共 {len(devices)} 台设备：\n")
        for d in devices:
            print(
                f"  name={d.get('name','')!r:24} "
                f"hardware={d.get('hardware',''):10} "
                f"deviceID={d.get('deviceID','')}"
            )
        print("\n把目标设备的 hardware / deviceID 填进 config.json 的 device 节点。\n")

    async def _warmup(self):
        """预热 agent 会话。OpenClaw 没启用就直接跳过——它不影响播放。"""
        if not self.agent.enabled:
            log.info("OpenClaw 未启用，跳过预热（本地播放不受影响）")
            return
        try:
            r = await self.agent.chat("hi")
            log.info("agent 预热完成：%s", (r or "")[:40])
        except Exception as e:
            log.warning("agent 预热失败：%s", e)

    async def _speak(self, text, resume=True, query="", force=True):
        """播报一句。resume=True 时播完把音乐接回去（小爱不支持 seek，只能从头重来）

        force 只对 resume=True 有意义：绕开「有线输入模式下不接回」那道闸。
        默认 True —— 这条出口绝大多数是用户点了歌 / 下了指令之后的收尾播报，
        播完必须把歌接上；进出会话那两句走 _speak_held，显式传 False。
        """
        if not text:
            return
        await self.player.pause_for_speech()
        # 自己的声音马上要出来了，先让压制让路。压制现在会一直持续到
        # _hold_mute 或 8 秒，而 _hold_mute 原本要等「检测到自己在播」才置真，
        # 中间这 0.2 秒足够把刚推上去的 TTS 掐掉（2026-11-21 22:15 双声重叠）。
        _sp = self.speaker
        _sp._hold_mute = True
        try:
            await self.speaker.say(text, query=query)
        finally:
            try:
                _sp._hold_mute = False
            except Exception:
                pass
            if resume:
                await self.player.resume_after_speech(force=force)

    async def _speak_held(self, text, resume=True):
        """进入/退会这两句的播报：按 session.hold 决定要不要先压住小爱。

        resume=False 用在「进入会话」那一句：播完不能把音乐接回来，否则
        用户刚说「跟我聊天」，音乐就自己接着响了 —— 会话本来要把麦克风
        敞开，音乐一起来又听不清（2026-11-22 18:51 实测「进入会话后
        断桥残雪从 27s 续播」）。退出会话那一句仍然接回，那是合理的。

        这两轮走的是「说完就 return」的短路，进不到 handle() 后面那段
        try/finally，所以压制和收手都在这里自己成对处理 —— 否则开了 hold
        就会出现「压住了没人放」。hold 默认关闭（会话内不压小爱）。
        """
        hold = bool(getattr(self.session, "hold", False))
        if hold:
            self.speaker.start_hold()
            # 先等原生停下来再开口。否则我们的应答语刚发出去，原生那句
            # 「大聪明忙着解谜题呢」紧跟着覆盖上来（2026-11-22 19:55 实测：
            # 应答语 len=8 已发出，但用户只听到原生那句）。
            for _ in range(12):
                try:
                    if not await self.speaker.is_playing():
                        break
                except Exception:
                    break
                await asyncio.sleep(0.2)
        try:
            # force=False：进出会话这两句不绕 AUX 那道闸。会话散了本来就是
            # 要把设备让给有线输入（用户可能正在用电脑），接回来等于抢 AUX。
            await self._speak(text, resume=resume, force=False)
            if hold:
                # 念完再守两秒：原生回答可能晚到（云端生成完才下发），
                # 早收手就会在末尾补一句。
                await asyncio.sleep(2.0)
        finally:
            if hold:
                await self.speaker.release_hold()

    async def _wake_and_hold(self):
        """重新把麦克风打开，同时立刻按住小爱。

        为什么要在唤醒的同一刻就压：压制原先只在本轮读到对话记录之后才开始，
        而那条记录是小爱把回答**生成完之后**才写入云端的（listener 模块头注释
        里写了这一点）。等我们 0.3 秒轮询看到，它往往已经开口 —— 用户听到的
        「小爱也会生成原生回答播报」就是这半拍（2026-11-15 21:03 反馈）。
        改成唤醒即按，窗口从「它已经出声」提前到「它还没出声」。
        """
        # 记下这次唤醒的时刻：补唤醒要按「距上次唤醒多久」算，不能按会话空闲算。
        # 按 idle 算会在唤醒后 2 秒就补第二次（2026-11-29 21:31 实测：
        # 21:31:08 唤醒，21:31:10 就补，用户连听两声「我在」）。
        # 会话已经散了就不再开麦：openclaw 单次路由在答题前就收掉会话，
        # 而「进入会话」那次唤醒可能还排在队列里（2026-11-30 16:11:18
        # 就在 openclaw 答题途中又发了一次 5-5）。
        if (getattr(self.session, "enabled", False)
                and not getattr(self.session, "active", False)):
            log.info("会话已结束，跳过唤醒")
            return
        _now = time.monotonic()
        _prev = getattr(self, "_wake_at", 0.0) or 0.0
        # 1.5 秒内重复唤醒要挡掉：main 收尾和 /api/say 收尾会同时叫一次，
        # 两发 5-5 连着落地，用户听到「叮」「叮」两声，第二发还会把第一次
        # 打开的麦克风打断（2026-11-30 14:17:48 实测两条唤醒相差 0 秒）。
        if _prev and (_now - _prev) < 1.5:
            log.info("刚唤醒过（%.1fs 前），跳过重复唤醒", _now - _prev)
            return
        self._wake_at = _now
        if not self.waker:
            return
        if WAKE_NATIVE:
            if getattr(self.session, "hold", True):
                self.speaker.start_hold()
            return
        # 先叫、后按（2026-11-30 改回）：压制先发的话，pause 会在 5-5 握手期间
        # 就到设备上把它按停，唤醒窗口根本建不起来 —— 13:14 那轮 5-5 之后零识别
        # 就是这个。代价是唤醒应答「我在」的开头会漏出来（wake 往返 90~400ms），
        # 比听不到人说话强。
        # 唤醒指令必须有超时：miot_request 卡住过一次 24 秒，导致下面的
        # release_hold 一直没执行，压制跟着跑了 24 秒、把整段会话都压住了
        # （2026-11-22 19:50 实测「压制结束：23.9s 内落地 49 次 stop」）。
        try:
            await asyncio.wait_for(self.waker.wake(), timeout=3.0)
        except asyncio.TimeoutError:
            log.warning("唤醒指令 3 秒没返回，继续往下走")
        except Exception:
            log.exception("唤醒失败")
        # 静默唤醒（5-5 的 in 第二参 = 1）：小爱只「叮」一声，不念应答语。
        # 唤醒后立刻起一个**稀疏**压制（1.5 秒一次 stop）：小爱生成原生回答
        # 比云端识别结果早几百毫秒，等收到识别再压就漏掉头一句。稀疏模式
        # 不会掐麦（实测 16~31 次 stop 期间用户说话照样被识别），也不占带宽。
        if getattr(self.session, "hold", True):
            self.speaker.start_hold(sparse_only=True)

    async def _session_watch(self):
        """会话看门狗：安静就主动问一句把话头递回去，问够次数还没人应才退出。

        三条边界，都是踩过坑定下来的：

        1. **不按时间偷偷续唤醒**。上一版安静满 8 秒就发一次 5-5，小爱每次被叫
           都会应一声（云端同时写一条「小爱同学」记录），于是用户只说了一句，
           它自己每 8 秒醒一次、一路叫到 90 秒超时 —— 2026-11-17 20:32 实测
           11 次，听感就是「陷入循环」。这里每次唤醒都配一句人话，用户听到的
           是「它问我」，不是「它自己在响」。
        2. **最多问 proactive_max 次**。问完还没人应就按 idle_sec 退出，
           不无限追问（人可能已经走了）。
        3. **正在放歌/暂停时不插话**。主动问要经过 TTS 推流，会把音乐切断。

        用户只要开口，`session.turns` 就会变，计数在下一拍清零，下次照样能问。
        """
        self._nudges = 0
        self._nudge_turns = -1
        self._proactive_why = ""      # 上一次「该问却没问」的原因，去重刷屏用
        # 补唤醒：5-5 唤醒后设备的聆听窗口很短，人一犹豫窗口就关了。
        # 每段安静最多补一次，用户真开口（turns 变化）后才重置。
        self._wake_retries = 0
        _sess = self.cfg.get("session", default={}) or {}
        try:
            retry_sec = float(_sess.get("wake_retry_sec") or 6.0)
        except (TypeError, ValueError):
            retry_sec = 6.0

        def _media_busy():
            # 「播报暂停」留下的 paused 不算在放歌：那一刻音乐是静的，主动问
            # 一句不会切断任何声音。以前把它算进去，于是会话里聊完一轮之后
            # proactive 永远认定"在放歌"，一次都不问，会话静悄悄超时退出
            # —— 2026-11-18 14:30:22 日志「主动问过 0 次」就是这么来的。
            if (getattr(self.player, "_speech_paused", False)
                    or getattr(self, "_left_paused", False)):
                return False
            st = self.player.status()
            if st.get("playing"):
                return True
            # 会话内不看 paused：压制首发就是 pause，会把媒体按成 paused=True，
            # 而 _speech_paused 只在 pause_for_speech() 里置位 —— 两个标记都对不上，
            # 于是每一拍都判成「在放歌」，主动追问永远是 0 次
            # （2026-11-30 12:37 实测「其间主动问过 0 次」）。人已经把歌暂停了，
            # 这一拍问一句不切断任何声音，该问就问。
            if getattr(self.session, "active", False):
                return False
            return bool(st.get("paused"))

        while True:
            try:
                await asyncio.sleep(1.0)
                s = self.session
                if not (s.enabled and s.active):
                    self._nudges = 0
                    self._nudge_turns = -1
                    continue
                # 真说了一轮 → 主动搭话的次数重新记
                if s.turns != self._nudge_turns:
                    self._nudge_turns = s.turns
                    self._nudges = 0
                    self._wake_retries = 0
                idle = s.idle_for()
                if idle > s.idle_sec:
                    s.exit("超时")
                    log.info("会话模式超时退出（%.0f 秒没说话，其间主动问过 %d 次）",
                             idle, self._nudges)
                    self._nudges = 0
                    self._nudge_turns = -1
                    self._wake_retries = 0
                    await self.speaker.release_hold()
                    # 会话散了就把为播报停下的音乐接回来：聊天轮次故意不接
                    # （接回来等于关上麦克风），但没人聊了还挂着「暂停」，
                    # 音乐就永远停在那儿（2026-11-18 14:30 实测停在 27 秒）。
                    await self._release_music()
                    continue
                # 补唤醒（2026-11-29 新增）：设备被 5-5 唤醒后只在一小段窗口里
                # 听，用户想一下再开口就错过了，那句话不上云、没有对话记录，
                # 听感是「它一直反问、我说什么都没反应」。这里在安静到
                # wake_retry_sec 时只补一次唤醒：不推 TTS、不计入主动问的次数，
                # 也**不刷新空闲计时** —— 刷新了会话永远退不出去。
                if (not WAKE_NATIVE and s.active and not self._busy
                        and self._nudges == 0
                        and self._wake_retries < 1 and idle >= retry_sec
                        and time.monotonic() - getattr(self, "_wake_at", 0.0) >= retry_sec):
                    self._wake_retries += 1
                    log.info("会话模式：安静 %.0f 秒没收到内容，补一次唤醒（%s）",
                             idle, "只补一次")
                    await self._wake_and_hold()
                    continue
                if (not s.proactive or self._busy or self._nudges >= s.proactive_max
                        or idle < s.proactive_sec):
                    continue
                # 走到这里说明「按配置该问了」。被挡下就问不了，把原因和四个
                # 状态值打一行（同一条原因只打一次，不刷屏）：11-29 那次
                # 「主动问过 0 次」就是因为看不出被哪一条挡的，只能猜。
                # next_prompt 会推进轮换下标，所以只在真要问的时候取一次。
                _blocked = "媒体在放（playing / paused）" if _media_busy() else ""
                line = "" if _blocked else s.next_prompt()
                if not _blocked and not line:
                    _blocked = "没有可问的话（proactive_lines 为空）"
                if _blocked:
                    if self._proactive_why != _blocked:
                        self._proactive_why = _blocked
                        _st = self.player.status() if self.player else {}
                        log.info("会话安静 %.0f 秒，主动追问被挡下：%s"
                                 "（playing=%s paused=%s speech_paused=%s left_paused=%s）",
                                 idle, _blocked, _st.get("playing"), _st.get("paused"),
                                 getattr(self.player, "_speech_paused", False),
                                 getattr(self, "_left_paused", False))
                    continue
                self._proactive_why = ""
                self._nudges += 1
                log.info("会话模式：安静 %.0f 秒，主动问一句（第 %d/%d 次）",
                         idle, self._nudges, s.proactive_max)
                await self._speak(line, resume=False)
                # 问完把聆听窗口续上：这句问话之后紧跟一次唤醒，
                # 用户听到的是「它问完就等着我说」。
                s.nudge()
                self._wake_retries = 0
                await self._wake_and_hold()
            except asyncio.CancelledError:
                return
            except Exception:
                log.exception("会话看门狗失败")
                await asyncio.sleep(5)

    async def handle(self, rec):
        """按 rec 里的 device_id 切到那台设备的上下文，再走原有处理逻辑

        不切的话 speaker/player/session 全指向同一台：LX01 问话、LX06 开口。
        没有 device_id（WebUI 手动触发）就沿用上一台，不报错。
        """
        did = str(rec.get("device_id") or "")
        prev, prev_did = self._cur, getattr(self, "_cur_did", "")
        ctx = self._ctxs.get(did)
        if ctx:
            self._cur = ctx
            self._cur_did = did
        try:
            return await self._handle(rec)
        finally:
            self._cur, self._cur_did = prev, prev_did

    async def _handle(self, rec):
        t0 = time.perf_counter()
        text = rec["query"]
        # 设备端 cloud_listen.sh 在识别完成时就把同一句推给 /api/speech/in，
        # listener 又会从云端记录里读到同一句。两条链路都处理就是播两遍、
        # 动作执行两遍。这里**先占位再处理**：抢到的这条继续，另一条静默跳过。
        # 比对键是剥掉唤醒词与标点后的正文（两条链路送来的形态不同）。
        if not self.claim_cmd(text, source="cloud"):
            log.info("跳过重复指令（另一条链路已在处理）：%s", (text or "")[:30])
            return
        # 这一轮结束后要不要继续按住小爱（会话内继续听 → True，见 finally）
        keep_hold = False

        # ---------- 会话模式：超时 / 退出 / 进入 ----------
        # 必须排在唤醒词判定之前：「进入对话」这句本身不带自定义唤醒名，
        # 而且它要先被喊醒才能说出口，落在这里正好是「唤醒之后的第一句」。
        #
        # 进/出会话的判定要先剥掉自定义唤醒词。session.body() 只剥「小爱同学」，
        # 「让机器人跟我对话」剩下整句匹配不上进入句式，于是先被当成普通指令
        # 交给模型寒暄一句 —— 2026-11-17 19:56 实测多花 7.4 秒，用户还多听
        # 一句「想听点什么」，会话也没进去。openclaw 触发词不剥，
        # 那是另一条线，交给 agent 处理。
        probe = text
        _ph, _pb = self.matcher.match(text)
        if _ph and _pb and getattr(self.matcher, "last_scope", None) != "openclaw":
            probe = _pb

        in_session = False
        if self.session.enabled:
            if self.session.active and self.session.expired():
                self.session.exit("超时")
                log.info("会话模式超时退出（%.0f 秒没说话）", self.session.idle_sec)
            if self.session.active and self.session.is_exit(probe):
                self.session.exit("用户退出")
                log.info("退出会话模式")
                # 先把手头这首接回来，再告别：聊天轮次用 resume=False 播报，
                # 会把音乐留在「播报暂停」上（2026-11-18 14:30 实测停在 27 秒）。
                # 放在 _speak_held 之前，是因为它内部会重置 _speech_paused，
                # 放后面就恢复不了。
                await self._release_music()
                await self._speak_held(self.session.exit_reply)
                return
            if not self.session.active and self.session.is_enter(probe):
                self.session.enter()
                log.info("进入会话模式（%s）", text)
                await self._speak_held(self.session.enter_reply, resume=False)
                # 说完立刻把耳朵打开，并马上按住小爱（见 _wake_and_hold 的说明）
                await self._wake_and_hold()
                return
            in_session = self.session.active

        # 场景先匹配一次（命中就等空闲后直接执行，见下面的 _run_scene）。
        # 必须排在唤醒词判定**之前**：不带唤醒词的口令（「我起床了」）本来会
        # 走到下面「未命中唤醒词 → return」那条路上直接丢掉，永远执行不到。
        # 会话进行中不认：那时人是在聊天，说「我起床了」多半是陈述句。
        _scene = None if in_session else self.scenes.match(text)

        if in_session:
            # 会话里等于已经叫过名字：整句都算指令
            hit = True
            bare_plan = None
            body = strip_device_wake(normalize(text))
            # 会话里用户仍可能带唤醒词（「让机器人播放樱花草」「让小龙虾放首歌」）。
            # 不剥掉的话 chat_plan 的播歌正则匹配不到，整句会被当成闲聊送给模型，
            # 歌就不放了 —— 2026-11-16 23:22 实测「让机器人播放樱花草」被转给
            # agent 后停播 105 秒、一句播报都没有。
            # 会话开着的时候这两种唤醒词都不再分流：openclaw 触发词也一并在
            # 这里剥掉（会话本身就是控制台在接管，不该把半句话甩给另一套）。
            if body:
                _h2, _b2 = self.matcher.match(body)
                if _h2 and _b2:
                    body = _b2
            if not body:
                # 只有唤醒词、没有内容 —— 这不是用户说的话。
                # 我们每次 wakeup 都会让云端写一条「小爱同学」记录（实测 60~340 毫秒
                # 就出现，不是等用户说完 ASR 出的）。此前这里用 `or normalize(text)`
                # 把空内容兜底成整句，于是「回答 → 唤醒 → 抓到自己那条 → 再回答」
                # 自激成死循环（2026-11-15 19:05 实测连跑 9 轮，每轮 9~12 秒）。
                # 这里直接丢：不播报、不唤醒，也**不刷新空闲计时** —— 否则一直喊
                # 名字就永远退不出会话。
                log.info("会话模式：只叫了唤醒词，等你说内容")
                return
            intent = body
        else:
            hit, intent = self.matcher.match(text)
            bare_plan = None
            if _scene:
                # 口令是用户自己定的一整句，命中即执行，不必先喊名字
                hit, intent = True, text
                log.info("无唤醒词命中场景「%s」：%s", _scene.get("phrase"), text)
            elif not hit:
                # 没叫名字：默认不处理（否则小爱的每句话都会被劫持）。
                # 但下面三条是「它该管却没管到」的：跟听窗口、自定义指令、
                # 明确的设备控制。三条都不中才算真的跳过。
                #
                # ① 跟听窗口：上一句喊过名字，这一句还在窗口内就直接当指令。
                # 人常常「小爱同学，把灯关了」——停一下——「还有空调」，
                # 后半句在设备侧照样被录进来，以前一律按「没叫名字」丢掉。
                if self._in_follow():
                    body = strip_device_wake(normalize(text)) or normalize(text)
                    if body:
                        hit, intent = True, body
                        log.info("跟听窗口内，不用再喊名字：%s", text)
                if not hit:
                    bare_plan = self.router.bare_plan(text)
                if not hit and bare_plan:
                    intent = strip_device_wake(normalize(text)) or normalize(text)
                    log.info("没叫唤醒词，但命中自定义指令「%s」：%s", bare_plan.note, text)
                elif not hit:
                    # ② 设备控制白名单：含设备名词 + 控制动词的短句、且不是问句。
                    # 「关闭日光灯」这种明显在下命令的句子，没喊名字也该做。
                    # 卡得很死（见 router.control_only），闲聊、提问一律不碰 ——
                    # 放宽了就成了劫持小爱自己的对话。
                    if self.router.control_only(text):
                        hit, intent = (True,
                                       strip_device_wake(normalize(text)) or normalize(text))
                        log.info("没叫名字，但整句是设备控制，照做：%s", text)
                    else:
                        # ③ 都兜不住：不再静默。以前这里是 log.debug，生产日志
                        # 级别 INFO 根本不落地，控制台也看不到，用户只觉得
                        # 「说了没反应」（2026-11-29 一天至少 5 句）。
                        log.info("未命中唤醒词，跳过：%s", text)
                        self.history.command(
                            text, "", reply="（没叫唤醒词，跳过）", ok=False,
                            stage="skip", route="skip",
                            note="未命中唤醒词，未处理")
                        await self._repeat_hint(text)
                        return
        # 命中唤醒词但后面没内容（「播放本地歌曲」）= 空意图，交给路由按"随便放点"处理；
        # 只有没命中唤醒词（走自定义指令兜底）时才拿整句当意图。
        if not intent and not hit:
            intent = text

        if self._busy:
            if in_session or self._in_follow():
                # 会话里连着追问很常见。布尔锁直接丢会让人以为"它没听见"，
                # 改成只留最后一条：队列里排老话没有意义，用户要的是最新那句。
                # 跟听窗口内同理：上一句还在跑，这一句是接着补的，不能丢。
                self._pending[self._cur_did or ""] = rec
                log.warning("上一条还在处理，排队最新一条：%s", text)
            else:
                log.warning("上一条还在处理，跳过")
                self.history.command(text, intent, reply="（上一条还在处理，已跳过）",
                                     ok=False, stage="busy")
            return
        self._busy = True
        # 处理期间挂起看门狗：它会把上一首拉回来，和新播放打架
        self.player.hold(150)
        # 对话记录的占位句柄。放 try 之前，finally 里无论怎么结束都能撤掉。
        _log_item = None
        _log_done = False
        try:
            # ---------- 场景：一句话触发一组设备动作 ----------
            # 排在路由与模型之前：场景短语是用户自己定义的口令，命中就该立刻动手。
            # 执行全程走 scenes.run，不经过 LLM —— 单条写属性多数 0.2 秒，
            # 三条串行一两秒就完；交给模型理解要 5~10 秒，还不保证每次都一样。
            # _scene 在上面唤醒词判定之前就算好了（不带唤醒词的口令也能命中）。
            if _scene:
                log.info("命中场景「%s」：%r", _scene.get("phrase"), text)
                await self._run_scene(_scene, text)
                return
            # 掐断小爱自己的回答。它的对话记录是在回答生成完之后才写的，
            # 我们拿到 query 时它往往已经开口，所以这一条必须排在所有 await
            # 之前（原先是算完 plan 才发，白等几十到几百毫秒）。
            #
            # 只连发三发不够：LLM 这轮要跑十几秒，三发全落在前 1 秒内，它若
            # 晚开口（云端 NLP 慢时很常见）就整句念完、没人再拦。改成持续
            # 压制，一直发到自己开始播报为止。
            #
            # 会话里默认**不压**（session.hold=false）：压住它换来的是等模型那
            # 十几秒完全没声音，用户以为卡住。放开来它会先用原生回答，我们的
            # 推流一上去就把它截断。想让会话里也一句都不许它说，把
            # session.hold 打开即可（POST /api/session {"hold":true}）。
            # 与 1.5.8 一致：三连发（0 / 400 / 1000 ms，见 stop_plan_ms），打完
            # 就收手，不做持续按压。持续按压会把它整段按住，连带压掉我们自己的
            # ExpectSpeech 窗口，观感就是「先哑火几秒、然后忽然出声」。
            stop_task = asyncio.create_task(self.speaker.stop_burst())
            # ★ 模型这一轮很可能在 router.plan() 内部就把歌点上了：llm 工具
            # 循环里 play_my_playlist 一执行就推流，等 plan 返回再去播报，
            # 那几秒的歌已经放过去了。2026-11-29 17:34 实测：17:34:05
            # 「play_by_url / 开新队列」、17:34:07 才打印「命中…→ llm」，
            # 两者都发生在 plan 内部；只给 plan.action 套暂缓拦不住它。
            # 所以从这里就压住：本轮只记账不起播，等播报完（或确认本轮
            # 没有播报）再由 resume 从当初的起点推。
            # 先把「我 说的这句」写进对话记录：轮询刚拿到识别文本就落一条，
            # 回答出来再补（原来整条要等模型答完才写，页面上看不出它已经听到了）。
            self.player.defer_play = True
            try:
                if in_session:
                    plan = await self.router.chat_plan(intent)
                else:
                    plan = bare_plan or await self.router.plan(
                        intent, wake_hit=hit,
                        wake_scope=getattr(self.matcher, "last_scope", None),
                        wake_name=getattr(self.matcher, "last_name", None))
            finally:
                self.player.defer_play = False
            # 只有「控制台模型聊天」这一路才进对话记录。openclaw 和本地指令
            # 不进页面：2026-11-30 16:00 用户要求，两条唤醒词是两套逻辑。
            # 只排除 OpenClaw 单次通道；其余（闲聊 / 模型 / 本地指令 / 会话口令）
            # 都要进对话记录。原来写成 == "chat" 只记一路，放歌、灯控那些
            # llm 轮全漏了（2026-11-30 17:43 实测：说了「播放本地歌曲周杰伦」，
            # chatlog.json 一条没加）。
            if self.chatlog and intent and getattr(plan, "source", "") != "openclaw":
                _log_item = self.chatlog.append(intent, "", ok=False)
            # OpenClaw 单次通道：plan 一确定就把会话收掉 —— 答题这几十秒里
            # 不再补唤醒 / 主动追问，也不再续听（2026-11-30 16:00 用户：
            # 「openclaw 不用监听连续对话，单次消息路由就可以了」）。
            _is_oc = getattr(plan, "source", "") == "openclaw"
            if _is_oc and (in_session or self.session.active):
                if self.session.exit("交给 OpenClaw（单次）"):
                    log.info("退出会话模式（OpenClaw 单次路由）")
            # 模型判定进/退会话（2026-11-30 18:10 用户要求）。
            # 白名单（session.is_enter）只认字面：「咱俩说说话吧」「陪我闲扯一会儿」
            # 语义一样却认不出，那种说法由模型调 enter_session 兜住。
            # 招呼语取 session.enter_reply（配置里那份），不写死在代码里。
            _src_sess = getattr(plan, "source", "")
            if _src_sess in ("session_enter", "session_exit"):
                plan.source = "session"
                plan.note = "模型判定"
                if _src_sess == "session_enter":
                    if self.session.active:
                        plan.reply = "在呢，你说"
                    elif self.session.enabled:
                        self.session.enter()
                        self.session.touch()
                        plan.reply = self.session.enter_reply or "在呢"
                        plan.detail["session"] = "enter"
                        log.info("模型判定进入连续对话（原话：%r）", intent)
                    else:
                        plan.source = "llm"
                        plan.reply = plan.reply or "会话模式已关闭"
                else:
                    if self.session.active:
                        self.session.exit("模型判定")
                        plan.reply = self.session.exit_reply or "好"
                        log.info("模型判定退出连续对话（原话：%r）", intent)
                    else:
                        plan.reply = plan.reply or "好"
            if in_session:
                log.info("会话第 %d 句：%r → %s %s",
                         self.session.turns + 1, intent, plan.source, plan.note)
            elif bare_plan:
                log.info("指令=%r → %s %s（未带唤醒词）", intent, plan.source, plan.note)
            else:
                # 配了模型时正则不跑，last_name 恒为空，原先会打成「命中「?」」，
                # 排查时全是误导（2026-12-02）。没有规则名就不印这一段。
                _ln = getattr(self.matcher, "last_name", "") or ""
                _ls = getattr(self.matcher, "last_scope", "") or ""
                if _ln:
                    log.info("命中「%s」(%s)，指令=%r → %s %s",
                             _ln, _ls or "-", intent, plan.source, plan.note)
                else:
                    log.info("规则未命中，指令=%r → %s %s",
                             intent, plan.source, plan.note)
            item = self.history.command(text, intent, stage="running",
                                        route=plan.source, note=plan.note,
                                        plan=plan.reply)

            confirm = self.cfg.speak.get("confirm_audio")
            # 应答音（filler-think，实测 8 秒）只该给「要等十几秒」的轮次垫。
            # 本地指令、控制台模型、会话口令一般一两秒就出声，垫这 8 秒反而把
            # 回答顶到后面，还会被正式播报截成半句（2026-11-15 20:48 实测整轮
            # 17.5 秒，8 秒全花在这句上）。
            # 原先这里是按 auto_enter 一刀切的（「喊一句就进入」的那一句不垫）。
            # 2026-11-18 auto_enter 默认关掉后这个条件恒不成立，等于每一轮都
            # 会垫，所以改成按路由来源判，别再依赖那个开关。
            if confirm and not in_session and (
                    plan.handled
                    or getattr(plan, "source", "") in ("llm", "chat", "session", "custom")):
                confirm = ""
            t1 = time.perf_counter()

            # 要出声的轮次先等三发压制落地，别和自己的播报叠音（对应 1.5.8 的
            # "finally: await stop_task"）。本地指令一秒内就回，不等。
            if not plan.handled:
                try:
                    await stop_task
                except Exception:
                    log.warning("压制三连发异常，继续")
            if plan.handled:
                reply, agent_ms = await self._run_plan(plan)
            elif plan.source == "chat":
                # 会话闲聊：直连模型。等待比本地指令长，照 agent 那条路先挂起音乐。
                # 先记一下「本来在放」：聊完故意不接回来（接回来等于关上耳朵），
                # 但会话散了得有人把它放回去，见 _release_music。
                if self.player.status().get("playing"):
                    self._left_paused = True
                await self.player.pause_for_speech()
                # 会话里不垫应答音：它要占 8 秒麦克风，人想插话根本插不进来，
                # 而会话的全部意义就是「说完接着听」。压制已经在跑，小爱不会开口，
                # 安静等模型回答比先占住耳朵更合适。
                if confirm and not in_session:
                    asyncio.create_task(self.speaker.confirm_then_hold(confirm))
                # 会话里这次调用已经带过工具了：模型选择纯聊天时把原话交回来
                # （plan.prefill），不必再请求一次模型；只有它没答上才走 _chat_reply。
                reply = plan.prefill or await self._chat_reply(intent)
                agent_ms = int((time.perf_counter() - t1) * 1000)
                if reply:
                    # 聊天轮次不把音乐接回来：一接回来就等于把耳朵关上，
                    # 下一句又得喊名字。要音乐就说「继续放」。
                    await self._speak(reply, resume=False, query=intent)
            else:
                # 等 agent 回答期间先把音乐挂起：否则看门狗看到"没在播"，
                # 会在等待的十几秒里把同一首歌反复重推
                await self.player.pause_for_speech()
                # 要等十几秒的这条路径才应声：本地指令一秒内就有回复，
                # 再垫一句「好的，稍等」反而拖沓。应答音播完会自动把压制
                # 接回来（见 speaker.confirm_then_hold）。
                if confirm and not in_session:
                    asyncio.create_task(self.speaker.confirm_then_hold(confirm))
                # 压制不在这里收手：这十几秒正是小爱可能开口的窗口，
                # 由 _speak / play_url 在推流前一手收掉（见 speaker.release_hold）
                t_ask = time.time()
                # agent 的 timeout 默认是「不限制」，让它想多久都行。但没有兜底时
                # 它若一直不回，音乐就会一直停在「播报暂停」上，用户什么也听不到
                # —— 2026-11-16 23:22 实测停了 105 秒，压制到上限退出后也没人
                # 把歌接回来。这里给一个比压制上限（105 秒）略长的保底：
                # 到点就恢复播放，并如实说一句，不留死等状态。
                try:
                    reply = await asyncio.wait_for(self.agent.chat(intent),
                                                   timeout=110)
                except asyncio.TimeoutError:
                    log.warning("agent 110 秒没有返回，恢复播放并如实提示")
                    reply = "后台那边一直没回话，先把歌接回来"
                agent_ms = int((time.perf_counter() - t1) * 1000)
                # agent 自己会用 speaker_say 播报（prompt 里要求它这么做）。
                # 这一轮它已经说过话，就别再把返回的文本念一遍。
                if reply and self.speaker.last_spoke_at <= t_ask:
                    await self._speak(reply, query=intent)
                else:
                    await self.player.resume_after_speech()


            t3 = time.perf_counter()
            # 安全网：这一轮在 plan 里点了歌（工具直接执行、被暂缓），却
            # 没有任何播报来「接」它 —— 别让歌一直挂在暂缓上不出声。
            # 正常路径下播报完已经 resume，这里读到的就是 None，不会重复推。
            if self.player._deferred_start is not None:
                log.info("本轮没有播报接住暂缓的曲目，直接起播")
                await self.player.start_deferred()
            item.update(reply=reply, ok=True, stage="done",
                        ms=int((t3 - t0) * 1000),
                        agent_ms=agent_ms,
                        say_ms=int((t3 - t1) * 1000) - agent_ms)
            # 记一句上下文：下一轮「他 / 那首 / 再换一首」靠它解析
            if self.memory:
                self.memory.record_turn(text, intent, reply,
                                        action=getattr(plan, "note", "") or "")
            log.info("耗时 总计 %.0fms（%s）", (t3 - t0) * 1000, plan.source)

            # ---------- 会话续期 / 唤醒即入会 ----------
            if (in_session or self.session.active) and not _is_oc:
                self.session.touch()
                # 纯模型聊天的那几轮同时落进对话记录（页面看的那份 = 模型看到的上文）
                self.session.record(intent, reply, ms=agent_ms,
                                    to_log=(getattr(plan, "source", "") == "chat"),
                                    item=_log_item)
                _log_done = True
                # 只有"纯聊天"的轮次才把耳朵重新打开。放歌/切歌那几轮一叫就
                # 把音乐打断了，等于每轮都停一次。
                # 还要再判一次开关：这一轮开始时是会话内，但答题期间用户可能
                # 已经从网页退出或关掉了会话，那种情况下不该再叫醒设备
                # （2026-11-15 19:07:34 关掉开关后仍发出一次唤醒就是这个缺口）。
                #
                # source=session 是「在呢，你说」这类会话口令回复（见
                # router.chat_plan 的 SESSION_CMD_RE 分支）。2026-11-17 19:00
                # 实测：会话里说「跟我对话」，本地回一句「在呢，你说」之后就
                # 没声了 —— 因为 session 不在白名单，麦克风没重新打开，
                # 会话名义上还 active、设备其实已经待机，用户再说话得自己
                # 先喊「小爱同学」。这类轮次不碰播放，必须续听。
                # source="llm" 是「模型自己调了工具」的轮次（会话里模型带工具）。
                # 原来不在白名单里，于是这类轮次播完之后**不重新唤醒**，麦克风一直
                # 关着，要等 20 秒后的主动追问才打开 —— 用户感觉「说完它不理我」。
                # 2026-11-20 22:47 实测：说「但是我不想听歌我只想跟你聊一会天」，
                # 22:47:04 播完，直到 22:47:25 主动问一句才重新唤醒，中间 21 秒静默。
                # 但如果这一轮真的放歌了，唤醒会打断音乐，所以额外要求「没在放」。
                _src = getattr(plan, "source", "")
                if (self.waker and self.session.enabled and self.session.active
                        and not getattr(plan, "owns_playback", False)
                        and _src in ("chat", "fallback", "session", "llm")
                        and (_src != "llm" or not self.player.status().get("playing"))):
                    await self._wake_and_hold()
                    keep_hold = True
            elif (hit and intent and self.session.enabled
                    and getattr(self.session, "auto_enter", False)
                    and getattr(plan, "source", "") != "openclaw"
                    and not getattr(plan, "owns_playback", False)):
                # 可选：喊一句就进连续对话（2026-11-15 定过，2026-11-18 默认关）。
                # 默认关的理由：用户只是问一句、闲扯一句，并没说要接着聊，
                # 程序替他开着麦克风、安静了还主动追问，听感就是「它自己
                # 在听我」（2026-11-18 15:22 用户原话）。要回旧效果：
                # POST /api/session {"auto_enter": true}。
                # 放歌/切歌这几轮仍不进：那类动作本来就要结束对话去放音。
                self.session.enter()
                self.session.touch()
                self.session.record(intent, reply, ms=agent_ms,
                                    to_log=(getattr(plan, "source", "") == "chat"),
                                    item=_log_item)
                _log_done = True
                log.info("唤醒即进入连续对话（首句：%s）", intent)
                if self.waker:
                    await self._wake_and_hold()
                    keep_hold = True
        except Exception as e:
            log.exception("处理指令失败")
            self.history.command(text, intent, ok=False, stage="error",
                                 reply=f"异常：{e}")
        finally:
            # 收手还是继续按：会话还开着就**不放手**。下一句的原生回答要在它开口
            # 之前就被拦住，所以压制必须跨轮连续，不能每轮播完就撒手
            # （撒手到下一次唤醒之间正是它最会开口的空档）。
            if keep_hold and self.session.active and getattr(self.session, "hold", True):
                self.speaker.start_hold()          # 幂等：已有压制任务就沿用
            else:
                await self.speaker.release_hold()
            self.player.release()
            self._busy = False
            # 占位没被 record 收走（不是聊天轮、或中途返回）：撤掉，别在页面上
            # 留一条只有提问没有回答的记录
            if _log_item is not None and not _log_done and self.chatlog:
                try:
                    self.chatlog.remove(_log_item)
                except Exception:
                    pass
            # 这一轮是喊过名字的（含跟听窗口、控制白名单）：留一小段跟听窗口，
            # 接下来那句话不必再喊。放 finally 里是因为「说到一半出错」也该留，
            # 用户不会因为代码异常就改成每句都喊名字。
            self._note_follow(hit)
            # 处理期间排队的最后一句：现在空闲了，接着办（只取本设备那条，
            # 别把另一台排队的话拿到这台来播）
            pend = self._pending.pop(self._cur_did or "", None)
            if pend:
                asyncio.create_task(self.handle(pend))

    def _mijia_inst(self):
        """米家实例：与 WebUI、模型工具共用同一个，设备清单和规格都缓存在里面

        米家关着时返回 None：连 bridge.mijia 都不 import，也就没有实例和缓存。
        """
        if not self.cfg.mijia_on:
            return None
        m = getattr(self, "_mijia", None)
        if m is None:
            from bridge.mijia import Mijia
            m = Mijia(self.auth, self.cfg)
            self._mijia = m
        return m

    async def _run_scene(self, sc, text, speak=True):
        """执行一条场景：先压住小爱 → 逐个下发 → 一句汇总播报

        压制必须先开：不带唤醒词的场景（「我起床了」）小爱会自己答一句，
        等它开口再压就来不及了，用户会听到两句话叠在一起。
        """
        mi = self._mijia_inst()
        if mi is None:
            # 米家没启用：场景里全是米家动作，硬跑只会逐条失败，直接说清楚。
            # 这里还没 start_hold，所以不必收手，也不该去松别人的手。
            msg = "米家设备还没启用，先在控制台「米家设备」页打开开关"
            log.warning("场景「%s」跳过：米家未启用", sc.get("phrase"))
            self.history.command(text, str(sc.get("phrase") or ""), reply=msg,
                                 ok=False, ms=0, stage="scene", route="scene",
                                 note="米家未启用")
            if speak:
                await self._speak(msg, resume=True, query=text)
            return {"ok": False, "say": msg, "done": [],
                    "failed": ["米家未启用"]}
        t0 = time.perf_counter()
        self.speaker.start_hold()
        for _ in range(12):
            try:
                if not await self.speaker.is_playing():
                    break
            except Exception:
                break
            await asyncio.sleep(0.15)

        r = await self.scenes.run(sc, mi)
        ms = int((time.perf_counter() - t0) * 1000)
        log.info("场景「%s」执行完：成 %d 条 / 败 %d 条，%d ms",
                 sc.get("phrase"), len(r["done"]), len(r["failed"]), ms)
        if r["failed"]:
            log.warning("场景未完成项：%s", "；".join(r["failed"]))

        self.history.command(text, str(sc.get("phrase") or ""),
                             reply=r.get("say") or "", ok=bool(r.get("ok")),
                             ms=ms, stage="scene", route="scene",
                             note="成 %d / 败 %d" % (len(r["done"]),
                                                     len(r["failed"])))
        if speak and r.get("say"):
            await self._speak(r["say"], resume=True, query=text)
        else:
            # 不播报这条路上没人替我们松手（语音触发那轮由 _handle 的 finally 收），
            # 网页「试跑」和模型工具调用都走这里：不松手小爱会一直被按着，
            # 之后谁说话它都不应，只能重启容器。
            await self.speaker.release_hold()
        return r

    async def _release_music(self):
        """会话散了把音乐接回来。

        聊天轮次用 resume=False 播报（为了留住麦克风），音乐就停在原处。
        两条路都要收：播报暂停走 resume_after_speech；它管不到的那种（音乐
        本来就因上一轮播报停着，pause_for_speech 会直接返回、不置标记）用
        _left_paused 补一次。用户自己按的暂停不碰 —— 那条不会置这个标记。
        """
        try:
            await self.player.resume_after_speech()
        except Exception:
            log.exception("恢复播报暂停失败")
        if getattr(self, "_left_paused", False):
            self._left_paused = False
            if getattr(self.player, "aux", False):
                # 有线输入模式：播报结束后不再把音乐接回来，否则会抢 AUX
                log.info("有线输入模式：会话结束不接回音乐")
                return
            try:
                if not self.player.status().get("playing"):
                    await self.player.resume("会话结束")
            except Exception:
                log.exception("会话结束恢复播放失败")

    def _persona_line(self):
        """本地闲聊的人设：跟 OpenClaw 那句「你叫…」对齐，别两边打架

        OpenClaw 的 system_prefix 第一句是「你叫小龙虾」，本地闲聊却没这句，
        于是「你是小龙虾吗」被答成「不是，我是这台音箱的助手」
        （2026-11-29 12:37:59 实测）。名字不写死：从 system_prefix 里取，
        取不到再看 openclaw.persona_name，都没有就不加这句。
        """
        c = self.cfg.openclaw or {}
        name = str(c.get("persona_name") or "").strip()
        if not name:
            m = re.search(r"你叫([^\s，。！？,.!?]{1,8})",
                          str(c.get("system_prefix") or ""))
            if m:
                name = m.group(1)
        return ("你叫%s，是这台音箱的助手。" % name) if name else ""

    async def _chat_reply(self, text):
        """会话模式的闲聊：只走控制台模型，带上会话里最近几轮。

        带上历史才有「那明天呢」「他多大」这种指代；不带就成了每句都从零开始。
        2026-11-17 按用户口径，控制台的模型对话只留在控制台 —— 这里不再回落
        OpenClaw（那套只走它自己的唤醒词），模型没配好或没答上就本地直说。
        """
        system = CHAT_SYSTEM + self._persona_line()
        msgs = self.session.messages(system, current=text)
        if self.llm and self.llm.enabled and self.llm.configured:
            r = await self.llm.chat(msgs, max_tokens=MAX_REPLY_TOKENS)
            if r.get("ok") and (r.get("reply") or "").strip():
                # 播报期间麦克风是关的，长回答等于把人挡在外面。截到 60 字内。
                return clip_reply(r["reply"])
            log.warning("会话模型没答上（%s），本地直说，不转 OpenClaw",
                        r.get("error") or "空回答")
        return "本地模型没配好，这句我答不了。"

    async def _run_plan(self, plan):
        """执行本地计划。返回 (播报文本, 动作耗时ms)"""
        t1 = time.perf_counter()
        # 动作要接管播放时，说完就别把旧队列接回来，否则旧歌会响半秒再被顶掉
        # 进会话那一句不把音乐接回来（与原来 enter 分支 resume=False 一致）：
        # 会话里是聊天，用户说「继续放」再恢复。
        _entering = (getattr(plan, "detail", {}) or {}).get("session") == "enter"
        keep = not getattr(plan, "owns_playback", False) and not _entering
        if plan.reply:
            await self._speak(plan.reply, resume=keep)
        if not plan.action:
            return plan.reply, 0

        # ★ 本地指令走的是「先执行动作、再播报」：点歌的动作当场就把流推出去，
        # 而播报要先合成（小米 TTS 实测 3 秒左右），等念完这几秒歌已经放过去了，
        # 只能从第 2 秒续上。2026-11-29 17:34 实测：05 秒「开新队列」→
        # 08 秒才「暂停（播报）」→ 14 秒「从 2.0s 续播」，开头被吃掉。
        # 和设备 listener 那条 /api/voice 对齐：本轮先只记账不起播，播报结束
        # 再由 resume 从当初的起点推。defer_play 只被 _play_current 读，
        # 调音量 / 暂停这类动作不读它。
        self.player.defer_play = True
        try:
            r = await plan.action()
        finally:
            self.player.defer_play = False
        ms = int((time.perf_counter() - t1) * 1000)
        if isinstance(r, dict):
            if r.get("spoken"):
                await self._speak(r["spoken"])
                return r["spoken"], ms
            if r.get("ok") is False and r.get("error"):
                await self._speak(r["error"])
                return r["error"], ms
            # 这一轮没有播报可接（切下一首、调音量这类本来不念话）：被暂缓下来
            # 的那一首得当场补推，否则它一直停在「等播报结束」，歌永远不出声。
            if r.get("deferred"):
                await self.player.start_deferred()
        return plan.reply, ms

    async def run(self):
        static_dir = self.speaker.static_dir
        os.makedirs(static_dir, exist_ok=True)

        # 预热：agent 首次请求要加载完整上下文（实测 40k+ token），冷启动可达 60s+
        if self.agent.enabled:
            asyncio.create_task(self._warmup())
        # 播放看门狗：整点报时等外部打断后自动续播（可在 config.music 里调）
        wd = self.cfg.music.get("watchdog") or {}
        asyncio.create_task(self.player.start_watchdog(
            interval=float(wd.get("interval", 6)),
            grace=float(wd.get("grace", 9)),
        ))
        # 音乐库索引（后台建，避免阻塞启动）
        asyncio.create_task(self.scan_library())
        # 曲库目录巡检：新歌放进去要能被发现（scan 本身不会自己重扫，见注释）
        asyncio.create_task(self._library_watch())
        # 会话续听：设备只监听几秒，靠它把麦克风一直接着（见 _session_watch）
        asyncio.create_task(self._session_watch())

        app = web.Application()
        web_dir = str(BASE_DIR / "web")
        webui.attach(app, self, web_dir)

        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(
            runner,
            self.cfg.server.get("host", "0.0.0.0"),
            int(self.cfg.server.get("port", 8790)),
        )
        await site.start()
        log.info(
            "服务已启动 %s:%s，WebUI 与音频地址均为 %s（OpenClaw：%s）",
            self.cfg.server.get("host"),
            self.cfg.server.get("port"),
            self.cfg.speak.get("public_base") or f"127.0.0.1:{self.cfg.server.get('port', 8790)}",
            self.agent.base or "未配置（仅本地播放）",
        )

        try:
            # 每台设备一个监听任务，谁有新记录就各自回调 handle（handle 自己切上下文）。
            # listen.enabled=false 时不起：设备端 cloud_listen.sh 已经在「识别刚
            # 完成」时就把同一句推给 /api/speech/in 了，两边都跑会把一句话处理
            # 两遍、播两遍，听着就是「大笨蛋在干嘛」和「你好」叠在一起
            # （2026-11-22 19:59 实测）。
            _listen_on = bool((self.cfg.get("listen", default={}) or {}).get("enabled", True))
            if not _listen_on:
                log.info("listen.enabled=false：不启用云端对话轮询，只走设备端 cloud_listen")
                await asyncio.Event().wait()
            await asyncio.gather(
                *(c["listener"].run(self.handle) for c in self._ctxs.values())
            )
        finally:
            await runner.cleanup()
            await self.auth.close()


async def amain(args):
    cfg = Config(args.config)
    setup_logging(args.verbose, cfg.abspath(cfg.get("log_file", default="")))
    bridge = Bridge(cfg)
    await bridge.start()

    if args.devices:
        await bridge.show_devices()
        await bridge.auth.close()
        return

    if args.simulate:
        await bridge.handle({"query": args.simulate, "time": 0, "answer": ""})
        await bridge.auth.close()
        return

    await bridge.run()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--devices", action="store_true", help="打印设备列表")
    ap.add_argument("--simulate", metavar="TEXT", help="模拟一句语音指令")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    setup_logging(args.verbose)
    try:
        asyncio.run(amain(args))
    except KeyboardInterrupt:
        print("\n已退出")


if __name__ == "__main__":
    main()
