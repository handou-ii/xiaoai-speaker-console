"""会话模式：喊一次唤醒词，之后连着说，不用每句都喊名字。

这里只管**状态和文本判定**，不碰网络、不发声 —— 收在 listener.py，说在
speaker.py，唤醒在 waker.py。

为什么进入/退出只能靠文本：程序看不到「喊唤醒词」这个动作，只能等云端 ASR
把整句话写进对话记录（`小爱同学` 会一起带进来，见 rules.DEVICE_WAKE）。
所以「进入对话」这句本身也必须先被喊醒才能说出口。

空闲超时是硬要求，不是可选项：会话不退出，「放首歌」「定个闹钟」会被当成
聊天抢走，原生小爱就废了。
"""
import re
import time

from .rules import normalize, strip_device_wake

DEFAULT_IDLE = 45.0
# 「进入会话」的口语说法。用户不该背固定口令：只要是一句明确的「咱们聊会儿」
# 就该进去，而不是非得说「进入对话」四个字。
DEFAULT_ENTER = ["进入对话", "开始对话", "聊一会", "聊会儿", "聊聊",
                 "聊聊天", "说说话", "陪我聊", "陪我说话", "跟我聊", "唠嗑", "闲聊"]
DEFAULT_EXIT = ["退出对话", "结束对话", "不聊了", "别聊了", "退出聊天", "结束聊天",
                # 口语里的「你走开」也得算退出：2026-11-17 22:26 用户说「退下」，
                # 模型口头答「好，我退下了」，会话没退、又在 22:26:45 和 22:27:08
                # 主动问了两句。口头答应却不退，比不回应更让人困惑。
                "退下", "你走吧", "别说了", "不用说话了", "安静吧", "闭嘴"]

# 会话里安静太久时主动问的话（轮换用，别每次都同一句）。
# 只求把话头递回去，不替用户决定聊什么。
DEFAULT_PROACTIVE = [
    "还在吗？想聊什么接着说",
    "我这边听着呢，你说",
    "想到什么就说，我在",
]

# 「进入会话」这句话的宽松识别。
#
# 2026-11-16 01:22 实测：用户说「让小龙虾跟我连续对话」，剥掉唤醒词后剩
# 「跟我连续对话」，不在 enter_phrases 里（那条要求正文以短语开头，
# 而这里短语在句中），于是被当成聊天内容送进 OpenClaw，它回了一句
# 「"小龙虾"我这边还是查不到是什么」，用户连说两次都没进去。
# 所以这里按「动词前缀 + 连续 + 对话」的结构匹配，不再要求字面开头。
_SESSION_WAKE = r"(?:(?:让|问|跟|叫|找)?小龙虾[，,]?)?"
_SESSION_HEAD = (r"(?:(?:我)?(?:想|要)?(?:跟你|和你|跟|和)?(?:咱们|我们)?"
                 r"(?:进入|开始|打开|启动|来|跟我|和我|陪我|陪)?)")
_SESSION_TAIL = (r"(?:连续)?(?:对话|聊天|聊聊天|聊会儿|聊一会|聊聊|说说话|唠嗑|闲聊|说话)"
                 r"(?:吧|呗|啊|呀|好吗|好不好)?")
SESSION_CMD_RE = re.compile(rf"^{_SESSION_WAKE}{_SESSION_HEAD}{_SESSION_TAIL}$")


def cmd_re(names=None):
    """按当前 OpenClaw 的名字拼一条进入口令的正则。

    名字是配置项 router.openclaw_names（默认「小龙虾」），随时能改；
    写死在正则里的话，改名之后「让新名字跟我连续对话」就进不去，
    等于把模块的入口绑在了一个可变的词上。
    """
    names = [str(n).strip() for n in (names or []) if str(n).strip()]
    if not names:
        return SESSION_CMD_RE
    alt = "|".join(re.escape(n) for n in names)
    wake = rf"(?:(?:让|问|跟|叫|找)?(?:{alt})[，,]?)?"
    return re.compile(rf"^{wake}{_SESSION_HEAD}{_SESSION_TAIL}$")

