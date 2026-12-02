"""给大模型用的播放域工具

模型只负责「选哪个工具、填什么参数」，执行权在这里：每个参数都要校验，
路径必须在曲库根目录内、曲目 id 必须在索引里、音量夹在 0–100。
除了这些动作，不向模型暴露任何文件 / 系统 / 网络能力。
"""
import asyncio
import json
import logging
import os

from bridge import online as online_mod
from bridge.tagging import (MOODS, TEMPOS, VOCALS, SCENES, ENERGIES)

log = logging.getLogger("llmtools")

# 自建 SearXNG（NAS 上 8888 端口）。容器里走 host.docker.internal，
# 因为控制台自己也跑在容器里，127.0.0.1 指向它自己。
SEARX_URL = os.environ.get("SEARX_URL") or "http://host.docker.internal:8888"


# 疑问词与口语句式。搜索引擎对长口语查询会退化成泛化结果：
# 2026-11-19 实测「今天金价多少 黄金价格」返回的是「今日黄历」，
# 而「今天金价」能正常返回金价页面。所以发给搜索引擎前要先削一遍。
_QUERY_NOISE = ("是多少钱", "是多少", "多少钱", "多少", "是什么", "怎么样",
                "怎么", "如何", "请问", "帮我查一下", "帮我搜一下", "帮我查",
                "查一下", "搜一下", "搜索一下", "好不好", "吗", "呢", "啊")


def simplify_query(q):
    """把口语查询压成搜索引擎认得的短词。

    先按空格取第一段（模型常把同义词并排写成「今天金价多少 黄金价格」，
    后半截会把结果带跑），再去疑问词，最后限长。
    """
    s = (q or "").strip()
    head = s.split()[0] if s.split() else s
    if len(head) >= 4:
        s = head
    for w in _QUERY_NOISE:
        s = s.replace(w, "")
    s = s.strip("，。？！, .?!")
    return s[:12] or (q or "").strip()[:12]


