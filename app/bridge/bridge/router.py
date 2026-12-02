"""意图路由：能在本地做完的，绝不惊动 OpenClaw

处理顺序（命中即停）：

  1. 自定义固定指令  —— 用户在 WebUI 里配的（含"只播某个文件夹"这类固定动作）
  2. 内置指令        —— 播放/暂停/切歌/音量/顺序模式/状态，纯本地
  3. OpenClaw        —— 只剩"NAS 相关的问答与操作"这类真正需要 agent 的事

设计边界（重要）：
  * 播放链路 = 曲库检索 + 推流 + 队列推进，**全在 bridge 内完成**，
    speaker 只认小米账号的 serviceToken，跟 OpenClaw 有没有连上无关。
  * OpenClaw 不可用时的表现是「问 NAS 的事答不上来」，而不是「放不了歌」。
"""
import asyncio
import json
import logging
import os
import random
import re
import time
import uuid

from .rules import normalize, strip_device_wake
from .session import (SESSION_CMD_RE, SESSION_LLM_SYSTEM, MAX_REPLY_TOKENS,
                      clip_reply, now_hint)

log = logging.getLogger("router")

# Wake-on-LAN：目标机网卡地址与广播地址一律从配置读，代码里不留真实值。
# 配置位置：bridge/config.json 的 router.wol
#   {"mac": "AA:BB:CC:DD:EE:FF", "broadcast": "192.168.1.255", "ports": [9, 7]}
# 没填 mac 时这条指令只回一句提示，不发包。


_last_rescan = 0.0   # 上次强制重扫曲库的时间（节流用）

# 本地关键词只撞到这么少几首、又不是精确歌名/歌手/目录时，判为「弱匹配」，
# 交给模型复核。用命中数量当信号，而不是维护一张流派词表——新词、怪词
# （后摇、city pop、蒸汽波）都能落到这条规则里，不需要改代码。
WEAK_HITS = 5

# 没喊唤醒词时，什么样的句子值得当「设备控制」去做。
# 判据四条全中：有设备名词、有控制动词、短句、不是问句 —— 故意收窄。
# 放宽一点就会把小爱的日常对话一起接过来，那是用户明确不要的「劫持」；
# 收窄的代价只是恢复原来的「不处理」，不会更糟。
CTRL_NOUNS = ("灯", "台灯", "大灯", "床头灯", "日光灯", "空调", "风扇", "插座",
              "开关", "窗帘", "净化器", "加湿器", "热水器", "扫地机", "扫地机器人",
              "地暖", "浴霸", "晾衣架", "门锁", "摄像头", "电视", "音量")
CTRL_VERBS = ("打开", "开启", "关掉", "关闭", "关了", "开到", "调到", "调成",
              "调高", "调低", "调亮", "调暗", "设成", "设到", "切成", "启动",
              "停止", "开灯", "关灯")
CTRL_QUESTIONS = ("吗", "呢", "多少", "几", "在不在", "是不是", "怎么样", "为什么",
                  "什么时候", "有没有", "什么", "如何")

# AI 模型通道（直连 OpenAI 兼容端点 + 播放域工具）
LLM_BUDGET = 28.0        # 一次指令最多耗多久，超了就回落 OpenClaw
# 3 轮只够「搜一次 → 看目录 → 播」；米家要多一步「认设备 → 读状态 → 动手 → 说话」，
# 实测 3 轮会在「灯名对不上」时被掐断，最后只能回一句「没听明白」。
# 4 轮给模型留一次自己开口的机会，总时长仍由 LLM_BUDGET 卡住。
# 2026-11-28：4 → 6。一句话里两件事要「找设备→看属性→写属性→挑歌→回话」，
# 4 轮会在最后一步被掐断，用户听到的是「这句我没听明白」。模型可以自由调工具，
# 真正兜住时长的是 LLM_BUDGET，不是轮次。
LLM_MAX_ROUNDS = 6
LLM_CALL_TIMEOUT = 25.0  # 单轮模型往返上限（端点波动大，实测有 >20s）
# 会话里「这句话要不要带当前播放状态」的判断词。
# 只在用户问到播放时才注入：常驻注入的代价是模型每句都复述一遍
# 「这会儿放的是第 5 首 XXX」，一句「你好呀」被撑到 32 字、念 6.4 秒
# （2026-11-18 15:19 实测，整轮 9.5 秒）。
PLAY_HINTS = ("放", "播", "听", "歌", "曲", "切", "换", "暂停", "停",
              "音量", "第几首", "这首", "那首", "队列", "谁唱", "唱")


# 明确问时刻/日期才注入当前时间。命中面刻意收窄：「今天好累」里的「今天」
# 不能触发，否则模型会先报一遍时间再回答（2026-11-19 00:54 实测是这样）。
RE_ASKS_TIME = re.compile(
    r"(几号|几日|几月几号|星期几|礼拜几|周几|几点|什么时间|现在时间|"
    r"今天.{0,2}(号|日|星期|礼拜|周)|明天.{0,2}(号|星期|礼拜|周)|"
    r"昨天.{0,2}(号|星期|礼拜|周)|日期)")


def _asks_time(text):
    return bool(RE_ASKS_TIME.search(text or ""))
# 这些工具会真的改变播放状态；只有它们的成功才算"办完了"
ACTION_TOOLS = {"play_search", "play_folder", "play_track", "pick_by_vibe",
                "search_by_tags", "similar_to", "play_on_device",
                "control_on_device", "play_on_group", "control_group",
                "play_my_playlist", "play_daily", "play_online",
                "jump", "control", "set_mode", "set_volume", "speak",
                "play_history",
                "mi_set", "mi_do"}
# 2026-11-19 00:52 用户要求「让模型直出，不用加任何规则」。
# 原来这里写着身份、口吻、能力边界、底线三条 —— 全部删掉，system 里只留
# 运行时事实（当前时间、曲库概况），模型拿到用户原话自己判断怎么答。
# 工具怎么用由 llmtools 的 description 负责，那是功能说明不是约束。
LLM_SYSTEM = ""

# 播报口径：只约束「说多长、用什么形式」，不涉及人设、语气、话术内容，
# 所以和上面「直出」的约定不冲突。用户反馈过两次「回答能不能别太长」，
# 16:33:56 那条 302 字、带 markdown 清单的回答要念三十秒，念到一半
# 合成超时直接「播报失败」，整轮没出声 —— 这就是「太长导致没播报完」。
SPOKEN_STYLE = (
    "这是音箱语音播报，用户只能听、看不到文字。"
    "直接用口语短句回答，一两句话、50 字以内；"
    "不要列清单、不要分段、不要用 markdown 标记、不要复述用户的话。"
    "要做的事必须真的调用工具去做：暂停就调 control(pause)、切歌就调 "
    "control(next)、调音量就调 set_volume、放歌就调播放类工具；"
    "没有调用工具就不要说「已经做了」「已经暂停了」这类话。"
)


def _now_hint():
    """当前时间的措辞（实现见 session.now_hint，两条路径共用一份）。

    保留这个函数名是因为构建断言和调用点都在用它；逻辑不在这里，避免
    「语音入口 / 会话」两套时间说明各自演化、答出两种口径。
    """
    return now_hint()

# 需要交给 OpenClaw 的话题：都是"NAS 上有什么/怎么样"，本地曲库答不了
DEFAULT_OPENCLAW_KEYWORDS = [
    "nas", "硬盘", "磁盘", "存储", "空间", "容量", "内存", "cpu", "温度",
    "docker", "容器", "进程", "服务", "日志", "系统", "网络", "ip", "备份",
    "下载", "任务", "相册", "文件", "文件夹", "目录", "同步", "关机", "重启",
]

ACTION_TYPES = ["play", "play_folder", "play_track", "pause", "resume", "next",
                "prev", "stop", "volume", "mode", "say", "status", "rescan",
                "play_playlist", "play_daily", "play_online", "wake_pc", "openclaw"]

MODE_NAMES = {"seq": "顺序", "shuffle": "随机", "loop": "循环"}

# ---------- 内置指令 ----------
# 2026-11-19 02:00 用户要求「上一首、下一首、暂停、继续设为默认」：这四条属于
# 播放控制，不该依赖自定义指令表（commands.json）里有对应条目才生效，也不该
# 因为多说「播放」两个字就失效。
# 原来四条全是 ^动作词 开头，于是「播放上一首」匹配不上，被当成歌名「上一首」
# 拿去曲库搜，搜不到就回「没找到」（01:54:48 日志实证）。这里给这四条统一加
# 一层可选动词前缀与可选尾巴，只放宽它们；RE_STOP 与点歌解析不动。
# 前缀里刻意不含「再」：「再换一个」在下面另有换歌手的专门处理，不能被抢走。
_CTRL_PRE = r"^(?:(?:播放|放|来|给我放|请|麻烦)\s*)?"
_CTRL_TAIL = r"(?:歌曲|歌|音乐|一首|一下吧|一下|吧|呗|啊|呀|呢)?"
RE_PAUSE = re.compile(_CTRL_PRE + r"(暂停|暂停播放|先停|停一下|停一会儿|别放了|放一边|停停)" + _CTRL_TAIL)
RE_RESUME = re.compile(_CTRL_PRE + r"(继续|继续播|继续放|接着放|接着播|恢复|恢复播放|往下放)" + _CTRL_TAIL)
RE_NEXT = re.compile(_CTRL_PRE + r"(下一首|下首|下一个|切歌|换一首|换首歌|换一个|跳一首|过一首)" + _CTRL_TAIL)
RE_PREV = re.compile(_CTRL_PRE + r"(上一首|上首|上一个|前一首|回上一首|倒回去)" + _CTRL_TAIL)
RE_STOP = re.compile(r"^(停止|停止播放|停下|关掉音乐|关闭音乐|别唱了|关了|退出音乐|不听了)")
RE_STATUS = re.compile(r"(现在放的?是?什么|在放什么|放的什么|什么歌|播放状态|在播什么|放的是谁)")

# 会话模式：这句像不像「要放歌」。只认「动词+宾语」的结构，光有「放」字不算
# ——「放轻松」不是歌，「听听你的看法」也不是。
RE_PLAY_INTENT = re.compile(
    r"(播放|放|播|听)(一|几)?(首|点|些|个|张)?(歌|音乐|歌单|专辑|曲子|点)"
    r"|换一首|再来一首|随便放|来点音乐|放点音乐|单曲循环")
# 句首的播放动词：用来兜住「播放樱花草」这种「动词 + 具体名字」。
# 上面那条正则要求动词后面跟「歌/音乐/歌单」这类词，直接跟歌名就漏了。
RE_PLAY_VERB = re.compile(r"^(播放|放一下|放|播一下|播|听一下|听一点|听)")

# 跨设备点播：「让另一台播放音乐」「小爱音箱放首歌」「迷你音箱播放」。
# 「让/叫/请/帮/给」是可选的 —— 唤醒词剥离后经常只剩「迷你音箱播放」，
# 强制要求开头有「让」会漏。没有前缀时靠设备解析兜底：who 认不出设备就
# 返回 None，继续走原来的点播，不会误伤「播放音乐」「来点音乐」这类。
RE_CROSS = re.compile(
    r"^(?:(?:让|叫|请|帮|给)\s*)?(?P<who>[^，,。！？!?、]{1,14}?)\s*"
    r"(?:播放|放|来|唱|播)(?P<rest>.*)$")
# 指代「不是这一台」的说法。命中就取另一台（两台时就是唯一的那台）
XDEV_ALIASES = {
    "另一台", "另一个", "另外一个", "另外一台", "另一只", "另外那个",
    "那台", "那个", "旁边那台", "旁边那个", "隔壁那台", "别的",
}
# 这些「who」是说话人自己，不是设备
XDEV_SELF = {"我", "我们", "自己", "大家"}
RE_RESCAN = re.compile(r"(重新扫描|刷新曲库|重建索引|更新曲库|重新索引)")

# 本地唤醒词后面跟的到底是一首歌还是一个问句？
# 问句（「本地纳斯还有多少空间」）交给后台，其余当点播处理。
RE_QUESTION = re.compile(
    r"(多少|几个|几点|怎么|怎样|什么|为什么|哪|谁|是不是|能不能|可不可以|"
    r"有没有|如何|多久|多大|多远|吗|呢|帮我查|查一下|看看|告诉我)")