# 进入/退出这两句要**短**。播报期间麦克风是关的（设备在说话就不听），
# 之前「在呢，你说，说完我会接着听。」实测占 3.7 秒，用户听完立刻接话会
# 正好落在这段里，那半句就丢了。压到两个字，开麦提前约 2.7 秒。
ENTER_REPLY = "在呢"
EXIT_REPLY = "好"

# 会话里的闲聊口径。和播放助手那套 LLM_SYSTEM 是两回事：
# 那个只许调工具，这个是正儿八经地说话。
#
# 三条约束都是实测踩出来的（2026-11-15 20:01 四轮对话）：
# ① 身份必须一句话说死 —— 三轮问了三次「你是谁」，答出三种口径
#    （「语音助手」「音箱里的助手」），越问越飘。
# ② 能力边界必须写明 —— 它答过「连了智能家具我就能帮你开关」，
#    而代码里根本没有家电控制接口（只有唤醒 5-5 和播/停），这是假承诺，
#    用户真说「关灯」它答应了却什么都不会发生。
# ③ 不许反问用户 —— 答过「我哪知道你是谁，你得告诉我名字才行」，
#    音箱里这种话很怪。
# ④ **不要用「能力只有」把闲聊一刀切掉**（2026-11-17 22:23 实证）：旧提示词写
#    「你的能力只有：播放音乐……遇到做不到的直接说做不到」，结果用户聊家常
#    连续被怼回「不能，我只能管放歌和音频这些」「日常聊天真做不到」四轮 ——
#    明明是模型能力够、提示词把它框死了。能力边界只对**具体动作**成立，
#    闲聊本身永远能做。
# 星期用固定表，不用 strftime('%A')：容器是 C locale，会输出 Wednesday。
_WEEKDAYS = "一二三四五六日"


def now_hint():
    """当前时间。模型没有时钟，不喂就只能回答「这块我看不到」。

    语音入口（router._to_llm）一直有注入，会话这条路漏了：2026-11-18 23:2x
    实测会话里问「现在几点了」答「我够不着时间」。放到这里由两条路径共用，
    router._now_hint 只做转发，免得两份实现各自漂移。
    每次调用现取，不用模块级常量 —— 长跑进程里常量会变成几天前的日期。
    """
    lt = time.localtime()
    return (
        "现在是 %d年%02d月%02d日 星期%s %02d:%02d。"
        "用户顺口问几点、今天几号、星期几，直接按这个答，"
        "不要说自己看不到时间。"
        % (lt.tm_year, lt.tm_mon, lt.tm_mday,
           _WEEKDAYS[lt.tm_wday], lt.tm_hour, lt.tm_min)
    )


# 2026-11-19 00:52 用户要求「让模型直出，不用加任何规则」：身份、口吻、
# 能力边界全部删空。system 里只留 now_hint() 的事实行，见 messages()。
#
# 2026-11-20 22:05 补回**一条**口语风格要求，原因不是要管住模型的人格，而是
# 播报时长：设备约 3.7 字/秒，system 全空时实测模型一次说 222 字，播 60 秒，
# 还会触发口播压缩（>130 字），压缩本身又要一次模型往返（实测 4 秒超时 + 1.6 秒
# 重试）。这条只约束「怎么说」（口语、简短、不要 Markdown），不约束身份与能力，
# 回答本身是完整的，不是截断。
# 实测对比（同一批问题，设备 3.7 字/秒，取平均字数）：
#   完全不给风格            222 字 / 播 60 秒，还会触发口播压缩（多花 5.6 秒）
#   「口语、一两句」         68~114 字 / 18~31 秒，能力类问题会顺口罗列
#   「两句 + 三十字以内」    24~25 字，但数字定死又变回「像被砍」
#   本条（不提数字，只要求简短） 平均 28 字（19~57）/ 约 8 秒，句子完整
# 要点：**不写具体字数**。定死数字会让模型按数字裁句子，听感反而生硬；
# 只要求「简短、能一句就一句、别罗列」，长度交给模型自己判断。
SPOKEN_STYLE = ("你在音箱里说话，口语、简短，能一句话说完就一句话；"
                "一般控制在 25 个字以内，最多不超过 40 个字 —— "
                "说长了对方要站着听好几秒，很拖节奏。"
                "不要罗列功能、不要分点、不要 Markdown、不要念出符号。"
                "用户在问「放的什么」「谁唱的」「还有几首」这类问题时，"
                "先查当前播放状态再回答，不要当成点歌去搜。")