async def _search_web(query, limit=5):
    """查一句话的实时信息，只回标题+摘要，回原文会把播报和上下文都拖垮。

    排序是自己做的：搜「今天金价多少」时，搜索引擎第一条往往是「今日金价
    查询网站」这种没有数字的入口页，而真正带价的那条排在第 3、第 4 位。
    只截前几条交给模型，它就只能说「没查到数字」。所以先粗排一遍：
    带具体数值/单位的优先，带日期的次之。
    """
    import re
    import aiohttp
    url = SEARX_URL.rstrip("/") + "/search"
    params = {"q": query, "format": "json", "language": "zh-CN"}
    try:
        to = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=to) as s:
            async with s.get(url, params=params) as r:
                if r.status != 200:
                    return {"ok": False, "error": "搜索服务返回 %s" % r.status}
                data = await r.json(content_type=None)
    except Exception as exc:
        return {"ok": False, "error": "搜索失败：%s" % exc}

    items = []
    for it in (data.get("results") or [])[:12]:
        t = str(it.get("title") or "").strip()
        c = str(it.get("content") or "").strip().replace("\n", " ")
        if not (t or c):
            continue
        items.append({"title": t[:80], "content": c[:280]})

    def score(it):
        s = 0
        text = it["title"] + " " + it["content"]
        if re.search(r"\d+\.\d+", text):
            s += 3                      # 小数：价格、汇率最常见的形式
        if re.search(r"元/[克g]|美元/盎司|/克|%|℃|度", text):
            s += 3                      # 带单位，基本就是具体数值
        if re.search(r"\d{4}-\d{2}-\d{2}|\d+月\d+日|\d+\s*小时|\d+\s*分钟", text):
            s += 1                      # 有时间锚，说明是近期数据
        return -s

    items.sort(key=score)
    if not items:
        return {"ok": False, "error": "没搜到结果"}
    return {"ok": True, "count": len(items[:limit]), "results": items[:limit]}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "enter_session",
            "description": "判断用户这句话是不是想「接着跟你聊下去」，或者是不想聊了。"
                           "只在他说完这句之后明显还想继续交流时才调用："
                           "「跟我聊聊」「陪我说话」「咱俩唠会儿」「我想跟你说会儿话」"
                           "「陪我闲扯一会儿」这类。只是问一件事、点歌、开关灯、"
                           "查天气、要一个答案的，都不要调用它。",
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["chat", "exit"],
                             "description": "chat=想接着聊，exit=不想聊了、要结束"},
                },
                "required": ["mode"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_library",
            "description": "在本地曲库里搜歌，返回匹配的歌曲摘要。不确定有没有这首歌时先调它。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "歌手、歌名或关键词"},
                    "limit": {"type": "integer", "description": "最多返回几条，默认 5"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_by_tags",
            "description": "按歌曲画像检索播放：情绪/节奏/人声/场景/能量。"
                           "用户说的是一类感觉（安静、适合睡前、想听伤感的、跑步听的）时优先用它。"
                           "情绪取值：平静/温柔/伤感/治愈/热血/欢快/忧郁/孤独/浪漫/神秘；"
                           "节奏：慢/中/快；人声：纯器乐/有歌词；"
                           "场景：睡前/工作/通勤/运动/雨天/独处/聚会；能量：低/中/高。"
                           "只能填这些值，不要自创。",
            "parameters": {
                "type": "object",
                "properties": {
                    "mood": {"type": "array", "items": {"type": "string"},
                             "description": "情绪，可多选，最多 2 个"},
                    "tempo": {"type": "string", "description": "节奏：慢/中/快"},
                    "vocal": {"type": "string", "description": "纯器乐/有歌词"},
                    "scene": {"type": "array", "items": {"type": "string"},
                              "description": "场景，可多选"},
                    "energy": {"type": "string", "description": "能量：低/中/高"},
                    "vibe": {"type": "string",
                             "description": "用户的原话，例如「安静」「适合睡前听」，用于在候选里精排"},
                    "note": {"type": "string",
                             "description": "只在需要推断时才填（人群、年代、隐喻说法，"
                                            "例如「80后常听的华语经典」）；"
                                            "用户直接说歌手/流派/情绪时不要填，避免废话"},
                    "limit": {"type": "integer", "description": "播几首，默认 20"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "similar_to",
            "description": "按「跟正在播的这首像」再挑一批：用户说再来点类似的、像刚才那首的、同一种感觉时用它。",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "播几首，默认 20"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pick_by_vibe",
            "description": "按氛围/风格挑歌：先取一批候选，再由你从中选出最符合的。"
                           "用户说安静、节奏舒缓、适合睡前、有点燃这类感觉时用它，"
                           "不要用 play_search 拿这些词去撞歌名。",
            "parameters": {
                "type": "object",
                "properties": {
                    "vibe": {"type": "string", "description": "用户要的感觉，例如 安静、节奏缓慢、适合睡前"},
                    "genres": {"type": "array", "items": {"type": "string"},
                               "description": "限定流派，可留空；留空则全库取样"},
                    "limit": {"type": "integer", "description": "播几首，默认 15"},
                },
                "required": ["vibe"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "play_search",
            "description": "按关键词随机/顺序播放曲库里匹配的歌。用户说放某歌手、某首歌、随便放点时用它。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "歌手、歌名或关键词；按流派放时留空"},
                    "genre": {"type": "string", "description": "流派，例如 电子、民谣、纯音乐（先用 list_genres 确认）"},
                    "mode": {"type": "string", "enum": ["shuffle", "seq", "loop"],
                             "description": "shuffle 随机（默认）、seq 顺序、loop 单曲循环"},
                    "limit": {"type": "integer", "description": "最多放几首，默认 20，0 表示不限"},
                    "note": {"type": "string",
                             "description": "只在需要推断时才填（人群、年代、隐喻说法，"
                                            "例如「80后常听的华语经典」）；"
                                            "用户直接说歌手/流派/情绪时不要填，避免废话"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "resolve_names",
            "description": "一次验证多个歌手/艺名在库里有没有，各多少首。"
                           "用户说的是库里没有的维度（某年代的人、某地区、某榜单）时，"
                           "先把它们联想成 3–6 个代表歌手名，用它一次问清楚，"
                           "再把命中的歌手拿去播。",
            "parameters": {
                "type": "object",
                "properties": {
                    "names": {"type": "array", "items": {"type": "string"},
                              "description": "要验证的歌手名，最多 8 个"},
                },
                "required": ["names"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_genres",
            "description": "列出曲库的流派及歌数（来自文件标签，已归一成大类）。用户说某个流派时先调它确认真实名称。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_folders",
            "description": "列出曲库目录（带歌数）。查询词搜不到、或用户说的是一类歌（纯电音、适合睡觉的、外国歌）时先调它，看清有哪些目录再决定播哪个。",
            "parameters": {
                "type": "object",
                "properties": {
                    "prefix": {"type": "string",
                               "description": "要展开的目录绝对路径；留空列曲库根目录下的一级目录"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_artists",
            "description": "列出歌手（带歌数），可按关键词过滤。不知道用户说的是不是某个歌手时用它确认。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "过滤关键词，可留空"},
                    "limit": {"type": "integer", "description": "最多几条，默认 20"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "play_folder",
            "description": "只播某个文件夹里的歌。path 必须是曲库根目录下的绝对路径。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件夹绝对路径，例如 /vol1/1000/音乐文件/周杰伦"},
                    "mode": {"type": "string", "enum": ["shuffle", "seq", "loop"]},
                    "limit": {"type": "integer", "description": "最多放几首，0 表示整个文件夹"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "play_track",
            "description": "播放指定的一首歌，id 来自 search_library 的结果。",
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "jump",
            "description": "跳到当前播放队列的第 N 首（从 1 开始数）。用户说"
                           "「我要听第三首」「切到第 5 首」「跳到那批里的第二首」时用它。"
                           "队列是刚才那批歌，不需要重新搜索。",
            "parameters": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer", "minimum": 1,
                              "description": "第几首，从 1 开始"},
                },
                "required": ["index"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "now_playing",
            "description": "读控制台实时状态：当前放的是哪首歌、第几首、"
                           "已经放了多少秒、总共多长、是不是暂停着、"
                           "音量和播放模式、队列里接下来几首。"
                           "用户问在放什么、哪首歌、第几首、还剩多久、"
                           "声音是不是太小、下一首是什么时调用它，"
                           "不要凭印象猜。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "control",
            "description": "播放控制：暂停、继续、下一首、上一首、停止。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string",
                               "enum": ["pause", "resume", "next", "prev", "stop"]},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_mode",
            "description": "切换播放模式，不影响正在播的歌。",
            "parameters": {
                "type": "object",
                "properties": {"mode": {"type": "string", "enum": ["shuffle", "seq", "loop"]}},
                "required": ["mode"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_volume",
            "description": "调节音箱音量。给 value 是设成固定值，给 delta 是相对增减。",
            "parameters": {
                "type": "object",
                "properties": {
                    "value": {"type": "integer", "description": "目标音量 0–100"},
                    "delta": {"type": "integer", "description": "相对变化，例如 +10 / -10"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "speak",
            "description": "什么都不做，只说一句话给用户（例如曲库里没有这首歌）。",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "play_my_playlist",
            "description": "播放用户在飞牛音乐里的歌单，整单连播。"
                           "用户说「我的歌单」「我喜欢的音乐」「放那个跑步歌单」时用它，"
                           "不要拿歌单名去 search_library。"
                           "歌单名是语音转出来的，常有同音错字；"
                           "如果返回 retry=true 并带着 candidates，"
                           "必须自己从 candidates 里按发音或字形挑最像的一个再调一次，"
                           "不要直接把候选念给用户反问。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string",
                             "description": "歌单名；按用户原话填，"
                                            "如果上次返回 retry，就填你从 candidates 里挑中的那个完整名字"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "play_daily",
            "description": "播放飞牛音乐的「每日推荐」，整批连播。"
                           "用户说每日推荐、今天听什么、给我推几首时用它。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "play_online",
            "description": "去飞牛音乐的在线曲库搜并按名字播放，只有本地曲库没有、"
                           "或用户明说「在线放」时才用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "歌名或歌手"},
                    "limit": {"type": "integer",
                              "description": "最多连播几首；按歌手搜时有效，默认 5"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_web",
            "description": "联网搜索，查实时或你不可能知道的信息：金价、汇率、股价、天气、"
                           "新闻、比赛比分、某地某店在哪、某个东西多少钱、某个概念的最新情况。"
                           "纯闲聊、讲笑话、问日期时间不要用它。"
                           "返回的是网页摘要，你要自己压成一句人话念出来，不要念网址和来源。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string",
                              "description": "搜索词，用用户原话里的关键词，别加解释"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "play_on_device",
            "description": "把音乐放到另一台音箱上播放。用户说「让另一台放」「放到客厅那个上」"
                           "「让 mini 唱首歌」这类指定了别的设备的话时用它。"
                           "device 填用户说的那个称呼原样即可（另一台 / 迷你音箱 / 大音箱）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device": {"type": "string",
                               "description": "目标音箱的称呼，用用户原话，不要自己编"},
                    "query": {"type": "string",
                              "description": "歌名或歌手；空字符串表示随便放"},
                    "mode": {"type": "string", "enum": ["shuffle", "seq", "loop"],
                             "description": "播放模式，默认 shuffle"},
                },
                "required": ["device"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "control_on_device",
            "description": "控制另一台音箱的播放：暂停、继续、下一首、上一首、停止、调音量。"
                           "用户说「把另一台暂停」「让 mini 继续放」「把 LX06 音量调到 30」"
                           "这类指定了别的设备的话时用它。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device": {"type": "string",
                               "description": "目标音箱的称呼，用用户原话，不要自己编"},
                    "action": {"type": "string",
                               "enum": ["pause", "resume", "next", "prev", "stop", "volume"],
                               "description": "要执行的动作"},
                    "value": {"type": "integer",
                              "description": "音量 0-100，只有 action=volume 时用"},
                },
                "required": ["device", "action"],
            },
        },
    },
    # ---------- 音响组：几台一起放 ----------
    {
        "type": "function",
        "function": {
            "name": "list_speakers",
            "description": "列出家里所有音箱和已配好的音响组：每台的房间名、型号、"
                           "是否在放、属于哪些组。用户说「客厅那几台」「全屋」"
                           "「书房和卧室一起」时，先调它确认组名与设备，不要编。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "play_on_group",
            "description": "让一组音箱一起播放（多台同时出声，不是挪走）。"
                           "用户说「让客厅那四台放歌」「全屋放周杰伦」"
                           "「书房和卧室一起放点轻音乐」时用它。"
                           "group 填组名或房间名（如「客厅」「全屋」），"
                           "不确定有哪些组就先调 list_speakers。",
            "parameters": {
                "type": "object",
                "properties": {
                    "group": {"type": "string",
                              "description": "组名或房间名，用用户原话"},
                    "query": {"type": "string",
                              "description": "歌名/歌手/风格；空字符串表示随便放"},
                    "mode": {"type": "string", "enum": ["shuffle", "seq", "loop"],
                             "description": "播放模式，默认 shuffle"},
                },
                "required": ["group"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "control_group",
            "description": "控制正在播放的那一组音箱：暂停、继续、下一首、上一首、"
                           "停止、调音量。用户说「都停一下」「客厅那组下一首」"
                           "「全屋音量小一点」时用它。",
            "parameters": {
                "type": "object",
                "properties": {
                    "group": {"type": "string",
                              "description": "组名或房间名；只说「都停了」时可留空"},
                    "action": {"type": "string",
                               "enum": ["pause", "resume", "next", "prev",
                                        "stop", "volume"],
                               "description": "要执行的动作"},
                    "value": {"type": "integer",
                              "description": "音量 0-100，只有 action=volume 时用"},
                },
                "required": ["action"],
            },
        },
    },
    # ---------- 米家设备（控制台自己的 xiaomiio 通道直连） ----------
    {
        "type": "function",
        "function": {
            "name": "mi_devices",
            "description": "列家里的米家设备：灯、开关、插座、空调、传感器、摄像头等，"
                           "带房间和在线状态。用户要开关灯、调空调、问家里有什么设备、"
                           "问某台设备状态时，先调它把名字对上，不要凭空编设备名。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string",
                                "description": "设备名或房间名的一部分，可省略；"
                                               "省略就列全部"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mi_state",
            "description": "读一台米家设备的当前状态和能做什么：每个属性的中文名、"
                           "当前值、能不能写、可选值；以及它支持的动作。"
                           "控制之前先调它确认属性名，不要猜。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device": {"type": "string",
                               "description": "设备名，用用户原话（如「日光灯」「客厅的灯」）"},
                },
                "required": ["device"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mi_set",
            "description": "改米家设备的属性：开灯/关灯（prop=on，value=true/false）、"
                           "亮度、色温、空调温度、风速、模式等。"
                           "prop 用 mi_state 返回的 prop 或 as（中文名或英文名都认）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device": {"type": "string", "description": "设备名"},
                    "prop": {"type": "string",
                             "description": "属性名或中文名，如 on / 开关 / 亮度"},
                    "value": {"type": ["boolean", "string", "number"],
                              "description": "目标值，开关类用 true/false"},
                },
                "required": ["device", "prop", "value"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mi_do",
            "description": "执行米家设备的动作，比如扫地机回充、空调自清洁、晾衣架升降。"
                           "动作名用 mi_state 返回的 actions 里的名字。"
                           "只是开关某样东西请用 mi_set，不要用这个。",
            "parameters": {
                "type": "object",
                "properties": {
                    "device": {"type": "string", "description": "设备名"},
                    "action": {"type": "string",
                               "description": "动作名或中文名，来自 mi_state 的 actions"},
                },
                "required": ["device", "action"],
            },
        },
    },
    # ---------- 场景：一句话触发一组设备动作 ----------
    {
        "type": "function",
        "function": {
            "name": "scene_list",
            "description": "列出现有的语音场景：用户说一句固定口令就触发的一组设备动作。"
                           "用户问「我都设了哪些场景」「起床那个是干嘛的」时先调它。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scene_add",
            "description": "新建或覆盖一条语音场景：用户说某个口令时，按顺序执行一组设备动作。"
                           "用户说「以后我说我起床了，就打开窗帘、关掉睡眠灯、烧壶水」这类需求时用它。"
                           "先调 mi_devices 对好设备名、调 mi_state 确认属性名，再调这个，不要编。"
                           "这一步只写规则，不会立刻执行。",
            "parameters": {
                "type": "object",
                "properties": {
                    "phrase": {"type": "string",
                               "description": "触发口令，用户会原样说出口的那句话，如「我起床了」"},
                    "actions": {
                        "type": "array",
                        "description": "按顺序执行的动作，最多 12 条",
                        "items": {
                            "type": "object",
                            "properties": {
                                "dev": {"type": "string", "description": "设备名"},
                                "prop": {"type": "string",
                                         "description": "属性名，来自 mi_state；填了 prop 就不要填 action"},
                                "value": {"type": ["boolean", "string", "number"],
                                          "description": "目标值，开关类用 true/false"},
                                "action": {"type": "string",
                                           "description": "设备动作名，来自 mi_state 的 actions；"
                                                          "填了 action 就不要填 prop"},
                            },
                            "required": ["dev"],
                        },
                    },
                    "say": {"type": "string",
                            "description": "执行完播报的那句话，如「好的，窗帘开了、睡眠灯关了」。"
                                           "留空就按成功的项自动拼一句"},
                },
                "required": ["phrase", "actions"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scene_del",
            "description": "删掉一条语音场景。用户说「把起床那个场景删了」时用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "phrase": {"type": "string", "description": "场景口令或名字"},
                },
                "required": ["phrase"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scene_run",
            "description": "立刻执行一条已经建好的场景。用户说「跑一下起床」「试试那个」时用。"
                           "建完场景不要顺手跑一遍，除非用户说要试。",
            "parameters": {
                "type": "object",
                "properties": {
                    "phrase": {"type": "string", "description": "场景口令"},
                },
                "required": ["phrase"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "play_history",
            "description": "播放最近听过的一首。用户说「放上次那首」「接着昨天听」「再放一遍刚才那首」时用它。"
                           "不填就是最近播放的那一首；填 keyword 会在最近 40 条里按歌名或歌手找。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string",
                                "description": "歌名或歌手的一部分，留空＝最近那一首"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "schedule_list",
            "description": "列出已经设好的定时任务（几点做什么）。用户问「我设了哪些定时」「几点放歌」时先调它。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "schedule_add",
            "description": "新建一条定时任务。用户说「每天七点放每日推荐」「四十分钟后停止播放」"
                           "「明早七点半执行起床场景」「每天八点提醒我吃药」时用它。"
                           "这一步只写规则，不会立刻执行。",
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["daily", "once"],
                             "description": "daily＝每天这个点；once＝只此一次"},
                    "at": {"type": "string",
                           "description": "时刻，24 小时制 HH:MM，例如 07:00。daily 必填；once 用相对时间时可留空"},
                    "date": {"type": "string",
                             "description": "once 用：哪一天，YYYY-MM-DD；留空＝今天（已过就是明天）"},
                    "minutes": {"type": "integer",
                                "description": "once 用：多少分钟后执行。填了它就忽略 at/date，用于「四十分钟后停止」"},
                    "action": {
                        "type": "object",
                        "description": "到点做什么，type 决定后面填哪几个字段",
                        "properties": {
                            "type": {"type": "string",
                                     "enum": ["play", "stop", "scene", "say", "volume"],
                                     "description": "play 播放 / stop 停止播放 / scene 执行场景 / say 播报一句 / volume 调音量"},
                            "target": {"type": "string",
                                       "enum": ["daily", "local", "online", "history"],
                                       "description": "play 用：daily 每日推荐 / local 本地曲库 / online 在线搜 / history 上次那首"},
                            "query": {"type": "string",
                                      "description": "play 且 target 是 local/online 时的搜索词，如「周杰伦」"},
                            "phrase": {"type": "string",
                                       "description": "scene 用：场景口令，如「起床」"},
                            "text": {"type": "string",
                                     "description": "say 用：要念的那句话"},
                            "volume": {"type": "integer",
                                       "description": "volume 用，或 play 时顺便把音量调到这个值（0-100）"},
                            "mode": {"type": "string", "enum": ["seq", "shuffle", "loop"],
                                     "description": "play 用，默认 shuffle"},
                            "limit": {"type": "integer",
                                      "description": "play 且 local 时的最多曲目数，默认 30"},
                        },
                        "required": ["type"],
                    },
                    "say": {"type": "string",
                            "description": "执行前先念的一句话，如「起床啦」。留空就安安静静地执行"},
                },
                "required": ["kind", "action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "schedule_del",
            "description": "删掉一条定时任务。用户说「把七点那个定时删了」时用；不确定是哪条就先 schedule_list。",
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "任务 id，来自 schedule_list"},
                    "key": {"type": "string",
                            "description": "没有 id 时可给描述，如「七点」「每日推荐」"},
                },
            },
        },
    },
]

# 命中数少于这个值就标记 weak=true，提示模型「可能不是用户要的那一类」。
# 用数量而不是词表：任何新词、怪词都会自然落到这条规则里。
WEAK_HITS = 5


MODE_NAMES = {"shuffle": "随机", "seq": "顺序", "loop": "循环"}

# 米家四条工具的名字：开关关着时整组不下发，模型既看不到也不会误调
MI_NAMES = ("mi_devices", "mi_state", "mi_set", "mi_do")


def mijia_on(cfg):
    """米家开关，默认关；配置读不出来也按关处理，宁可少给能力"""
    if cfg is None:
        return False
    try:
        v = cfg.get("mijia", default=None) or {}
    except Exception:
        return False
    return bool(v.get("enabled", False)) if isinstance(v, dict) else False


def tools_for(bridge):
    """按开关给工具清单：米家关着就剔掉 mi_*，省下四条工具描述的 token"""
    if not mijia_on(getattr(bridge, "cfg", None)):
        return [t for t in TOOLS if t["function"]["name"] not in MI_NAMES]
    return TOOLS


def _roots(bridge):
    roots = []
    for r in ((bridge.cfg.get("music") or {}).get("roots") or []):
        try:
            roots.append(os.path.realpath(str(r)))
        except OSError:
            continue
    return roots


def _under_roots(path, roots):
    try:
        p = os.path.realpath(path)
    except OSError:
        return False
    return any(p == r or p.startswith(r + os.sep) for r in roots)


def _clip(v, lo, hi, default):
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _list_folders(bridge, prefix=""):
    """列 prefix 下的一层目录及歌数；prefix 为空时列每个曲库根目录的一级目录"""
    lib = bridge.library
    lib.scan()
    roots = [os.path.realpath(str(r)) for r in lib.roots]
    if prefix:
        base = os.path.realpath(prefix)
        if not _under_roots(base, roots):
            return {"ok": False, "error": "这个目录不在曲库范围内"}
        targets = [base]
    else:
        targets = roots
    out = []
    for base in targets:
        counts = {}
        for t in lib.tracks:
            p = os.path.realpath(t.path)
            if not p.startswith(base + os.sep):
                continue
            rel = os.path.relpath(p, base)
            parts = rel.split(os.sep)
            key = parts[0] if len(parts) > 1 else "(根目录散文件)"
            counts[key] = counts.get(key, 0) + 1
        items = sorted(counts.items(), key=lambda kv: -kv[1])[:30]
        for name, cnt in items:
            path = base if name == "(根目录散文件)" else os.path.join(base, name)
            out.append({"name": name, "count": cnt, "path": path})
    return {"ok": True, "count": len(out), "folders": out}


def _vibe_pool(lib, genres, size=40):
    """按流派取候选；没指定流派就全库随机取样"""
    pool = []
    for g in genres:
        pool.extend(lib.pick_genre(g, "shuffle", size))
        if len(pool) >= size:
            break
    if not pool:
        pool = lib.random_pick(size)
    # 去重后截断
    seen = set()
    out = []
    for t in pool:
        if t.tid in seen:
            continue
        seen.add(t.tid)
        out.append(t)
        if len(out) >= size:
            break
    return out


async def _rank_by_vibe(bridge, vibe, pool, limit):
    """把候选交给模型挑：只回序号，不生成新歌名，避免它编造"""
    lines = []
    for i, t in enumerate(pool, 1):
        g = ("/" + t.genre) if t.genre else ""
        lines.append("%d. %s - %s%s" % (i, t.artist or "未知", t.name, g))
    prompt = ("用户想听「%s」的歌。下面是本地曲库里的一批候选，"
              "请只挑选最符合这个感觉的，最多 %d 首。\n"
              "只回一个 JSON 数组，元素是序号，例如 [3,7,12]，不要任何解释。\n\n%s"
              % (vibe, limit, "\n".join(lines)))
    try:
        r = await bridge.llm.chat(
            [{"role": "system", "content": "你只做挑歌，只输出 JSON 数组。"},
             {"role": "user", "content": prompt}], timeout=12)
    except Exception:
        r = None
    picks = []
    if r and r.get("ok"):
        text = r.get("reply") or ""
        start, end = text.find("["), text.rfind("]")
        if start >= 0 and end > start:
            try:
                nums = json.loads(text[start:end + 1])
                for n in nums:
                    try:
                        idx = int(n) - 1
                    except (TypeError, ValueError):
                        continue
                    if 0 <= idx < len(pool):
                        picks.append(pool[idx])
            except Exception:
                picks = []
    if not picks:
        picks = pool[:limit]          # 模型没给出可用结果：按原顺序取前几首
    seen = set()
    out = []
    for t in picks:
        if t.tid in seen:
            continue
        seen.add(t.tid)
        out.append(t)
        if len(out) >= limit:
            break
    return out


def _want_text(want):
    """把画像条件拼成一句人话，给精排用（模型没有原话时用）"""
    parts = []
    if want.get("mood"):
        parts.append("情绪%s" % "/".join(want["mood"]))
    if want.get("scene"):
        parts.append("适合%s" % "/".join(want["scene"]))
    if want.get("tempo"):
        parts.append("节奏%s" % want["tempo"])
    if want.get("vocal"):
        parts.append(want["vocal"])
    if want.get("energy"):
        parts.append("能量%s" % want["energy"])
    return "、".join(parts) or "这类歌"


async def _rank_tagged(bridge, desire, pool, limit):
    """在候选里按用户原话精排：只回序号，不让它生成歌名

    返回排好序的曲目列表；模型失败或返回不可用时返回 None，
    调用方会退回「按原顺序取前几首」。
    """
    tg = getattr(bridge, "tagger", None)
    lines = []
    for i, t in enumerate(pool, 1):
        tgv = (tg.tags_of(t) if tg else None) or {}
        bits = []
        if tgv.get("mood"):
            bits.append("/".join(tgv["mood"]))
        if tgv.get("tempo"):
            bits.append("节奏%s" % tgv["tempo"])
        if tgv.get("vocal"):
            bits.append(tgv["vocal"])
        if tgv.get("energy"):
            bits.append("能量%s" % tgv["energy"])
        tag = ("（%s）" % "、".join(bits)) if bits else ""
        lines.append("%d. %s - %s%s" % (i, t.artist or "未知", t.name, tag))
    prompt = ("用户想听：%s\n"
              "下面是曲库里符合这个描述的候选（括号里是这首歌的画像标签）。\n"
              "请挑出最贴合的，最多 %d 首，按贴合度从高到低排列。\n"
              "明显不符合的（例如有人声的音乐剧、太吵的）直接跳过。\n"
              "只回 JSON 数组，元素是序号，例如 [3,7,12]，不要任何解释。\n\n%s"
              % (desire, limit, "\n".join(lines)))
    try:
        r = await bridge.llm.chat(
            [{"role": "system", "content": "你只做挑歌，只输出 JSON 数组。"},
             {"role": "user", "content": prompt}], timeout=15)
    except Exception:
        r = None
    if not (r and r.get("ok")):
        return None
    text = r.get("reply") or ""
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return None
    try:
        nums = json.loads(text[start:end + 1])
    except Exception:
        return None
    out, seen = [], set()
    for n in nums:
        try:
            idx = int(n) - 1
        except (TypeError, ValueError):
            continue
        if not (0 <= idx < len(pool)):
            continue
        t = pool[idx]
        if t.tid in seen:
            continue
        seen.add(t.tid)
        out.append(t)
        if len(out) >= limit:
            break
    return out or None


def _enum_list(raw, allowed, limit=2):
    """把模型给的值收敛到受控枚举内（自创值直接丢掉，不猜）"""
    if not isinstance(raw, (list, tuple)):
        raw = [raw] if raw else []
    out = []
    for v in raw:
        v = str(v or "").strip()
        if v in allowed and v not in out:
            out.append(v)
    return out[:limit]


def _nice(track):
    """播报用的短名字（去编号、去码率后缀）"""
    return getattr(track, "pretty", None) or str(track)


# ---------- 在线音乐（固定指令与模型工具共用这一段） ----------
NO_LOGIN = "在线音乐没连上，先在控制台看一下飞牛音乐是否正常"


def _online(bridge):
    """在线音乐通道挂在 player 上（create_app 里注入），没有就是没装好"""
    return getattr(getattr(bridge, "player", None), "online", None)


async def _need_account(ne):
    """没登录就返回一句人话，登录了返回空串。要打网络，必须 to_thread"""
    acc = await asyncio.to_thread(ne.account)
    if acc.get("logged"):
        return ""
    return NO_LOGIN


def _fail(msg, err="", **extra):
    """失败也要带人话：spoken 给模型念，error 给固定指令路径念

    extra 用来把「可以自己纠正的失败」讲清楚（例如歌单名被语音听错时
    带上全部候选），模型拿到 retry=True 会自己再试一次，而不是把这句话
    原样念给用户（2026-11-29「只限回忆」「执行回忆」「知线回忆」实测）。
    """
    out = {"ok": False, "spoken": msg, "error": msg,
           "detail": err[:120] if err else ""}
    out.update(extra)
    return out


async def online_playlist(bridge, name="", mode="seq"):
    """按名字播整张飞牛歌单。name 留空 = 我喜欢的音乐"""
    ne = _online(bridge)
    if not ne:
        return _fail(NO_LOGIN, "online 通道未初始化")
    why = await _need_account(ne)
    if why:
        return _fail(why)
    pls = await asyncio.to_thread(ne.playlists)
    if not pls:
        return _fail("这个账号里没有歌单")
    pick = online_mod.pick_playlist(pls, name)
    hit = pick["hit"]
    if not hit:
        # 语音转写会把歌单名听成同音字（「主线回忆」→「只限回忆」「执行回忆」
        # 「知线回忆」，2026-11-29 连着三条都这样）。这里不做拼音纠错 ——
        # 纠错交给模型：把全部歌单名原样交出去，让它按发音挑一个重试。
        names = [p.get("name") or "" for p in pls if p.get("name")]
        hint = ("用户说的名字可能是语音转写错的同音字，"
                "请从 candidates 里按发音或字形挑最接近的一个，"
                "把完整名字填进 name 再调一次；一个都不像再问用户。")
        cand = "、".join((p.get("name") or "") for p in (pick["matches"] or [])[:5])
        if cand:
            return _fail("有好几个歌单都对得上：%s。你要放哪个？" % cand,
                         "ambiguous playlist: %s" % name,
                         candidates=names, retry=True, hint=hint)
        return _fail("没找到叫「%s」的歌单，你有：%s"
                     % (name, "、".join(names[:6])),
                     "no playlist match: %s" % name,
                     candidates=names, retry=True, hint=hint)
    tracks = await asyncio.to_thread(ne.playlist_tracks, hit["id"])
    if not tracks:
        return _fail("歌单「%s」里没有能播的曲目" % (hit.get("name") or ""))
    r = await bridge.player.play_online(tracks, mode or "seq")
    if not r.get("ok"):
        return _fail("这个歌单暂时播不了：%s" % (r.get("error") or "没有可用音源"))
    return {"ok": True, "count": len(tracks), "playlist": hit.get("name") or "",
            "online": True,
            "spoken": "放上了，歌单「%s」，一共 %d 首" % (hit.get("name") or "", len(tracks))}


async def online_daily(bridge, mode="seq"):
    """每日推荐整批播（当天有缓存，第二次不再打接口）"""
    ne = _online(bridge)
    if not ne:
        return _fail(NO_LOGIN, "online 通道未初始化")
    why = await _need_account(ne)
    if why:
        return _fail(why)
    rows = await asyncio.to_thread(ne.daily, False)
    if not rows:
        return _fail("今天还没生成推荐，稍后再试")
    r = await bridge.player.play_online(rows, mode or "seq")
    if not r.get("ok"):
        return _fail("今日推荐暂时播不了：%s" % (r.get("error") or "没有可用音源"))
    return {"ok": True, "count": len(rows), "online": True,
            "spoken": "放上今日推荐了，%d 首" % len(rows)}


async def online_search_play(bridge, query, limit=5, mode=""):
    """在线搜完就播。歌名对得上播一首，对不上但歌手对得上就播这位歌手前 N 首"""
    q = str(query or "").strip()
    if not q:
        return _fail("没给搜索词")
    ne = _online(bridge)
    if not ne:
        return _fail(NO_LOGIN, "online 通道未初始化")
    why = await _need_account(ne)
    if why:
        return _fail(why)
    limit = max(1, min(int(limit or 5), 20))
    rows = await asyncio.to_thread(ne.search, q, max(10, limit * 2))
    if not rows:
        return _fail("曲库里没搜到「%s」" % q)
    hit = online_mod.best_match(q, rows)
    if hit:
        tracks, how = [hit], "单曲"
    else:
        # 歌名对不上，看看是不是在说某个歌手（best_match 只认歌名，这里另走一条）
        qn = online_mod._norm_text(q)
        same = [r for r in rows if qn and qn in online_mod._norm_text(r.get("artist"))]
        if not same:
            return _fail("曲库里有 %d 首相近的，但没有和「%s」对得上的，换个说法试试"
                         % (len(rows), q), "no confident match")
        tracks, how = same[:limit], "歌手"
    mode = mode or ("one" if len(tracks) == 1 else "seq")
    r = await bridge.player.play_online(tracks, mode)
    if not r.get("ok"):
        return _fail("这首暂时播不了：%s" % (r.get("error") or "没有可用音源"))
    # 点歌成功不再念「为你播放X」：歌已经开始放，再念一遍只让用户多等一次
    # TTS（2026-12-02 16:07 实测 36 字需 13 秒）。失败仍由 _run_plan 念 error。
    return {"ok": True, "count": len(tracks), "online": True, "match": how,
            "spoken": ""}


# ---------- 米家设备（控制台自己的 xiaomiio 通道，直连不转发） ----------

_ON_WORDS = ("打开", "开启", "启动", "开一下", "开开", "开灯")
_OFF_WORDS = ("关闭", "关掉", "关了", "关上", "关一下", "关灯", "停掉")
_LEADS = ("请帮我", "帮我把", "帮忙", "请", "帮我", "把", "给我", "麻烦", "现在")


def split_switch(text):
    """「把床头灯关掉」 -> (False, "床头灯")；不是开关句返回 None

    只认开/关，其它（亮度、温度、模式）交给模型解析，不在这里猜。
    """
    t = str(text or "").strip()
    for _ in range(3):
        for lead in _LEADS:
            if t.startswith(lead):
                t = t[len(lead):].strip()
                break
        else:
            break
    if not t:
        return None
    # 动词在前：「关闭床头灯」
    for w in _ON_WORDS + _OFF_WORDS:
        if t.startswith(w):
            on = w in _ON_WORDS
            rest = t[len(w):].strip()
            if w in ("开灯", "关灯"):
                rest = rest or "灯"
            return (on, rest) if rest else None
    # 动词在后：「床头灯关掉」
    for w in _OFF_WORDS + _ON_WORDS:
        if w in t:
            on = w in _ON_WORDS
            rest = t.replace(w, "").strip().strip("把").strip()
            return (on, rest) if rest else None
    return None


async def mi_quick(bridge, text):
    """开关句直接执行米家，不经模型

    返回 {"ok": True, "done": "..."}；不是开关句、或设备名对不上一律返回
    None，交给原来的路由，绝不自己猜设备。
    """
    parsed = split_switch(text)
    if not parsed:
        return None
    on, word = parsed
    if len(word) > 12:
        return None
    m = _mi(bridge)
    dev, _miss = await m.find(word)
    if dev is None:
        return None
    spec = await m.spec(str(dev.get("model") or ""))
    if not spec.get("ok"):
        return None
    prop = None
    for p in (spec.get("properties") or []):
        if p.get("type") == "bool" and "w" in str(p.get("rw") or ""):
            prop = p
            break
    if prop is None:
        return None
    w = await m.write(str(dev.get("did") or ""),
                      prop["siid"], prop["piid"], bool(on))
    if not w.get("ok"):
        return {"ok": False, "error": w.get("error")}
    return {"ok": True,
            "done": "%s已%s" % (dev.get("name"), "打开" if on else "关闭")}


def _mi(bridge):
    """每台 bridge 一个实例：规格与设备清单都缓存在里面

    模块在这里才 import：米家关着时整条路径不会碰到 bridge.mijia，
    少一个模块的常驻导入开销。
    """
    m = getattr(bridge, "_mijia", None)
    if m is None:
        from bridge.mijia import Mijia
        m = Mijia(bridge.auth, bridge.cfg)
        bridge._mijia = m
    return m


def _dev_brief(d):
    return {"name": d.get("name"), "room": d.get("room") or "",
            "did": d.get("did"), "online": bool(d.get("online")),
            "model": d.get("model")}


async def _mi_tool(name, a, bridge):
    """米家四个工具。全部先锁定设备再动手，锁定不了就把候选交回模型。"""
    m = _mi(bridge)

    if name == "mi_devices":
        r = await m.devices()
        if not r.get("ok"):
            return r
        items = r["items"]
        kw = str(a.get("keyword") or "").strip()
        if kw:
            items = [d for d in items
                     if kw in str(d.get("name") or "")
                     or kw in str(d.get("room") or "")]
        return {"ok": True, "count": len(items),
                "devices": [_dev_brief(d) for d in items[:30]]}

    word = str(a.get("device") or "").strip()
    if not word:
        return {"ok": False, "error": "没说清是哪台设备"}
    dev, miss = await m.find(word)
    if dev is None:
        return miss
    did = str(dev.get("did") or "")
    spec = await m.spec(str(dev.get("model") or ""))
    if not spec.get("ok"):
        return spec
    props = spec.get("properties") or []

    if name == "mi_state":
        rv = await m.read(did, props)
        vals = (rv.get("values") or {}) if rv.get("ok") else {}
        out_props = []
        for p in props[:24]:
            item = {"prop": p["name"], "type": p.get("type"),
                    "rw": p.get("rw") or ""}
            if p.get("en") and p["en"] != p["name"]:
                item["as"] = p["en"]          # 英文名，prop 填哪个都认
            if p["name"] in vals:
                item["now"] = vals[p["name"]]
            opts = p.get("options") or []
            if opts:
                item["options"] = [{"value": o["value"], "zh": o["zh"]}
                                   for o in opts[:8]]
            out_props.append(item)
        out = {"ok": True, "device": _dev_brief(dev), "properties": out_props}
        acts = spec.get("actions") or []
        if acts:
            out["actions"] = [{"name": x["name"],
                               **({"as": x["en"]} if x.get("en") and x["en"] != x["name"] else {})}
                              for x in acts[:10]]
        if not rv.get("ok"):
            out["note"] = "读当前值失败：%s" % rv.get("error")
        return out

    if name == "mi_set":
        prop = m.pick_prop(props, a.get("prop"))
        if prop is None:
            return {"ok": False,
                    "error": "「%s」上没有属性「%s」" % (dev.get("name"), a.get("prop")),
                    "properties": [p["name"] if p["name"] == p.get("en")
                                   else "%s(%s)" % (p["name"], p.get("en"))
                                   for p in props[:14]]}
        if "w" not in str(prop.get("rw") or ""):
            return {"ok": False, "error": "「%s」是只读的，改不了" % prop["name"]}
        try:
            val = m.coerce(prop, a.get("value"))
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        w = await m.write(did, prop["siid"], prop["piid"], val)
        if not w.get("ok"):
            return w
        name = dev.get("name")
        if prop.get("type") == "bool":
            on_off = "打开" if val else "关闭"
            if str(prop.get("en") or "").startswith("on"):
                done = "%s已%s" % (name, on_off)
            else:
                done = "%s：%s %s" % (name, prop["name"], on_off)
        else:
            done = "%s：%s 调到 %s" % (name, prop["name"], val)
        return {"ok": True, "done": done}

    if name == "mi_do":
        acts = spec.get("actions") or []
        if not acts:
            return {"ok": False, "error": "「%s」没有可执行的动作" % dev.get("name")}
        act = m.pick_action(acts, a.get("action"))
        if act is None:
            return {"ok": False,
                    "error": "「%s」没有动作「%s」" % (dev.get("name"), a.get("action")),
                    "actions": [x["name"] for x in acts[:8]]}
        w = await m.do(did, act["siid"], act["aiid"])
        if not w.get("ok"):
            return w
        return {"ok": True, "done": "%s：已执行「%s」" % (dev.get("name"), act["name"])}

    return {"ok": False, "error": "没有这个工具"}


async def _scene_check(acts, bridge):
    """把模型写的动作逐条落到「真设备 + 真属性」上

    模型只知道「大灯」「on」这种人话，不知道 did / siid / piid。这里一次把
    三条都对完：设备名换成设备真名、属性名换成规范名、值按属性类型转好。
    任何一条对不上就整体退回，让模型改 —— 宁可多一轮对话，也不把坏规则存进去
    （存进去的坏规则以后每次触发都会失败，而且现场没人能改）。
    """
    m = _mi(bridge)
    out = []
    for i, a in enumerate(acts or [], 1):
        if not isinstance(a, dict):
            return {"ok": False, "error": "第 %d 条不是对象" % i}
        word = str(a.get("dev") or a.get("device") or "").strip()
        if not word:
            return {"ok": False, "error": "第 %d 条没写设备名" % i}
        dev, miss = await m.find(word)
        if dev is None:
            miss = miss or {}
            return {"ok": False,
                    "error": "第 %d 条：%s" % (i, miss.get("error") or ("找不到「%s」" % word)),
                    "devices": (miss.get("devices") or [])[:20],
                    "candidates": (miss.get("candidates") or [])[:5]}
        name = str(dev.get("name") or word)
        spec = await m.spec(str(dev.get("model") or ""))
        if not spec.get("ok"):
            return {"ok": False, "error": "第 %d 条：%s 读不到能力表" % (i, name)}
        props = spec.get("properties") or []

        if a.get("action"):
            act = m.pick_action(spec.get("actions") or [], a.get("action"))
            if act is None:
                return {"ok": False,
                        "error": "第 %d 条：「%s」没有动作「%s」" % (i, name, a.get("action")),
                        "actions": [x["name"] for x in (spec.get("actions") or [])[:10]]}
            out.append({"dev": name, "action": act["name"]})
            continue

        prop = m.pick_prop(props, a.get("prop"))
        if prop is None:
            return {"ok": False,
                    "error": "第 %d 条：「%s」没有属性「%s」" % (i, name, a.get("prop")),
                    "properties": [p["name"] for p in props[:16]]}
        if "w" not in str(prop.get("rw") or ""):
            return {"ok": False,
                    "error": "第 %d 条：「%s」的「%s」是只读的" % (i, name, prop["name"])}
        try:
            val = m.coerce(prop, a.get("value"))
        except ValueError as e:
            return {"ok": False,
                    "error": "第 %d 条：%s" % (i, str(e)[:80]),
                    "options": [{"value": o.get("value"), "zh": o.get("zh")}
                                for o in (prop.get("options") or [])[:8]]}
        out.append({"dev": name, "prop": prop["name"], "value": val})
    return {"ok": True, "actions": out}


def _scene_brief(it):
    do = []
    for x in it.get("actions") or []:
        if x.get("action"):
            do.append("%s.%s" % (x.get("dev"), x.get("action")))
        else:
            do.append("%s.%s=%s" % (x.get("dev"), x.get("prop"), x.get("value")))
    return {"phrase": it.get("phrase"), "do": do,
            "say": it.get("say") or "", "runs": int(it.get("runs") or 0)}


async def _scene_tool(name, a, bridge):
    """场景四个工具。写规则一律先校验，执行复用 bridge._run_scene（有播报）。"""
    sc = getattr(bridge, "scenes", None)
    if sc is None:
        from bridge.scenes import Scenes
        sc = Scenes(bridge.cfg)
        bridge.scenes = sc

    if name == "scene_list":
        items = sc.all()
        if not items:
            return {"ok": True, "count": 0,
                    "note": "还没设过场景。用户要建就用 scene_add。"}
        return {"ok": True, "count": len(items),
                "scenes": [_scene_brief(x) for x in items]}

    phrase = str(a.get("phrase") or a.get("name") or "").strip()
    if not phrase:
        return {"ok": False, "error": "没说清是哪条场景"}

    if name == "scene_add":
        chk = await _scene_check(a.get("actions"), bridge)
        if not chk.get("ok"):
            return chk
        r = sc.add(phrase, chk["actions"], a.get("say") or "")
        if not r.get("ok"):
            return r
        it = r["scene"]
        return {"ok": True,
                "done": ("已覆盖场景「%s」" if r.get("replaced") else "已建好场景「%s」") % it["phrase"],
                "scene": _scene_brief(it),
                "note": "以后说这句话就会直接执行，不用叫唤醒词，也不用再经过你。"
                        "现在不要顺手执行一遍。"}

    if name == "scene_del":
        r = sc.remove(phrase)
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error"),
                    "scenes": [x.get("phrase") for x in sc.all()]}
        return {"ok": True, "done": "已删掉场景「%s」" % r["removed"].get("phrase")}

    if name == "scene_run":
        it = sc.get(phrase)
        if not it:
            return {"ok": False, "error": "没有叫「%s」的场景" % phrase,
                    "scenes": [x.get("phrase") for x in sc.all()]}
        runner = getattr(bridge, "_run_scene", None)
        if runner is not None:
            # speak=False：这条路径是模型在对话里调用的，播报交给模型那句最终回复，
            # 否则会「好的，打开了灯」播两遍。
            r = await runner(it, phrase, speak=False)
        else:
            r = await sc.run(it, _mi(bridge))
        return {"ok": bool(r.get("ok")),
                "done": list(r.get("done") or [])[:8],
                "failed": list(r.get("failed") or [])[:4],
                "spoken": r.get("say") or ""}

    return {"ok": False, "error": "没有这个工具"}


def _sched_brief(job):
    """给模型看的定时摘要：只说「几点做什么」，不带内部字段"""
    return {"id": job.get("id"), "when": job.get("when"),
            "kind": "每天" if job.get("kind") == "daily" else "仅一次",
            "do": job.get("do"), "say": job.get("say") or "",
            "enabled": bool(job.get("enabled", True)),
            "runs": int(job.get("runs") or 0),
            "last_note": job.get("last_note") or ""}


async def _sched_tool(name, a, bridge):
    """播放历史 + 定时四个工具。

    和场景一样的分工：模型只负责「把话翻成一条规则」，写进去就结束，
    真正到点执行由 Scheduler 干，不经过模型 —— 半夜三点模型答不上来或者慢，
    闹钟就哑了。
    """
    if name == "play_history":
        pl = getattr(bridge, "playlog", None)
        if pl is None or not pl.count():
            return {"ok": False, "error": "还没有播放记录"}
        kw = str(a.get("keyword") or "").strip()
        rec = pl.find_name(kw) if kw else pl.last()
        if not rec:
            return {"ok": False, "error": "最近播放里没找到「%s」" % kw,
                    "recent": [x.get("name") for x in pl.items(8)]}
        r = await bridge.player.play_logged(rec)
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error") or "这首放不了"}
        return {"ok": True, "now": r.get("now") or rec.get("name"),
                "online": bool(rec.get("online")),
                "note": "从最近播放里点的，不用说歌名"}

    tb = getattr(bridge, "schedules", None)
    if tb is None:
        from bridge.schedule import Schedules
        tb = Schedules(bridge.cfg)
        bridge.schedules = tb

    if name == "schedule_list":
        items = tb.briefs()
        if not items:
            return {"ok": True, "count": 0,
                    "note": "还没设过定时。用户要设就用 schedule_add。"}
        return {"ok": True, "count": len(items),
                "jobs": [_sched_brief(x) for x in items]}

    if name == "schedule_add":
        act = a.get("action")
        if not isinstance(act, dict):
            return {"ok": False, "error": "没说清到点做什么（action 为空）"}
        kind = str(a.get("kind") or "daily")
        r = tb.add(kind, a.get("at") or "", act, a.get("say") or "",
                   a.get("date") or "", a.get("minutes") or 0)
        if not r.get("ok"):
            return r
        job = r["job"]
        return {"ok": True, "done": "已设好：%s %s" % (job["when"], job["do"]),
                "job": _sched_brief(job),
                "note": "到点会自己执行，不用再确认。现在不要顺手执行一遍。"}

    if name == "schedule_del":
        key = str(a.get("id") or a.get("key") or "").strip()
        if not key:
            return {"ok": False, "error": "没说删哪条",
                    "jobs": [_sched_brief(x) for x in tb.briefs()]}
        r = tb.remove(key)
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error"),
                    "jobs": [_sched_brief(x) for x in tb.briefs()]}
        return {"ok": True, "done": "已删掉 %s %s" % (r["removed"].get("when"),
                                                   r["removed"].get("do"))}

    return {"ok": False, "error": "没有这个工具"}


async def run_tool(name, args, bridge):
    """执行一个工具，返回给模型看的摘要（尽量短，省 token）"""
    a = args or {}
    # 进/退会话：这里只回一个信号，真正开/关会话由 main 处理 ——
    # session 状态归主流程，工具层不去碰。2026-11-30 18:10 用户要求：
    # 「跟我聊天」这类语义交给模型判断，不再只靠 enter 短语白名单。
    if name == "enter_session":
        mode = str(a.get("mode") or "chat").strip().lower()
        if mode not in ("chat", "exit"):
            mode = "chat"
        return {"ok": True, "session": mode, "note": "已交给主流程，不必再说话"}
    lib = bridge.library
    player = bridge.player
    speaker = bridge.speaker

    if name == "search_web":
        q = str(a.get("query") or "").strip()
        if not q:
            return {"ok": False, "error": "查询词为空"}
        q2 = simplify_query(q)
        out = await _search_web(q2)
        if out.get("ok"):
            out["note"] = "只念结论，一句话，不念网址和来源"
        return out

    if name == "search_library":
        q = str(a.get("query") or "").strip()
        if not q:
            return {"ok": False, "error": "查询词为空"}
        tracks = lib.search(q, limit=_clip(a.get("limit"), 1, 20, 5))
        if not tracks:
            # 文件索引只是飞牛库的快照，空索引不等于飞牛里没有（2026-12-02
            # 装完未配目录时索引 0 首，模型据此回「曲库里没有许嵩」，实际
            # 飞牛有 93 首）。这里回落飞牛曲库，结果标 provider=fn 交给
            # play_online 播，别让模型对用户说「没有」。
            fn = _online(bridge)
            rows = []
            if fn is not None:
                try:
                    rows = await asyncio.to_thread(fn.search, q, 10)
                except Exception as e:                 # noqa: BLE001
                    log.warning("飞牛曲库搜索失败：%s", str(e)[:100])
            # 飞牛的搜索是模糊的：查「不存在的东西zzz」也能回 50 条（林俊杰
            # 的《不存在的情人》之类）。不按包含关系筛一遍，模型会拿去硬播。
            qn = online_mod._norm_text(q)
            rows = [r for r in (rows or [])
                    if qn and (qn in online_mod._norm_text(r.get("name"))
                               or qn in online_mod._norm_text(r.get("artist")))]
            if rows:
                return {"ok": True, "count": len(rows), "provider": "fn",
                        "tracks": [{"id": r.get("id"), "name": r.get("name"),
                                    "artist": r.get("artist"),
                                    "online": bool(r.get("online"))}
                                   for r in rows[:5]],
                        "note": "文件索引没命中，以下来自飞牛音乐曲库；播放用 play_online"}
            # 两边都没有才是真的没有
            return {"ok": False, "error": "曲库里没有「%s」" % q}
        out = {"ok": True, "count": len(tracks),
               "tracks": [{"id": t.tid, "name": t.name, "artist": t.artist,
                           "genre": t.genre} for t in tracks[:5]]}
        if len(tracks) < WEAK_HITS:
            out["weak"] = True
            out["hint"] = "命中很少，可能不是用户要的那一类；可以 list_folders 看目录"
        return out

    if name == "search_by_tags":
        tg = getattr(bridge, "tagger", None)
        if not tg:
            return {"ok": False, "error": "画像模块没初始化"}
        want = {}
        moods = _enum_list(a.get("mood"), MOODS)
        if moods:
            want["mood"] = moods
        scenes = _enum_list(a.get("scene"), SCENES)
        if scenes:
            want["scene"] = scenes
        for key, allowed in (("tempo", TEMPOS), ("vocal", VOCALS), ("energy", ENERGIES)):
            v = str(a.get(key) or "").strip()
            if v in allowed:
                want[key] = v
        if not want:
            return {"ok": False,
                    "error": "没有可用的画像条件。如果用户说的是「年代」（八零年代、老歌）、"
                             "「语言」（英文歌）或「地区」这类，曲库里没有这些字段；"
                             "改用 list_artists 找具体歌手，或 list_folders 看目录，"
                             "都对不上就用 speak 直说没有这一类。"}
        limit = _clip(a.get("limit"), 3, 60, 20)
        # 先多取一些候选（最多 60），再交给模型按用户原话精排——
        # 画像只能保证「都在这一类里」，贴合度排序需要模型看曲名/歌手再判断
        tracks, dropped = tg.search(want, max(limit, 60))
        if not tracks:
            st = tg.status()
            return {"ok": False,
                    "error": "按这个画像没找到歌；已标画像 %d/%d 首，"
                             "可能这一类的歌还没标到，或换个说法再试"
                             % (st.get("covered", 0), st.get("total", 0))}
        ranked = False
        if len(tracks) > limit:
            desire = str(a.get("vibe") or "").strip() or _want_text(want)
            picked = await _rank_tagged(bridge, desire, tracks, limit)
            if picked:
                tracks = picked
                ranked = True
        # 精排过就按顺序播（最贴的在最前），没精排才随机
        await player.start_tracks(tracks, "seq" if ranked else "shuffle")
        out = {"ok": True, "count": len(tracks), "mode": "顺序" if ranked else "随机",
               "ranked": ranked,
               "understanding": str(a.get("note") or "").strip(),
               "first": _nice(tracks[0]),
               "picked": [_nice(t) for t in tracks[:5]]}
        if dropped:
            out["relaxed"] = dropped
            out["hint"] = "严格条件下歌太少，已放宽：%s" % "、".join(dropped)
        return out

    if name == "similar_to":
        tg = getattr(bridge, "tagger", None)
        if not tg:
            return {"ok": False, "error": "画像模块没初始化"}
        cur = None
        if 0 <= getattr(player, "cursor", -1) < len(getattr(player, "queue", []) or []):
            cur = player.queue[player.cursor]
        if not cur:
            return {"ok": False, "error": "现在没在播歌，不知道跟哪首像"}
        limit = _clip(a.get("limit"), 3, 60, 20)
        tracks = tg.similar(cur, limit)
        if not tracks:
            return {"ok": False,
                    "error": "《%s》还没有画像，或者库里没有相近的歌" % _nice(cur)}
        await player.start_tracks(tracks, "shuffle")
        return {"ok": True, "count": len(tracks), "mode": "随机",
                "based_on": _nice(cur), "first": _nice(tracks[0]),
                "picked": [_nice(t) for t in tracks[:5]]}

    if name == "pick_by_vibe":
        vibe = str(a.get("vibe") or "").strip()
        if not vibe:
            return {"ok": False, "error": "没给氛围描述"}
        limit = _clip(a.get("limit"), 3, 30, 15)
        genres = [str(x).strip() for x in (a.get("genres") or []) if str(x).strip()]
        # 候选池：按流派取，或全库随机抽 60 首，交给模型从里面挑
        pool = _vibe_pool(lib, genres, size=60)
        if not pool:
            return {"ok": False, "error": "曲库里没有可挑的歌"}
        picked = await _rank_by_vibe(bridge, vibe, pool, limit)
        if not picked:
            return {"ok": False, "error": "没能从候选里挑出符合「%s」的歌" % vibe}
        log.info("vibe 挑选 vibe=%s 候选=%d 选中=%d → %s", vibe, len(pool),
                 len(picked), "；".join(_nice(t) for t in picked[:6]))
        await player.start_tracks(picked, "shuffle")
        return {"ok": True, "count": len(picked), "vibe": vibe,
                "first": _nice(picked[0]),
                "picked": [_nice(t) for t in picked[:5]]}

    if name == "play_search":
        q = str(a.get("query") or "").strip()
        g = str(a.get("genre") or "").strip()
        mode = a.get("mode") if a.get("mode") in ("shuffle", "seq", "loop") else "shuffle"
        limit = _clip(a.get("limit"), 0, 60, 20)
        if g and not q:
            tracks = lib.pick_genre(g, mode, limit or 20)
            if not tracks:
                return {"ok": False, "error": "曲库里没有「%s」这个流派的歌" % g}
        else:
            tracks = lib.pick(q, mode, limit) if q else lib.random_pick(limit or 20)
        if not tracks:
            # 索引空/没命中时先问飞牛曲库：它才是这个项目的曲库本体
            if q:
                r = await online_search_play(bridge, q, min(limit or 5, 10))
                if r.get("ok"):
                    r["source"] = "fn"
                    r["note"] = "文件索引没命中，按飞牛音乐曲库播放"
                    return r
                return {"ok": False,
                        "error": r.get("error") or ("曲库里没有「%s」" % q)}
            return {"ok": False, "error": "曲库是空的（还没扫到音乐文件）"}
        await player.start_tracks(tracks, mode)
        out = {"ok": True, "count": len(tracks), "mode": MODE_NAMES[mode],
               "first": _nice(tracks[0]),
               "understanding": str(a.get("note") or "").strip()}
        if q and len(tracks) < WEAK_HITS:
            out["weak"] = True
            out["hint"] = ("只按名字撞到 %d 首，可能不是用户要的那一类；"
                           "可以先 list_folders 看有没有更像的目录" % len(tracks))
        return out

    if name == "list_speakers":
        # 让模型自己看有哪些音箱、哪些组，别凭空编房间名
        ctxs = getattr(bridge, "_ctxs", None) or {}
        gs = getattr(bridge, "groups", None)
        cur = str(getattr(bridge, "_cur_did", "") or "")
        devs = []
        for did, c in ctxs.items():
            pl = c.get("player")
            st = pl.status() if pl is not None else {}
            devs.append({"name": c.get("name") or did,
                         "hardware": c.get("hardware") or "",
                         "current": did == cur,
                         "playing": bool(st.get("playing")),
                         "now": st.get("now") or ""})
        groups = []
        if gs is not None:
            for g in gs.list():
                groups.append({
                    "name": g["name"],
                    "members": [(ctxs.get(d) or {}).get("name") or d
                                for d in g["members"]],
                    "volume": g.get("volume") or 0})
        return {"ok": True, "devices": devs, "groups": groups,
                "playing": (gs.playing() if gs is not None else None)}

    if name == "play_on_group":
        # 一组一起放。组名对不上时退回「单台设备」，不让模型白跑一趟。
        gs = getattr(bridge, "groups", None)
        if gs is None:
            return {"ok": False, "error": "音响组功能没初始化"}
        who = str(a.get("group") or "").strip()
        q = str(a.get("query") or "").strip()
        mode = a.get("mode") if a.get("mode") in ("shuffle", "seq", "loop") else "shuffle"
        g = gs.resolve(who) if who else None
        ctxs = getattr(bridge, "_ctxs", None) or {}
        if g is None:
            router = getattr(bridge, "router", None)
            got = router._resolve_device(who, ctxs) if (router is not None and who) else None
            if not got:
                names = "、".join(x["name"] for x in gs.list()) or "（还没配组）"
                return {"ok": False,
                        "error": "没找到「%s」这组音箱，现有的组：%s" % (who, names)}
            did, c = got
            pl = c.get("player")
            if pl is None:
                return {"ok": False, "error": "目标设备没有可用的播放器"}
            tracks, err = await gs.pick(q, mode, 20)
            if not tracks:
                return {"ok": False, "error": err or "没有可播放的曲目"}
            await pl.start_tracks(tracks, mode)
            return {"ok": True, "group": c.get("name") or did, "devices": 1,
                    "count": 1, "now": str(tracks[0])}
        tracks, err = await gs.pick(q, mode, 20)
        if not tracks:
            return {"ok": False, "error": err or "没有可播放的曲目"}
        r = await gs.play(g, tracks, mode, "语音组播")
        # 说话台若不在这一组里，把它停住 —— 否则卧室这台跟着唱，人在卧室听不清回复
        cur_pl = getattr(bridge, "player", None)
        if cur_pl is not None and cur_pl not in (gs._players or []):
            try:
                await cur_pl.pause("组播挪到别处")
                cur_pl.hold_after_speech = True
                cur_pl._deferred_start = None
            except Exception:                        # noqa: BLE001
                log.exception("组播前暂停说话台失败")
        return r

    if name == "control_group":
        gs = getattr(bridge, "groups", None)
        if gs is None:
            return {"ok": False, "error": "音响组功能没初始化"}
        act = str(a.get("action") or "").strip()
        who = str(a.get("group") or "").strip()
        if act == "volume":
            v = _clip(a.get("value"), 0, 100, None)
            if v is None:
                return {"ok": False, "error": "没说音量调到多少"}
            g = gs.get(who) if gs.get(who) else gs.resolve(who)
            if g is None and gs.active:
                g = gs.get(gs.active.get("id") or "")
            if g is None:
                return {"ok": False, "error": "没找到要调音量的那组"}
            return await gs.volume(g["id"], v)
        table = {"pause": gs.pause, "resume": gs.resume,
                 "next": gs.next, "prev": gs.prev, "stop": gs.stop}
        fn = table.get(act)
        if fn is None:
            return {"ok": False, "error": "不认识的动作：%s" % act}
        if who:
            g = gs.resolve(who)
            if g is None:
                return {"ok": False, "error": "没找到「%s」这组" % who}
            if not gs.active or gs.active.get("id") != g["id"]:
                return {"ok": False, "error": "「%s」这组现在没在放" % g["name"]}
        if not gs.active:
            return {"ok": False, "error": "现在没有组在放"}
        return await fn()

    if name == "play_on_device":
        # 跨设备点播：模型自己判断「另一台」「迷你音箱」指谁，再交给那台的 player。
        # 设备解析复用 router 那一套（含 config 里的 aliases），规则和模型同一个口径。
        who = str(a.get("device") or "").strip()
        q = str(a.get("query") or "").strip()
        mode = a.get("mode") if a.get("mode") in ("shuffle", "seq", "loop") else "shuffle"
        ctxs = getattr(bridge, "_ctxs", None) or {}
        if len(ctxs) < 2:
            return {"ok": False, "error": "只配了一台音箱，没有别的设备可以放"}
        if not who:
            return {"ok": False, "error": "没说清是哪一台"}
        router = getattr(bridge, "router", None)
        got = router._resolve_device(who, ctxs) if router is not None else None
        if not got:
            names = "、".join(str(c.get("name") or "") for c in ctxs.values())
            return {"ok": False, "error": "没找到「%s」，现有的是：%s" % (who, names)}
        did, ctx = got
        if did == getattr(bridge, "_cur_did", ""):
            return {"ok": False,
                    "error": "「%s」就是当前这台，直接放就行，不用跨设备" % ctx.get("name")}
        pl = ctx.get("player")
        if pl is None:
            return {"ok": False, "error": "目标设备没有可用的播放器"}
        tracks = lib.pick(q, mode, 20) if q else lib.random_pick(20)
        if not tracks:
            return {"ok": False, "error": ("曲库里没有「%s」" % q) if q else "曲库是空的"}
        await pl.start_tracks(tracks, mode)
        nm = ctx.get("name") or who
        # 「挪过去」：当前这台暂停，别两台一起响（用户 2026-11-21 19:27 选 B）。
        # 同时置 hold_after_speech，设备端收尾查到 hold:true 就不会把它接回来。
        cur_pl = getattr(bridge, "player", None)
        if cur_pl is not None and cur_pl is not pl:
            try:
                await cur_pl.pause("跨设备挪走")
                cur_pl.hold_after_speech = True
                # 清掉「暂缓起播」的队列：语音轮次里点播会先挂起不推流，
                # 12 秒没等到 resume 兜底会自己拉起来 —— 跨设备挪走时那是白暂停
                # （2026-11-21 19:31 实测：暂停 5 秒后又被兜底起播）
                cur_pl._deferred_start = None
            except Exception:
                log.exception("跨设备暂停当前设备失败")
        # 不返回 spoken：让模型自己组织一句话，模板话术太机械。
        return {"ok": True, "device": nm, "count": len(tracks),
                "first": _nice(tracks[0])}

    if name == "control_on_device":
        # 跨设备控制：暂停/继续/切歌/停止/音量。设备解析与 play_on_device 同一口径。
        who = str(a.get("device") or "").strip()
        act = str(a.get("action") or "").strip()
        ctxs = getattr(bridge, "_ctxs", None) or {}
        if len(ctxs) < 2:
            return {"ok": False, "error": "只配了一台音箱，没有别的设备可以控制"}
        if not who:
            return {"ok": False, "error": "没说清是哪一台"}
        _router = getattr(bridge, "router", None)
        got = _router._resolve_device(who, ctxs) if _router is not None else None
        if not got:
            names = "、".join(str(c.get("name") or "") for c in ctxs.values())
            return {"ok": False, "error": "没找到「%s」，现有的是：%s" % (who, names)}
        did, ctx = got
        nm = ctx.get("name") or who
        if act == "volume":
            v = _clip(a.get("value"), 0, 100, None)
            if v is None:
                return {"ok": False, "error": "没说音量调到多少"}
            sp = ctx.get("speaker")
            if sp is None:
                return {"ok": False, "error": "目标设备没有音箱对象"}
            r = await sp.set_volume(v)
            if not r.get("ok"):
                return {"ok": False, "error": r.get("error") or "设置失败"}
            return {"ok": True, "device": nm, "done": "音量调到 %d" % v}
        table = {"pause": ("pause", "暂停了"), "resume": ("resume", "接着放"),
                 "next": ("next", "下一首"), "prev": ("prev", "上一首"),
                 "stop": ("stop", "停了")}
        if act not in table:
            return {"ok": False, "error": "不认识的动作：%s" % act}
        pl = ctx.get("player")
        if pl is None:
            return {"ok": False, "error": "目标设备没有播放器"}
        fn, word = table[act]
        # pause/resume/stop 收 reason，next/prev 不收，统一传参会 TypeError
        if act in ("pause", "resume", "stop"):
            await getattr(pl, fn)("跨设备")
        else:
            await getattr(pl, fn)()
        return {"ok": True, "device": nm, "done": word}

    if name == "list_genres":
        items = lib.genres()[:25]
        total = sum(c for _, c in lib.genres())
        return {"ok": True, "covered": total, "total": len(lib.tracks),
                "genres": [{"name": k, "count": v} for k, v in items]}

    if name == "list_folders":
        prefix = str(a.get("prefix") or "").strip()
        return _list_folders(bridge, prefix)

    if name == "resolve_names":
        names = [str(x).strip() for x in (a.get("names") or []) if str(x).strip()][:8]
        if not names:
            return {"ok": False, "error": "没给歌手名"}
        lib.scan()
        counts = {}
        for t in lib.tracks:
            nm = (t.artist or "").strip()
            if nm:
                counts[nm] = counts.get(nm, 0) + 1
        out = []
        for n in names:
            low = n.lower()
            hit = [(k, v) for k, v in counts.items() if low in k.lower()]
            hit.sort(key=lambda kv: -kv[1])
            out.append({"name": n,
                        "count": sum(v for _, v in hit),
                        "artists": [{"name": k, "count": v} for k, v in hit[:3]]})
        total = sum(x["count"] for x in out)
        res = {"ok": True, "total": total, "names": out}
        if total == 0:
            res["hint"] = ("这些名字库里都没有；也许用户指的是别的写法，"
                           "或者换个方向（目录、流派、画像）再找")
        return res

    if name == "list_artists":
        q = str(a.get("query") or "").strip().lower()
        limit = _clip(a.get("limit"), 1, 50, 20)
        lib.scan()
        counts = {}
        for t in lib.tracks:
            nm = (t.artist or "").strip()
            if not nm:
                continue
            if q and q not in nm.lower():
                continue
            counts[nm] = counts.get(nm, 0) + 1
        items = sorted(counts.items(), key=lambda kv: -kv[1])[:limit]
        return {"ok": True, "count": len(items),
                "artists": [{"name": k, "count": v} for k, v in items]}

    if name == "play_folder":
        path = str(a.get("path") or "").strip()
        roots = _roots(bridge)
        if not path or not _under_roots(path, roots):
            return {"ok": False, "error": "路径不在曲库目录里"}
        mode = a.get("mode") if a.get("mode") in ("shuffle", "seq", "loop") else "shuffle"
        limit = _clip(a.get("limit"), 0, 60, 20)
        tracks = lib.search_in(path, "", limit, shuffle=(mode == "shuffle"))
        if not tracks:
            return {"ok": False, "error": "这个文件夹里没有歌"}
        await player.start_tracks(tracks, mode)
        return {"ok": True, "count": len(tracks), "mode": MODE_NAMES[mode],
                "first": _nice(tracks[0])}

    if name == "play_track":
        raw = str(a.get("id") or "").strip()
        t = lib.get(raw)
        if not t:
            # 模型常常把「歌手 - 歌名」直接当 id 填进来（2026-11-28 19:47 实测：
            # play_track{"id":"张国荣 - 别话"}），旧行为是直接报错，它再花一整轮
            # search_library 拿 id、再调一次 play_track —— 白等 6 秒，同一首还可能
            # 被前面那一批起播盖住重来一遍。这里就地当成搜索词：
            # 唯一命中就直接放，多命中就把候选交回去让它选，都不中才报错。
            hits = lib.search(raw, limit=5) if raw else []
            if len(hits) == 1:
                t = hits[0]
            elif len(hits) > 1:
                return {"ok": False,
                        "error": "「%s」对上好几首，id 要指定一个" % raw,
                        "candidates": [{"id": x.get("id"), "name": _nice(x)}
                                       for x in hits]}
            else:
                return {"ok": False, "error": "曲库里没有这个 id，也没搜到「%s」" % raw}
        await player.start_tracks([t], "one")
        return {"ok": True, "first": _nice(t)}

    if name == "jump":
        # 「我要听第三首」：直接在现成队列里跳，不重新搜、不重放整批。
        # 2026-11-18 14:28 实测：模型听懂了这个意思，但工具表里只有
        # control{next,prev}，没有「跳到第 N 首」，它只能挑最接近的
        # play_daily，于是把 30 首推荐从头重放了 —— 缺的是这只手，不是理解。
        try:
            n = int(a.get("index"))
        except (TypeError, ValueError):
            return {"ok": False, "error": "第几首要给个数字"}
        q = list(getattr(player, "queue", []) or [])
        if not q:
            return {"ok": False, "error": "现在没在放，先说想听什么"}
        if not (1 <= n <= len(q)):
            return {"ok": False, "error": "没找到第 %d 首，队列只有 %d 首" % (n, len(q))}
        r = await player.jump(n - 1)
        if isinstance(r, dict) and r.get("ok") is False:
            return {"ok": False, "error": str(r.get("error") or "没跳过去")}
        return {"ok": True, "index": n, "count": len(q), "now": str(q[n - 1])}

    if name == "control":
        act = str(a.get("action") or "")
        table = {"pause": ("pause", "暂停了"), "resume": ("resume", "接着放"),
                 "next": ("next", "下一首"), "prev": ("prev", "上一首"),
                 "stop": ("stop", "停了")}
        if act not in table:
            return {"ok": False, "error": "不认识的控制动作"}
        fn, word = table[act]
        # pause/resume/stop 收 reason 参数，next/prev 不收，统一传参会 TypeError
        if act in ("pause", "resume", "stop"):
            await getattr(player, fn)("语音")
        else:
            await getattr(player, fn)()
        return {"ok": True, "done": word}

    if name == "set_mode":
        mode = str(a.get("mode") or "")
        if mode not in ("shuffle", "seq", "loop"):
            return {"ok": False, "error": "模式只能是 shuffle/seq/loop"}
        await player.set_mode(mode)
        return {"ok": True, "mode": MODE_NAMES[mode]}

    if name == "set_volume":
        if a.get("value") is not None:
            target = _clip(a.get("value"), 0, 100, 40)
        elif a.get("delta") is not None:
            st = await speaker.get_state(ttl=2.0)
            cur = st.get("volume")
            if cur is None:
                return {"ok": False, "error": "读不到当前音量"}
            target = _clip(int(cur) + _clip(a.get("delta"), -50, 50, 0), 0, 100, int(cur))
        else:
            return {"ok": False, "error": "要么给 value，要么给 delta"}
        r = await speaker.set_volume(target)
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error") or "设置失败"}
        return {"ok": True, "volume": target}

    if name == "speak":
        text = str(a.get("text") or "").strip()
        if not text:
            return {"ok": False, "error": "没有要说的内容"}
        return {"ok": True, "spoken": text}

    if name == "play_my_playlist":
        return await online_playlist(bridge, str(a.get("name") or "").strip(), "seq")

    if name == "play_daily":
        return await online_daily(bridge, "seq")

    if name == "play_online":
        return await online_search_play(bridge, a.get("query"),
                                        _clip(a.get("limit"), 1, 20, 5))

    if name == "now_playing":
        # 读而不是猜：模型问「现在放什么」时唯一的可靠来源。
        # 以前没有这个工具，模型只能凭上下文硬答，实测 2026-11-28 17:15
        # 队列停着第 3/30 首《雨季症候》，它回了「现在没在放」。
        st = player.status()
        out = {
            "playing": bool(st.get("playing")),
            "paused": bool(st.get("paused")),
            "now": st.get("now") or "",
            "index": int(st.get("index") or 0),
            "total": int(st.get("total") or 0),
            "pos": int(st.get("pos") or 0),
            "dur": int(st.get("dur") or 0),
            "mode": st.get("mode") or "",
            "upcoming": list(st.get("upcoming") or [])[:3],
        }
        try:
            _vs = await speaker.get_state(ttl=3.0)
            if _vs.get("volume") is not None:
                out["volume"] = int(_vs["volume"])
        except Exception:
            pass
        if not out["now"]:
            out["note"] = "队列是空的，现在没有在放歌"
        return out

    if name in MI_NAMES:
        if not mijia_on(getattr(bridge, "cfg", None)):
            return _fail("米家设备没启用，先在控制台「米家设备」页打开开关")
        return await _mi_tool(name, a, bridge)

    if name in ("scene_list", "scene_add", "scene_del", "scene_run"):
        return await _scene_tool(name, a, bridge)

    if name in ("play_history", "schedule_list", "schedule_add", "schedule_del"):
        return await _sched_tool(name, a, bridge)

    return {"ok": False, "error": "没有这个工具"}


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False)
