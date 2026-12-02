"""音箱控制：掐断、播报、播音频

播报默认只走 edge-tts，避免"小米 TTS 成功 / 超时降级"两套音色来回跳。
长文本自动切段，按实测时长顺序播放（时长由 mutagen 读取，不依赖 ffmpeg）。
"""
import asyncio
import base64
import collections
import hashlib
import json
import logging
import os
import re
import socket
import time

from .audio import duration_of, sniff_ext
from . import transcode

log = logging.getLogger("speaker")

SENT_END = re.compile(r"(?<=[。！？!?；;])")

# 给每段合成音频补的静音（秒）。小爱把推过去的 URL 当单曲循环放，
# 播报又是靠"到点自己掐断"来收尾，掐断的时机算不准就会把这句话再念一遍。
# 尾巴留一段静音，掐断就落在静音里，声音上听不出来。
# 长度只需覆盖"状态确认 + 掐断指令往返"的抖动，留 6 秒足够，不影响响应速度
# （念完就掐，不会等满静音）。
PAD_TAIL = 6.0


class LanBridge:
    """局域网直连控音通道：米家云端发不出去的指令，改由设备自己来取

    方向是「设备 → NAS」：设备上的 listen.sh 本来每隔约一秒就会向控制台取
    一次状态，借这条现成连接反向下发指令，不需要 NAS 主动连设备（容器里没有
    ssh 客户端），也不经过米家账号。刷机后设备本地 ubus 能直接播 NAS 的流，
    所以只要指令送到了，播放就不受云端登录状态影响。

    指令格式是一行纯文本 `编号|动作|参数`，设备端用 wget + cut 就能解析，
    不用装 jq。动作只认 PLAY / PAUSE / VOL 三种，不做任意命令执行。
    """

    VERBS = ("PLAY", "PAUSE", "VOL")

    def __init__(self):
        self._q = collections.deque()
        self._seq = 0
        self._taken = collections.OrderedDict()   # 编号 -> 被取走的时间
        self.last_poll = 0.0                      # 设备最近一次来取的时间
        self.dev_status = None                    # 设备自报的播放状态（1 在响 / 0 停着）
        self.dev_status_at = 0.0
        # —— 给「链路」面板看的事实（2026-11-20 加）——
        # 设备 IP 不是猜的：每次设备来取指令，HTTP 请求的 remote 就是它的真实地址。
        self.last_remote = ""
        # 最近发生的链路事件（谁在什么时候拉了音频、取走了哪条指令）。
        # 设备拉流会连续发多个 range 请求，同一句话 3 秒内只记一次，避免刷屏。
        self.events = collections.deque(maxlen=60)
        self._last_note = ("", 0.0)

    def note(self, text, direction="dev>nas", kind="audio"):
        """记一条链路事件，同一内容 3 秒内去重（设备拉流会连发多个分段请求）"""
        now = time.time()
        if self._last_note[0] == text and now - self._last_note[1] < 3.0:
            return
        self._last_note = (text, now)
        self.events.append({"t": now, "dir": direction, "kind": kind, "text": text})
        while len(self.events) > 60:
            self.events.popleft()

    def recent(self, n=20):
        return list(self.events)[-n:]

    def alive(self, window=600.0):
        """设备最近来取过指令，就认为这条通道通着

        刚启动时 last_poll 是 0：这时不能当成可用，否则指令会被塞进队列等一个
        永远不会来的取件人，反而把原本能走云端的路径拖慢 4 秒。
        """
        return self.last_poll > 0 and (time.time() - self.last_poll) < window

    def take(self, status=None, remote=""):
        """设备来取指令。返回 `编号|动作|参数`，没有待办就返回 none

        status 是设备顺带上报的本地播放状态（1/0），云端查不到状态时靠它兜底。
        remote 是这条 HTTP 请求的来源地址，也就是设备的真实 IP。
        """
        self.last_poll = time.time()
        if remote:
            self.last_remote = remote
        if status in ("0", "1"):
            self.dev_status = int(status)
            self.dev_status_at = time.time()
        if not self._q:
            return "none"
        cid, verb, arg = self._q.popleft()
        self._taken[cid] = time.time()
        while len(self._taken) > 32:
            self._taken.popitem(last=False)
        shown = arg
        if verb == "PLAY" and "/" in arg:
            shown = arg.rsplit("/", 1)[-1]
        elif verb == "VOL":
            shown = "音量 %s" % arg
        self.note("下发 %s %s" % (verb, shown), "nas>dev", "cmd")
        return "%d|%s|%s" % (cid, verb, arg)

    async def send(self, verb, arg="", timeout=4.0):
        """投一条指令并等设备取走；等不到（设备没在轮询）返回 False"""
        if verb not in self.VERBS:
            return False
        self._seq += 1
        cid = self._seq
        self._q.append((cid, verb, str(arg or "")))
        while len(self._q) > 8:          # 堆积说明设备掉线了，丢最老的
            self._q.popleft()
        deadline = time.time() + timeout
        while time.time() < deadline:
            if cid in self._taken:
                return True
            await asyncio.sleep(0.1)
        log.warning("局域网通道：%s 指令 %d 秒内没被设备取走", verb, timeout)
        return False

    def playing(self, fresh=20.0):
        """设备自报的播放状态；太久没更新返回 None（宁可不知道，也别瞎猜）"""
        if self.dev_status is None or time.time() - self.dev_status_at > fresh:
            return None
        return self.dev_status == 1


def lan_ip():
    """本机对外 IP：音箱要按这个地址来拉音频

    用 UDP connect 探路由出口（不会真的发包），拿不到再退回 hostname。
    这样 config 里不必写死 public_base，换机器/换网段都不用改配置。
    """
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
        finally:
            s.close()
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip:
            return ip
    except Exception:
        pass
    return "127.0.0.1"


def split_text(text, max_len=60, max_total=80):
    """先按总长截断，再按句末标点切分，超长句按逗号/长度硬切"""
    text = text.strip()
    if max_total and len(text) > max_total:
        kept, acc = [], 0
        for sent in SENT_END.split(text):
            if not sent.strip():
                continue
            if acc + len(sent) > max_total and kept:
                break
            kept.append(sent)
            acc += len(sent)
        text = "".join(kept).strip() or text[:max_total]

    out = []
    for sent in SENT_END.split(text):
        sent = sent.strip().strip("，,、")
        if not sent:
            continue
        while len(sent) > max_len:
            cut = sent.rfind("，", 0, max_len)
            cut = cut + 1 if cut >= max_len // 3 else max_len
            out.append(sent[:cut].strip().strip("，,、"))
            sent = sent[cut:].strip().strip("，,、")
        if sent:
            out.append(sent)
    return [s for s in out if s] or [text]