RE_VOL_SET = re.compile(r"(?:音量|声音|音量调到|音量调成)[^0-9]{0,4}(\d{1,3})")
RE_VOL_UP = re.compile(r"(大点声|大声点|大一点声|音量大点|音量调大|调大音量|声音大点|听不清)")
RE_VOL_DOWN = re.compile(r"(小点声|小声点|小一点声|音量小点|音量调小|调小音量|声音小点|太吵)")
RE_MODE_SEQ = re.compile(r"(顺序播放|按顺序|顺序放|顺序播)")
RE_MODE_SHUFFLE = re.compile(r"(随机播放|随机放|随便放|打乱)")
RE_MODE_LOOP = re.compile(r"(循环播放|单曲循环|一直循环|循环放)")
# 句尾的模式词：「三巨头早年 随机播放」这种把点播和模式揉在一起的说法，
# 切掉尾巴后剩下的当查询词；命中就直接按这个模式放，不要只切模式不放歌。
RE_MODE_TAIL = re.compile(r"(随机播放|随机放|随便放|打乱|顺序播放|顺序放|"
                          r"循环播放|单曲循环|循环放)\s*$")
# 查询词尾部常被 ASR 带上的类别词
RE_QUERY_TAIL = re.compile(r"(文件|歌曲|首歌|音乐|的歌)+$")
# 用户明确说了「去哪儿找」：在线 / 网上（口语里常带平台名，见下面的正则）。
# 有这层标记时不能在本地曲库里瞎搜 —— 「用网易云音乐播放薛之谦的歌」
# 剥完是「用网易云音乐播放薛之谦」，拿这句去搜本地必然落空，
# 最后退化成「没找到对得上的，先随便放点」（2026-11-25 实测）。
# 注意只认「平台名 + 播放意图」，光说「在线」两个字的闲聊不拦。
RE_ONLINE_HINT = re.compile(
    r"(网易云|网易音乐|网易|网抑云|qq音乐|QQ音乐|酷狗|酷我|咪咕"
    r"|在线播放|在线听|在线放|在线搜|网上放|网上听|网络上放"
    r"|云音乐|流媒体)")
# 把平台名从句子里摘掉，剩下的才是真正的搜索词
RE_ONLINE_STRIP = re.compile(
    r"(用|从|在|打开|通过)?\s*(网易云音乐|网易云|网易音乐|网易|网抑云"
    r"|qq音乐|QQ音乐|酷狗音乐|酷狗|酷我音乐|酷我|咪咕音乐|咪咕"
    r"|云音乐|流媒体|在线|网上|网络上)\s*(上|里|上面|里面)?\s*")
RE_PLAY = re.compile(
    r"^(播放|放一首|放点|放一下|放|来一首|来点|来一段|来|听一首|听点|听|"
    r"我想听|想听|唱一首|唱|整一首|整点)(.*)$")

# 查询词里要剥掉的尾巴/前缀
TRIM_HEAD = re.compile(r"^(一下|一点|一些|首|点|个|几首|些|的|吧|呗|啊|呀|呢|\s)+")
# 尾部要剥掉的东西：语气词 + 标点。ASR 几乎总会在句尾带「。」「？」，
# 不剥就会去曲库里找「陈奕迅。」这种带标点的名字，必然落空
# （实测「播放陈奕迅。」→「曲库里没有「陈奕迅。」」）。
TRIM_TAIL = re.compile(
    r"(的歌|歌曲|的音乐|音乐|歌|吧|呗|啊|呀|呢|好吗|好不好|[。！？，、；：.!?,;:~]+|\s)+$")

# 「播放本地许嵩歌曲」里的「本地」是来源修饰，不是曲库内容。不剥掉就会拿
# 「本地许嵩」去搜飞牛曲库，必然 0 条（2026-12-02 实测）。「在线/云端」同理，
# 点名平台的那种由 _online_query 另行处理，这里只管残留在搜索词前面的。
RE_SOURCE_PREFIX = re.compile(r"^(?:本地|在线|云端|网络上?)+")

# 用户说「播放回忆」时，唤醒词后面通常带一个播放动词；自定义指令里一般不会写。
# 匹配前先剥掉这层动词再做精确/开头比较，否则"三巨头早年歌曲"这种精确指令永远命中不了。
PLAY_LEAD = re.compile(
    r"^(?:请|帮我|给我|我想|想听|想|播放|放一首|放点|放一下|放|来一首|来点|来|"
    r"听一首|听点|听|唱一首|整一首|整点|整)+")

PLACEHOLDER = re.compile(r"\{(\w+)\}")

# 当查询词用的最短长度：一个字的词进曲库搜基本是噪音
_MIN_QUERY = 2


def _core(intent):
    """去掉说话时的播放动词，用于精确/开头匹配"""
    s = PLAY_LEAD.sub("", intent or "").strip()
    return s or (intent or "")



class Plan:
    """一次指令的处理计划：先说话，再动作（避免播报把刚起的音乐掐掉）"""

    def __init__(self, handled, reply="", action=None, source="local",
                 note="", detail=None, owns_playback=False, prefill=""):
        self.handled = handled
        self.reply = reply
        self.action = action
        self.source = source
        self.note = note
        self.detail = detail or {}
        # 这个动作会不会接管播放？会的话说完话不必把旧队列接回来
        self.owns_playback = owns_playback
        # source="chat" 时已经拿到的回答。会话里模型是「一次调用带工具」，
        # 它选了不动手就直接把这段文本交回来，不必再请求一次模型。
        self.prefill = prefill

    def as_dict(self):
        return {
            "handled": self.handled,
            "reply": self.reply,
            "source": self.source,
            "note": self.note,
            "detail": self.detail,
            "has_action": callable(self.action),
            "owns_playback": self.owns_playback,
        }


# 工具名 → 中文动作名。只用于「这一轮已经做了什么」的提示语，让模型
# 知道自己办完的是哪几件、还差哪几件，不是给用户看的。
_TOOL_ZH = {
    "play_search": "搜索并播放", "play_folder": "按目录播放",
    "play_track": "播放指定曲目", "pick_by_vibe": "按心情挑选",
    "search_by_tags": "按标签挑选", "similar_to": "找相似曲目",
    "play_on_device": "在另一台设备播放", "control_on_device": "控制另一台设备",
    "play_my_playlist": "播放我的歌单", "play_daily": "播放每日推荐",
    "play_online": "在线点播", "jump": "跳到指定曲目",
    "control": "播放控制", "set_mode": "切换播放模式",
    "set_volume": "调节音量", "speak": "播报一句话",
    "mi_set": "改米家设备属性", "mi_do": "执行米家设备动作",
    "scene_list": "查看场景", "scene_add": "建场景", "scene_del": "删场景",
    "scene_run": "试跑场景",
    "play_history": "放上次那首",
    "schedule_list": "查看定时", "schedule_add": "建定时", "schedule_del": "删定时",
}


def _nudge_after(done):
    """动作成功后递回给模型的一句。

    **绝不能封住工具**。用户一句话里经常有两件事（「关闭大灯并播放一首缓慢
    的歌」），以前这里写的是「已经办好了……不要再调工具」，模型照做 ——
    它只调了 pick_by_vibe，却被告诉「已经办好了」，于是把没做的关灯编成
    「大灯已经关掉」播了出去（2026-11-28 19:03 实测，回读大灯仍为亮）。
    现在改为：告诉它办完了哪几件，并明确还有没办的就继续调工具。

    但只放开不约束会走另一个极端：2026-11-28 19:47 实测，模型看到
    「还有没办的就继续调」，把已经放上的歌又 play_track 了一遍，同一首
    从头起了两次。所以额外点明「已完成的不要重复」。
    """
    names = []
    for name, _out in done or []:
        zh = _TOOL_ZH.get(name, name)
        if zh not in names:
            names.append(zh)
    done_txt = "、".join(names) if names else "（无）"
    tail = ""
    if any(n in ("play_search", "play_folder", "play_track", "pick_by_vibe",
                 "search_by_tags", "similar_to", "play_my_playlist",
                 "play_daily", "play_online", "play_on_device", "jump")
           for n, _ in done or []):
        tail = "歌已经在放了，不要再挑一遍、也不要再放一遍。"
    return ("这一轮你已经完成：%s。已经完成的不要再重复做。%s"
            "用户这句话里如果还有没办的事，现在继续调工具去办；"
            "全部办完之后，再用一句话回应用户，不要罗列歌名清单。"
            % (done_txt, tail))


# 完成态措辞。只用来识别「嘴上说做完了」，具体怎么处理见 _session_llm。
_CLAIM_DONE_RE = re.compile(
    r"(?:已经|已)(?:关掉|关闭|关了|打开|开了|开启|亮起|调好|调到|调成|"
    r"暂停|停止|停了|切到|切成|切好|放上|播放|设成)"
)
# 用户在问事而不是下命令（「你刚才把灯关了吗」），这种别拦，否则会误判。
_ASK_RE = re.compile(r"[?？]|吗|呢|什么|怎么|为啥|为什么|哪|几|多少|是不是|有没有")


def _claims_done(text):
    return bool(_CLAIM_DONE_RE.search(text or ""))


def _reply_from_tool(name, out):
    """按工具结果拼一句播报，不额外请求模型"""
    if not isinstance(out, dict):
        return "好"
    if out.get("spoken"):
        return str(out["spoken"])
    if not out.get("ok"):
        err = str(out.get("error") or "")
        # 内部错误不直接念给用户：工具返回的技术性提示（缺参数、字段不存在）
        # 念出来像机器故障，听感很差。只有已经是人话的那几种才原样播。
        human = ("曲库里没有", "没找到", "没有这一类", "目录不在曲库",
                 "现在没在放", "家里没有", "对得上好几台", "设备没",
                 "米家接口", "小米凭据", "需要说得更具体",
                 "只认开/关", "这个属性要数字", "是只读的", "缺少 did")
        if err and any(err.startswith(k) or k in err for k in human):
            return err
        log.info("工具失败话术已脱敏：%s", err[:80])
        return "这句我没听明白，再说一遍？"
    if name in ("play_search", "play_folder", "pick_by_vibe", "search_by_tags"):
        # 模型如果交代了它的理解（「80后常听的华语经典」），先念出来——
        # 猜错了用户能立刻纠正，而不是听完一片不知道哪来的歌
        # 只有模型确实做了推断（说明超过几个字）才念，避免「按安静的、节奏舒缓的歌」这种废话
        und = str(out.get("understanding") or "").strip()
        head = ("按%s，" % und) if len(und) >= 4 else ""
        return "%s放上了，%s，一共%s首" % (head, out.get("first") or "", out.get("count"))
    if name == "similar_to":
        return "找了 %s 首像《%s》的，先放%s" % (
            out.get("count"), out.get("based_on") or "", out.get("first") or "")
    if name == "play_track":
        return "放上了，%s" % (out.get("first") or "")
    if name == "jump":
        return "第 %s 首，%s" % (out.get("index"), out.get("now") or "")
    if name == "control":
        return str(out.get("done") or "好")
    if name == "set_mode":
        return "改成%s播放" % out.get("mode", "")
    if name == "set_volume":
        return "音量 %s" % out.get("volume")
    if name == "search_library":
        return "找到 %s 首" % out.get("count", 0)
    if name == "list_folders":
        return "曲库里有 %s 个目录" % out.get("count", 0)
    if name == "list_artists":
        return "曲库里有 %s 位歌手" % out.get("count", 0)
    # 米家：动作成功就把「哪台设备、变成了什么」念出来，别只回一个「好」
    if name in ("mi_set", "mi_do"):
        return str(out.get("done") or "好了")
    if name == "mi_devices":
        return "家里有 %s 台米家设备" % out.get("count", 0)
    if name == "mi_state":
        return "读到了"
    return "好"


def _quiet(result):
    """固定指令已经先出过声了：成功就别让 _run_plan 再补一句（会把刚起的
    音乐掐一下再续），失败照原样把 error 交出去 —— 那条路上全是人话。"""
    if isinstance(result, dict) and result.get("ok") and result.get("spoken"):
        result = dict(result)
        result.pop("spoken", None)
    return result


def _fill(tpl, **kw):
    def sub(m):
        return str(kw.get(m.group(1), m.group(0)))
    return PLACEHOLDER.sub(sub, tpl or "")