CHAT_SYSTEM = SPOKEN_STYLE

# 会话里给模型带上工具的那一套口径。工具怎么用由 llmtools 的说明决定，
# 这里只加口语风格（同上，为播报时长，不为改人格）。
#
# 2026-11-28 追加「诚实」这一条，不是限制它调工具，而是相反：以前动作工具
# 成功后代码会灌一句「已经办好了…不要再调工具」，模型照做，把没办的第二件事
# 编成「大灯已经关掉」播了出去。现在允许它一直调，但也明说不许谎报结果。
SESSION_LLM_SYSTEM = (SPOKEN_STYLE +
                      "用户让你做的事，必须真的调用工具去做，一件事没做完就继续调；"
                      "工具没有返回成功，就不要说「已经做了」「已经关掉了」这类话。")

# 播报长度**不再截断**（2026-11-20 22:05 用户要求「不要留字数限制，不然感觉
# 很奇怪」）。此前限 22 字，模型常在一句话中间被切断，末尾挂个「…」，听起来
# 像话没说完 —— 比说得长更难受。
#
# 历史：40 → 22 → 0。40/22 都是为了压播报时长（设备约 3.7 字/秒，40 字约 11 秒），
# 但截断换来的时长优势抵不过听感损失，改为完全不截。
# 防超长的兜底仍在 speaker.say 的口播压缩（>130 字才触发，会改写而不是截断）。
MAX_REPLY_CHARS = 0

# 会话闲聊不再限制输出 token：截断同样会造成「半句话」。留 None 表示不发送
# 该参数，由模型自己决定长度。
MAX_REPLY_TOKENS = None

_PUNCT_HARD = "。！？；…"
_PUNCT_SOFT = "，、,"