# 云端合成（edge-tts）可选音色。id 直接就是 edge-tts 的 voice 名，
# 界面上只显示 name + desc，改成别的值一律按默认音色处理。
DEFAULT_VOICE = "zh-CN-XiaoxiaoNeural"
EDGE_VOICES = [
    {"id": "zh-CN-XiaoxiaoNeural", "name": "晓晓", "desc": "女声 · 自然亲切（默认）"},
    {"id": "zh-CN-XiaoyiNeural", "name": "晓伊", "desc": "女声 · 偏活泼"},
    {"id": "zh-CN-YunxiNeural", "name": "云希", "desc": "男声 · 年轻"},
    {"id": "zh-CN-YunjianNeural", "name": "云健", "desc": "男声 · 浑厚有力"},
    {"id": "zh-CN-YunyangNeural", "name": "云扬", "desc": "男声 · 新闻播报腔"},
    {"id": "zh-CN-YunxiaNeural", "name": "云夏", "desc": "男声 · 少年感"},
    {"id": "zh-CN-liaoning-XiaobeiNeural", "name": "晓北", "desc": "女声 · 东北话"},
    {"id": "zh-CN-shaanxi-XiaoniNeural", "name": "晓妮", "desc": "女声 · 陕西话"},
    {"id": "zh-HK-HiuMaanNeural", "name": "曉曼", "desc": "女声 · 粤语"},
    {"id": "zh-TW-HsiaoChenNeural", "name": "曉臻", "desc": "女声 · 台湾腔"},
]
EDGE_VOICE_IDS = {v["id"] for v in EDGE_VOICES}


def mp3_duration(path):
    """播报音频时长（秒），失败返回 None"""
    d = duration_of(path, default=0.0)
    return d or None


