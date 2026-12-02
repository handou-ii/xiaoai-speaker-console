"""格式兼容：设备不认的音频现场转成 mp3 推流（管道，不落盘）

为什么需要：小爱各型号支持的封装并不一样，`.ape`、`.wma`、`.wv`、`.dsf`
这类基本都不认。以前是把原文件原样推过去，设备不认就静默不播、也没有回执，
听感上就是"点了没反应"。

策略由 `transcode` 段控制，缺省（老配置里没有这一段）走 auto：

    "transcode": {
      "mode": "auto",                  auto | always | off
      "bitrate": "192k",
      "passthrough": [".mp3", ".m4a", ".flac", ".wav", ".ogg", ".aac"]
    }

  auto    白名单内的原样推（带宽省、无 CPU），其余现场转 mp3
  always  除 mp3 外全转（老型号连 flac、24bit 都不吃时用）
  off     全不转，回到旧行为

本模块只做判断与拼参数，不碰 aiohttp、不起进程，方便用真值表测。
"""
import os
import re

# 市面在售小米音箱（L 系列、Pro、Play、Art 等）普遍能直读的封装。
# 不进这个集合的一律转 mp3 —— 转错最多浪费一点 CPU，不转错就是不出声。
PASSTHROUGH = (".mp3", ".m4a", ".flac", ".wav", ".ogg", ".aac")

MODES = ("auto", "always", "off")

# 只接受 96k / 128k / 192k / 320k 这种写法，挡住手填的怪值直接进命令行
_BITRATE = re.compile(r"^(\d{2,3})k?$")


def settings(cfg):
    """从配置里取 (mode, bitrate, 直推后缀集合)，非法值一律回落到默认"""
    mode = str(cfg.get("transcode", "mode", default="auto") or "auto").strip().lower()
    if mode not in MODES:
        mode = "auto"

    bitrate = str(cfg.get("transcode", "bitrate", default="192k") or "192k").strip()
    m = _BITRATE.match(bitrate.lower())
    if m and 64 <= int(m.group(1)) <= 320:
        bitrate = "%sk" % m.group(1)
    else:
        bitrate = "192k"

    raw = cfg.get("transcode", "passthrough", default=None)
    keep = set()
    if isinstance(raw, list):
        for e in raw:
            if isinstance(e, str) and e.strip():
                e = e.strip().lower()
                keep.add(e if e.startswith(".") else "." + e)
    if not keep:
        keep = set(PASSTHROUGH)
    return mode, bitrate, keep


def bitrate_for(path, cfg, real_ext=""):
    """需要转码就返回目标码率字符串，不需要（或关掉了）返回 None

    real_ext 传文件头嗅探出的真实后缀，优先于文件名后缀：曲库里存在
    后缀写 .flac 实际是 OggS 的文件，按文件名判断会漏转或白转。
    """
    mode, bitrate, keep = settings(cfg)
    if mode == "off":
        return None
    ext = (real_ext or os.path.splitext(path or "")[1] or "").lower()
    if mode == "always":
        return None if ext == ".mp3" else bitrate
    return None if ext in keep else bitrate


def ffmpeg_cmd(exe, path, start=0, bitrate="192k"):
    """拼出「解码 + 编码 mp3 + 写标准输出」的命令

    - `-ss` 放在 `-i` 前面：先跳到位置再解码，长文件不用从头解一遍
    - `-vn/-sn/-dn`：丢掉封面图与外挂轨。ape/flac 内嵌封面是视频流，
      不丢的话 mp3 复用器会报 "Unsupported codec" 或写出带图的怪帧
    - `-map 0:a:0`：只取第一条音频轨，避免多轨文件转出错位的声音
    - `-id3v2_version 0 -write_xing 0`：管道里没法回头改文件头，
      Xing/ID3 头写了也是坏的，干脆不要，纯 mp3 帧最省事
    """
    cmd = [exe, "-nostdin", "-hide_banner", "-loglevel", "error"]
    # 起点允许小数：组播对齐要用亚秒级起点把几台摆到同一位置
    try:
        start = round(max(0.0, float(start or 0)), 3)
    except (TypeError, ValueError):
        start = 0.0
    if start > 0:
        cmd += ["-ss", "%.3f" % start]
    cmd += [
        "-i", path,
        "-vn", "-sn", "-dn", "-map", "0:a:0",
        "-c:a", "libmp3lame", "-b:a", bitrate,
        "-id3v2_version", "0", "-write_xing", "0",
        "-f", "mp3", "pipe:1",
    ]
    return cmd
