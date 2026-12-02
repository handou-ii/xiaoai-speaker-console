"""模型 → 音箱 的整链路测速

单独成一个模块，不引 aiohttp / speaker 这些重依赖：这样这层判定能在
没有设备、没有网关的环境里跑单测，接口层只负责把 llm 与 speaker 传进来。
"""
import logging
import time

log = logging.getLogger("modeltest")

# 测试时让模型说的那一句，也是音箱会念出来的那一句（2026-11-18 用户指定）。
# 用「只回这一句」把模型的自由发挥压住：多回半句，播报就要多念三四秒。
TEST_PROMPT = "只回这一句，不要多说：你好，我是你的控制台 AI 助手，有需要随时唤醒我"


async def model_test(llm, speaker, text=TEST_PROMPT, speak=True):
    """返回 {ok, reply, ms, speak, spoke, say_ms, error}

    ok 表示「整条链路通」：模型回了文本，并且这句文本被播报通道送了出去。
    只有模型通了、声音没出来，判 ok=False —— 用户要的是听见声音，
    不是看到一个 HTTP 200（地址能连、模型名写错、TTS 通道坏掉都会 200）。
    speak=False 时只测接口，退化成纯模型测速。
    """
    if not getattr(llm, "configured", False):
        return {"ok": False, "speak": bool(speak),
                "error": "先填 base_url 与模型名再测"}
    r = await llm.test(text)
    r["speak"] = bool(speak)
    if not speak or not r.get("ok"):
        return r
    reply = str(r.get("reply") or "").strip()
    if not reply:
        r.update(ok=False, spoke=False,
                 error="模型回了空内容，没有可念的文字")
        return r
    if speaker is None:
        r.update(ok=False, spoke=False,
                 error="播报通道没就绪，没能念出来")
        return r
    t0 = time.perf_counter()
    try:
        await speaker.say(reply)
        r["spoke"] = True
    except Exception as e:
        log.warning("测试播报失败：%s", e)
        r["spoke"] = False
        r["ok"] = False
        r["error"] = "模型通了，但音箱没念出来：%s" % str(e)[:140]
    r["say_ms"] = int((time.perf_counter() - t0) * 1000)
    return r