class Speaker:
    def __init__(self, auth, cfg):
        self.auth = auth
        self.cfg = cfg
        self.device_id = cfg.device.get("device_id", "")
        self.tts_mode = cfg.speak.get("tts_mode", "edge")
        self.voice = cfg.speak.get("edge_voice", DEFAULT_VOICE)
        self.max_seg = int(cfg.speak.get("max_seg_chars", 60))
        # 播报总字数上限，0 = 不限制。OpenClaw 侧已有「超过 100 字自己总结」的规则，
        # 这里再按字数砍会把整段丢掉：2026-11-11 实测一条三段共 167 字的回复，
        # 被截成 65 字播出，末段「要我现在切模型吗」的问句整个消失。
        try:
            self.max_total = int(cfg.speak.get("max_say_chars") or 0)
        except (TypeError, ValueError):
            self.max_total = 0
        # 单段合成超时。edge-tts 偶尔会卡住几十秒才报 "No audio was received"，
        # 这段时间音箱会把上一段播报循环重放（实测 42 秒），必须自己卡死上限。
        self.tts_timeout = float(cfg.speak.get("tts_timeout") or 12)
        # 播报前把长回答压成一句口播。shrinker 由 main 注入（agent.shrink），
        # 这样 speaker 不认识 agent，也不会和它循环引用。
        # 为什么需要：agent 侧 system 有 4.7 万字符、会话堆了 300 多条历史，
        # 「不超过60字」那句被淹没，实测照样回 167 字（2026-11-11）。
        self.shrinker = None
        try:
            self.shrink_over = int(cfg.speak.get("shrink_over", 80))
        except (TypeError, ValueError):
            self.shrink_over = 80
        try:
            self.shrink_chars = int(cfg.speak.get("shrink_chars", 130))
        except (TypeError, ValueError):
            self.shrink_chars = 60
        # 打断点与播报时长估算（毫秒），可在 config.timing 里按机型微调
        self.timing = (cfg.get("timing") or {})
        self.static_dir = cfg.abspath(cfg.speak.get("static_dir") or "./media")
        self.public_base = (cfg.speak.get("public_base") or "").rstrip("/")
        if not self.public_base:
            # 启动脚本会按宿主机的局域网 IP 注入（容器内的 IP 音箱访问不到）
            self.public_base = (os.environ.get("XIAOAI_PUBLIC_BASE") or "").rstrip("/")
            if self.public_base:
                log.info("使用启动参数指定对外地址 %s", self.public_base)
        if not self.public_base:
            # 没配就按本机 IP 自动拼，避免出厂就带一个写死的地址
            self.public_base = f"http://{lan_ip()}:{cfg.server.get('port', 8790)}"
            log.info("未配置 speak.public_base，自动使用 %s", self.public_base)
        self._state_cache = None
        self._state_at = 0.0
        # 播报窗口：say() 开口前置成「未来时刻」，念完清零并记下结束时刻。
        # 兜底起播据此判断「现在还在念吗」，避免播报中途把歌推上去。
        self.speaking_until = 0.0
        self.last_speech_end = 0.0
        self.last_spoke_at = 0.0      # 最近一次真正播报的时间（防止重复念）
        self._audio_gen = 0           # 每次推新音频 +1，用来让连发 stop 及时收手
        self._hold_task = None        # 持续压制小爱原生回答的任务
        self._hold_stop = False       # 置真后压制循环立刻收手
        # 置真时压制循环只空转不发指令：我们自己的播报正在念的时候用，
        # 那段时间原生插不进来（同一路播放器），把 ubus 让给状态查询。
        self._hold_mute = False
        self.silence_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                        "silence6.mp3")
        self._silence = None
        # 局域网直连控制通道：云端指令发不出去时改由设备来取（见 LanBridge）
        self.lan = LanBridge()
        # 强制走局域网：米家账号失效又不想马上重新扫码时，配置里打开这个开关，
        # 播放/暂停/音量就完全不经云端（语音播报仍要云端 ASR，这条不影响）
        self.prefer_lan = bool((cfg.speak or {}).get("prefer_lan"))
        # 云端连续失败计数：连续 3 次就当米家不可用，后续指令直接走局域网，
        # 免得每一条指令都要先白等一轮云端超时
        self._cloud_fail = 0
        os.makedirs(self.static_dir, exist_ok=True)

    # ---------- 返回码校验 ----------
    @staticmethod
    def _ubus_ok(ret, action=""):
        """ubus 返回是否真被设备接受

        三层都可能拒绝，此前只把 code 打进日志、调用方一律当成功：
          - 没返回：网络异常或超时，已被上层吞成 None
          - 外层 code != 0：云端这一层就没受理
          - data.code != 0：云端受理了、设备拒绝，是最容易被误判成"已执行"的一类
        """
        if not isinstance(ret, dict) or not ret:
            if action:
                log.warning("%s 无返回", action)
            return False
        if ret.get("code") != 0:
            if action:
                log.warning("%s 云端拒绝 code=%s message=%s",
                            action, ret.get("code"), ret.get("message", ""))
            return False
        data = ret.get("data")
        if isinstance(data, dict) and "code" in data:
            try:
                dcode = int(data.get("code"))
            except (TypeError, ValueError):
                dcode = 0
            if dcode != 0:
                if action:
                    log.warning("%s 设备拒绝 data.code=%s data=%s", action, dcode, data)
                return False
        return True

    # ---------- 掐断 ----------
    async def stop(self):
        # 云端连续失败过几次就别再加一轮超时等待了（米家登录失效时它每次
        # 都是 5~10 秒才回），直接走局域网通道，否则停一下要等小半分钟
        if (self.prefer_lan or self._cloud_dead()) and self.lan.alive():
            if await self.lan.send("PAUSE", timeout=2.0):
                log.info("已通过局域网直连停止播放")
                return {"code": 0, "lan": True}
        try:
            ret = await self.auth.mina.player_stop(self.device_id)
            log.info("player_stop -> %s", (ret or {}).get("code"))
            if self._ubus_ok(ret, "player_stop"):
                self._cloud_ok()
                return ret
            self._cloud_fail += 1
        except Exception as e:
            log.warning("player_stop 失败: %s", e)
            self._cloud_fail += 1
        if self.lan.alive() and await self.lan.send("PAUSE", timeout=2.0):
            log.info("已通过局域网直连停止播放")
            return {"code": 0, "lan": True}
        return None

    def _cloud_dead(self):
        """连续 3 次云端指令没成功，就先当它不可用（登录失效/网络断）"""
        return self._cloud_fail >= 3

    def _cloud_ok(self):
        self._cloud_fail = 0

    async def stop_verified(self, tries=2, gap_ms=700):
        """停止并回读校验：设备偶发收到 stop 却不执行，回读仍 playing 就补发一轮

        只给用户主动暂停这类"慢一点没关系"的路径用。推流前的 stop 保持单发，
        否则每次换歌都要多等一轮校验。
        """
        ret = await self.stop()
        for _ in range(max(1, tries)):
            await asyncio.sleep(gap_ms / 1000.0)
            if await self.is_playing() is not True:
                return ret
        log.warning("stop 被设备忽略（回读仍在播放），补发一轮")
        await self.stop_burst()
        return ret

    def _ms(self, key, default_ms):
        """从 config.timing 读毫秒值，读不到/非法就用默认"""
        try:
            return max(0.0, float(self.timing.get(key, default_ms))) / 1000.0
        except (TypeError, ValueError):
            return default_ms / 1000.0

    def _stop_plan(self):
        """停止序列：第一发 pause（比 stop 早约 0.3 秒停下），后面几发 stop 兜底。

        config.timing.stop_plan_ms 可以改时机，例如 [0, 300, 800]。
        """
        raw = self.timing.get("stop_plan_ms")
        plan = []
        if isinstance(raw, (list, tuple)):
            for v in list(raw)[:4]:
                try:
                    delay = max(0.0, float(v)) / 1000.0
                except (TypeError, ValueError):
                    continue
                # 第一发必须是 pause：即使前面有脏值被跳过，也不能变成 stop 打头
                plan.append((delay, "pause" if not plan else "stop"))
        return tuple(plan) or ((0.0, "pause"), (0.4, "stop"), (1.0, "stop"))

    async def stop_burst(self, plan=None):
        """连发几次控制指令，专治「小爱开口了但控制台还没打断」。

        小米的对话记录是在回答生成完之后才写入的：我们拿到 query 时，小爱
        往往已经念出前几个字。这时单发一次 stop 有两种落空方式——
        ① 设备还没真正开播，指令落在空处，之后它照念；
        ② 指令丢了或延迟到，等它到达已经过去一两句。

        第一发用 pause 而不是 stop：同一台设备上实测 pause 往返约 0.60 秒、
        stop 约 0.88 秒（都是走小米的远程代理），pause 能让声音早约 0.3 秒停下；
        后面两发 stop 兜住「pause 没落实」的情况，同时把播放状态清干净。

        每次发之前看 _audio_gen 有没有变：play_url 一推新音频就 +1，
        说明已经进入「播自己的东西」阶段，立刻收手，绝不把刚起的音乐停掉。
        """
        plan = plan or self._stop_plan()
        gen = self._audio_gen

        async def once(d, action):
            if d:
                await asyncio.sleep(d)
            if self._audio_gen != gen:
                log.info("停止序列中止：已经推送新音频")
                return
            await self._play_action(action)

        # 并发发，不串行：单次往返 0.6~0.9 秒，串行会把第三次推到 2 秒后
        await asyncio.gather(*(once(d, a) for d, a in plan))

    # ---------- 持续压制（按住小爱，直到轮到我们开口） ----------
    def start_hold(self, sparse_only=False):
        """拿到指令就按住小爱，别让它把原生回答念出来

        小米只开放事后的对话记录接口，拿不到「云端识别出唤醒词」那一刻；
        而这条记录是云端把回答生成完之后先写入、再下发设备播报的，所以我们
        读到时它通常还没出声或刚出声。

        原来只连发三发（0/400/1000ms）就撒手，之后 LLM 要跑十几秒，这中间
        它若晚开口就整句念完、没人拦 —— 用户听到「小爱先说完整一句才被掐」
        多半是这种，而不是三发没生效。

        这里改成持续按：每 hold_interval_ms 发一次 pause，一直发到自己开始
        推音频（_audio_gen 变化）或到 hold_max_ms 上限。
        """
        # 幂等：已有压制任务就沿用。但已经收手（_hold_stop=True）的旧任务
        # 不能沿用 —— 它正在退出，沿用它等于这一轮完全没压（21:45 之后
        # 几次点歌都没有「开始压制」日志，就是这个原因）。
        if (self._hold_task and not self._hold_task.done()
                and not self._hold_stop):
            # 已有任务：稀疏的要就地升级成密集，不能新建（会双发 stop）。
            # 这里只翻一个标志，压制循环下一拍自动改用它自己的间隔。
            if not sparse_only:
                self._hold_upgrade = True
            return self._hold_task
        self._hold_stop = False
        self._hold_upgrade = not sparse_only
        self._hold_task = asyncio.create_task(self._hold_loop(sparse_only))
        return self._hold_task

    async def release_hold(self, timeout=2.0):
        """停止压制，并等在飞的 pause 落地

        必须等：晚到的 pause 会把我们刚推上去的播报停掉，等于自己掐自己。
        """
        task, self._hold_stop = self._hold_task, True
        if not task or task.done():
            self._hold_task = None
            return
        try:
            await asyncio.wait_for(task, timeout=timeout)
        except asyncio.TimeoutError:
            log.warning("压制没在 %.1fs 内收手，强制取消", timeout)
            task.cancel()
            try:
                await task
            except BaseException:
                pass
        except BaseException:
            pass
        self._hold_task = None

    async def _hold_loop(self, sparse_only=False):
        """密前疏后：小爱几乎都在前几秒开口，过了这段它已经念完了

        OpenClaw 一轮实测 30~40 秒，全程 0.4 秒一次的密度要发上百次请求，
        没必要，也会被小米限流。所以前 hold_dense_ms（默认 5 秒）用
        hold_interval_ms（0.4 秒）密集按，之后放宽到 hold_sparse_ms（1.5 秒）
        继续兜住晚开口的情况，总上限 hold_max_ms（默认 45 秒）覆盖最长一轮。
        """
        dense = self._ms("hold_interval_ms", 400)
        sparse = self._ms("hold_sparse_ms", 1500)
        # sparse_only：唤醒后的兜底压制，一开始就用稀疏间隔（1.5 秒一次），
        # 不占请求量，也不会频繁打断设备。
        dense_sec = 0.0 if sparse_only else self._ms("hold_dense_ms", 5000)
        max_sec = self._ms("hold_max_ms", 45000)
        # 会话模式下压制要**跨轮连续**（见 main._wake_and_hold）：45 秒的上限会在
        # 一轮对话的中途撒手，把「小爱开口的窗口」又还回去。按会话空闲上限 +15 秒
        # 放宽，会话退出后自然落到上限结束，不会一直按着。
        sess_cfg = (self.cfg.get("session") or {}) if self.cfg else {}
        if sess_cfg.get("enabled", True):
            try:
                max_sec = max(max_sec, float(sess_cfg.get("idle_sec") or 90) + 15.0)
            except (TypeError, ValueError):
                pass
        gen = self._audio_gen
        _gen_at = None          # 自己开始推流的时刻，用来多压 1.5 秒
        t0 = time.time()
        pending, sent = set(), 0
        # 压制指令：pause 只是暂停，设备可以自己接着往下播；stop 会终止这次播放，
        # 它在暂停空隙里「续上」的可能就没了。默认仍是 pause（与历史行为一致），
        # 需要更强的手段时把 timing.hold_cmd 改成 stop。
        cmd = str(self.timing.get("hold_cmd") or "pause").strip().lower()
        if cmd not in ("pause", "stop"):
            cmd = "pause"
        log.info("开始压制小爱原生回答（%s，%.1fs 内每 %.2fs，其后每 %.2fs，上限 %.0fs）",
                 cmd, dense_sec, dense, sparse, max_sec)

        async def fire():
            nonlocal sent
            # 单次给 1 秒上限：卡住的请求会拖慢收手，而收手慢就会掐到自己的播报
            if cmd == "stop":
                # 通道名按设备固件不同。LX01 实测只有 media='music' 能真正停
                # （stop 后 is_playing 立刻 False）；'tts' 和 miservice 默认的
                # 'app_ios' 都是「返回 code 0、设备照播」——之前怎么压都压不住，
                # 就是停错了通道（2026-11-21 22:09 逐通道实测）。
                for _media in ("music", "tts"):
                    try:
                        ret = await asyncio.wait_for(
                            self.auth.mina.ubus_request(
                                self.device_id, "player_play_operation", "mediaplayer",
                                {"action": "stop", "media": _media}), timeout=1.2)
                        if self._ubus_ok(ret, None):
                            sent += 1
                            return
                    except Exception as e:
                        log.debug("压制 stop(%s) 失败：%s", _media, e)
                try:
                    ret = await asyncio.wait_for(
                        self.auth.mina.player_stop(self.device_id), timeout=1.2)
                    if self._ubus_ok(ret, None):
                        sent += 1
                        return
                except Exception as e:
                    log.debug("压制 stop 失败，退回 pause：%s", e)
            try:
                await asyncio.wait_for(
                    self.auth.mina.player_pause(self.device_id), timeout=1.0)
                sent += 1
            except Exception as e:
                log.debug("压制 pause 失败：%s", e)

        try:
            # 保底先打一发。拿到指令时小爱可能已经在念了；而点歌场景下
            # 推流会让 _audio_gen 立刻变化，循环一进就退出 —— 实测就是
            # 「0.0s 内落地 0 次 stop」（2026-11-21 21:36/21:41/21:45），
            # 原生回答一句没被掐。会话场景不推流，所以那里是正常的。
            if not self._hold_mute:
                _first = asyncio.create_task(fire())
                pending.add(_first)
                _first.add_done_callback(pending.discard)
            while not self._hold_stop:
                elapsed = time.time() - t0
                if elapsed >= max_sec:
                    log.info("压制到上限 %.0fs 退出（还没轮到我们播报）", max_sec)
                    break
                # 自己的播报正在响：不发 stop（会掐自己），但**不能退出任务**。
                # 原来这里直接 break，我们那句「你好，大聪明来了」念完的瞬间压制
                # 就没了，原生 23 字的回答立刻钻进来（19:52 实测 len=8 之后紧跟
                # len=23）。改成原地等一下继续守，播报结束自动恢复发 stop。
                if self._hold_mute:
                    await asyncio.sleep(0.2)
                    continue
                # 拿到记录时原生回答往往还没开口，提前发的 stop 会打空；
                # 等它真的开始念时压制已经收手了（22:15 实测「完整念了
                # 开通会员听全曲」）。所以 8 秒内不管推没推流都持续压，
                # 盖住「云端下发 → 开口」这段不确定的窗口。
                if elapsed >= 8.0 and self._audio_gen != gen:
                    break
                # 收到识别后把稀疏兜底升级成密集：小爱这时候才真的要开口。
                interval = (dense if (elapsed < dense_sec or getattr(self, "_hold_upgrade", False)) else sparse)
                if not self._hold_mute:
                    task = asyncio.create_task(fire())
                    pending.add(task)
                    task.add_done_callback(pending.discard)
                # 细粒度等待：外部要求收手时最多 50ms 就能反应，不用等满一个间隔
                waited = 0.0
                while waited < interval and not self._hold_stop:
                    await asyncio.sleep(0.05)
                    waited += 0.05
        finally:
            # 等在飞的请求落地，否则它们会停掉我们随后推出的播报
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            log.info("压制结束：%.1fs 内落地 %d 次 %s", time.time() - t0, sent, cmd)

    async def _play_action(self, action):
        try:
            ret = await self.auth.mina.ubus_request(
                self.device_id, "player_play_operation", "mediaplayer",
                {"action": action, "media": "app_ios"})
            log.info("player_%s -> %s", action, (ret or {}).get("code"))
            return ret if self._ubus_ok(ret, "player_" + action) else None
        except Exception as e:
            log.warning("player_%s 失败: %s", action, e)
            return None

    async def is_playing(self):
        """是否正在播放。注意 status 藏在 data.info 这个 JSON 字符串里，不是 data 直接给

        云端查不到（登录失效、网络断）时，改用设备轮询时顺带上报的本地状态：
        设备自己读的是本地 ubus，比云端更准，只是新鲜度差一点（约 1 秒）。
        """
        try:
            resp = await self.auth.mina.player_get_status(self.device_id)
            data = (resp or {}).get("data") or {}
            info = data.get("info")
            if isinstance(info, str):
                try:
                    info = json.loads(info)
                except Exception:
                    info = {}
            status = (info or {}).get("status", data.get("status", -1))
            if status in (0, 1, 2):
                return status == 1
            return self.lan.playing()
        except Exception as e:
            log.debug("player_get_status 失败：%s", e)
            return self.lan.playing()

    # ---------- 音量 / 状态 ----------
    async def get_state(self, ttl=3.0):
        """音箱真实状态。WebUI 每 2 秒轮询，这里做短缓存，别把 ubus 打爆。"""
        now = time.time()
        if self._state_cache and now - self._state_at < ttl:
            return self._state_cache
        state = {"online": False, "status": -1, "volume": None, "loop": None,
                 "position": None, "duration": None}
        try:
            resp = await self.auth.mina.player_get_status(self.device_id)
            data = (resp or {}).get("data") or {}
            info = data.get("info")
            if isinstance(info, str):
                try:
                    info = json.loads(info)
                except Exception:
                    info = {}
            info = info or {}
            status = info.get("status", data.get("status", -1))
            detail = info.get("play_song_detail") or {}
            state = {
                "online": bool((resp or {}).get("code") == 0) and status >= 0,
                "status": status,
                "volume": info.get("volume"),
                "loop": info.get("loop_type"),
                # 毫秒；断点续播要的就是这两个
                "position": detail.get("position"),
                "duration": detail.get("duration"),
            }
        except Exception as e:
            log.debug("get_state 失败：%s", e)
        # 云端查不到时用设备自报的状态兜底：米家登录失效后界面照样显示
        # 「在线/在播」，不然所有按钮都会因为"设备离线"变灰
        if not state.get("online"):
            dev = self.lan.playing()
            if dev is not None:
                state["online"] = True
                state["status"] = 1 if dev else 0
        self._state_cache = state
        self._state_at = now
        return state

    async def set_volume(self, volume):
        volume = max(0, min(100, int(volume)))
        if (self.prefer_lan or self._cloud_dead()) and self.lan.alive():
            if await self.lan.send("VOL", volume, timeout=2.0):
                log.info("局域网直连调音量 -> %s", volume)
                self._state_cache = None
                return {"ok": True, "volume": volume, "code": 0, "lan": True}
        try:
            ret = await self.auth.mina.player_set_volume(self.device_id, volume)
            log.info("player_set_volume %s -> %s", volume, (ret or {}).get("code"))
            self._state_cache = None                       # 让下次读走真值
            ok = self._ubus_ok(ret, "player_set_volume")
            if ok:
                self._cloud_ok()
            else:
                self._cloud_fail += 1
            return {"ok": ok, "volume": volume, "code": (ret or {}).get("code")}
        except Exception as e:
            log.warning("set_volume 失败：%s", e)
            self._cloud_fail += 1
        if self.lan.alive() and await self.lan.send("VOL", volume, timeout=2.0):
            log.info("局域网直连调音量 -> %s（云端不可用）", volume)
            self._state_cache = None
            return {"ok": True, "volume": volume, "code": 0, "lan": True}
        return {"ok": False, "error": "音量没调上"}

    # ---------- 播报音量 ----------
    def resolve_voice(self):
        """当前音色：每次现读配置，值不认识就用默认音色"""
        v = str(self.cfg.speak.get("edge_voice") or DEFAULT_VOICE).strip()
        return v if v in EDGE_VOICE_IDS else DEFAULT_VOICE

    def speech_volume(self):
        """播报时希望达到的设备音量，0 表示不干预"""
        try:
            return max(0, min(100, int(self.cfg.speak.get("speech_volume") or 0)))
        except (TypeError, ValueError):
            return 0

    async def _raise_volume_for_speech(self):
        """播报前把音量顶到设定值，返回原音量（None = 不需要还原）

        只抬不降：用户自己开的比设定值高就不动，避免播报把音乐音量压下去。
        """
        target = self.speech_volume()
        if target <= 0:
            return None
        # 用短缓存而不是强制刷新：WebUI 每 2 秒轮询，缓存里基本就是最新值，
        # 省下的 0.8 秒直接体现在指令响应上；缓存过期时 get_state 会自己回源。
        st = await self.get_state(ttl=3.0)
        cur = st.get("volume")
        if cur is None:
            log.info("播报音量：读不到当前音量，跳过抬高")
            return None
        try:
            cur = int(cur)
        except (TypeError, ValueError):
            return None
        if cur >= target:
            return None
        r = await self.set_volume(target)
        if not r.get("ok"):
            return None
        log.info("播报音量：%s → %s（播完还原）", cur, target)
        return cur

    async def _restore_volume(self, prev):
        if prev is None:
            return
        # 直接还原，不再先查一次状态：查询要 0.8 秒，而它是每条指令的关键路径。
        # 播报期间用户手动改音量的概率很低，被顶回原值时再调一次即可。
        await self.set_volume(prev)
        log.info("播报音量：已还原 %s", prev)

    # ---------- 播报 ----------
    async def say(self, text, interrupt=True, query=""):
        """播报一句，并在整个过程中挂上「播报窗口」

        speaking_until 是给兜底起播看的：只要还在念，就不许把歌推上去
        （2026-11-29 17:13 实测：回答 5.8 秒，兜底 4 秒就到点，歌在播报
        中途起播，说完时已经放到第几秒）。窗口按整段播报计，念完清零，
        并把结束时刻记进 last_speech_end 供调用方算等待。
        """
        text = (text or "").strip()
        if not text:
            return
        self.speaking_until = time.time() + 300      # 硬上限，异常也能收回
        try:
            return await self._say_inner(text, interrupt=interrupt, query=query)
        finally:
            self.speaking_until = 0.0
            self.last_speech_end = time.time()

    async def _say_inner(self, text, interrupt=True, query=""):
        """分段合成 + 顺序播放。默认 edge-tts，音色稳定。"""
        text = (text or "").strip()
        if not text:
            return
        # 长回答先压成一句口播。放在 release_hold 之前：
        # 压缩这几秒压制还在跑，小爱仍被按住，顺便补上原先的收手空窗。
        # 只有真的超过口播预算才压：预算本身就是"听说完刚好够用"的长度，
        # 短于它的回答压了只会更差，还白花两秒。
        if self.shrinker is not None and self.shrink_over > 0 \
                and len(text) > max(self.shrink_over, self.shrink_chars):
            raw_len = len(text)
            try:
                brief = await self.shrinker(text, self.shrink_chars,
                                            query=query)
            except Exception as e:
                log.warning("口播压缩失败，按原文播：%s", e)
                brief = ""
            if brief and len(brief) < raw_len:
                log.info("口播压缩 %d 字 → %d 字", raw_len, len(brief))
                text = brief
        # ★ 这里原本是 `await self.release_hold()`，等于「开始压制」和「解除压制」
        # 在同一条指令里首尾相接：压制刚起就被自己放掉，edge-tts 合成那一两秒
        # 完全没人按，小爱正好把对这句话的原生回答念出来，两句话叠着响
        # （2026-11-15 20:35 用户实测：「说了进入对话，小爱也会生成原生回答播报」）。
        # 现在只在真正要用设备 TTS 时才放手；edge 路径由 play_url 内部 release，
        # 压制一直持续到我们自己的音频推上去那一刻，中间不再留窗口。
        mode = str(self.cfg.speak.get("tts_mode") or "edge")
        # 云端已经判定不可用（连续失败）或强制局域网时，别再等小米 TTS 超时：
        # 直接用 edge-tts 合成、再由局域网通道推给设备，一句话不用等十几秒
        if mode == "xiaomi" and (self.prefer_lan or self._cloud_dead()):
            log.info("云端不可用，播报改用 edge-tts（局域网通道推流）")
            mode = "edge"
        if mode == "xiaomi":
            await self.release_hold()
        # 现读配置：换 TTS 通道不用重启容器，方便两个通道来回对比
        if mode == "xiaomi":
            # 原生 TTS 由设备自己合成，音量就是设备当前音量，中间没有推流音频，
            # 所以不需要播报时临时抬音量——抬了反而多出一次 15→28→15 的起伏。
            try:
                ret = await self.auth.mina.text_to_speech(self.device_id, text)
                verdict = self._tts_verdict(ret)
                if verdict is None:
                    # 3012 是设备回执超时，实际往往已经开口。判成失败去补 edge-tts
                    # 会把同一句念两遍，所以按"已播"处理、只等它念完。
                    log.warning("小米 TTS 送达未确认（3012），按已播处理，不补发")
                    await self._wait_native_done(text)
                    return ret
                if not verdict:
                    log.warning("小米 TTS 被拒绝: %s，改用 edge-tts", ret)
                else:
                    log.info("小米 TTS ok len=%d", len(text))
                    # ★ 必须等它念完再返回：调用方紧接着就要放歌（stop + play_url），
                    # 早一步就会把小爱正在念的这句话掐断（2026-11-08 实测）。
                    await self._wait_native_done(text)
                    return ret
            except Exception as e:
                # 3012 = 设备回执超时（"远程控制超时"）。命令其实已经送达，设备往往
                # 正在念，只是没在超时内回执。此时**绝不能**降级 edge-tts：
                #   1) 会把同一句念两遍；
                #   2) edge 每段尾部垫 PAD_TAIL=6 秒静音，一段 5 字的音频也有 7.8 秒，
                #      两段就是 14 秒，麦克风被白关十几秒（2026-11-20 21:54 实测：
                #      20 字的回答 say_ms=13965，就是这条路径）。
                # 这个错误是以异常形式抛上来的，payload 里 code=101、真正的 3012
                # 藏在 data.device_data 这个 JSON 字符串里，_tts_verdict 看不到，
                # 所以只能在这里按文本识别。
                msg = str(e)
                if "3012" in msg or "远程控制超时" in msg:
                    log.warning("小米 TTS 回执超时（3012），按已送达处理，不补 edge-tts")
                    try:
                        await self._wait_native_done(text)
                    except Exception:
                        pass
                    return None
                log.warning("小米 TTS 失败(%s)，改用 edge-tts", e)

        segs = split_text(text, self.max_seg, self.max_total)
        # 语音场景只需要"两段"：首段短，快速出声；其余合并成一大段，减少 stop/play 次数
        if len(segs) > 2:
            head = segs[0]
            # 直接拼接：每段本身以句末标点结尾，再加逗号会出现「了。，你」这种双标点
            tail = "".join(s for s in segs[1:] if s)
            segs = [head, tail] if tail else [head]
        log.info("播报 %d 段：%s", len(segs), " | ".join(segs))

        # ★ 先全部合成完，再开始播。
        # 原来是「边合成边播」：播完第 1 段才去合成第 2 段，只要第 2 段慢或失败，
        # 音箱就会把第 1 段当成待播内容反复循环（2026-10-28 14:53 实测被念了 42 秒）。
        paths = await asyncio.gather(*(self._tts_file(s) for s in segs))

        if not any(paths):
            log.warning("所有段合成失败，改用小米原生 TTS 兜底")
            await self.release_hold()
            try:
                return await self.auth.mina.text_to_speech(self.device_id, text)
            except Exception as e:
                log.warning("小米 TTS 兜底也失败: %s", e)
                return

        # ★ 合成全部成功之后再抬音量：合成失败率高的时候，别让音量白抬一趟
        prev_vol = await self._raise_volume_for_speech()
        try:
            for i, (seg, path) in enumerate(zip(segs, paths)):
                if not path:
                    log.warning("第 %d 段合成失败，跳过：%s", i + 1, seg[:20])
                    continue
                dur = mp3_duration(path) or (len(seg) * 0.22 + 0.8 + PAD_TAIL)
                await self.play_url(f"{self.public_base}/media/{os.path.basename(path)}",
                                    interrupt=(interrupt and i == 0))
                # ★ 小爱推 URL 时默认 loop=1（单曲循环），短音频播完不会自己停；
                # 而 player_set_loop(0) 只改 loop_type 字段、状态照样是 playing，
                # 所以只能自己到点掐断。
                #
                # 掐断点必须落在尾巴的静音里，否则会把这句话再念一遍（2026-11-07 实测）。
                # 1.5.4 是「语音时长 − 0.25 秒」固定值，遇上起播延迟就会踩进循环；
                # 1.5.6 改成「总长 − 3 秒」，安全但每条指令多等约 3 秒。
                # 现在先确认设备真的开播再计时，余量只需 0.8 秒，既不截断也不重复。
                await self._wait_speech(dur - PAD_TAIL)
                if i == len(segs) - 1:
                    await self.stop()
        finally:
            await self._restore_volume(prev_vol)
        self.last_spoke_at = time.time()

    async def _wait_speech(self, speech_dur):
        """等到这句念完（再留一点余量），不依赖设备起播延迟

        设备从收到 URL 到真正出声有 0.5~1.5 秒抖动，固定从推流时刻起算
        要么截断、要么白等。这里先用播放状态确认已开播，再按语音本身的时长计时。
        """
        t0 = time.time()
        started = None
        while time.time() - t0 < 3.0:
            if await self.is_playing():
                started = time.time()
                break
            await asyncio.sleep(0.15)
        if started is None:
            # 状态查询失败（设备没回报）：退回按推流时刻 + 一次查询延迟估算
            log.info("播报：未确认到开播状态，按推流时刻估算")
            started = t0 + 0.7
        remain = (speech_dur + 0.4) - (time.time() - started)
        if remain > 0:
            await asyncio.sleep(remain)

    @staticmethod
    def _tts_verdict(ret):
        """TTS 送达判定：True 已受理 / False 被拒 / None 未确认

        None 专给 3012（设备回执超时）：这种情形实际往往已经念了，
        当失败去补发 edge-tts 就会念两遍，所以单列一态。
        """
        if not isinstance(ret, dict) or not ret:
            return False
        data = ret.get("data") if isinstance(ret.get("data"), dict) else {}
        try:
            dcode = int(data.get("code")) if "code" in data else 0
        except (TypeError, ValueError):
            dcode = 0
        if dcode == 3012:
            return None
        if ret.get("code") not in (0, 101):
            return False
        return dcode == 0

    async def _wait_native_done(self, text):
        """等原生播报念完再返回

        原生 TTS 的时长拿不到，但设备状态会变：念的时候 status=1，念完回到 0。
        先确认进入播放态、再等它离开播放态，比按字数硬估准得多。
        万一起播没抓到（例如音乐同时在放，状态一直是 1），退回按字数估算，不会卡死。
        """
        # 这几个时间量不同机型/网络下不一样，全部走 config.timing：
        #   speech_char_ms  每字估算毫秒、speech_base_ms 固定开销、speech_min_ms 下限
        #   speech_margin_ms 估算外的余量、start_wait_ms 等进入播放态的上限、poll_ms 轮询间隔
        est = max(self._ms("speech_min_ms", 1200),
                  len(text) * self._ms("speech_char_ms", 200)
                  + self._ms("speech_base_ms", 1000))
        t0 = time.time()
        deadline = t0 + est + self._ms("speech_margin_ms", 2500)
        started = False
        muted = False
        started_at = 0.0
        false_hits = 0
        # 至少念过这么久才算「念完」。原先只要 started 之后查到一次空态就
        # return，6 个字那条 0.8 秒就判结束（2026-12-02 14:22:26 实测），
        # 后一句 stop + play 紧跟着来，尾音被切。取估算时长的 75% 作下限，
        # 并要求连续两次空态（避免云查询抖动误判）。
        # est 是秒；这里统一用秒比较，别再除以 1000（2026-12-02 实测写成
        # int(est*0.75) 后又被 /1000，保护等于没加，1.2 秒就判念完）。
        done_min = max(self._ms("speech_done_min_ms", 900), est * 0.75)
        try:
            while time.time() < deadline:
                # 单次查询给 1.2 秒上限：这条走米家云，设备忙时会拖到好几秒，
                # 一旦卡住整个循环就停在那里，最后只能按字数估算 —— 实测同一条
                # 22 字回复，能查到状态 5.6 秒，卡住时 9.5 秒（2026-11-20 22:37）。
                try:
                    playing = await asyncio.wait_for(self.is_playing(), timeout=1.2)
                except asyncio.TimeoutError:
                    playing = None
                if playing is True:
                    if not started:
                        started_at = time.time()
                    started = True
                    false_hits = 0
                    if not muted:
                        # 已经在念我们这句了：这期间原生插不进来（同一路播放器），
                        # 把压制停掉，ubus 全留给状态查询。否则每 0.2 秒一次 stop
                        # 会把状态查询挤掉，查不到就只能按字数估算 —— 实测同一条
                        # 22 字回复，能查到状态时 5.6 秒，查不到时 9.5 秒
                        # （2026-11-20 22:37 与 22:39 各一次）。
                        self._hold_mute = True
                        muted = True
                elif playing is False and started:
                    false_hits += 1
                    if (false_hits >= 2
                            and time.time() - started_at >= done_min):
                        log.info("原生播报念完（%.1fs）", time.time() - t0)
                        return
                else:
                    false_hits = 0
                if not started and time.time() - t0 > self._ms("start_wait_ms", 2000):
                    break                      # 一直没进入播放态，不再空等
                await asyncio.sleep(self._ms("poll_ms", 200))
            # 等待时长仍按字数估算：点歌链路已经不预播报了（2026-12-02），
            # 走到这里的都是「确实要念完」的话（闲聊、状态、错误提示），
            # 按上限截断只会让播报念到一半停住。仅把估算系数调到接近实际
            # 语速（config.timing.speech_char_ms 200）。
            remain = est - (time.time() - t0)
            if remain > 0:
                await asyncio.sleep(remain)
            log.info("原生播报按字数估算结束（%.1fs，%s）", time.time() - t0,
                     "已确认起播" if started else "未确认起播")
        finally:
            if muted:
                self._hold_mute = False

    def _pad_tail(self, path):
        """在合成结果后面接一段静音

        MP3 是逐帧编码的，直接按字节拼接即可；同采样率/声道下解码器能连着放。
        静音文件随代码分发（容器里没有 ffmpeg，没法现生成）。
        """
        if self._silence is None:
            try:
                with open(self.silence_path, "rb") as f:
                    self._silence = f.read()
            except OSError as e:
                log.warning("静音垫缺失（%s），跳过补静音：%s", self.silence_path, e)
                self._silence = b""
        if not self._silence:
            return
        try:
            with open(path, "ab") as f:
                f.write(self._silence)
        except OSError as e:
            log.warning("补静音失败：%s", e)

    async def _tts_file(self, text):
        """合成并缓存 mp3，返回本地路径"""
        import edge_tts

        # 音色每次现读配置：换音色不用重启容器，和 edge_volume 一个道理
        voice = self.resolve_voice()
        # 音量与静音垫都进缓存键：改过播报增益或垫长之后，旧文件不能继续复用，
        # 否则会出现「设置改了但声音没变」的假象。
        vol = str(self.cfg.speak.get("edge_volume") or "+100%")
        name = hashlib.md5(("%s|%s|%s|g1|pad%d" % (text, voice, vol, PAD_TAIL))
                           .encode()).hexdigest()[:16]
        path = os.path.join(self.static_dir, f"{name}.mp3")
        if os.path.isfile(path) and os.path.getsize(path) > 1024:
            return path
        # 先写 .part，成功后再原子改名：否则中途失败会留下半截文件，
        # 下次被当成"已缓存"直接播，永远错下去。
        tmp = f"{path}.part"
        try:
            await asyncio.wait_for(
                edge_tts.Communicate(text, voice, volume=vol).save(tmp),
                timeout=self.tts_timeout)
            if not os.path.isfile(tmp) or os.path.getsize(tmp) < 1024:
                raise RuntimeError("合成结果为空")
            self._pad_tail(tmp)
            os.replace(tmp, path)
            log.info("edge-tts 生成 %s (%d 字，总长 %.2fs)",
                     os.path.basename(path), len(text), mp3_duration(path) or 0)
            return path
        except asyncio.TimeoutError:
            log.warning("edge-tts 超时(%ss)，跳过该段", self.tts_timeout)
        except Exception as e:
            log.warning("edge-tts 合成失败: %s", e)
        finally:
            if os.path.isfile(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        return None

    # ---------- 应答音：先应一声，别让用户以为没听见 ----------
    async def confirm_then_hold(self, filename):
        """播一句极短的应答音，播完把压制接回来

        为什么需要：走 OpenClaw 时一轮要 12~15 秒才出声，这段时间小爱被
        pause 按住、我们也没声音，用户听到的是纯静默，会以为没唤醒、于是
        重复喊一遍，把上一轮直接顶掉（云端记录里同一个问题连问 5 次就是
        这么来的）。推一段预置 mp3 占住音频通道，既填了静默，也顺带把
        小爱可能漏出来的开头几个字顶掉。

        注意两点：
        - play_url 内部会 release_hold 并让 _audio_gen +1，压制循环随之收手，
          所以播完必须重新 start_hold，否则 agent 那 10 秒全程没人压。
        - 播的这 1~2 秒里若正式回答已经回来（gen 又变了），就不要再接压制，
          否则会把刚推上去的播报掐掉。
        """
        if not filename:
            return
        path = os.path.join(self.static_dir, filename)
        if not os.path.isfile(path):
            log.warning("应答音不存在，跳过：%s", path)
            return
        gen = self._audio_gen
        await self.play_url(self.media_url(filename), interrupt=False)
        dur = mp3_duration(path) or (1.0 + PAD_TAIL)
        # ★ 小爱推 URL 默认 loop=1（单曲循环），短音频播完不会自己停 —— 不掐就会
        # 把「好的，稍等」念到天荒地老（2026-11-11 17:35 实测）。这里和 say() 一样：
        # 音频尾部带 PAD_TAIL 秒静音，按"总长 − 静音"掐断，掐断点落在静音里，
        # 既不会漏出第二遍开头的字，也不会截断语音。
        await self._wait_speech(dur - PAD_TAIL)
        await self.stop()
        if self._audio_gen != gen + 1:
            log.info("应答音播完，但已有新音频，不再接压制")
            return
        self.start_hold()
        log.info("应答音播完（%.1fs），继续压制", dur)

    async def play_url(self, url, interrupt=True):
        # 先收手再推流：压制期间在飞的 pause 晚到会把这条播报掐掉
        await self.release_hold()
        self._audio_gen += 1          # 通知压制/连发：已经进入播自己的东西，别再发 stop
        if interrupt:
            await self.stop()
            await asyncio.sleep(0.2)
        # 云端已经连挂三次：别再等它超时，直接让设备自己来取地址
        if (self.prefer_lan or self._cloud_dead()) and self.lan.alive():
            if await self.lan.send("PLAY", url):
                log.info("局域网直连推流 %s", url)
                return {"code": 0, "lan": True}
        try:
            ret = await self.auth.mina.play_by_url(self.device_id, url)
            log.info("play_by_url %s -> %s", url, (ret or {}).get("code"))
            if self._ubus_ok(ret, "play_by_url"):
                self._cloud_ok()
                return ret
            self._cloud_fail += 1
        except Exception as e:
            log.warning("play_by_url 失败: %s", e)
            self._cloud_fail += 1
        # 云端发不出去（登录失效/网络断）：改走局域网直连，设备本地 ubus 能
        # 直接播 NAS 上的流，这条路完全不经米家
        if self.lan.alive() and await self.lan.send("PLAY", url):
            log.info("局域网直连推流 %s（云端不可用）", url)
            return {"code": 0, "lan": True}
        return None

    def media_url(self, filename):
        return f"{self.public_base}/media/{filename}"

    def media_url_for_track(self, track, start=0, sync_at=None):
        """曲目播放地址：用短 id，避免超长 URL 被设备拒绝

        后缀以小爱能识别的真实格式为准 —— 曲库里存在 .flac 其实是 OggS 的文件，
        按后缀发过去设备可能不认，这里先嗅一眼前 16 字节。

        start > 0 时带 ?start=秒，服务端会切一段从该秒开始的音频（断点续播）。
        设备不支持 seek，只能这样绕。

        设备不认的封装（ape/wma/wv/dsf 等）服务端会现场转 mp3，
        这里后缀必须同步改成 .mp3 —— 后缀不对，设备拿到 mp3 也照样不播。

        sync_at > 0 是组播对齐用的「放行时刻」（unix 秒）：服务端收到这条
        地址后压着不回声，到点才一起放行，几台音箱于是同时出声。
        """
        ext = sniff_ext(track.path) or os.path.splitext(track.path)[1].lower() or ".mp3"
        if transcode.bitrate_for(track.path, self.cfg, ext):
            ext = ".mp3"
        url = f"{self.public_base}/m/{track.tid}{ext}"
        qs = []
        if start and float(start) > 0:
            qs.append("start=%.3f" % float(start))
        if sync_at:
            qs.append("sync=%.3f" % float(sync_at))
        if qs:
            url += "?" + "&".join(qs)
        return url

    def media_url_for_path(self, path):
        """本地音乐文件的播放地址（token = base64 路径 + 原扩展名）

        小爱靠 URL 后缀判断音频格式，缺后缀会静默不播，所以必须带上。
        需要转码时同样改成 .mp3，理由同上。
        """
        ext = os.path.splitext(path)[1].lower() or ".mp3"
        if transcode.bitrate_for(path, self.cfg, sniff_ext(path) or ext):
            ext = ".mp3"
        token = base64.urlsafe_b64encode(path.encode("utf-8")).decode().rstrip("=")
        return f"{self.public_base}/audio/{token}{ext}"