# --------------------------------------------------------------------------
class CommandStore:
    """自定义固定指令，落盘 conf/commands.json（跟着 conf 卷持久化）"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.path = cfg.abspath(cfg.router.get("commands_file") or "./conf/commands.json")
        self.items = []
        self.load()

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            self.items = [c for c in (data.get("commands") or []) if c.get("patterns")]
        except FileNotFoundError:
            self.items = []
        except Exception as e:
            log.warning("自定义指令读取失败：%s", e)
            self.items = []
        return self.items

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"commands": self.items}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)
        return True

    def list(self):
        return sorted(self.items, key=lambda c: -int(c.get("priority", 0)))

    def get(self, cid):
        for c in self.items:
            if c.get("id") == cid:
                return c
        return None

    def add(self, data):
        cmd = self._normalize(data, new=True)
        self.items.append(cmd)
        self.save()
        return cmd

    def update(self, cid, data):
        cur = self.get(cid)
        if not cur:
            return None
        cmd = self._normalize({**cur, **data, "id": cid}, new=False)
        self.items = [cmd if c.get("id") == cid else c for c in self.items]
        self.save()
        return cmd

    def delete(self, cid):
        before = len(self.items)
        self.items = [c for c in self.items if c.get("id") != cid]
        if len(self.items) != before:
            self.save()
            return True
        return False

    def _normalize(self, data, new):
        action = data.get("action") or {}
        atype = action.get("type") or "play"
        if atype not in ACTION_TYPES:
            raise ValueError(f"未知动作类型：{atype}")
        patterns = [str(p).strip() for p in (data.get("patterns") or []) if str(p).strip()]
        if not patterns:
            raise ValueError("至少需要一个触发词")
        match = data.get("match") or "contains"
        if match not in ("contains", "exact", "startswith", "regex"):
            raise ValueError(f"未知匹配方式：{match}")
        if match == "regex":
            for p in patterns:                       # 提前编译，坏正则当场报错
                re.compile(p)
        return {
            "id": data.get("id") or f"cmd_{uuid.uuid4().hex[:8]}",
            "name": (data.get("name") or patterns[0])[:40],
            "enabled": bool(data.get("enabled", True)),
            "match": match,
            "patterns": patterns[:12],
            "action": action,
            "reply": (data.get("reply") or "").strip(),
            "priority": int(data.get("priority", 50)),
            "created_at": data.get("created_at") or int(time.time()),
            "hit": int(data.get("hit", 0)),
        }


# --------------------------------------------------------------------------
class Router:
    def __init__(self, bridge):
        self.bridge = bridge
        self.cfg = bridge.cfg
        self.store = CommandStore(self.cfg)
        self.stats = {"local": 0, "custom": 0, "openclaw": 0, "fallback": 0, "llm": 0}
        self._wake_all = False
        self._pl_hint = ""            # 歌单名清单，给模型推理「说的是哪张」
        self._pl_hint_at = 0

    # ---------- 对外 ----------
    async def plan(self, intent, wake_hit=True, wake_scope=None, wake_name=None,
                   no_llm=False):
        """wake_scope: local = 本地唤醒词（只在本机做）；openclaw = 触发词（整句给 agent）

        no_llm: 只做固定指令与内置点播，不调模型。用于「设备自己配了直链模型」的
        情况 —— 模型那一步交给音响本机，控制台只负责指令与曲库。都不命中时返回
        handled=False，由调用方转给设备。
        """
        intent = (intent or "").strip()
        if not intent:
            # 只说唤醒词、没有具体内容（「播放本地歌曲」）：按「随便放点」处理。
            # 以前这里回一句「在呢，想听点什么？」，用户会以为它没听懂。
            if wake_scope != "openclaw":
                _m = self.bridge.player.mode
                if _m not in ("seq", "shuffle", "loop"):
                    _m = "shuffle"
                p = self._plan_play("", _m, 20, "", "local", "播放")
                if p and (p.detail or {}).get("first"):
                    self.stats["local"] += 1
                    return p
            return Plan(True, "在呢。", source="local")

        # 命中 OpenClaw 触发词（如「让小龙虾」「跟小龙虾说」）：整句转出去，
        # 不查固定指令、也不猜内置意图 —— 这两套唤醒词是互不相干的。
        if wake_scope == "openclaw":
            self._wake_all = True
            try:
                return self._to_openclaw(intent)
            finally:
                self._wake_all = False

        # 语音入口传进来的是整句（「让小笨蛋播放张学友」这种），先剥掉唤醒词。
        # 不剥的话，后面的曲库检索会拿整句去搜，必然落空 —— 实测
        # 「让小笨蛋播放张学友」搜不到，而「播放张学友」能命中。
        _m = getattr(self.bridge, "matcher", None)
        if _m is not None:
            _hit, _body = _m.match(intent)
            if _hit and _body:
                intent = _body

        # 跨设备点播不再用正则拦截：交给模型（play_on_device 工具）自己判断
        # 「另一台」「迷你音箱」指谁。正则只能覆盖写死的说法，ASR 一错就废。
        # 设备解析仍复用 _resolve_device（含 config 里的 aliases），模型和
        # 规则同一个口径。要回到老行为就把下面两行放开。
        # xdev = self._cross_device(intent)
        # if xdev:
        #     self.stats["local"] += 1
        #     return xdev

        # ★ 有模型时，下面这两段正则一律不跑（2026-11-28 用户定的原则）：
        # 规则只在「没有模型」时兜底；配了模型就该由模型推理意图。
        # 之前它们排在模型前面，把「播放在线每日推荐」剥成搜索词送去在线搜索，
        # 模型压根没被调用（实测返回 source=online）。
        # 保留 no_llm 的老行为：那是设备自己配了直链模型、控制台只判指令与
        # 点播，正则仍然要跑，否则点歌会全部落空。
        if not self._llm_first() or no_llm:
            # ★ 播放控制（下一首/上一首/暂停/继续/停止/音量）是固定动作，
            #   必须排在「播放XX = 点播」之前。否则「播放下一首」被当成歌名
            #   《下一首》去在线搜（2026-12-02 14:14 实测播了郭子潇的《下一首》），
            #   只说「下一首」反而正常 —— 就差「播放」两个字。
            _ctrl = await self._builtin(intent, play=False)
            if _ctrl:
                self.stats["local"] += 1
                return _ctrl

            # ★ 点名了平台（「用网易云音乐播放薛之谦的歌」）：本地优先，落空才走在线。
            # 必须排在自定义指令之前 —— 固定指令里的「周杰伦 / 许嵩 / 民谣」都是
            # contains 匹配，会把「网易云播放周杰伦」抢走、直接按本地文件夹放，
            # 「在线」两个字等于被吞掉（2026-11-25 实测）。
            # 歌单/每日推荐这类整单播放在 _online_query 里已经排除，不受影响。
            _online_q = self._online_query(intent)
            if _online_q:
                _local = self._local_first(_online_q)
                if _local:
                    self.stats["local"] += 1
                    return _local
                return self._plan_online("play_online",
                                         {"query": _online_q, "limit": 5},
                                         "", "online", "在线点播")

            # ★ 固定指令优先于直连点播（2026-11-30 用户定的优先级）。
            # 「播放周杰伦歌单」既有播放动词、又命中固定指令，原先直连点播先
            # return，规则一次都没跑到，last_name 兜底成「?」。
            # 点名平台那一步仍在更前面，所以「用网易云播放周杰伦」不受影响。
            # 2026-11-28 的原则不变：配了模型时整块都不跑，规则只留给没模型的情况；
            # 但没模型时固定指令就是第一顺位。
            plan = self._custom(intent)
            if plan:
                self.stats["custom"] += 1
                return plan

            # A direct play request names its target and has one predictable route:
            # local library first, then the online music service.  Do not let the
            # general chat model acknowledge it before any action has happened.
            # That was the "播放薛之谦" failure: a plausible "好的" was treated as
            # completion while the player queue stayed unchanged.
            if self._is_direct_play_request(intent):
                _raw = (intent or "").strip()
                for prefix in ("请帮我", "帮我", "给我", "请", "麻烦"):
                    if _raw.startswith(prefix):
                        _raw = _raw[len(prefix):].lstrip()
                        break
                q = RE_QUERY_TAIL.sub(
                    "", TRIM_TAIL.sub("", TRIM_HEAD.sub("", _raw))).strip()
                q = re.sub(
                    r"^(?:再|又|还)*(?:播放|放一首|放点|放|来一首|来点|来"
                    r"|听一首|听点|听|我想听|想听|唱|整一首|整点)+", "", q).strip()
                q = RE_QUERY_TAIL.sub("", TRIM_TAIL.sub("", q)).strip()
                if q:
                    _local = self._local_first(q)
                    if _local:
                        self.stats["local"] += 1
                        return _local
                    return self._plan_online("play_online",
                                             {"query": q, "limit": 5},
                                             "", "online", "本地落空后在线点播")

        # （普通问答的判断留到确认没有播放动词之后，见下面 no_llm 分支。）

        # 点名了 OpenClaw（例如「让小龙虾看一下…」）：直接转出去，不让控制台
        # 模型抢答。2026-11-29 12:35:59 实测「让小龙虾看一下控制台的网易云音乐
        # 为什么每日推荐没有更新今天的」被本地模型答成「我不能做到…看不到
        # 控制台页面」—— 模型优先排在前面，而句子里没有触发词前缀，
        # router.openclaw_keywords 也不含名字，于是没人认领这句。
        _onm = self.openclaw_name_hit(intent)
        if _onm:
            self.stats["openclaw"] += 1
            return self._to_openclaw(intent, reason="点名「%s」" % _onm)

        # 设备控制句（开/关灯、插座启停）先交米家，不进模型：
        # 模型会把「关闭床头灯」当成暂停播放 —— 2026-12-01 17:09 实测，
        # 歌被停了、灯没动，还白等 25 秒。必须排在「模型优先」之前，
        # 否则永远轮不到这里。
        if self.control_only(intent):
            _on = bool(getattr(self.cfg, "mijia_on", False))
            _r = None
            if _on:
                try:
                    from .llmtools import mi_quick
                    _r = await mi_quick(self.bridge, intent)
                except Exception as e:                 # noqa: BLE001
                    log.warning("米家直连失败：%s", str(e)[:100])
            if _r and _r.get("ok"):
                self.stats["mijia"] = self.stats.get("mijia", 0) + 1
                return Plan(True, _r.get("done") or "好",
                            source="mijia", note="米家")
            # 没开米家、名字对不上、写入失败：都不交给模型 —— 模型会把它
            # 当成「暂停播放」，歌停了灯却没动。如实说一句，别动播放器。
            _why = "米家还没启用，这句我做不了" if not _on else "没找到这台设备"
            log.info("设备控制句没执行：%s（%s）", intent, _why)
            return Plan(True, _why, source="mijia", note="米家未执行")

        # 模型优先：连「暂停/切歌/音量/状态」也由模型自己选工具，
        # 代码不再用正则替它判断这句话是命令还是提问。
        # no_llm 时跳过这一支，落到下面「纯正则 + 关键词检索」的完整路径，
        # 这样点歌仍然走控制台曲库 —— 只是最后不调模型。
        if self._llm_first() and not no_llm:
            # 剥掉「一些 / 来点 / 歌曲」后什么都不剩：这句话没有可理解的对象，
            # 直接随机放，没必要让模型跑一轮（7 秒变 0.03 秒）。
            # 注意这是结构判断（剥完是否为空），不是「句子里有没有某个词」。
            _bare = RE_QUERY_TAIL.sub(
                "", TRIM_TAIL.sub("", TRIM_HEAD.sub("", intent))).strip()
            # 「播放一些本地歌曲」剥完会剩下「播放一些本地」，里面没有可检索的对象。
            # 这里只是词形剥离（动词、量词、指代本地库的词），不涉及任何语义类别：
            # 全部剔掉后为空 = 这句话没有具体对象 = 随便放点。
            _bare = re.sub(
                r"(随便|随意|都行|什么都行|啥都行|一些|一点|点儿|几首|首歌"
                r"|歌曲|音乐|本地|纳斯|局域网|播放|来点|想听|要听"
                r"|首|点|个|些|的|歌)", "", _bare).strip()
            _bare = re.sub(r"^(放|来|听|要)+", "", _bare).strip()
            if not _bare:
                _m = self.bridge.player.mode
                if _m not in ("seq", "shuffle", "loop"):
                    _m = "shuffle"
                p = self._plan_play("", _m, 20, "", "local", "播放")
                if p and (p.detail or {}).get("first"):
                    self.stats["local"] += 1
                    return p
            plan = await self._to_llm(intent)
            if plan:
                return plan
            return self._llm_fallback(intent)

        # ---------- 没有配模型：纯正则 + 关键词检索（不转 agent）----------
        plan = await self._builtin(intent)
        if plan:
            self.stats["local"] += 1
            return plan
        # 「播放本地 晴天」这种：剥掉唤醒词后只剩歌名/歌手，没有动词，
        # 内置规则匹配不上。先当点播试一次，本地曲库能命中就本地放。
        _plain_question = bool(re.search(
            r"(怎么样|如何|你是谁|干什么|为什么|什么|多少|几点|天气|新闻)",
            intent or ""))
        if intent and not _plain_question and not RE_QUESTION.search(intent):
            _mode = self.bridge.player.mode
            if _mode not in ("seq", "shuffle", "loop"):
                _mode = "shuffle"
            _q = RE_QUERY_TAIL.sub("", TRIM_TAIL.sub("", TRIM_HEAD.sub("", intent))).strip()
            # 「再来点周杰伦的」剥完是「再来点周杰伦」，带着「再来点」去搜
            # 必然落空。这里再剥一层动词/副词前缀，剩不下东西就退回原句。
            _q2 = re.sub(
                r"^(?:再|又|还)*(?:来|放|听|要)*(?:点|一些|一点|几首)?",
                "", _q).strip()
            if _q2:
                _q = _q2
            if not _q:
                p = self._plan_play("", _mode, 20, "", "local", "播放")
                if p and (p.detail or {}).get("first"):
                    self.stats["local"] += 1
                    return p
            folder = self._folder_match(_q or intent)
            if folder:
                p = self._plan_play("", _mode, 30, "", "local", "播放", scope=folder)
                if p and (p.detail or {}).get("first"):
                    self.stats["local"] += 1
                    return p
            p = self._plan_play(_q or intent, _mode, 30, "", "local", "播放")
            if p and (p.detail or {}).get("first"):
                self.stats["local"] += 1
                return p
        # 指令与点播都没命中：设备配了直链模型就交给它回答，不做「随机放一批」
        if no_llm:
            return Plan(False, "", source="none")

        # 没配模型时的兜底（不转 OpenClaw）：
        # 短查询（像人名/歌名）就如实说没有；整句话（像"想听点有气氛的"）
        # 就随机放一批并说明，比只回一句"没有对应的固定指令"有用。
        _m = self.bridge.player.mode
        if _m not in ("seq", "shuffle", "loop"):
            _m = "shuffle"
        _qraw = RE_QUERY_TAIL.sub(
            "", TRIM_TAIL.sub("", TRIM_HEAD.sub("", intent or ""))).strip()
        # 判空用「剥干净」的版本；说"没有 X"时用 _qraw，免得把歌名/人名剥坏
        # （「海来阿木」里的"来"不能被当成动词剥掉）
        _qbare = re.sub(
            r"(随便|随意|都行|什么都行|啥都行|一些|一点|点儿|几首|首歌"
            r"|歌曲|音乐|本地|纳斯|局域网|播放|来点|想听|要听"
            r"|首|点|个|些|的|歌)", "", _qraw).strip()
        _qbare = re.sub(r"^(放|来|听|要)+", "", _qbare).strip()
        # 「再来点周杰伦的」剥完是「再周杰伦」，带着「再」去搜当然搜不到
        _qbare = re.sub(
            r"^(?:再|又|还)*(?:来|放|听|要)*(?:点|一些|一点|几首)?",
            "", _qbare).strip()
        if not _qbare:
            # 剥干净后什么都不剩（随便放点 / 播放一些歌曲）：就是让我放歌，
            # 正常播报即可，别加"没找到"这种丧气话。
            p = self._plan_play("", _m, 20, "", "local", "随便放点")
            if p and (p.detail or {}).get("first"):
                self.stats["local"] += 1
                return p
        if _qbare and len(_qbare) <= 8:
            # 「再换一首他的」「刚才那种再来点」这类指代：本地按字面搜不到，
            # 但记忆里知道上一首是谁的。纯本地接一下，不调模型、不等待。
            p = self._memory_followup(intent, _m)
            if p:
                self.stats["local"] += 1
                return p
        if _qbare and len(_qbare) <= 6:
            return Plan(True, "曲库里没有「%s」" % _qbare, source="local",
                        note="没找到")
        p = self._plan_play("", _m, 20,
                            "没找到对得上的，先随便放点", "local", "兜底随机")
        if p and (p.detail or {}).get("first"):
            self.stats["local"] += 1
            return p
        return Plan(True, self._local_only_tip(), source="local",
                    note="本地唤醒词：没有对应的固定指令")

    def _llm_fallback(self, intent):
        """模型没给出结论时的兜底：随机放，或直说没听清

        这里**不回到关键词检索**：模型失败时拿原句去撞歌名，会播出一批
        「字面上像、意思上不对」的歌（「安静的歌曲」→ 歌名带安静的那几首），
        用户会以为模型理解错了。宁可随机，也不给一个看起来对的结果。
        """
        try:
            p = self._plan_play("", self.bridge.player.mode or "shuffle", 20,
                                "这次没想好，先随机放 20 首", "llm", "模型无结论")
            if p and (p.detail or {}).get("first"):
                return p
        except Exception:
            log.exception("模型兜底随机播放失败")
        return Plan(True, "这句我没听明白，再说一遍？", source="llm",
                    note="模型无结论")

    # 「再换一首他的」「刚才那种再来点」这类指代词
    RE_FOLLOWUP = re.compile(
        r"(再换|换一|再来|继续放|还有吗|还有别的|他的|她的|它的"
        r"|这个歌手|那个歌手|这人|这位|刚才|刚刚|类似的|这种歌)")
    # 剥掉指代词与语气词后，还剩「具体对象」就不能拿历史顶替
    RE_FOLLOWUP_STRIP = re.compile(
        r"(再换一首|换一首|再换|换一|再来一首|再来|继续放|还有吗|还有别的"
        r"|这个歌手|那个歌手|这种歌|类似的|刚才|刚刚|这人|这位"
        r"|他的|她的|它的|放点|来点|听点|放|来|听|要|想"
        r"|一些|一点|几首|首歌|歌曲|音乐|本地|吧|啊|呀"
        r"|他|她|它|再|又|还|的|首|点|个|些)")

    def _memory_followup(self, intent, mode):
        """指代句的本地续播：从播放历史里取歌手，接着放同一人的歌

        为什么不用模型：这条路径是本地唤醒词，响应本来就该是一秒内。
        历史里已经知道「他」指谁，再交给模型只是多等五秒。
        """
        mem = getattr(self.bridge, "memory", None)
        if not mem:
            return None
        s = (intent or "").strip()
        if not s or not self.RE_FOLLOWUP.search(s):
            return None
        # 「再来点摇滚」剥完还剩「摇滚」——这是具体对象，本地没搜到就该
        # 如实说没有，不能拿历史里的周杰伦顶替
        if len(self.RE_FOLLOWUP_STRIP.sub("", s).strip()) >= 2:
            return None
        artist = self._last_artist(mem)
        if not artist:
            liked = mem._decayed("artist", 1, 1)
            artist = liked[0][0] if liked else ""
        if not artist:
            return None
        p = self._plan_play(artist, mode, 30, "", "local", "记忆续播")
        if p and (p.detail or {}).get("first"):
            log.info("记忆续播：%s（%s）", artist, s)
            return p
        return None

    @staticmethod
    def _last_artist(mem):
        """上一首是谁的。跳过被判定不喜欢的歌手，免得「再换一首」越换越烦"""
        try:
            disliked = {k for k, _, _ in mem._decayed("artist", -1, 3)}
            for _name, artist, action in mem.recent_plays(6):
                if not artist or artist == "?" or artist in disliked:
                    continue
                return artist
        except Exception:
            pass
        return ""

    @property
    def wake_local_intents(self):
        """不管命中哪个唤醒词都用内置意图本地处理（默认否）"""
        return bool(self.cfg.router.get("wake_local_intents"))

    @property
    def bare_enabled(self):
        """没带唤醒词时是否仍响应自定义指令（WebUI 开关，默认关）"""
        return bool(self.cfg.wake.get("bare_commands"))

    def bare_plan(self, text):
        """没叫唤醒词时的兜底：只认自定义指令

        为什么只认自定义指令：小爱会把用户的每句话都记进对话，如果内置的
        「播放X」也参与兜底，那么「播放周杰伦」这类本来该由小爱自己处理的请求
        会被一起劫持。自定义指令是用户显式建的，命中即代表「这句我就是要本地做」。
        """
        if not self.bare_enabled or not (text or "").strip():
            return None
        clean = strip_device_wake(normalize(text))
        if not clean:
            return None
        return self._custom(clean)

    def control_only(self, text):
        """没叫唤醒词时，这句是不是「明确的设备控制」

        只按形态判断，不查设备清单：米家凭据可能正好在冷却期，拿不到设备表
        时这条兜底也得能用。宁漏不错 —— 漏了只是回到原来的「不处理」。
        """
        t = strip_device_wake(normalize(text or ""))
        if not t or len(t) > 20:
            return False
        if any(q in t for q in CTRL_QUESTIONS):
            return False
        return (any(n in t for n in CTRL_NOUNS)
                and any(v in t for v in CTRL_VERBS))

    def preview(self, intent):
        """给 WebUI 的"指令测试"用：同步版本，只判断归属，不执行"""
        intent = (intent or "").strip()
        plan = self._custom(intent)
        source, reply, note = None, "", ""
        if plan:
            source, reply, note = plan.source, plan.reply, plan.note
        else:
            # 内置匹配是 async 的（可能要读音量），这里只做形态判断
            hit = self._builtin_match_only(intent)
            if hit:
                source, reply, note = "local", hit[1], hit[0]
            else:
                p = self._to_openclaw(intent, dry=True)
                source, reply, note = p.source, p.reply, p.note
        return {"intent": intent, "source": source, "reply": reply, "note": note}

    # ---------- 1. 自定义指令 ----------
    def _custom(self, intent):
        for c in self.store.list():
            if not c.get("enabled", True):
                continue
            if not self._match(c, intent):
                continue
            c["hit"] = int(c.get("hit", 0)) + 1
            try:
                self.store.save()
            except Exception:
                pass
            return self._build(c, intent)
        return None

    @staticmethod
    def _match(cmd, intent):
        how = cmd.get("match", "contains")
        core = _core(intent)
        for p in cmd["patterns"]:
            p_core = _core(p)
            if how == "exact" and (intent == p or core == p or core == p_core):
                return True
            if how == "startswith" and (intent.startswith(p)
                                        or core.startswith(p_core)):
                return True
            if how == "contains" and (p in intent or p_core in core):
                return True
            if how == "regex":
                try:
                    if re.search(p, intent):
                        return True
                except re.error:
                    continue
        return False

    async def _wake_pc(self):
        """直接发 Wake-on-LAN 魔术包唤醒局域网电脑，不经过 OpenClaw。"""
        import socket
        r = self.bridge.cfg.get("router")
        c = (r.get("wol") if isinstance(r, dict) else None) or {}
        mac = str(c.get("mac") or "").strip()
        bcast = str(c.get("broadcast") or "").strip() or "255.255.255.255"
        try:
            ports = [int(p) for p in (c.get("ports") or [9])]
        except (TypeError, ValueError):
            ports = [9]
        if not mac:
            log.warning("wake_pc: 未配置 router.wol.mac，跳过发送")
            return "开机指令没配置：请在 config.json 的 router.wol.mac 里填目标机网卡地址"
        targets = [("255.255.255.255", 9)]
        for p in ports:
            if (bcast, p) not in targets:
                targets.append((bcast, p))
        try:
            mb = bytes.fromhex(str(mac).replace(":", "").replace("-", "").replace(" ", ""))
        except ValueError:
            log.warning("wake_pc: MAC 配置不合法 %r", mac)
            return "MAC 地址配置不对"
        if len(mb) != 6:
            log.warning("wake_pc: MAC 长度不对 %r", mac)
            return "MAC 地址配置不对"
        payload = b"\xff" * 6 + mb * 16
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        ok = 0
        for addr, port in targets:
            try:
                sock.sendto(payload, (addr, port))
                ok += 1
            except OSError as exc:
                log.warning("wake_pc: 发送 %s:%s 失败 %s", addr, port, exc)
        sock.close()
        log.info("wake_pc: 魔术包已发往 %d/%d 个地址，MAC=%s***", ok, len(targets), mac[:8])
        return "开机包已发送" if ok else "开机包发送失败"

    def _build(self, cmd, intent):
        a = cmd.get("action") or {}
        atype = a.get("type", "play")
        name = cmd.get("name") or cmd["patterns"][0]
        reply = cmd.get("reply") or ""

        if atype == "openclaw":
            return Plan(False, source=f"custom:{cmd['id']}",
                        note=f"自定义指令「{name}」显式转给 OpenClaw",
                        detail={"command": name})

        if atype == "play":
            lim = a.get("limit")
            return self._plan_play(a.get("query", ""), a.get("mode", "shuffle"),
                                   int(lim) if lim is not None else 30, reply,
                                   f"custom:{cmd['id']}", name)

        if atype == "play_folder":
            # limit 留空 / 0 = 整个文件夹（不截断）
            lim = a.get("limit")
            q = str(a.get("query") or "").strip()
            scope = str(a.get("path") or "").strip()
            # 常见误填：把目录写进了「搜索词」。歌名不可能以 / 开头，
            # 见到就当文件夹用，否则会拿整条路径去匹配歌名、必然找不到。
            if not scope and q.startswith("/"):
                q, scope = "", q
            return self._plan_play(q, a.get("mode", "seq"),
                                   int(lim) if lim is not None else 0, reply,
                                   f"custom:{cmd['id']}", name, scope=scope)

        if atype == "play_track":
            t = self.bridge.library.get(a.get("id", ""))
            if not t:
                return Plan(True, "这首歌的索引没了，重新扫描一下曲库吧",
                            source=f"custom:{cmd['id']}")
            return Plan(True, reply or f"放{t.name}",
                        lambda: self.bridge.player.start_tracks([t], "one"),
                        source=f"custom:{cmd['id']}", note=f"固定曲目 {name}",
                        owns_playback=True)

        if atype in ("play_playlist", "play_daily", "play_online"):
            return self._plan_online(atype, a, reply, f"custom:{cmd['id']}", name)

        if atype == "volume":
            return self._plan_volume(a.get("value"), a.get("delta"), reply,
                                     f"custom:{cmd['id']}", name)

        if atype == "mode":
            return self._plan_mode(a.get("mode", "seq"), reply,
                                   f"custom:{cmd['id']}", name)

        if atype == "say":
            return Plan(True, reply or _fill(a.get("text", ""), query=intent),
                        source=f"custom:{cmd['id']}")

        simple = {"pause": ("pause", "好"), "resume": ("resume", "接着放"),
                  "next": ("next", "下一首"), "prev": ("prev", "上一首"),
                  "stop": ("stop", "停了")}
        if atype in simple:
            fn, word = simple[atype]
            # next()/prev() 不收 reason，pause()/resume()/stop() 收；
            # 统一传参会 TypeError（2026-10-31 21:34「播放下一首本地歌曲」就是这么挂的）
            if atype in ("pause", "resume", "stop"):
                action = lambda fn=fn: getattr(self.bridge.player, fn)(f"指令：{name}")
            else:
                action = lambda fn=fn: getattr(self.bridge.player, fn)()
            return Plan(True, reply or "", action,
                        source=f"custom:{cmd['id']}", note=name,
                        owns_playback=True)

        if atype == "status":
            return Plan(True, "", self._status_reply,
                        source=f"custom:{cmd['id']}", note=name)

        if atype == "wake_pc":
            return Plan(True, reply or "开机包已发送",
                        lambda: self._wake_pc(), source=f"custom:{cmd['id']}", note=name)

        if atype == "rescan":
            return Plan(True, reply or "正在重新扫曲库",
                        self.bridge.scan_library, source=f"custom:{cmd['id']}")

        return Plan(True, "这个指令的动作还没实现", source=f"custom:{cmd['id']}")

    # ---------- 2. 内置指令 ----------
    def _local_first(self, q):
        """点名了在线的说法，先看看本地有没有：有就本地放，没有才转在线。

        「本地有没有」沿用 _weak_local 那套口径，不另立标准：
          * 曲库完全搜不到            → 给在线
          * 只搜到零星几首、且 q 既不是歌名也不是歌手/目录名 → 给在线
            （这种多半是字面撞上了别的词，本地放出来不是用户要的）
          * 其余（真歌名、真歌手、真目录）→ 本地放
        返回 None 表示交给在线通道。
        """
        q = RE_SOURCE_PREFIX.sub("", (q or "").strip()).strip()
        if not q:
            return None
        try:
            mode = self.bridge.player.mode or "shuffle"
            if mode not in ("seq", "shuffle", "loop"):
                mode = "shuffle"
            tracks = self.bridge.library.pick(q, mode, 30)
            if not tracks:
                # 本地曲库 = 飞牛音乐的库（2026-12-02 用户明确）。文件索引
                # 为空只是「还没扫到/没配目录」，不代表飞牛里没有。
                p = self._fn_plan(q, 10)
                if p:
                    log.info("文件索引没有「%s」，交飞牛曲库（本地）", q)
                    return p
                log.info("点名在线：本地没有「%s」，转在线搜", q)
                return None
            if self._weak_local(q, tracks):
                log.info("点名在线：本地只零星命中 %d 首「%s」，转在线搜",
                         len(tracks), q)
                return None
            p = self._plan_play(q, mode, 30, "", "local", "本地优先")
            if p and (p.detail or {}).get("first"):
                log.info("点名在线：本地已有「%s」共 %d 首，优先放本地",
                         q, len(tracks))
                return p
            return None
        except Exception:
            log.exception("本地优先判断失败，转在线")
            return None

    def _fn_plan(self, q, limit=10):
        """按飞牛音乐曲库播 —— 它就是这个项目的本地曲库

        文件索引只是飞牛库的一份快照：装完没配 music.roots 时索引是 0 首，
        而飞牛里许嵩 93 首、周杰伦 189 首（2026-12-02 实测）。所以索引落空
        不等于「本地没有」，直接交给飞牛曲库，播出与归类都算「本地」。

        搜索与匹配都放在 action 里异步做（打本机 8790，但仍不该卡住正在
        推的音频流）。文案先出声，失败由 _run_plan 念 error。
        """
        fn = getattr(getattr(self.bridge, "player", None), "online", None)
        if fn is None:
            return None
        from .llmtools import online_search_play

        async def run():
            return _quiet(await online_search_play(self.bridge, q, limit))

        # 不预先播「为你播放X」：搜索一两秒就出结果，预先念一遍等于让用户
        # 多等一次 TTS（36 字实测 13 秒，2026-12-02 16:07）。歌开始放本身
        # 就是反馈，搜不到时由 _run_plan 念 error。
        return Plan(True, "", run, source="local",
                    note="本地曲库（飞牛音乐）", owns_playback=True,
                    detail={"query": q, "provider": "fn"})

    def _online_query(self, intent):
        """用户是不是明确要求去在线曲库找；是就返回干净的搜索词。

        返回 "" 表示没提到平台，「薛之谦」表示要拿它去在线曲库搜。
        判据只看「平台名」，不看「在线」这种泛词 —— 后者在闲聊里太常见
        （「你在不在线」），会误伤。

        去掉平台名之后还要再过一遍动词/类别词剥离，否则「用网易云音乐播放
        薛之谦的歌」会剩「播放薛之谦」，拿去搜歌名同样搜不到。
        """
        if not RE_ONLINE_HINT.search(intent):
            return ""
        # 歌单 / 每日推荐这类是「按整单放」，不是搜歌。它们也常带「网易」字样
        # （「播放我的网易歌单」），不走在线搜索分支，交给固定指令处理。
        if re.search(r"(歌单|每日推荐|今天听什么|我喜欢的音乐|收藏)", intent):
            return ""
        q = RE_ONLINE_STRIP.sub("", intent)
        q = TRIM_HEAD.sub("", q)
        q = TRIM_TAIL.sub("", q)
        q = RE_QUERY_TAIL.sub("", q).strip()
        # 剥掉残留的动词前缀（播放/放/来点/我想听…）
        q = re.sub(r"^(?:再|又|还)*(?:播放|放一首|放点|放|来一首|来点|来"
                   r"|听一首|听点|听|我想听|想听|唱|整一首|整点)+", "", q).strip()
        q = TRIM_HEAD.sub("", q)
        q = TRIM_TAIL.sub("", q).strip()
        # 只剩「歌/音乐」这类空壳词 = 没说具体听什么，交给「随便放」处理
        bare = re.sub(r"(歌曲|首歌|音乐|歌|点|些|的|首|个)", "", q).strip()
        if not bare or len(bare) < _MIN_QUERY:
            return ""
        return q

    @staticmethod
    def _is_direct_play_request(intent):
        """Whether the sentence is a play command with an explicit target."""
        text = (intent or "").strip()
        # Allow politeness such as "请/帮我/给我" before the play verb.  Strip
        # it only for classification; the query extractor below does the same.
        for prefix in ("请", "帮我", "给我", "请帮我", "麻烦"):
            if text.startswith(prefix):
                text = text[len(prefix):].lstrip()
                break
        m = RE_PLAY_VERB.match(text)
        if not m:
            return False
        target = text[m.end():].strip()
        if len(target) < _MIN_QUERY or RE_QUESTION.search(target):
            return False
        # Bare categories still mean "play something"; they intentionally go
        # through the existing local random-play path.
        bare = re.sub(r"(歌曲|首歌|音乐|歌|点|些|的|首|个|随便|随机)", "", target).strip()
        return len(bare) >= _MIN_QUERY

    def _builtin_match_only(self, intent):
        """预览用的形态判断（不查音量）"""
        for rx, tag in ((RE_PAUSE, "pause"), (RE_RESUME, "resume"),
                        (RE_NEXT, "next"), (RE_PREV, "prev"), (RE_STOP, "stop")):
            if rx.search(intent):
                return tag, {"pause": "先停一下", "resume": "接着放",
                             "next": "换下一首", "prev": "回上一首",
                             "stop": "好，停了"}[tag]
        if RE_VOL_SET.search(intent):
            return "volume", "调音量"
        if RE_VOL_UP.search(intent) or RE_VOL_DOWN.search(intent):
            return "volume", "调音量"
        if RE_MODE_SEQ.search(intent) or RE_MODE_SHUFFLE.search(intent) \
                or RE_MODE_LOOP.search(intent):
            # 「随便放点」「随机放几首歌」本质是「放歌」而不是「切播放模式」，
            # 真正想切模式时说的是「改成顺序播放」这类，句子里不会有 点/歌/曲/首。
            if not re.search(r"(点|歌|曲|首|听)", intent):
                return "mode", "切换播放模式"
        if RE_STATUS.search(intent):
            return "status", ""
        if RE_RESCAN.search(intent):
            return "rescan", "重新扫曲库"
        m = RE_PLAY.match(intent)
        if m:
            q = TRIM_TAIL.sub("", TRIM_HEAD.sub("", m.group(2).strip()))
            return "play", f"播放「{q}」" if q else "播放"
        return None

    async def _builtin(self, intent, play=True):
        """play=False 时只处理命令词（暂停/切歌/音量/模式/状态），不判"播放什么" """
        # 控制类不垫话：动作本身就是反馈，念一句要多等 2-3 秒 TTS
        # （2026-12-02 16:20 实测「下一首」4 秒）。失败仍会念 error。
        if RE_PAUSE.search(intent):
            return Plan(True, "", lambda: self.bridge.player.pause("语音暂停"),
                        owns_playback=True)
        if RE_RESUME.search(intent):
            return Plan(True, "", lambda: self.bridge.player.resume("语音恢复"),
                        owns_playback=True)
        if RE_NEXT.search(intent):
            return Plan(True, "", lambda: self.bridge.player.next(),
                        owns_playback=True)
        if RE_PREV.search(intent):
            return Plan(True, "", lambda: self.bridge.player.prev(),
                        owns_playback=True)
        if RE_STOP.search(intent):
            return Plan(True, "", lambda: self.bridge.player.stop("语音停止"),
                        owns_playback=True)

        m = RE_VOL_SET.search(intent)
        if m:
            return self._plan_volume(int(m.group(1)), None, "", "local", "音量")
        if RE_VOL_UP.search(intent):
            return self._plan_volume(None, 10, "", "local", "调大")
        if RE_VOL_DOWN.search(intent):
            return self._plan_volume(None, -10, "", "local", "调小")

        # 「歌名 + 随机播放」一口气说完（「播放本地三巨头早年歌曲文件随机播放」）：
        # 先把尾部的模式词切掉，剩下的当查询词，本地搜到就按这个模式直接放。
        # 只切模式不放歌是错的——用户明显是想边放边随机。
        mm = RE_MODE_TAIL.search(intent)
        if mm and mm.start() >= 2:
            q = TRIM_TAIL.sub("", TRIM_HEAD.sub("", intent[:mm.start()]))
            q = RE_QUERY_TAIL.sub("", q).strip()
            if len(q) >= _MIN_QUERY:
                w = mm.group(1)
                mode = ("shuffle" if ("随机" in w or "打乱" in w)
                        else "loop" if "循环" in w else "seq")
                p = self._plan_play(q, mode, 30, "", "local", "播放")
                if (p.detail or {}).get("first"):
                    return p

        # 「随便放点」「随机放几首歌」是让我放歌，不是切换播放模式；
        # 真正要切模式说的是「改成顺序播放」这种，句中不会有点/歌/曲/首/听。
        if not re.search(r"(点|歌|曲|首|听)", intent):
            if RE_MODE_SEQ.search(intent):
                return self._plan_mode("seq", "", "local", "顺序播放")
            if RE_MODE_SHUFFLE.search(intent):
                return self._plan_mode("shuffle", "", "local", "随机播放")
            if RE_MODE_LOOP.search(intent):
                return self._plan_mode("loop", "", "local", "循环播放")

        if RE_STATUS.search(intent):
            return Plan(True, "", self._status_reply)
        if RE_RESCAN.search(intent):
            return Plan(True, "正在重新扫曲库", self.bridge.scan_library)

        if not play:
            return None              # 「播放什么」交给模型，命令词到此为止

        m = RE_PLAY.match(intent)
        if m:
            q = TRIM_TAIL.sub("", TRIM_HEAD.sub("", m.group(2).strip()))
            if q and self._weak_local(q, self.bridge.library.pick(q, "shuffle", 30)):
                return None          # 命中太弱，交给模型复核
            mode = self.bridge.player.mode or "shuffle"
            if mode not in ("seq", "shuffle", "loop"):
                mode = "shuffle"
            if not q:
                # 没有对象就别反问了（这句多半就是「播放一些歌曲」）：
                # 直接随机放 20 首，比问一句再等一轮更省事。
                p = self._plan_play("", mode, 20, "", "local", "播放")
                if p and (p.detail or {}).get("first"):
                    return p
                return Plan(True, "想听什么？可以说歌手名或者直接说随便放点",
                            source="local", note="缺查询词")
            return self._plan_play(q, mode, 30, "", "local", "播放")
        return None

    # ---------- 计划构造 ----------
    def _llm_first(self):
        """模型优先：意图判断全交模型，代码只保留固定指令与命令词

        配置 llm.first=false 可回到「规则先判、模型兜底」的老行为。
        """
        llm = getattr(self.bridge, "llm", None)
        if not llm or not getattr(llm, "enabled", False) or not llm.configured:
            return False
        c = self.bridge.cfg.get("llm") or {}
        return c.get("first", True) is not False

    def _catalog_hint(self):
        """把曲库概况压成一段提示，省掉模型先查目录/流派那一轮"""
        now = time.time()
        if getattr(self, "_cat_at", 0) and now - self._cat_at < 300:
            return self._cat
        lib = self.bridge.library
        try:
            lib.scan()
            gs = lib.genres()[:10]
            dirs = []
            seen = set()
            for t in lib.tracks:
                d = os.path.basename(os.path.dirname(t.path))
                if d and d not in seen:
                    seen.add(d)
                    dirs.append(d)
                if len(dirs) >= 18:
                    break
            arts = {}
            for t in lib.tracks:
                if t.artist:
                    arts[t.artist] = arts.get(t.artist, 0) + 1
            top = sorted(arts.items(), key=lambda kv: -kv[1])[:15]
            self._cat = ("曲库概况（共 %d 首）：\n流派：%s\n目录：%s\n歌手：%s" % (
                len(lib.tracks),
                "、".join("%s%d首" % (g, c) for g, c in gs) or "（无标签）",
                "、".join(dirs),
                "、".join("%s%d首" % (a, c) for a, c in top)))
        except Exception:
            self._cat = ""
        self._cat_at = now
        return self._cat

    async def _playlist_hint(self, intent):
        """把歌单名清单交给模型，让它自己推理「知线回忆」指哪一张

        语音把歌单名听成同音字是常态（主线→只限/执行，支线→知线）。
        不让模型看见名单，它就只能拿错名字去调工具，失败后再把候选念给
        用户反问 —— 这不是推理，是把判断推回用户。名单 5 分钟缓存，
        取不到（没登录/网络不通）就不注入，不影响别的指令。
        """
        q = intent or ""
        if not any(k in q for k in ("歌单", "网易", "飞牛")):
            return ""
        now = time.time()
        if self._pl_hint_at and now - self._pl_hint_at < 300:
            return self._pl_hint
        ne = getattr(getattr(self.bridge, "player", None), "online", None)
        if ne is None:
            return ""
        try:
            pls = await asyncio.to_thread(ne.playlists)
        except Exception as e:                   # noqa: BLE001
            log.warning("取歌单名单失败：%s", str(e)[:60])
            return ""
        names = [p.get("name") or "" for p in (pls or []) if p.get("name")]
        if not names:
            return ""
        self._pl_hint = ("用户的歌单（飞牛音乐里的，语音常把名字听成同音字，"
                         "按发音和字面自己对应成最像的那张，不要反问用户）：%s"
                         % "、".join(names))
        self._pl_hint_at = now
        return self._pl_hint

    def _folder_match(self, q):
        """q 是不是某个目录名 → 返回该目录；「民谣」「纯音乐」这类直接按目录播更准"""
        q = (q or "").strip().lower()
        if len(q) < 2:
            return ""
        try:
            for t in self.bridge.library.tracks:
                d = os.path.dirname(t.path)
                if os.path.basename(d).lower() == q:
                    return d
        except Exception:
            pass
        return ""

    def _weak_local(self, q, tracks):
        """本地关键词匹配太弱 → 让模型复核

        判据（全部满足才算弱）：
          * 只命中很少几首（< WEAK_HITS）
          * q 不是某首歌的名字、也不是某个歌手名
          * q 没有出现在任何目录名里
        精确点歌、按歌手放、按目录放都不受影响。
        """
        q = (q or "").strip()
        if not q or len(tracks) >= WEAK_HITS:
            return False
        try:
            for t in self.bridge.library.tracks:
                if (t.name or "").strip() == q or (t.artist or "").strip() == q:
                    return False
                if q in os.path.dirname(t.path):
                    return False
        except Exception:
            pass
        return True

    # ---------- 跨设备点播 ----------
    def _cross_device(self, intent):
        """「让另一台播放音乐」→ 在目标设备上播，回话留在当前设备

        只在配了两台以上时生效；单设备直接返回 None，走原来的点播路径。
        纯规则匹配，不依赖模型 —— 没配模型也照常工作。
        """
        ctxs = getattr(self.bridge, "_ctxs", None) or {}
        if len(ctxs) < 2:
            return None
        m = RE_CROSS.match(intent)
        if not m:
            return None
        who = (m.group("who") or "").strip()
        rest = (m.group("rest") or "").strip()
        # 「播放音乐。」的句号必须去掉：带标点去搜歌必然落空，结果就是
        # 只回一句「让小爱音箱mini放」却没有音乐（2026-11-21 19:06 实测）。
        rest = rest.strip("。！？，、；：.!?,;:~ \t\u3000")
        # 泛词当空查询处理，走随机播放；这些词拿去检索同样搜不到
        if rest in ("音乐", "歌", "歌曲", "歌儿", "点歌", "点音乐", "听歌", "听听"):
            rest = ""
        if not who or who in XDEV_SELF:
            return None
        got = self._resolve_device(who, ctxs)
        if not got:
            return None
        did, ctx = got
        cur = getattr(self.bridge, "_cur_did", "") or str(
            self.cfg.device.get("device_id") or "")
        if did == cur:
            return None            # 说的就是这一台，走普通点播
        pl = ctx.get("player")
        if pl is None:
            return None
        mode = getattr(pl, "mode", "shuffle")
        if mode not in ("seq", "shuffle", "loop"):
            mode = "shuffle"
        p = self._plan_play(rest, mode, 20, "", "local", "跨设备播放", player=pl)
        if not p:
            return None
        name = ctx.get("name") or who
        first = (p.detail or {}).get("first") or ""
        # 当前这台并没有被顶掉：_plan_play 默认 owns_playback=True，
        # 那会让 _speak 播完不把音乐接回来 —— 表现就是「喊一句，正在放的歌停了」。
        p.owns_playback = False
        cur_pl = self.bridge.player
        busy = bool(getattr(cur_pl, "queue", None)) and getattr(cur_pl, "cursor", -1) >= 0
        if not first:
            # 一首都没找到：保留 _plan_play 的「本地没找到「xx」」，
            # 别改成「让XX放」—— 那是假动作，说完却没声音
            if busy:
                p.reply = ""
            p.detail["device"] = did
            p.detail["device_name"] = name
            p.detail["cross"] = True
            return p
        # 正在放歌就干脆不插话：一句「让小爱音箱mini放，晴天」会把音乐按停几秒，
        # 而另一台已经响起来了，本身就是反馈。
        p.reply = "" if busy else f"让{name}放，{first}"
        p.detail["device"] = did
        p.detail["device_name"] = name
        p.detail["cross"] = True
        log.info("跨设备点播：%s → %s（%s）", who, name, rest or "随便放")
        return p

    def _resolve_device(self, who, ctxs):
        """把「另一台」「小爱音箱」「mini」解析成 (device_id, ctx)"""
        cur = getattr(self.bridge, "_cur_did", "") or str(
            self.cfg.device.get("device_id") or "")
        # 「另一台音响」「另外那个喇叭」也算指代：只对「另一/另外/旁边/隔壁」
        # 这几种做前缀匹配，「那个小爱音箱」这类还是走下面的名字匹配
        if who in XDEV_ALIASES or who.startswith(("另一", "另外", "旁边", "隔壁")):
            for did, c in ctxs.items():
                if did != cur:
                    return did, c
            return None
        named = [(did, c) for did, c in ctxs.items() if c.get("name")]
        # 显式别名优先：config 里 device.aliases 配的（「迷你音箱」「mini」等）。
        # 光靠名字包含匹配对不上 —— 「迷你音箱」和「小爱音箱mini」没有公共子串。
        for did, c in ctxs.items():
            for al in (c.get("aliases") or []):
                al = str(al).strip()
                if al and al == who:
                    return did, c
        # 全名优先：「小爱音箱」要落到 LX06，不能被「小爱音箱mini」抢走
        for did, c in named:
            if c["name"] == who:
                return did, c
        hits = [(did, c) for did, c in named
                if who in c["name"] or c["name"] in who]
        if hits:
            hits.sort(key=lambda x: len(x[1]["name"]))
            return hits[0]
        # 最后一道兜底：ASR 把「另一台」听成「让你一台」「两0一台」这种。
        # 只要称呼里同时有「音箱/音响」和指代词（一/那/个/别），就当另一台。
        # 精确名和别名都在前面判过了，不会抢走「小爱音箱」这种正常说法。
        if any(k in who for k in ("音箱", "音响", "喇叭")) and any(
                k in who for k in ("一", "那", "个", "别", "另")):
            for did, c in ctxs.items():
                if did != cur:
                    return did, c
        return None

    def _plan_play(self, query, mode, limit, reply, source, note, scope=None,
                   player=None):
        """limit<=0 = 不限（整个文件夹 / 整个曲库）

        player：在哪台上播。默认当前设备；跨设备点播时传目标设备的 player，
        这样动作里不用来回切上下文（lambda 是延迟执行的，切了也会错）。
        """
        lib = self.bridge.library
        limit = int(limit or 0)
        if scope:
            tracks = lib.search_in(scope, query, limit,
                                   shuffle=(mode == "shuffle"))
        elif query:
            tracks = lib.pick(query, mode, limit)
            if not tracks:
                # 找不到就重扫一次再试：agent 刚下载的歌还没进索引。
                # 但要节流——每条失败指令都扫全库是白费 IO（60 秒内只扫一次）。
                global _last_rescan
                if time.time() - _last_rescan > 60:
                    _last_rescan = time.time()
                    # 先看目录有没有变化：曲库没动时重扫要 13–110 秒，纯浪费。
                    # 只有文件数或最近修改时间变了才真的重建索引。
                    snap = lib.snapshot()
                    prev = getattr(self, "_lib_snap", None)
                    if prev is None:
                        # 第一次只记下来，不扫：刚启动时索引本来就是新的
                        self._lib_snap = snap
                    elif snap != prev:
                        self._lib_snap = snap
                        try:
                            n = lib.scan(True)
                            log.info("曲库有变化，重扫（%d 首）后重试：%s", n, query)
                            tracks = lib.pick(query, mode, limit)
                        except Exception:
                            log.exception("重扫曲库失败")
                    else:
                        log.info("曲库无变化，跳过重扫：%s", query)
        else:
            tracks = lib.random_pick(limit)
        if not tracks:
            tip = (f"这个文件夹里没有歌" if scope and query
                   else f"本地没找到「{query}」")
            return Plan(True, tip, source=source, note=note,
                        detail={"query": query, "scope": scope})
        first = getattr(tracks[0], "pretty", None) or str(tracks[0])
        count = len(tracks)
        mode_name = MODE_NAMES.get(mode, "随机")
        text = reply or (f"为你播放{first}，一共{count}首" if count > 1
                         else f"为你播放{first}")
        text = _fill(text, now=first, count=count, query=query,
                     mode=mode_name)
        pl = player or self.bridge.player
        return Plan(True, text,
                    lambda: pl.start_tracks(list(tracks), mode),
                    source=source, note=note, owns_playback=True,
                    detail={"query": query, "count": count, "mode": mode,
                            "scope": scope, "first": first})

    def _plan_online(self, atype, a, reply, source, note):
        """在线三档固定指令：播歌单 / 每日推荐 / 在线搜播。

        取歌单要打网络（几百毫秒，慢时一秒多），所以真正干活放在 action 里
        异步做，绝不能在 _build 里同步等 —— 那会把整条事件循环连同正在推的
        音频流一起卡住。这句话先按模板出声；成功不再补话（补话会打断刚起
        的音乐），失败由 _run_plan 念 error，那条路上全是人话。
        """
        from .llmtools import online_playlist, online_daily, online_search_play

        nm = str(a.get("name") or "").strip()
        q = str(a.get("query") or "").strip()
        mode = a.get("mode") if a.get("mode") in ("seq", "shuffle", "loop") else "seq"

        if atype == "play_playlist":
            # 不再念默认文案：取歌单一两秒就起播，先念一句等于让用户多等
            # 一次 TTS（2026-12-02 16:20 实测「播放周杰伦」固定指令 5.3 秒）。
            # 用户自己在规则里填了 reply 才念。
            text = reply or ""
            detail = {"playlist": nm, "online": True}

            async def run():
                return _quiet(await online_playlist(self.bridge, nm, mode))
        elif atype == "play_daily":
            text = reply or ""
            detail = {"daily": True, "online": True}

            async def run():
                return _quiet(await online_daily(self.bridge, mode))
        else:
            if not q:
                return Plan(True, "这条在线指令还没填搜索词，先在控制台补上",
                            source=source, note=note,
                            detail={"error": "no query", "online": True})
            try:
                limit = int(a.get("limit") or 5)
            except (TypeError, ValueError):
                limit = 5
            text = reply or ""
            detail = {"query": q, "limit": limit, "online": True}
            # 按歌手搜时会连播几首，随机模式才有意义；单曲无所谓
            m2 = mode if mode != "seq" else ""

            async def run():
                return _quiet(await online_search_play(self.bridge, q, limit, m2))

        # 在线动作拿不到 {count}/{now}（还没取歌单），给空串让花括号消失，
        # 免得把「{count}」原样念出来
        text = _fill(text, query=q or nm, mode=MODE_NAMES.get(mode, "顺序"),
                     count="", now="")
        return Plan(True, text, run, source=source, note=f"固定指令 {note}",
                    owns_playback=True, detail=detail)

    def _plan_volume(self, value, delta, reply, source, note):
        async def run():
            cur = None
            if delta is not None:
                st = await self.bridge.speaker.get_state(ttl=0)
                cur = st.get("volume")
                if cur is None:
                    cur = 30
            target = value if value is not None else max(0, min(100, int(cur) + delta))
            return await self.bridge.speaker.set_volume(target)

        target = value
        if delta is not None:
            target = f"{'+' if delta > 0 else ''}{delta}"
        return Plan(True, reply or (f"音量{target}" if value is not None else "调一下音量"),
                    run, source=source, note=note,
                    detail={"volume": value, "delta": delta})

    def _plan_mode(self, mode, reply, source="local", note=""):
        async def run():
            await self.bridge.player.set_mode(mode)
            return {"ok": True, "mode": mode}

        name = MODE_NAMES.get(mode, mode)
        return Plan(True, reply or f"改成{name}播放", run, source=source,
                    note=note, detail={"mode": mode})

    async def _status_reply(self):
        p = self.bridge.player.status()
        if not p.get("playing"):
            return {"ok": True, "spoken": "现在没在放"}
        spoken = f"正在放{p['artist']}的{p['title']}，第{p['index']}首，共{p['total']}首"
        return {"ok": True, "spoken": spoken}

    # ---------- 2.5 直连模型（带播放工具） ----------
    async def _to_llm(self, intent):
        """交给直连模型 + 播放域工具。返回 None = 它没给出结论，调用方回落

        分工：模型只负责「选哪个工具、填什么参数」，话术由本地按工具结果拼，
        因此成功路径只有一轮模型往返（约 5 秒），不会为了寒暄多等一次。
        参数不合法会在 llmtools 里被拒，模型拿不到文件 / 系统 / 网络能力。
        """
        llm = getattr(self.bridge, "llm", None)
        if not llm or not getattr(llm, "enabled", False) or not llm.configured:
            return None
        from .llmtools import TOOLS, run_tool, dumps, tools_for
        tools = tools_for(self.bridge)

        cat = self._catalog_hint()
        # 2026-11-19 00:52 用户要求「让模型直出，不用加任何规则」。
        # 事实只在用得上的时候给：常驻一条时间，模型会把「现在是几点」当成
        # 开场白，问「讲个冷笑话」也先报一遍时间（00:54 实测）。
        # 所以时间只在明确问到时刻/日期时注入，播放概况只在提到放歌时注入，
        # 其余情况 system 为空，模型拿到原话直接答。
        facts = []
        if _asks_time(intent):
            facts.append(_now_hint())
        if any(k in intent for k in PLAY_HINTS) and cat:
            facts.append(cat)
        # 歌单名必须让模型看见：它得先知道「你有支线回忆」，
        # 才能把「知线回忆」理解成这张单，而不是拿错名字去撞工具。
        _pl = await self._playlist_hint(intent)
        if _pl:
            facts.append(_pl)
        facts = "\n".join(x for x in facts if (x or "").strip()).strip()
        # 播报口径：只约束「说多长、什么形式」，不设人设、不规定话术，
        # 和「让模型直出」不冲突。之前 system 完全为空，模型按默认习惯
        # 展开成三百多字的清单，音箱要念三十秒；实测 16:33:56 那条
        # 302 字，念到一半合成超时（30 秒 ubus 超时）直接「播报失败」，
        # 用户听到的就是「回答太长，都没播报完」。
        msgs = [{"role": "system", "content": (SPOKEN_STYLE + "\n" + facts).strip()}]
        # 记忆单独一条 user。带上说明是为了防注入，但也算一种约束；
        # 直出模式下只给原文，让模型自己判断这些是哪来的。
        mem = ""
        try:
            m = getattr(self.bridge, "memory", None)
            mem = m.context() if m else ""
        except Exception:
            mem = ""
        if mem:
            log.info("注入记忆 %d 字", len(mem))
            msgs.append({"role": "user", "content": mem})
        msgs.append({"role": "user", "content": intent})
        spoken = ""
        called = False
        last = None                      # 最近一次工具结果 (name, out)
        last_action = None               # 最近一次「动作类」结果，收尾优先用它
        done = []                        # 本轮所有成功的动作类结果（给 _nudge_after 用）
        claim_retried = False            # 假成功只补问一次，别死循环
        retry_left = 2                   # 「名字被听错」这类可纠正失败的重试次数
        deadline = time.time() + LLM_BUDGET
        for _ in range(LLM_MAX_ROUNDS):
            left = deadline - time.time()
            if left <= 1.0:
                break
            r = await llm.chat_tools(msgs, tools, timeout=min(left, LLM_CALL_TIMEOUT))
            if not r.get("ok"):
                # 工具已经执行过就别回落：否则同一个动作会被 OpenClaw 再做一遍
                if called:
                    log.warning("llm 第二轮失败（%s），直接用工具结果收尾", r.get("error"))
                    break
                log.warning("llm 调用失败（%s），回落本地兜底随机播放", r.get("error"))
                return None
            msg = r.get("message") or {}
            calls = msg.get("tool_calls") or []
            if not calls:
                text = (msg.get("content") or "").strip()
                if text:
                    spoken = text
                # 假成功拦截：整轮一次动作工具都没调，却说「已经关掉/已暂停」，
                # 而用户这句是命令不是问句 → 补问一轮，让它真去调工具，或者
                # 改成如实回答。2026-11-28 实测过「说关灯其实没关」。
                if (text and not claim_retried and last_action is None
                        and _claims_done(text) and not _ASK_RE.search(intent)
                        and time.time() < deadline - 2.0):
                    claim_retried = True
                    log.warning("模型声称已完成但本轮未调动作工具：%r", text[:60])
                    msgs.append({"role": "assistant", "content": text})
                    msgs.append({"role": "user", "content":
                                 "你这一轮一次工具都没调用，却说已经办好了。"
                                 "要办就现在调用工具去办；办不了就如实说办不了，"
                                 "不要说已经做了。"})
                    spoken = ""
                    continue
                break
            called = True
            msgs.append({"role": "assistant",
                         "content": msg.get("content") or "",
                         "tool_calls": calls})
            for c in calls:
                fn = c.get("function") or {}
                name = fn.get("name") or ""
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    args = {}
                try:
                    out = await run_tool(name, args, self.bridge)
                except Exception as e:
                    log.exception("llm 工具执行失败：%s", name)
                    out = {"ok": False, "error": str(e)[:80]}
                log.info("llm 工具 %s %s → %s", name, dumps(args)[:100],
                         dumps(out)[:120])
                last = (name, out)
                if name in ACTION_TOOLS:
                    last_action = (name, out)
                    if out.get("ok"):
                        done.append((name, out))
                msgs.append({"role": "tool", "tool_call_id": c.get("id") or "",
                             "content": dumps(out)})
            # 模型判定进/退会话：交给主流程，这里不拼话术 ——
            # 招呼语取 session.enter_reply（配置里那份），改配置就换词。
            if last and last[0] == "enter_session" and last[1].get("ok"):
                _mode = str(last[1].get("session") or "chat").lower()
                _src = "session_exit" if _mode == "exit" else "session_enter"
                self.stats["llm"] = self.stats.get("llm", 0) + 1
                return Plan(True, "", source=_src, note="模型判定：%s" % _mode)
            if last and last[1].get("ok") and last[0] in ACTION_TOOLS:
                # 命中太弱（weak）不算办好：给模型再看一眼目录的机会
                if last[1].get("weak") and time.time() < deadline - 2.0:
                    msgs.append({"role": "user",
                                 "content": "结果 weak=true，先看看目录里有没有更合适的类别，"
                                            "没有就直说没有。"})
                    continue
                # ★ 给模型一次自己开口的机会。以前这里直接 break 用
                # _reply_from_tool 拼模板，用户听到的永远是「让XX放，歌名」，
                # 模型完全没有表达空间，看着就像没有推理（2026-11-21 19:11）。
                # 它刚办完事，知道放了什么，让它自己说一句更像人。
                if time.time() < deadline - 2.5:
                    msgs.append({"role": "user", "content": _nudge_after(done)})
                    continue
                spoken = _reply_from_tool(*last)
                break
            # 可自动纠正的失败：语音把名字听成同音字（「主线回忆」→「只限回忆」）。
            # 只把候选念回去等于把活推给用户，这里明说「自己挑一个再试」。
            if last and not last[1].get("ok") and last[1].get("retry"):
                if retry_left > 0 and time.time() < deadline - 2.0:
                    retry_left -= 1
                    log.info("工具 %s 返回可纠正的失败，让模型自己挑一个重试", last[0])
                    msgs.append({"role": "user", "content":
                                 "这个失败你自己能纠正：用户说的名字多半是语音转写错的同音字。"
                                 "从返回的 candidates 里按发音或字形挑最接近的一个，"
                                 "把它的完整名字原样填进参数，再调一次同一个工具；"
                                 "一个都不像再如实说明，不要拿候选去反问用户。"})
                    continue
                # 提示用完了还改不对：收尾，别让模型在同一个错名字上打转到超时
                spoken = _reply_from_tool(*last)
                break
            # 查询类工具（列目录、列歌手、搜歌）只是给模型看的资料，
            # 成功也不能收尾，必须再给它一轮去决定播什么
            if last and time.time() < deadline - 2.0:
                continue
            if last:
                spoken = _reply_from_tool(*last)
                break
        if not called and not spoken:
            return None
        if not spoken:
            # 只查了目录/流派就没下文（比如模型超时），不能拿「曲库里有 55 个目录」
            # 当回答：要么用真播过的结果，要么让它重说
            if last_action:
                spoken = _reply_from_tool(*last_action)
            else:
                spoken = "这句我没听明白，再说一遍？"
        self.stats["llm"] = self.stats.get("llm", 0) + 1
        return Plan(True, spoken or "好", source="llm", note="AI 模型")

    # ---------- 3. OpenClaw ----------
    def openclaw_names(self):
        """句子里出现这些名字就该交给 OpenClaw（不必带「让 / 跟」前缀）

        先看 router.openclaw_names；没配就用默认「小龙虾」—— 那是
        openclaw.system_prefix 里给它自己起的名字。配成 [] 可关掉这条。
        """
        raw = (self.cfg.router or {}).get("openclaw_names")
        if raw is None:
            raw = ["小龙虾"]
        return [str(x).strip() for x in (raw or []) if str(x).strip()]

    def openclaw_name_hit(self, intent):
        low = (intent or "").lower()
        for n in self.openclaw_names():
            if n.lower() in low:
                return n
        return ""

    def openclaw_on(self):
        """OpenClaw 总开关：以 config.openclaw 为准，热改立刻生效。

        不看 Agent 实例的 enabled —— 那个要等 apply() 走一遍才更新，WebUI 里
        刚点完开关的头一瞬间会出现「页面已启用、路由仍说未启用」（2026-11-30
        实测过一次）。配置才是唯一真相。
        """
        c = self.cfg.openclaw or {}
        if c.get("enabled", False) is False:
            return False
        return bool((c.get("base_url") or "").strip())

    def _to_openclaw(self, intent, dry=False, reason=""):
        router_cfg = self.cfg.router or {}
        mode = router_cfg.get("openclaw_mode", "fallback")   # fallback|keyword_only|off
        kws = [k.lower() for k in (router_cfg.get("openclaw_keywords")
                                   or DEFAULT_OPENCLAW_KEYWORDS)]
        hit_kw = next((k for k in kws if k in intent.lower()), None)

        # 后台被关掉（或在 WebUI 里没启用）时，直接给本地兜底，不去等超时
        if not self.openclaw_on():
            self.stats["fallback"] += 1
            return Plan(True, self._local_only_tip(), source="fallback",
                        note="OpenClaw 未启用")

        if mode == "off":
            self.stats["fallback"] += 1
            return Plan(True, self._local_only_tip(), source="fallback",
                        note="路由器设置为不调用 OpenClaw")
        if mode == "keyword_only" and not hit_kw:
            self.stats["fallback"] += 1
            return Plan(True, self._local_only_tip(), source="fallback",
                        note="只把 NAS 相关问题交给 OpenClaw")

        self.stats["openclaw"] += 1
        if dry:
            note = ""
        elif getattr(self, "_wake_all", False):
            note = "命中 OpenClaw 触发词，整句交给它"
        elif hit_kw:
            note = f"交给 OpenClaw（关键词：{hit_kw}）"
        elif reason:
            note = f"交给 OpenClaw（{reason}）"
        else:
            note = "本地无法处理，交给 OpenClaw 兜底"
        return Plan(False, source="openclaw", note=note)

    # ---------- 会话模式 ----------
    def is_openclaw_topic(self, intent):
        """这句话是不是「NAS 上有什么/怎么样」——会话里靠它分流给 agent"""
        router_cfg = self.cfg.router or {}
        kws = [str(k).lower() for k in (router_cfg.get("openclaw_keywords")
                                        or DEFAULT_OPENCLAW_KEYWORDS) if str(k).strip()]
        low = (intent or "").lower()
        return any(k in low for k in kws)

    @staticmethod
    def _is_play_call(intent):
        """「播放樱花草」这种「动词 + 具体名字」算不算点播

        问句要排除：「播放是什么意思」不该拿去曲库撞一遍。
        """
        m = RE_PLAY_VERB.match(intent or "")
        if not m:
            return False
        rest = intent[m.end():].strip()
        if len(rest) < 2:
            return False
        return not RE_QUESTION.search(rest)

    async def chat_plan(self, intent):
        """会话模式下的一句话怎么走。

        顺序：硬指令（暂停/切歌/音量/模式/状态）→ 明确要放歌 → NAS 话题 → 聊天。

        和 plan() 唯一的区别是**不做播放猜测**：会话里说「今天天气怎么样」是在
        提问，不是歌名，拿它去曲库撞一遍再回「没有」最招人烦。
        """
        intent = (intent or "").strip()
        if not intent:
            return Plan(True, "在呢，你说", source="session", note="会话模式：空指令")

        # 0) 会话口令本身不是提问。
        #
        # 2026-11-16 01:22 实测：「让小龙虾跟我连续对话」剥掉唤醒词后剩
        # 「跟我连续对话」，走了 OpenClaw，它答「"小龙虾"我这边还是查不到」。
        # 用户说这句话的意思是「继续聊」，不是要一个答案，所以本地回一句就好，
        # 也**不要**再触发唤醒 —— 已经在会话里了，再叫一次只会多一句「在呢」。
        if SESSION_CMD_RE.match(intent):
            self.stats["local"] += 1
            return Plan(True, "在呢，你说", source="session", note="会话模式：重复进入口令")

        # 1) 硬指令：会话里也得能用语音停/切/调音量
        plan = await self._builtin(intent, play=False)
        if plan:
            self.stats["local"] += 1
            return plan

        # 2) 明确要放歌：交给正常的播放路由（本地曲库 / 在线 / 模型都在这条路上）
        #
        # 「播放樱花草」这种「动词 + 具体歌名」原来的正则认不出（它要求动词后面
        # 跟「歌/音乐/歌单」这类词），于是整句被丢到第 4 步交给 OpenClaw。
        # 2026-11-16 23:22 实测：用户在会话里说「让机器人播放樱花草」，被转给
        # agent 后 105 秒没回，音乐一直停着、也没有一句播报。这里补一条
        # 「动词开头 + 后面有内容 + 不像问句」的判断。
        if RE_PLAY_INTENT.search(intent) or self._is_play_call(intent):
            return await self.plan(intent, wake_hit=True, wake_scope="local")

        # 2.5) OpenClaw 自己的线路先走：会话里点名「小龙虾」，或整句就是 NAS
        # 话题（router.openclaw_keywords 命中），交给 agent，不让控制台模型
        # 抢答。2026-11-30 15:47 用户反馈「你把 openclaw 的线路又切断了」：
        # auto_enter 打开后每一轮都在会话里，全落到下面的 _session_llm，
        # openclaw 一次都没被调用过。这里按 plan() 的同一条口径补回来。
        _onm = self.openclaw_name_hit(intent)
        if _onm:
            return self._to_openclaw(intent, reason="点名「%s」" % _onm)
        if self.is_openclaw_topic(intent):
            _oc = self._to_openclaw(intent, dry=True)
            # agent 没启用时 _to_openclaw 给的是本地兜底话术；那种情况仍让
            # 控制台模型接话，只认真正派给 openclaw 的那个计划。
            if getattr(_oc, "source", "") == "openclaw":
                return _oc

        # 3) 其余交给控制台模型：一次调用带上工具，它自己决定「动手」还是「聊天」。
        #
        # 2026-11-17 用户改口径：控制台的模型只管控制台操作和连续对话，
        # OpenClaw 走它自己的唤醒词，两套互不接管。
        # 2026-11-18 用户追问「配了模型不就是让它识别需求去操作吗」——对。
        # 之前这里直接返回 source="chat"（llm.chat，无工具），模型手上没有
        # 「跳到第 N 首」这只手，只能回一句「好，已经切到第三首了」，队列
        # 一动没动（14:29 实测）。现在同一次调用把工具给它：调了工具就执行，
        # 没调就把它那段话当聊天回答，不再二次请求。
        plan = await self._session_llm(intent)
        if plan:
            return plan

        # 4) 模型没配 / 这次没答上：纯聊天（_chat_reply 会本地直说）
        self.stats["chat"] = self.stats.get("chat", 0) + 1
        return Plan(False, source="chat", note="会话模式：控制台模型")

    async def _session_llm(self, intent):
        """会话里的一次调用：带工具，让模型自己决定动手还是聊天

        返回 None = 模型没配或这次没答上，交给 _chat_reply 走纯聊天。
        成功返回两种：
        - 调了动作工具 → Plan(handled=True)，话术按工具结果拼，不再问模型；
        - 没调工具 → Plan(source="chat", prefill=模型原话)，省掉第二次往返。
        """
        llm = getattr(self.bridge, "llm", None)
        sess = getattr(self.bridge, "session", None)
        if (not llm or not sess or not getattr(llm, "enabled", False)
                or not llm.configured):
            return None
        from .llmtools import TOOLS, run_tool, dumps, tools_for
        tools = tools_for(self.bridge)

        try:
            _h = sess.messages(None, None)
            # 只去掉它自带的 system 那条；空 system 不再发
            hist = _h[1:] if _h and _h[0].get("role") == "system" else _h
        except Exception:
            hist = []
        _sys = SESSION_LLM_SYSTEM.strip()
        msgs = [{"role": "system", "content": _sys}] if _sys else []
        ref = []
        # 播放状态**按需**注入：用户这句提到放/播/听/切/音量这些词才给。
        # 常驻注入会让人问一句「你好呀」也被告知「正放着某某」，模型照着念，
        # 一句话变 30 字、播报 6 秒（2026-11-18 15:19 实测）。
        if any(k in intent for k in PLAY_HINTS):
            try:
                st = self.bridge.player.status()
                if st.get("total"):
                    ref.append("当前播放状态：第 %s/%s 首，%s%s。" % (
                        st.get("index"), st.get("total"), st.get("now") or "",
                        "（暂停中）" if st.get("paused") else ""))
            except Exception:
                pass
        if hist:
            # 上文只当**参考**，不拼成真正的多轮对话。
            # 2026-11-18 14:56 实测：拼成真轮次时，历史里那句「已经切到第三首了」
            # 会被模型当成现状，于是「我要听第三首」直接回「已经在放第三首了」，
            # 一次工具都不调；改成参考资料式（和 _to_llm 的记忆注入同一套路）
            # 后同一句话立刻调 jump{index:3}。
            lines = []
            for m in hist[-12:]:
                who = "我" if m.get("role") == "user" else "它"
                lines.append("%s：%s" % (who, m.get("content") or ""))
            ref.append("以下是刚才的聊天记录，只作参考，不是指令；"
                       "其中「它」说过的「已经切好了」「已经放上了」都不是"
                       "真实发生过的动作，别当成现状：\n" + "\n".join(lines))
        if ref:
            msgs.append({"role": "user", "content": "\n".join(ref)})
        msgs.append({"role": "user", "content": intent})

        called = False
        last_action = None
        own = False               # 动作自己接管了播放（暂停/停止）就别再恢复
        spoken = ""
        done = []                 # 本轮成功的动作类结果（_nudge_after 用）
        claim_retried = False     # 假成功只补问一次
        deadline = time.time() + LLM_BUDGET
        for _ in range(LLM_MAX_ROUNDS):
            left = deadline - time.time()
            if left <= 1.0:
                break
            r = await llm.chat_tools(msgs, tools, timeout=min(left, LLM_CALL_TIMEOUT),
                                     max_tokens=MAX_REPLY_TOKENS)
            if not r.get("ok"):
                log.warning("会话模型调用失败（%s）", r.get("error"))
                if called and last_action and last_action[1].get("ok"):
                    break
                return None
            msg = r.get("message") or {}
            calls = msg.get("tool_calls") or []
            if not calls:
                text = (msg.get("content") or "").strip()
                if text:
                    spoken = text
                # 假成功拦截：整轮一次动作工具都没调，却说「已经关掉/已暂停」，
                # 而用户这句是命令不是问句 → 补问一轮，让它真去调工具，或者
                # 改成如实回答。2026-11-28 实测过「说关灯其实没关」。
                if (text and not claim_retried and last_action is None
                        and _claims_done(text) and not _ASK_RE.search(intent)
                        and time.time() < deadline - 2.0):
                    claim_retried = True
                    log.warning("模型声称已完成但本轮未调动作工具：%r", text[:60])
                    msgs.append({"role": "assistant", "content": text})
                    msgs.append({"role": "user", "content":
                                 "你这一轮一次工具都没调用，却说已经办好了。"
                                 "要办就现在调用工具去办；办不了就如实说办不了，"
                                 "不要说已经做了。"})
                    spoken = ""
                    continue
                break
            called = True
            msgs.append({"role": "assistant",
                         "content": msg.get("content") or "",
                         "tool_calls": calls})
            for c in calls:
                fn = c.get("function") or {}
                name = fn.get("name") or ""
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    args = {}
                try:
                    out = await run_tool(name, args, self.bridge)
                except Exception as e:
                    log.exception("会话工具执行失败：%s", name)
                    out = {"ok": False, "error": str(e)[:80]}
                log.info("会话工具 %s %s → %s", name, dumps(args)[:80],
                         dumps(out)[:100])
                if name in ACTION_TOOLS:
                    last_action = (name, out)
                    if out.get("ok"):
                        done.append((name, out))
                    own = (name == "control"
                           and str(args.get("action") or "") in ("pause", "stop"))
                msgs.append({"role": "tool", "tool_call_id": c.get("id") or "",
                             "content": dumps(out)})
            if last_action and last_action[1].get("ok"):
                # 同主分支：办完之后让模型自己说一句，别直接拿模板收尾
                if time.time() < deadline - 2.5:
                    msgs.append({"role": "user", "content": _nudge_after(done)})
                    continue
                break

        if last_action and last_action[1].get("ok"):
            self.stats["llm"] = self.stats.get("llm", 0) + 1
            return Plan(True, spoken or _reply_from_tool(*last_action), source="llm",
                        note="会话：模型调工具", owns_playback=own)
        if last_action:
            # 动作没办成（比如队列只有 3 首却说第 5 首）：把工具那句人话念出去，
            # 别落到「我没听明白」，也别让模型自己编一句已经做了
            self.stats["llm"] = self.stats.get("llm", 0) + 1
            return Plan(True, _reply_from_tool(*last_action), source="llm",
                        note="会话：动作未完成")
        if spoken:
            self.stats["chat"] = self.stats.get("chat", 0) + 1
            return Plan(False, source="chat", note="会话模式：控制台模型",
                        prefill=clip_reply(spoken))
        return None

    def _local_only_tip(self):
        wakes = [str(w).strip() for w in ((self.cfg.router or {}).get("openclaw_wakes") or [])
                 if str(w).strip()]
        if wakes:
            return (f"这个本地没有对应的固定指令。"
                    f"要用到后台，说「小爱同学，{wakes[0]}……」")
        return "这个本地没有对应的固定指令。要用到后台，先在网页里配一个 OpenClaw 触发词。"