def clip_reply(text, limit=MAX_REPLY_CHARS):
    """把要播的文本压到 limit 字以内，尽量在标点处断开，不截半句。

    规则（纯函数，便于单测）：
      1) 不超限：原样返回，只压掉多余空白；
      2) 前 limit 字里最后一个句末标点位置 >= limit/4：截到那里；
      3) 否则退到最后一个逗号、顿号，补一个句号；
      4) 都没有：硬截 limit 字再加省略号。
    第 3 条之所以还要卡 1/4，是为了避免「好。后面一大段」被截成只有两个字。
    """
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if limit <= 0 or len(t) <= limit:
        return t
    head = t[:limit]
    floor = max(1, limit // 4)
    hard = max((head.rfind(p) for p in _PUNCT_HARD), default=-1)
    if hard >= floor:
        return head[:hard + 1]
    soft = max((head.rfind(p) for p in _PUNCT_SOFT), default=-1)
    if soft >= floor:
        return head[:soft] + "。"
    return head + "…"

# 会话内保留多少条消息（user+assistant 合计）。太多了模型会跑题，太少了
# 「那明天呢」这种指代就接不上。
MAX_MESSAGES = 12


class Session:
    def __init__(self, cfg, clock=time.monotonic):
        s = (cfg.get("session") or {}) if cfg else {}
        # 进入口令里可以带「让<名字>」。名字属于 OpenClaw 模块的配置
        # （router.openclaw_names，默认「小龙虾」），不是控制台的常量：
        # 改了名字，这句口令也必须跟着认新的、不认旧的。
        _rcfg = (cfg.get("router") or {}) if cfg else {}
        _names = _rcfg.get("openclaw_names")
        self.openclaw_names = ([str(x).strip() for x in _names]
                               if isinstance(_names, list) else ["小龙虾"])
        self.openclaw_names = [x for x in self.openclaw_names if x]
        self._enter_re = cmd_re(self.openclaw_names)
        self.enabled = bool(s.get("enabled", True))
        self.idle_sec = float(s.get("idle_sec") or DEFAULT_IDLE)
        self.enter_phrases = self._phrases(s.get("enter"), DEFAULT_ENTER)
        self.exit_phrases = self._phrases(s.get("exit"), DEFAULT_EXIT)
        self.enter_reply = str(s.get("enter_reply") or ENTER_REPLY).strip()
        self.exit_reply = str(s.get("exit_reply") or EXIT_REPLY).strip()
        # 喊一句唤醒词就自动留在连续对话里。**默认关**。
        #
        # 2026-11-15 曾按用户要求设成默认开（「喊一句就进入，不用经过小爱」），
        # 当时只算了「少喊一次名字」的好处，没算代价：用户只是问一句天气、
        # 随口闲扯一句，并没说要接着聊，音箱也会继续听 45 秒、安静了还主动
        # 追问 —— 2026-11-18 15:22 用户的原话是「我没有让他连续对话就不需要
        # 监听」。监听必须由用户明确开口才建立，不能由程序替他决定。
        #
        # 现在的口径：
        #   · 默认单轮 —— 喊一次名字、答一句、结束，麦克风不再替用户开着；
        #   · 明确说「进入对话 / 跟我连续对话 / 陪我聊会儿 / 我们聊聊天」
        #     这类话，才进会话（见 SESSION_CMD_RE / DEFAULT_ENTER）；
        #   · 想让「喊一句就续听」回来：POST /api/session {"auto_enter": true}。
        self.auto_enter = bool(s.get("auto_enter", False))
        # 会话里要不要压住小爱自己的回答。默认**压**。
        #
        # 2026-11-15 19:40 曾默认关掉，因为当时会话聊天落到 OpenClaw，等模型
        # 要 6~18 秒，压制期间音箱一声不响像卡住。现在直连模型实测 2.0~2.6 秒，
        # 空档缩到可接受，而关掉压制的代价很明显：你说「进入对话」，小爱对它
        # 听到的这句话也会自己答一句，和我们的播报撞在一起，两句叠着响。
        # 想回到不压的行为：POST /api/session {"hold": false}，不用重装。
        self.hold = bool(s.get("hold", True))
        # 会话里主动搭话：安静 proactive_sec 秒就自己问一句，把麦克风重新打开，
        # 而不是干等着超时退出（2026-11-17 21:17 用户要求「我没明确退出，它可以
        # 反问我然后继续听」）。最多问 proactive_max 次，仍没人应就老实退出。
        # 正在放歌时不插话（见 main._session_watch）。
        self.proactive = bool(s.get("proactive", True))
        try:
            self.proactive_sec = max(5.0, float(s.get("proactive_sec", 20) or 20))
        except (TypeError, ValueError):
            self.proactive_sec = 20.0
        try:
            self.proactive_max = max(0, int(s.get("proactive_max", 2)))
        except (TypeError, ValueError):
            self.proactive_max = 2
        lines = s.get("proactive_lines")
        self.proactive_lines = [str(x).strip() for x in lines if str(x).strip()] \
            if isinstance(lines, list) else list(DEFAULT_PROACTIVE)
        if not self.proactive_lines:
            self.proactive_lines = list(DEFAULT_PROACTIVE)
        self._prompt_idx = 0
        # 对话记录（落盘的那一份）。由 main 在启动时挂进来，没挂也不影响会话。
        self.log = None
        self._clock = clock

        self.active = False
        self.started_at = 0.0
        self.last_at = 0.0
        self.turns = 0
        self.history = []
        self.last_reason = ""

    @staticmethod
    def _phrases(raw, fallback):
        items = raw if isinstance(raw, list) else None
        out = [normalize(str(x)) for x in (items or fallback)]
        out = [x for x in out if x]
        return out or [normalize(x) for x in fallback]

    # ---------- 判定 ----------
    @staticmethod
    def body(text):
        """剥掉「小爱同学」和标点后的正文"""
        return strip_device_wake(normalize(text)) or normalize(text)

    @staticmethod
    def _hit(body, phrases):
        """短句才算。长句里偶然出现同字不该触发 —— 「我不想进入对话这个话题」
        要是被当成进入指令，就变成没法说话了。"""
        for p in phrases:
            if body == p:
                return True
            if body.startswith(p) and len(body) <= len(p) + 2:
                return True
        return False

    def is_enter(self, text):
        if not self.enabled:
            return False
        body = self.body(text)
        if not body or len(body) > 12:
            return False
        if self._enter_re.match(body):
            return True
        return self._hit(body, self.enter_phrases)

    def is_exit(self, text):
        if not self.enabled:
            return False
        body = self.body(text)
        if not body or len(body) > 10:
            return False
        return self._hit(body, self.exit_phrases)

    # ---------- 状态 ----------
    def enter(self):
        self.active = True
        self.started_at = self.last_at = self._clock()
        self.turns = 0
        self.history = []
        self.last_reason = "进入"

    def exit(self, reason="退出"):
        was = self.active
        self.active = False
        self.history = []
        self.last_reason = reason
        return was

    def expired(self):
        return bool(self.active and self._clock() - self.last_at > self.idle_sec)

    def touch(self):
        self.last_at = self._clock()
        self.turns += 1

    def nudge(self):
        """主动搭话之后重置空闲计时。

        只改 last_at：不算一轮（不动 turns、不写对话记录），否则「它问了两次」
        会变成历史里的两个假回合，模型下次会把它们当成用户说过的话。
        """
        self.last_at = self._clock()

    def next_prompt(self):
        """取下一句主动搭话，轮换使用。"""
        if not self.proactive_lines:
            return ""
        line = self.proactive_lines[self._prompt_idx % len(self.proactive_lines)]
        self._prompt_idx += 1
        return line

    def idle_for(self):
        return 0.0 if not self.active else max(0.0, self._clock() - self.last_at)

    # ---------- 上下文 ----------
    def record(self, user, assistant, ms=0, to_log=False, item=None):
        """记一轮。to_log=True 的那几轮（只有纯模型聊天）同时写进落盘的对话记录。

        分开的理由：本地放歌/切歌那几轮不是「跟模型说的话」，
        塞进上文只会让模型以为自己在管音乐库。
        """
        if not (user or assistant):
            return
        if user:
            self.history.append({"role": "user", "content": str(user)})
        if assistant:
            self.history.append({"role": "assistant", "content": str(assistant)})
        if len(self.history) > MAX_MESSAGES:
            del self.history[:len(self.history) - MAX_MESSAGES]
        if to_log and self.log:
            # item 是拿到识别文本时先占的那条（main.handle 里 append 的）：
            # 传了它就补写回答，没传就照旧整条追加。
            if item is not None:
                self.log.fill(item, assistant, ms=ms, ok=bool(assistant))
            else:
                self.log.append(user, assistant, ms=ms, ok=bool(assistant))
        elif item is not None and self.log:
            # 本轮不是模型聊天，占位不该留在记录里
            self.log.remove(item)

    def messages(self, system=None, current=None):
        """整成模型要的 messages。current 是这一句还没进历史的提问 ——
        不传它的话，模型只能看到上一轮，等于每句都在答上上句。

        上文优先取落盘的对话记录：退出会话不清空、重启也还在，
        「那我刚才说的那个呢」才有东西可指。
        """
        # 只留时间这一条事实；system 为空时整条不发，别让模型收到一个空 system
        sysmsg = ((system or CHAT_SYSTEM) + "\n" + now_hint()).strip()
        msgs = [{"role": "system", "content": sysmsg}] if sysmsg else []
        # 一轮 = 一问一答两条，所以按条数折半算轮数
        hist = (self.log.messages(MAX_MESSAGES // 2) if self.log else self.history)
        msgs.extend(hist)
        if current:
            msgs.append({"role": "user", "content": str(current)})
        return msgs

    def status(self):
        return {
            "enabled": self.enabled,
            "active": self.active,
            "idle_sec": int(self.idle_sec),
            "idle_for": int(self.idle_for()),
            "turns": self.turns,
            "hold": self.hold,
            "auto_enter": self.auto_enter,
            "proactive": self.proactive,
            "proactive_sec": int(self.proactive_sec),
            "proactive_max": self.proactive_max,
            "log_turns": self.log.count() if self.log else 0,
            "enter": list(self.enter_phrases),
            "exit": list(self.exit_phrases),
            "last_reason": self.last_reason,
        }
