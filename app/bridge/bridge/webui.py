"""HTTP 路由：WebUI 静态资源 + 控制 API + 音频回传

分三层能力：
  * 播放控制   —— 只依赖小米账号（serviceToken），与 OpenClaw 无关
  * 配置管理   —— 音乐路径、自定义指令、OpenClaw 地址，写回 config.json
  * 诊断       —— 登录态、OpenClaw 连通性、MCP 工具清单、网关日志
"""
import asyncio
import base64
import gzip
import mimetypes
import tempfile
import hashlib
import json
import logging
import os
import re
import shutil
import time

import aiohttp
from aiohttp import web

from .agent import canonical as oc_canonical, host_ip as oc_host_ip
from .audio import sniff_ext
from .rules import (WakeMatcher, names_from_patterns, normalize,
                    strip_device_wake)
from . import online, fnmusic, security, transcode
from .music import Track
from . import playlog as playlog_mod
from .modeltest import model_test, TEST_PROMPT
from .speaker import DEFAULT_VOICE, EDGE_VOICES, EDGE_VOICE_IDS
from .session import clip_reply, ENTER_REPLY, EXIT_REPLY

log = logging.getLogger("webui")

AUDIO_EXTS = (".mp3", ".flac", ".m4a", ".wav", ".ape", ".ogg", ".wma")

# ---------- 静态资源：gzip + 版本化缓存 ----------
# 页面资源总共不到 200 KB，压一遍毫秒级；按 mtime 命中，超上限整表清空。
_GZ_CACHE = {}
_GZ_MAX = 32
_GZ_EXTS = (".html", ".css", ".js", ".json", ".svg", ".txt", ".map", ".ico")
_LONG_CACHE_EXTS = (".css", ".js", ".svg", ".png", ".jpg", ".jpeg", ".webp",
                    ".woff", ".woff2", ".ico")


def _serve_static(request, path, versioned=False):
    """带 gzip / ETag / 缓存头的静态文件响应。

    原来用 add_static，既没有压缩也没有长缓存：8790 的 app.js 每次
    70 KB 全量下载，手机上首屏明显慢一截。这里统一成和 8900 一致的
    策略：文本类走 gzip，带 ?v= 的一律 immutable，HTML 每次回源校验。
    """
    if os.path.isdir(path):
        path = os.path.join(path, "index.html")
    if not os.path.isfile(path):
        raise web.HTTPNotFound()
    try:
        st = os.stat(path)
    except OSError:
        raise web.HTTPNotFound()

    ext = os.path.splitext(path)[1].lower()
    ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
    if ext in (".html", ".css", ".js", ".json", ".svg", ".txt", ".map"):
        ctype += "; charset=utf-8"

    etag = '"%x-%x"' % (st.st_size, int(st.st_mtime))
    headers = {"ETag": etag, "Vary": "Accept-Encoding",
               "Content-Type": ctype}
    if ext == ".html":
        headers["Cache-Control"] = "no-cache"
    elif versioned or request.query.get("v") or ext in _LONG_CACHE_EXTS:
        headers["Cache-Control"] = "public, max-age=31536000, immutable"
    else:
        headers["Cache-Control"] = "public, max-age=3600"

    if (request.headers.get("If-None-Match") or "").strip() == etag:
        return web.Response(status=304, headers=headers)

    ae = (request.headers.get("Accept-Encoding") or "").lower()
    if ext in _GZ_EXTS and st.st_size >= 1024 and "gzip" in ae:
        key = (st.st_mtime_ns, st.st_size)
        hit = _GZ_CACHE.get(path)
        body = hit[1] if hit and hit[0] == key else None
        if body is None:
            with open(path, "rb") as f:
                body = gzip.compress(f.read(), 6)
            if len(_GZ_CACHE) >= _GZ_MAX:
                _GZ_CACHE.clear()
            _GZ_CACHE[path] = (key, body)
        headers["Content-Encoding"] = "gzip"
        return web.Response(body=body, headers=headers)

    return web.FileResponse(path, headers=headers)

STARTED_AT = time.time()

# 容器里挂进来的 OpenClaw 侧文件（配置可写，切换后端模型要改它；日志只读）
OC_CONFIG = os.environ.get("OC_CONFIG", "/oc/openclaw.json")
OC_LOG = os.environ.get("OC_LOG", "/oc/gateway.log")
# 这段是给 OpenClaw 侧「宿主进程」跑 MCP 用的路径，随应用装在 @appcenter 下
MCP_HOST_SCRIPT = os.environ.get(
    "MCP_HOST_SCRIPT", "/vol1/@appcenter/xiaoai-console/bridge/mcp_server.py")


def _need_json(fn):
    async def wrapper(request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        return web.json_response(await fn(body))
    return wrapper


def _mask(obj, depth=0):
    """把疑似凭据的值打码，诊断接口只用于看结构"""
    if depth > 4:
        return "…"
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if any(s in k.lower() for s in ("token", "secret", "password", "key")):
                out[k] = "***" if v else ""
            else:
                out[k] = _mask(v, depth + 1)
        return out
    if isinstance(obj, list):
        return [_mask(v, depth + 1) for v in obj[:10]]
    if isinstance(obj, str) and len(obj) > 80:
        return obj[:80] + "…"
    return obj


class _CtxProxy:
    """把 bridge.player / bridge.speaker 包成动态代理。

    多设备下这两个是 property，指向「当前设备」。但 attach 里到处都是
    `player.xxx`，如果在这里取一次就绑死了默认设备 —— WebUI 操作会打到
    另一台上（2026-11-21 20:54「LX06 在放但控制台不显示、还和 LX01 冲突」）。
    用代理每次访问都重新取，配合 _dev_middleware 按 ?dev= 切上下文。
    """

    def __init__(self, getter):
        object.__setattr__(self, "_getter", getter)

    def __getattr__(self, name):
        return getattr(self._getter(), name)

    def __setattr__(self, name, value):
        setattr(self._getter(), name, value)


def _dev_middleware(bridge):
    """按 ?dev=<device_id> 切上下文，请求结束复位。

    加在最外层，所有接口（status/queue/play/next/volume…）一次性支持多设备，
    不用逐个改 handler 签名。
    """

    @web.middleware
    async def mw(request, handler):
        dev = (request.query.get("dev") or "").strip()
        if not dev:
            return await handler(request)
        c = getattr(bridge, "_ctxs", {}).get(dev)
        if c is None:
            return await handler(request)
        prev_cur = bridge._cur
        prev_did = getattr(bridge, "_cur_did", "")
        bridge._cur, bridge._cur_did = c, dev
        try:
            return await handler(request)
        finally:
            bridge._cur, bridge._cur_did = prev_cur, prev_did

    return mw


def attach(app, bridge, web_dir):
    # 口令校验放在最前面：控制台（8900）与桥接（8790）共用同一枚 cookie
    app.middlewares.append(security.guard)
    app.middlewares.append(_dev_middleware(bridge))
    cfg = bridge.cfg
    library = bridge.library
    # 动态代理：每次访问都取「当前设备」的那一套
    player = _CtxProxy(lambda: bridge.player)
    speaker = _CtxProxy(lambda: bridge.speaker)
    history = bridge.history
    router = bridge.router
    auth = bridge.auth
    agent = bridge.agent
    llm = bridge.llm
    static_dir = speaker.static_dir
    # 在线音乐走飞牛音乐：控制台不碰任何平台的加密与账号，只读它的本地
    # API（Unix socket）做搜索与歌单，音频流原样转给音箱。令牌由 FnMusic
    # 自己从 music.db 只读取用，配置里不需要任何账号密码。
    fn = fnmusic.FnMusic(port=int(cfg.server.get("port", 8790)))
    providers = {"fn": fn}
    PROVIDER_LABELS = {"fn": "飞牛音乐"}

    def _need_login(prov):
        """未登录不许用 —— 用的是你自己的账号

        返回空串表示放行，否则是要显示给用户的拒绝原因。
        登录态判断全是读本地 cookie 文件，不发网络请求。
        """
        eng = providers.get(prov)
        if eng is None:
            return "不认识的音乐平台：%s" % prov
        try:
            a = eng.account()
        except Exception as e:                      # noqa: BLE001
            return "读取登录态失败：%s" % str(e)[:60]
        if a.get("logged"):
            return ""
        return "%s 还没登录，请先到「账户」页登录你自己的账号" % \
            PROVIDER_LABELS.get(prov, prov)

    # 在线曲目进队列：播放器按曲目的 provider 选引擎取直链，只播不落地
    player.online = fn
    player.providers = providers

    # 组播对齐的放行闸门：几条媒体路由认 ?sync=<unix 秒>，
    # 在回第一块数据之前压到那一刻，几台设备于是同时出声（见 bridge/sync.py）
    _gm = getattr(bridge, "groups", None)
    syncmgr = _gm.sync if _gm is not None else None

    async def _sync_gate(request, label=""):
        raw = request.query.get("sync")
        if not raw or syncmgr is None:
            return None
        try:
            rel = float(raw)
        except ValueError:
            return None
        if rel <= 0:
            return None
        return await syncmgr.gate.hold(rel, label or os.path.basename(
            request.path or ""))

    # ---------- 音频 ----------
    async def media(request):
        name = request.match_info["name"]
        path = os.path.join(static_dir, os.path.basename(name))
        if not os.path.isfile(path):
            raise web.HTTPNotFound()
        speaker.lan.note("拉流 media/%s" % os.path.basename(name))
        return web.FileResponse(path)

    # ---------- 断点续播：从第 N 秒切一段推给音箱 ----------

    async def _fn_transcode(exe, url, start=0.0):
        """把飞牛下来的 flac/wav 转成 mp3 临时文件，返回（路径, 错误）

        设备只吃 mp3/m4a：直接推 flac 会读几 MB 就断流；边转边推首字节
        要等 ffmpeg 起来，设备往往先放弃。落成文件再整段给出去，长度
        准确、进度正常，代价是起播多等几秒。
        """
        fd, path = tempfile.mkstemp(prefix="ontc_", suffix=".mp3", dir="/tmp")
        os.close(fd)
        cmd = [exe, "-hide_banner", "-loglevel", "error", "-y"]
        if start > 0:
            cmd += ["-ss", str(start)]
        cmd += ["-i", url, "-vn", "-sn", "-dn",
                "-c:a", "libmp3lame", "-b:a", "192k", path]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE)
            _, errb = await asyncio.wait_for(proc.communicate(), timeout=240)
            if os.path.getsize(path) <= 0:
                os.unlink(path)
                return "", (errb or b"")[:120].decode("utf-8", "ignore")
            return path, ""
        except Exception as e:                       # noqa: BLE001
            try:
                os.unlink(path)
            except OSError:
                pass
            return "", type(e).__name__

    def _ffmpeg_exe():
        """静态 ffmpeg 路径；没装就返回 None（降级为从头播，不报错）

        优先用镜像里自带的 /usr/local/bin/ffmpeg（Alpine 静态版，约 16MB），
        找不到再退回 imageio_ffmpeg（老镜像的路径）。
        """
        for cand in ("/usr/local/bin/ffmpeg", "/usr/bin/ffmpeg"):
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
        hit = shutil.which("ffmpeg")
        if hit:
            return hit
        try:
            import imageio_ffmpeg
            return imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            return None

    def _trim_clips(clip_dir, keep=12, max_bytes=400 * 1024 * 1024):
        """切片缓存按「最近 12 个 / 不超过 400MB」保留

        flac 不重编码，一段 4 分钟的歌能到 45MB，不清会一直涨。
        """
        try:
            items = []
            for fn in os.listdir(clip_dir):
                p = os.path.join(clip_dir, fn)
                if os.path.isfile(p):
                    st = os.stat(p)
                    items.append((st.st_mtime, st.st_size, p))
            items.sort()
            total = sum(x[1] for x in items)
            for _mt, size, p in items:
                if len(items) <= keep and total <= max_bytes:
                    break
                try:
                    os.remove(p)
                    total -= size
                except OSError:
                    pass
                items = [x for x in items if x[2] != p]
        except Exception:
            pass

    async def _clip(real, start_sec, ext):
        """从 start 秒起切一段，按「路径+起点+修改时间」缓存

        小爱不支持 seek（player_set_play_position 等 4 个候选方法全返回 code 101），
        所以续播只能换一个「从该秒开始」的音频文件。-c copy 不重编码，切 3 分钟的歌
        通常 0.2 秒内完成。

        起点保留 3 位小数：组播对齐要靠亚秒级起点把各台摆到同一位置，
        按整秒切会把 600 毫秒的差距重新引入。
        """
        exe = _ffmpeg_exe()
        if not exe:
            return None
        try:
            start_sec = round(max(0.0, float(start_sec or 0)), 3)
            clip_dir = os.path.join(static_dir, "clips")
            os.makedirs(clip_dir, exist_ok=True)
            key = hashlib.md5(("%s|%.3f|%d" % (
                real, start_sec, int(os.path.getmtime(real))
            )).encode()).hexdigest()[:16]
            out = os.path.join(clip_dir, key + (ext or ".mp3"))
            if os.path.isfile(out) and os.path.getsize(out) > 2048:
                return out
            # 临时文件后缀必须留在最后：ffmpeg 靠它对不上格式时会报
            # "Unable to choose an output format"
            tmp = os.path.join(clip_dir, key + ".part" + (ext or ".mp3"))
            proc = await asyncio.create_subprocess_exec(
                exe, "-y", "-loglevel", "error",
                "-ss", "%.3f" % start_sec, "-i", real,
                "-c", "copy", "-vn", tmp,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE)
            _, err = await asyncio.wait_for(proc.communicate(), timeout=25)
            if proc.returncode != 0 or not os.path.isfile(tmp) \
                    or os.path.getsize(tmp) < 2048:
                log.warning("切片失败 rc=%s %s", proc.returncode,
                            (err or b"")[:160])
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                return None
            os.replace(tmp, out)
            log.info("切片完成 %.1fs 起 %.1fKB %s", start_sec,
                     os.path.getsize(out) / 1024, os.path.basename(real))
            _trim_clips(clip_dir)
            return out
        except Exception as e:
            log.warning("切片异常：%s", str(e)[:160])
            return None

    # ---------- 格式不兼容：现场转 mp3 推流 ----------

    async def _transcode_stream(request, path, start_sec, bitrate):
        """把 ffmpeg 的输出直接灌给客户端；转不出来返回 None 让调用方回落原文件

        为什么不先落盘再播：ape 转 mp3 大约 2～3 秒一首，等转完再回 200，
        切歌体感就是卡两秒多；管道首块数据 0.2 秒内就有，体感与直推一样。
        代价是没有 Content-Length（走分块传输），也没有 Range。
        """
        exe = _ffmpeg_exe()
        if not exe:
            return None
        cmd = transcode.ffmpeg_cmd(exe, path, start_sec, bitrate)
        headers = {
            "Content-Type": "audio/mpeg",
            "Cache-Control": "no-store",
            "Accept-Ranges": "none",
        }
        if request.method == "HEAD":
            return web.Response(headers=headers)

        t0 = time.time()
        name = os.path.basename(path)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        err_task = asyncio.ensure_future(proc.stderr.read())
        # 先等第一块：确认这个文件真能解，再对客户端承诺 200
        try:
            first = await asyncio.wait_for(proc.stdout.read(8192), 8)
        except asyncio.TimeoutError:
            first = b""
        if not first:
            if proc.returncode is None:
                proc.kill()
            err = b""
            try:
                err = await asyncio.wait_for(err_task, 3)
            except Exception:
                err_task.cancel()
            log.warning("转码无输出 %s：%s", name, (err or b"")[:200])
            return None

        resp = web.StreamResponse(status=200, headers=headers)
        await resp.prepare(request)
        sent = 0
        try:
            await resp.write(first)
            sent += len(first)
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                await resp.write(chunk)
                sent += len(chunk)
            await resp.write_eof()
        except (ConnectionResetError, asyncio.CancelledError, RuntimeError):
            log.info("转码中途断开 %s（客户端提前停止）", name)
        finally:
            if proc.returncode is None:
                proc.kill()
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except Exception:
                pass
            err_task.cancel()
        log.info("转码推送 %s 起点 %.1fs %s → %.1fMB/%.1fs", name,
                 float(start_sec or 0), bitrate, sent / 1048576.0,
                 time.time() - t0)
        return resp

    async def audio(request):
        """按 base64 路径播放本地音乐，限制在 music.roots 之内"""
        name = request.match_info["name"]
        stem, ext = os.path.splitext(name)
        raw = stem if ext.lower() in AUDIO_EXTS else name
        token = raw + "=" * (-len(raw) % 4)
        try:
            path = base64.urlsafe_b64decode(token.encode()).decode("utf-8")
        except Exception:
            log.warning("audio: bad token")
            raise web.HTTPBadRequest(text="bad token")
        log.info("audio 请求 %s", path)
        real = os.path.realpath(path)
        if not any(real.startswith(os.path.realpath(r) + os.sep)
                   or os.path.dirname(real) == os.path.realpath(r)
                   for r in library.roots):
            log.warning("audio: 越界 %s", real)
            raise web.HTTPForbidden(text="outside music roots")
        if not os.path.isfile(real):
            log.warning("audio: 文件不存在 %s", real)
            raise web.HTTPNotFound()
        await _sync_gate(request, "audio/%s" % os.path.basename(real))
        br = transcode.bitrate_for(real, cfg, sniff_ext(real))
        if br:
            try:
                start = float(request.query.get("start") or 0)
            except ValueError:
                start = 0.0
            resp = await _transcode_stream(request, real, start, br)
            if resp is not None:
                log.info("audio 转码播放 %s（第 %.1fs 起）", os.path.basename(real),
                         start)
                return resp
            log.warning("audio 转码失败，改推原文件 %s", real)
        return web.FileResponse(real)

    async def _fn_as_track(tid):
        """飞牛曲目 id -> 本地曲目对象（查不到返回 None）

        飞牛库内曲目就是磁盘上那个文件：guid 查得到路径就当成一个普通
        本地曲目，交给后面同一套逻辑（转码判定 / _clip 续播 /
        FileResponse），不再另开取流通道。音源扩展搜来的在线结果查不到
        路径，返回 None，由调用方按无音源处理（那条仍走 /on/ 代理）。
        """
        if not re.fullmatch(r"[0-9a-fA-F]{32}", str(tid or "")):
            return None
        d = await _fn_file(tid)
        if not d or not d.get("ok"):
            return None
        fp = str(d.get("path") or "")
        if not fp or not d.get("exists") or d.get("deleted"):
            return None
        return Track(fp, os.path.basename(fp), "", "")

    async def short_audio(request):
        """短 id 播放：/m/<tid>.mp3[?start=秒][&sync=放行时刻]"""
        name = request.match_info["name"]
        stem, ext = os.path.splitext(name)
        tid = stem
        track = library.get(tid)
        if not track:
            # 飞牛库内曲目的 id 是 32 位 guid，不在本地索引里：现场查一次
            # 磁盘路径，之后与本地曲目共用同一个函数
            track = await _fn_as_track(tid)
        if not track:
            log.warning("m: 未知曲目 %s", tid)
            raise web.HTTPNotFound()
        try:
            start = float(request.query.get("start") or 0)
        except ValueError:
            start = 0.0
        # 组播对齐：压到放行时刻再给流（必须在回第一块数据之前）
        await _sync_gate(request, "m/%s" % tid)
        speaker.lan.note("拉流「%s」%s" % (track, ("从 %.1fs" % start) if start > 0 else "从头"))
        # 设备不认的封装：现场转 mp3，起点直接交给 ffmpeg 的 -ss。
        # 不走 _clip —— 切片是 -c copy，ape 切出来还是 ape，设备照样不认。
        br = transcode.bitrate_for(track.path, cfg, sniff_ext(track.path))
        if br:
            resp = await _transcode_stream(request, track.path, start, br)
            if resp is not None:
                log.info("m 转码播放 %s（第 %.1fs 起）", track, start)
                return resp
            log.warning("m 转码失败，改推原文件 %s", track.path)
        elif start > 0:
            clip = await _clip(track.path, start, ext or ".mp3")
            if clip:
                log.info("m 续播 %s 从 %.1fs", track, start)
                return web.FileResponse(clip)
            log.info("m 无切片能力，%s 从头播", track)
        log.info("m 请求 %s (%s)", track, track.path)
        return web.FileResponse(track.path)

    # ---------- 在线音乐：把飞牛上的音频转发给音箱 ----------

    async def _pipe_response(request, cmd, headers, first_timeout=15):
        """跑一条输出到 stdout 的命令，把它当流推给设备。

        先读到第一块再 prepare：命令跑不出东西（解码失败/上游不通）时
        还能回 502，而不是先给设备一个 200 然后立刻断流。
        切片流的长度事先不知道，Content-Length 必须去掉 —— 留着会让设备
        按旧长度等，等到超时自己断掉。
        """
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
        except Exception as e:
            log.warning("切片子进程起不来：%s", str(e)[:100])
            return None
        try:
            first = await asyncio.wait_for(proc.stdout.read(8192),
                                           timeout=first_timeout)
        except asyncio.TimeoutError:
            proc.kill()
            log.warning("切片子进程 %.0f 秒没有输出，放弃", first_timeout)
            return None
        if not first:
            proc.kill()
            return None
        out = dict(headers)
        out.pop("Content-Length", None)
        resp = None
        try:
            resp = web.StreamResponse(status=200, headers=out)
            await resp.prepare(request)
            await resp.write(first)
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                await resp.write(chunk)
            await resp.write_eof()
        except (ConnectionResetError, asyncio.CancelledError):
            log.info("设备提前断开（切片流）")
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            try:
                await proc.wait()
            except Exception:
                pass
        return resp

    def _log_stream_end(stem, sent, why):
        """转流结束按「已发字节」分档记日志

        发得多（≥4MB）八成是设备自己收够了关流 —— 文件本来就那么大，
        不是故障；发得少（<1MB）才是真断了。2026-11-29 实测一首歌断了 4 次，
        每次都推了 5.7MB，全按 warn 记只会把真故障淹掉。
        """
        mb = sent / 1048576.0
        if mb >= 4.0:
            log.info("on: 设备收够了自行关流 %s（已发 %.1fMB）", stem, mb)
        elif mb >= 1.0:
            log.info("on: 转流中断 %s（已发 %.1fMB，%s）", stem, mb, why)
        else:
            log.warning("on: 转发失败 %s（只发了 %.1fMB，%s）", stem, mb, why)

    async def _fn_file(stem):
        """曲目 id -> 库里登记的真实文件（查不到返回 None）

        飞牛音乐只提供元数据，音频就是本地那个文件：track.audio_file_id
        指向 audio_file.path。拿到路径就直接交给 FileResponse，和本地
        曲库 `/m/` 完全同一条路 —— 不下载、不落盘、后缀天然一致。
        """
        try:
            async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=8)) as sess:
                async with sess.get(fnmusic.BASE + "/path",
                                    params={"guid": stem}) as r:
                    if r.status != 200:
                        return None
                    return await r.json(content_type=None)
        except Exception as e:                        # noqa: BLE001
            log.warning("on 查路径失败 %s：%s", stem, str(e)[:80])
            return None

    async def _fn_cache(url, stem, ext):
        """把飞牛的文件落一份到本地，交给 FileResponse 再发

        小爱要的是完整文件语义（Range 精确分片、ETag、Last-Modified），
        裸 StreamResponse 下它读到几百 KB 就停住不再 ACK（实测 Send-Q
        卡在 736KB、5 分钟不动）。本地曲库走 FileResponse 就正常，
        这里照同样的方式给文件。
        """
        d = "/tmp/oncache"
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass
        path = os.path.join(d, "%s.%s" % (stem, ext or "mp3"))
        if os.path.isfile(path) and os.path.getsize(path) >= 65536:
            return path
        tmp = path + ".part"
        try:
            async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=None, sock_connect=10,
                                                  sock_read=60)) as sess:
                async with sess.get(url) as up:
                    if up.status != 200:
                        return ""
                    _ct = (up.headers.get("Content-Type") or "").lower()
                    if "audio" not in _ct:
                        # 上游出错时仍回 200 + JSON（实测 54 字节的
                        # {"code":100005,"msg":"resource not found"}），
                        # 不拦就会被当成音频缓存，设备永远重试这一坨
                        log.warning("on 上游不是音频 %s：%s", stem, _ct[:40])
                        return ""
                    f = await asyncio.to_thread(open, tmp, "wb")
                    try:
                        async for chunk in up.content.iter_chunked(262144):
                            await asyncio.to_thread(f.write, chunk)
                    finally:
                        await asyncio.to_thread(f.close)
            if os.path.getsize(tmp) < 65536:
                log.warning("on 落盘过小 %s：%d 字节",
                            stem, os.path.getsize(tmp))
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                return ""
            os.replace(tmp, path)
            # 在线曲缓存原来只增不减：2026-12-09 实测 56MB / 4 首。
            # 和切片走同一套「最近 N 个 + 总量上限」的清理。
            _trim_clips(d, keep=8, max_bytes=512 * 1024 * 1024)
            return path
        except Exception as e:                        # noqa: BLE001
            log.warning("on 缓存失败 %s：%s", stem, str(e)[:100])
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return ""

    async def online_audio(request):
        """ `/on/<歌曲id>.mp3` 的实现在这里

        为什么不让设备直连飞牛：飞牛只监听本机 Unix socket，容器与设备都够不到；
        这里的音频还要按设备能吃的格式过滤，flac/wav 当场转 mp3。
        Content-Length 照抄上游的 size，设备才能算进度。

        路径里的 id 可选带来源前缀（`fn_<guid>`），不带前缀也按飞牛处理 ——
        飞牛的 guid 是 32 位 hex 或 `online:` 开头的虚拟歌单。
        """
        name = request.match_info["name"]
        log.info("on 请求 %s %s range=%r ua=%r ip=%s", request.method, name, request.headers.get("Range"), (request.headers.get("User-Agent") or "")[:40], request.headers.get("X-Forwarded-For") or (request.transport.get_extra_info("peername") if request.transport else ""))
        stem, _ext = os.path.splitext(name)
        prov = "fn"
        if "_" in stem:
            head, rest = stem.split("_", 1)
            if head in providers:
                prov, stem = head, rest
        if prov == "fn" and not re.fullmatch(r"[0-9a-fA-F]{32}|online:[^/]+", stem):
            raise web.HTTPNotFound()
        eng = providers.get(prov) or fn
        # 设备拉流也按「必须登录」把关：曲目 id 能从界面复制出来，
        # 光靠 API 层那道门挡不住直接拼 /on/ 地址取链
        deny = await asyncio.to_thread(_need_login, prov)
        if deny:
            log.warning("on: %s 拒绝取链（%s）", prov, deny)
            raise web.HTTPNotFound(text="login required")
        info = await asyncio.to_thread(eng.song_url, stem)
        if not info:
            log.warning("on: 没有可用音源 %s/%s（多为版权缺失或未登录）", prov, stem)
            raise web.HTTPNotFound(text="no source")
        # 飞牛的流由本机端点转发，不带平台防盗链头
        up_ua, up_ref = "", ""
        # QQ 下发的容器是 m4a，照抄 audio/mpeg 会让部分播放器不认
        kind = str(info.get("type") or "").lower()
        # 飞牛音乐吐的是原始文件，本地曲目多为 flac：设备只吃 mp3/m4a，
        # 其余格式当场转 mp3 推过去，否则设备读几 MB 就自己断流。
        need_tc = kind in ("ape", "ogg", "wma", "wv")
        # ?start=N：设备不支持 seek，只能让服务端从第 N 秒开始切一段推过去。
        # 必须在下面两条 FileResponse 之前取 —— 它们处理完就 return 了，解析
        # 写在推流分支里等于从没生效（2026-12-02 实测：带 start=30 与不带
        # 返回的 Content-Range 完全相同，日志 63 次「on 落盘」、0 次「on 续播」）。
        try:
            start = max(0.0, float(request.query.get("start") or 0))
        except ValueError:
            start = 0.0
        # 飞牛曲库每条曲目就是磁盘上的本地文件（track.audio_file_id ->
        # audio_file.path）：拿到真实路径就直接按文件交付，不下载、不落盘，
        # 后缀与内容天然一致，和本地曲库 `/m/` 走同一条 FileResponse 路径。
        if not need_tc:
            _jf = await _fn_file(stem)
            if _jf is not None:
                _lp = str(_jf.get("path") or "")
                _ok = (bool(_jf.get("exists")) and bool(_lp)
                       and str(_jf.get("suffix") or "").lower() == kind)
                if _ok:
                    await _sync_gate(request, "on/%s" % stem)
                    if start > 0:
                        _ce = "." + str(_jf.get("suffix") or kind
                                        or "mp3").lstrip(".")
                        _c = await _clip(_lp, start, _ce)
                        if _c:
                            log.info("on 本地续播 %s 从 %.1fs", stem, start)
                            return web.FileResponse(
                                _c, headers={"Cache-Control": "no-store"})
                        log.warning("on 本地切片失败，改从头播 %s", stem)
                    log.info("on 本地直出 %s (%s)", stem, _lp)
                    return web.FileResponse(
                        _lp, headers={"Cache-Control": "no-store"})
                # 库里登记的文件已经不在了：直接判无音源，交给播放器跳下一首。
                # 不能回落到 HTTP 代理 —— 飞牛对不存在的 guid 会回 200 +
                # 一个 {"code":100005} 的 JSON，被当成音频送下去后设备会
                # 每 25 秒重试一次，永远播不出来。
                log.warning("on 本地文件不可用 %s（%s）", stem,
                            "文件已删" if _jf.get("deleted") else "路径不可读")
                raise web.HTTPNotFound(text="no local file")
        ctype = "audio/mpeg" if need_tc else (
            info.get("ctype")
            or ("audio/mp4" if kind == "m4a" else "audio/mpeg"))
        # 能直传的格式先落成本地文件再交给 FileResponse：设备只接受
        # 完整文件语义，裸流会让它读到几百 KB 就不再读（见 _fn_cache）。
        if not need_tc:
            _p = await _fn_cache(info["url"], stem, info.get("type") or "mp3")
            if _p:
                await _sync_gate(request, "on/%s" % stem)
                if start > 0:
                    _c = await _clip(_p, start, os.path.splitext(_p)[1] or ".mp3")
                    if _c:
                        log.info("on 落盘续播 %s 从 %.1fs", stem, start)
                        return web.FileResponse(
                            _c, headers={"Cache-Control": "no-store"})
                    log.warning("on 落盘切片失败，改从头播 %s", stem)
                log.info("on 落盘 %s (%s %.1fMB)", stem, kind,
                         os.path.getsize(_p) / 1048576.0)
                return web.FileResponse(
                    _p, headers={"Cache-Control": "no-store"})
        # 小爱对每个曲目都发 Range（起播 bytes=0-、拖动或读尾部结构 bytes=N-），
        # 并把 Accept-Ranges 当成「能否播放」的开关：回 none 时设备连上却不读
        # 数据（实测 Send-Q 积压 700KB、5 分钟不动）。这里把 Range 原样转给
        # 飞牛，状态码与 Content-Range 以它返回的 206 为准。
        _rng = (request.headers.get("Range") or "").strip()
        status = 200
        headers = {
            "Content-Type": ctype,
            "Accept-Ranges": "bytes" if (not need_tc and _rng) else "none",
            "Cache-Control": "no-store",
        }
        if info.get("size") and not need_tc and not _rng:
            headers["Content-Length"] = str(info["size"])
        if request.method == "HEAD":
            return web.Response(status=status, headers=headers)
        if need_tc:
            exe = _ffmpeg_exe()
            if exe:
                try:
                    _st = float(request.query.get("start") or 0)
                except ValueError:
                    _st = 0.0
                path, err = await _fn_transcode(exe, info["url"], _st)
                if path:
                    try:
                        data = await asyncio.to_thread(
                            lambda p: open(p, "rb").read(), path)
                    finally:
                        try:
                            os.unlink(path)
                        except OSError:
                            pass
                    if data:
                        log.info("on 转码 %s（%s → mp3 %.1fMB）", stem, kind,
                                 len(data) / 1048576.0)
                        return web.Response(
                            body=data,
                            headers={"Content-Type": "audio/mpeg",
                                     "Accept-Ranges": "none",
                                     "Cache-Control": "no-store"})
                log.warning("on 转码失败 %s：%s", stem, err or "空输出")
            else:
                log.warning("on 无 ffmpeg，%s（%s）设备可能播不了", stem, kind)

        # 组播对齐：压到放行时刻再取流（必须在两条推流分支之前）
        await _sync_gate(request, "on/%s" % stem)

        # ?start=N：设备不支持 seek，只能让服务端从第 N 秒开始切一段推过去。
        # 上游是 http 直链，ffmpeg 能直接读（镜像里那版带 http/https 协议），
        # 前置 -ss 让它先定位再读，不会把整首从 0 秒拉一遍。
        try:
            start = float(request.query.get("start") or 0)
        except ValueError:
            start = 0.0
        if start > 0:
            exe = _ffmpeg_exe()
            if exe:
                copy_args = (["-c", "copy"]
                             if str(info.get("type") or "").lower() == "mp3"
                             else ["-c:a", "libmp3lame", "-b:a", "192k"])
                cmd = ([exe, "-hide_banner", "-loglevel", "error",
                        "-ss", str(start), "-i", info["url"], "-vn", "-sn", "-dn"]
                       + copy_args + ["-f", "mp3", "pipe:1"])
                resp = await _pipe_response(request, cmd, headers)
                if resp is not None:
                    log.info("on 续播 %s 从 %.1fs", stem, start)
                    return resp
                log.warning("on 续播切片失败，改从头播 %s", stem)
            else:
                log.warning("on 续播无 ffmpeg，改从头播 %s", stem)

        t0 = time.time()
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=30)
        resp = None
        sent = 0
        try:
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                up_headers = {"User-Agent": up_ua}
                if up_ref:
                    up_headers["Referer"] = up_ref
                if _rng:
                    up_headers["Range"] = _rng
                async with sess.get(info["url"], headers=up_headers) as up:
                    if up.status not in (200, 206):
                        log.warning("on: 上游 %s 返回 %s", stem, up.status)
                        raise web.HTTPBadGateway(text="upstream %s" % up.status)
                    # 先读到第一块再应答：上游给了空体时还来得及回错，
                    # 而不是先给设备一个 200 然后立刻断流
                    first = await up.content.read(8192)
                    if not first:
                        raise web.HTTPBadGateway(text="upstream empty")
                    # 长度以上游实际返回为准：接口里的 size 偶尔是估算值，
                    # 拿它当 Content-Length 会让设备多等或早断
                    clen = up.headers.get("Content-Length")
                    if clen:
                        headers["Content-Length"] = clen
                    else:
                        headers.pop("Content-Length", None)
                    if up.status == 206:
                        _cr = up.headers.get("Content-Range")
                        if _cr:
                            headers["Content-Range"] = _cr
                        headers["Accept-Ranges"] = "bytes"
                        status = 206
                    resp = web.StreamResponse(status=status, headers=headers)
                    await resp.prepare(request)
                    await resp.write(first)
                    sent = len(first)
                    while True:
                        chunk = await up.content.read(65536)
                        if not chunk:
                            break
                        await resp.write(chunk)
                        sent += len(chunk)
                    await resp.write_eof()
        except (ConnectionResetError, asyncio.CancelledError):
            _log_stream_end(stem, sent, "设备关流")
        except web.HTTPException:
            raise
        except Exception as e:
            _log_stream_end(stem, sent, str(e)[:120])
            if resp is None:
                raise web.HTTPBadGateway(text="proxy failed")
        log.info("on 转发 %s %.1fMB/%.2fs", stem, sent / 1048576.0, time.time() - t0)
        return resp

    async def api_music_lib(request):
        """飞牛曲库分类：albums / artists / genres / recent / favorites / tracks

        全部由 hub 直接读飞牛自己的 music.db（/fnlib/*），不碰平台接口：
        飞牛的 /track/list 不认 albumGuid / artistGuid / genreGuid，
        传什么都回全库，只有直接查库才筛得出来。
        """
        what = request.match_info["what"]
        try:
            d = await asyncio.to_thread(fn.lib, what, dict(request.query))
        except Exception as e:                       # noqa: BLE001
            return web.json_response(
                {"ok": False, "error": str(e)[:160] or "飞牛音乐不可用"})
        if not isinstance(d, dict) or not d.get("ok"):
            return web.json_response(
                {"ok": False,
                 "error": (d or {}).get("error") or "飞牛音乐没有返回数据"})
        return web.json_response(d)

    async def api_fn_audio(request):
        """本机转流端点：从飞牛音乐的 Unix socket 读，写给音箱

        飞牛的音频流只在本地 socket 上，aiohttp 拉不到，所以由这个端点
        代理一层。只允许回环地址访问 —— 它没有鉴权，暴露到局域网等于把
        整个音乐库送出去。
        """
        if request.remote not in ("127.0.0.1", "::1", "localhost"):
            raise web.HTTPForbidden()
        guid = (request.query.get("guid") or "").strip()
        if not guid:
            raise web.HTTPBadRequest(text="guid required")
        try:
            resp, conn = await asyncio.to_thread(fn.open_stream, guid)
        except Exception as e:                      # noqa: BLE001
            log.warning("fn/audio 打开流失败 %s：%s", guid[:12], e)
            raise web.HTTPBadGateway(text="open failed")
        try:
            if resp.status not in (200, 206):
                log.warning("fn/audio 上游 %s 返回 %s", guid[:12], resp.status)
                raise web.HTTPNotFound(text="upstream %s" % resp.status)
            headers = {
                "Content-Type": resp.getheader("Content-Type") or "audio/mpeg",
                "Accept-Ranges": "none",
                "Cache-Control": "no-store",
            }
            out = web.StreamResponse(status=200, headers=headers)
            await out.prepare(request)
            while True:
                chunk = await asyncio.to_thread(resp.read, 65536)
                if not chunk:
                    break
                await out.write(chunk)
            await out.write_eof()
            return out
        finally:
            try:
                conn.close()
            except Exception:                       # noqa: BLE001
                pass

    # ---------- 播报 / 播放 ----------
    @_need_json
    async def api_say(body):
        text = (body.get("text") or "").strip()
        if not text:
            return {"ok": False, "error": "文本为空"}
        history.action(f"播报：{text[:40]}", source=body.get("source", "webui"))
        await player.pause_for_speech()
        try:
            await speaker.say(text)
        finally:
            # 网页上手动点「播报」是人主动发的，播完要把歌接回来（force 绕开
            # 有线输入模式那道闸，理由同 main._speak）
            await player.resume_after_speech(force=True)
        # 云端链路续听：设备端播完会调这里，播完把耳朵重新打开。
        # 静默唤醒（5-5 的 in 第二参 = 1）只「叮」一声，不念应答语；
        # 唤醒后不压制，麦克风窗口留给用户说下一句。
        try:
            _s = bridge.session
            if (getattr(_s, "enabled", False) and getattr(_s, "active", False)
                    and getattr(_s, "hold", True)):
                asyncio.create_task(bridge._wake_and_hold())
        except Exception:
            log.exception("播报后唤醒失败")
        return {"ok": True}

    async def _deferred_fallback(pl):
        """兜底起播：语音轮次暂缓的歌，等一小会儿还没 resume 就自己推。

        设备端正常会在播报结束时调 /api/resume，实测 1~2 秒就到。旧值是等
        12 秒，回调一丢用户就干听十几秒静音 —— 2026-11-29 实测「播报结束
        12 秒仍未收到 resume」。降到 4 秒（music.resume_grace 可调），
        并把待起播点与暂停标记一起写进日志：下次再出问题能一眼看出是
        「没人喊 resume」还是「标记被别的路径清了」。
        """
        grace = float((cfg.music or {}).get("resume_grace") or 4)
        # ★ 等播报念完再开始数：4 秒原本从「拿到指令」那一刻算，回答超过
        # 4 秒时它会在播报中途把歌推上去，用户听到的就是「还在说话，歌已经
        # 放了」——2026-11-29 17:13 实测。等待逻辑见 player.wait_speech_idle。
        await pl.wait_speech_idle(grace, since=time.time())
        if getattr(pl, "_deferred_start", None) is not None:
            log.warning("播报结束 %.0f 秒仍未收到 resume，兜底起播"
                        "（待起播点 %ss，speech_paused=%s）",
                        grace, pl._deferred_start,
                        getattr(pl, "_speech_paused", False))
            # 走 resume_if_we_paused：用户这一轮如果是「暂停播放」，
            # 兜底绝不能替他恢复（2026-11-25 17:13 实测过这条路径把歌放回来）。
            await pl.resume_if_we_paused()

    async def api_speech_in(request):
        """音箱端语音入口：收已识别的文本，走一遍路由，只回文本不播报。

        音箱自己用本地合成念（不经过小米云端），所以这里**不能**调
        speaker.say，否则同一句话会被念两遍。

        这里手动构造响应、关掉 ASCII 转义：aiohttp 的 json_response 默认把中文
        转成 \\uXXXX，音箱上只有 busybox，没有工具能解回去，念出来会是一串字母。
        """
        try:
            body = await request.json()
        except Exception:
            body = {}
        # 本地唤醒时 listen.sh 会带上自己的 device_id。不切上下文的话，
        # 点播/暂停/播报全落到默认设备上 —— 表现就是「唤醒 LX06，
        # 另一台正在放的歌被暂停了」（2026-11-21 19:00 实测）。
        dev = str((body or {}).get("dev") or request.query.get("dev") or "").strip()
        prev_cur, prev_did = bridge._cur, getattr(bridge, "_cur_did", "")
        _dctx = getattr(bridge, "_ctxs", {}).get(dev) if dev else None
        if _dctx:
            bridge._cur, bridge._cur_did = _dctx, dev
        player = bridge.player          # 局部遮蔽：指向这台设备自己的播放器
        t0 = time.time()
        text = (body.get("text") or "").strip()
        if not text:
            bridge._cur, bridge._cur_did = prev_cur, prev_did
            return web.json_response({"ok": False, "error": "文本为空"})
        history.action(f"语音输入：{text[:40]}", source="speaker")
        speaker.lan.note("听成「%s」" % text[:24], "dev>nas", "voice")
        # 会话口令必须先在这里吃掉，不能漏给设备端。
        # 设备上的 cloud_listen.sh 拿到 handled=false 会调它自己的本机小模型
        # 答一句（实测 2026-11-22 20:30：「大聪明忙着聪明呢，先让小笨蛋陪你
        # 唠两句呗～」），而 listener 那条路同时也会进会话并播报应答语 ——
        # 两路声音叠在一起，就是用户听到的「在吗 / 大聪明在干嘛 / 你好」串台。
        # 这里只回 handled=true 且 reply 为空：真正的应答语与唤醒由 listener
        # 那条路负责，设备端看到非空 reply 才会去播，空字符串它就安静收工。
        # **不能登记去重** —— 登记了 listener 会把整句当重复指令跳过，
        # 会话就永远进不去。
        #
        # 判据必须和 main.handle 一致：先用 WakeMatcher 剥掉唤醒词再判。
        # 直接拿原句判会漏 —— 「让大聪明跟我聊天」里的「大聪明」不在
        # session.py 那条 SESSION_CMD_RE 的唤醒词里（那里只写死了小龙虾），
        # 剥掉之后剩「跟我聊天」才命中（2026-11-22 20:38 实测）。
        try:
            _sess = bridge.session
            _probe = text
            _m = getattr(bridge, "matcher", None)
            if _m is not None:
                _ph, _pb = _m.match(text)
                if _ph and _pb and getattr(_m, "last_scope", None) != "openclaw":
                    _probe = _pb
            if _sess.enabled and (_sess.is_enter(_probe) or _sess.is_exit(_probe)):
                bridge._cur, bridge._cur_did = prev_cur, prev_did
                player.defer_play = False
                return web.Response(
                    text=json.dumps({"ok": True, "handled": True, "session": True,
                                     "reply": "", "source": "session"},
                                    ensure_ascii=False),
                    content_type="application/json", charset="utf-8")
        except Exception:
            log.exception("会话口令拦截失败，继续按普通指令处理")
        # 去重占位：listener 那条路可能已经在处理同一句了（两条链路同时到达，
        # 以前是「处理完才登记」，谁都还没登记就双双执行 → 两声播报、
        # 动作做两遍，2026-11-28 19:04 实测）。这里进路由前先抢，抢不到就回
        # handled=true + 空 reply：设备端看到空 reply 会安静收工，交给 listener。
        if not bridge.claim_cmd(text, source="speaker"):
            bridge._cur, bridge._cur_did = prev_cur, prev_did
            player.defer_play = False
            log.info("跳过重复指令（listener 已接手）：%s", text[:30])
            return web.Response(
                text=json.dumps({"ok": True, "handled": True, "reply": "",
                                 "source": "dup"}, ensure_ascii=False),
                content_type="application/json", charset="utf-8")
        # 这一轮里模型很可能「边回答边点歌」。这时立刻起播的话，歌刚进缓冲
        # 就被回答的播报抢走通道，缓冲作废，播完要重新下整段才出声 ——
        # 实测就是那段 20 秒静音。所以先把起播压住，只记「要播哪首」，
        # 等设备播报完调 /api/resume 再真正推。
        player.defer_play = True
        player.hold_after_speech = False
        # no_llm：设备自己配了直链模型，这边只判指令与点播，模型交给设备
        no_llm = bool(body.get("no_llm"))
        # ---------- 命中 OpenClaw 触发词（让小龙虾 / 问小龙虾 / 问一下小龙虾…）----------
        # 整句交给 agent，和 main.handle 同一套判定。
        # 以前下面那句写死 wake_scope="local"，触发词只被当成普通正文剥掉、
        # 整句丢给控制台模型，agent 一次都没被调 —— 云端链路（cloud_listen.sh）
        # 走的正是这个入口，所以用户听到的是模型自己编的「我能帮你放歌、切歌、
        # 调音量…」（2026-11-28 21:21 实测：这里收到的就是「问一下小龙虾你能帮
        # 我 做些什么」，回了 38 个字，日志里一条 openclaw 都没有）。
        _oc = None
        _m_oc = getattr(bridge, "matcher", None)
        try:
            if _m_oc is not None:
                _h_oc, _b_oc = _m_oc.match(text)
                if (_h_oc and _b_oc
                        and getattr(_m_oc, "last_scope", None) == "openclaw"):
                    _oc = _b_oc
        except Exception:
            log.exception("OpenClaw 触发词判定失败，按普通指令处理")
        if _oc:
            _prev_all = getattr(router, "_wake_all", False)
            router._wake_all = True
            try:
                _p_oc = router._to_openclaw(_oc)
            finally:
                router._wake_all = _prev_all
            if _p_oc.handled:
                # 未启用 / 模式不符：本地回一句提示就收工，不必等 agent
                _reply_oc, _src_oc = _p_oc.reply or "", _p_oc.source
            else:
                _t_oc = time.time()
                try:
                    _reply_oc = await asyncio.wait_for(bridge.agent.chat(_oc),
                                                       timeout=110) or ""
                except asyncio.TimeoutError:
                    _reply_oc = "后台那边一直没回话"
                except Exception as e:
                    log.exception("OpenClaw 调用失败")
                    _reply_oc = "后台那边出了点问题：%s" % str(e)[:40]
                _src_oc = "openclaw"
                # agent 常常自己用 speaker_say 念过一遍了，别再让设备念第二遍
                if getattr(bridge.speaker, "last_spoke_at", 0) > _t_oc:
                    _reply_oc = ""
            # 只有它算「我们答过了」才登记去重，listener 那条路才会跳过
            bridge.note_cmd(text, source="speaker")
            _cl_oc = getattr(bridge, "chatlog", None)
            if _cl_oc and _reply_oc:
                try:
                    _cl_oc.append(text, _reply_oc,
                                  ms=int((time.time() - t0) * 1000))
                except Exception:
                    log.exception("语音入口写对话记录失败")
            bridge._cur, bridge._cur_did = prev_cur, prev_did
            return web.Response(
                text=json.dumps({"ok": True, "handled": True, "source": _src_oc,
                                 "reply": clip_reply(_reply_oc, 90)},
                                ensure_ascii=False),
                content_type="application/json", charset="utf-8")
        plan = None
        action_ok = False
        try:
            plan = await router.plan(text, wake_hit=True, wake_scope="local",
                                     no_llm=no_llm)
            # 模型判定进/退会话（2026-11-30）：设备端这条链路不能当普通回答，
            # 否则会话没打开、reply 又是空的，这句就白说了。
            # 就地开关会话，招呼语交给设备念；5-5 等它念完再补。
            if getattr(plan, "source", "") in ("session_enter", "session_exit"):
                _s = bridge.session
                if plan.source == "session_enter":
                    if (not _s.active) and _s.enabled:
                        _s.enter()
                        _s.touch()
                        reply = _s.enter_reply or "在呢"

                        async def _later_wake():
                            await asyncio.sleep(2.5)
                            try:
                                await bridge._wake_and_hold()
                            except Exception:
                                log.exception("进会话后补唤醒失败")
                        asyncio.create_task(_later_wake())
                    else:
                        reply = "在呢，你说"
                else:
                    if _s.active:
                        _s.exit("模型判定")
                    reply = _s.exit_reply or "好"
                bridge._cur, bridge._cur_did = prev_cur, prev_did
                return web.Response(
                    text=json.dumps({"ok": True, "handled": True, "session": True,
                                     "reply": reply, "source": "session"},
                                    ensure_ascii=False),
                    content_type="application/json", charset="utf-8")
            spoken = ""
            if plan.action:
                try:
                    r = await plan.action()
                    if isinstance(r, dict):
                        action_ok = bool(r.get("ok"))
                        if r.get("spoken"):
                            spoken = str(r["spoken"])
                        elif r.get("ok") is False and r.get("error"):
                            spoken = str(r["error"])
                except Exception:
                    log.exception("语音入口执行动作失败")
                    spoken = "这个操作没成功"
        finally:
            player.defer_play = False
            # 本轮是「暂停/停止」这类接管播放的指令：没有等着播的歌、
            # 且当前确实处于暂停 —— 告诉设备端收尾时别再把它接回来。
            # 19:14 实测：说「不要播放了」，模型答「已经停了」，
            # 音箱收尾又把歌从 18s 续上了。
            # 工具里已经明确要求「别接回来」的（跨设备挪走）不能覆盖：
            # 它刚把当前这台按停，这里算成 False 会让设备 1 秒后又接回来
            # （2026-11-21 19:29 实测）。
            if not player.hold_after_speech:
                player.hold_after_speech = bool(
                    plan and getattr(plan, "owns_playback", False)
                    and player._deferred_start is None
                    and player._paused)
        # 设备端播报完会调 /api/resume 起播。万一那一步没走到（设备侧收尾
        # 被插话打断等），这里兜底：12 秒后还没起播就自己推，别让歌一直挂着。
        if player._deferred_start is not None:
            asyncio.create_task(_deferred_fallback(player))
        # Online playback has already queued the first track.  Speaking a
        # confirmation here immediately steals the buffering player channel;
        # the device then has to resume/download it a second time.  A silent
        # success lets the music take the channel directly.  Failures still
        # return the concrete error and are spoken normally.
        if (action_ok and plan is not None and plan.source == "online"
                and (plan.detail or {}).get("online")):
            if player._deferred_start is not None:
                await player.start_deferred()
            payload = {"ok": True, "reply": "", "source": plan.source,
                       "handled": True}
            bridge.note_cmd(text, source="speaker")
            bridge._cur, bridge._cur_did = prev_cur, prev_did
            return web.Response(
                text=json.dumps(payload, ensure_ascii=False),
                content_type="application/json", charset="utf-8")
        # 硬上限兜底：system 里已经要求「一两句话、50 字以内」，但模型不一定听。
        # 90 字是留给「稍长一点也合理」的余量，超过就在句末标点处截断
        # （clip_reply 只在标点处断，不会截半句）。不裁的话，302 字那条
        # 让本地合成吃了 30 秒超时，直接播报失败、整轮没声音。
        # 这一轮什么都没命中、又要求不调模型：明确告诉设备「交给你了」，
        # 设备会用自己配的直链模型回答，不用猜空字符串代表什么
        if no_llm and plan is not None and not plan.handled:
            bridge._cur, bridge._cur_did = prev_cur, prev_did
            return web.json_response({"ok": True, "handled": False,
                                      "reply": "", "source": "none"})
        payload = {"ok": True, "reply": clip_reply(spoken or plan.reply or "", 90),
                   "source": plan.source}
        # 只有真的处理了才登记去重：listener 那条路 8 秒内读到同一句会跳过，
        # 否则同一句被播两遍（2026-11-22 19:59 实测三路声音叠在一起）。
        # handled=false 的不登记 —— 那是交给设备本地模型的，不是我们答的。
        if plan.handled:
            bridge.note_cmd(text, source="speaker")
        # 兜底：用户说的是「停」类指令，但内置规则没命中（ASR 把「不要播放了」
        # 听成「不要拨」，走的是模型分支、没触发暂停动作），那就看模型怎么答。
        # 答里带「已经停/不播了」这类话，就告诉设备端收尾别把歌接回来。
        if re.search(r"(已经停|停下了|不播了|不放了|停止播放|已停止)", payload["reply"] or ""):
            player.hold_after_speech = True
            # 模型嘴上说「已经停了」，实际可能没调停止动作（19:19 实测：
            # 回「好，已经停了。」但 status 仍是 playing:true）。这里替它停掉，
            # 用 pause 不用 stop —— 队列留着，用户说「继续」还能接上。
            if not player._paused:
                try:
                    await player.pause("语音停止")
                except Exception:
                    log.exception("按回复补停止失败")
        # 落进对话记录。以前这里只写了 history.action（操作流水），
        # 所以语音说出来的话在「对话记录」里一片空白，模型也接不上上文。
        # chatlog 同时也是模型的上文（ChatLog.messages），写进去两处都能看到。
        cl = getattr(bridge, "chatlog", None)
        if cl and payload["reply"]:
            try:
                cl.append(text, payload["reply"],
                          ms=int((time.time() - t0) * 1000))
            except Exception:
                log.exception("语音入口写对话记录失败")
        bridge._cur, bridge._cur_did = prev_cur, prev_did
        return web.Response(
            text=json.dumps(payload, ensure_ascii=False),
            content_type="application/json", charset="utf-8")

    @_need_json
    async def api_play_local(body):
        _clear_online()
        query = (body.get("query") or "").strip()
        mode = body.get("mode") or player.mode or "shuffle"
        limit = int(body.get("limit") or 0)          # 0 = 不限
        scope = (body.get("scope") or "").strip()
        if scope:
            tracks = library.search_in(scope, query, limit,
                                       shuffle=(mode == "shuffle"))
            r = await player.start_tracks(tracks, mode) if tracks else {
                "ok": False, "error": "这个目录里没有匹配的歌曲"}
        else:
            r = await player.play_local(query, mode, limit)
        history.action(f"播放「{query or '全部'}」", ok=bool(r.get("ok")),
                       detail=r.get("error") or f"{r.get('queued')} 首")
        return r

    @_need_json
    async def api_play_id(body):
        _clear_online()
        r = await player.play_id(body.get("id", ""))
        history.action(f"播放单曲 {body.get('id','')}", ok=bool(r.get("ok")))
        return r

    # ---------- 在线音乐（飞牛音乐） ----------
    _last_played = {}

    def _clear_online():
        """本地一开播就把「在线在播」标记清掉，在线定时收尾才不会误停本地"""
        _last_played.clear()

    async def api_online_me(_request):
        d = await asyncio.to_thread(fn.account)
        return web.json_response({"ok": True, "account": d,
                                  "playing": _last_played or None})

    async def api_online_providers(_request):
        """已接入的音乐平台与登录态（当前只有飞牛音乐一项）

        账号页与「搜索播放」的来源切换都读这一个接口。account() 只读
        本地数据库判断令牌，不发网络请求。
        """
        out = []
        for key, eng in providers.items():
            try:
                a = await asyncio.to_thread(eng.account)
            except Exception as e:                  # noqa: BLE001
                log.warning("读取 %s 状态失败：%s", key, e)
                a = {"logged": False, "reason": "读取失败"}
            out.append({
                "id": key,
                "label": PROVIDER_LABELS.get(key, key),
                "logged": bool(a.get("logged")),
                "userId": str(a.get("userId") or ""),
                "nickname": a.get("nickname") or "",
                "reason": a.get("reason") or "",
                "search": True,
                "playlists": True,
                "daily": True,
                "download": False,
                # 不需要登录动作：令牌由飞牛音乐自己维护
                "login": "none",
            })
        return web.json_response({"ok": True, "providers": out})

    @_need_json
    async def api_online_search(body):
        q = (body.get("q") or "").strip()
        if not q:
            return {"ok": False, "error": "关键词为空"}
        try:
            rows = await asyncio.to_thread(fn.search, q,
                                           body.get("limit") or 30)
        except Exception as e:                      # noqa: BLE001
            return {"ok": False, "error": "搜索失败：%s" % str(e)[:80]}
        if not rows:
            return {"ok": False, "error": "没搜到结果"}
        return {"ok": True, "tracks": rows, "provider": "fn"}

    @_need_json
    async def api_online_play(body):
        """点播一首在线歌（进队列，不再是一次性推流）"""
        sid = str(body.get("id") or "").strip()
        if not sid:
            return {"ok": False, "error": "歌曲 id 不对"}
        row = {"id": sid, "name": str(body.get("name") or "未知曲目"),
               "artist": str(body.get("artist") or ""),
               "album": str(body.get("album") or ""),
               "duration": int(body.get("duration") or 0),
               "provider": "fn"}
        r = await player.play_online([row], "one")
        if not r.get("ok"):
            return {"ok": False, "error": "这首歌没有可用音源"}
        _last_played.update({"id": sid, "name": row["name"],
                             "artist": row["artist"], "at": int(time.time())})
        history.action("在线播放：%s" % row["name"][:30])
        return r

    @_need_json
    async def api_online_play_batch(body):
        """整批播：搜索结果、歌单、每日推荐都走这条"""
        rows = [r for r in (body.get("tracks") or [])
                if isinstance(r, dict) and r.get("id")]
        if not rows:
            return {"ok": False, "error": "没有曲目"}
        for r in rows:
            r.setdefault("provider", "fn")
        r = await player.play_online(rows, body.get("mode") or "seq")
        history.action("在线播放 %d 首" % len(rows), ok=bool(r.get("ok")))
        if r.get("ok"):
            _last_played.update({"id": rows[0].get("id"),
                                 "name": rows[0].get("name") or "",
                                 "artist": rows[0].get("artist") or "",
                                 "at": int(time.time())})
        return r

    # ---------- 歌单 / 每日推荐 ----------
    @_need_json
    async def api_online_playlists(body):
        try:
            rows = await asyncio.to_thread(fn.playlists)
        except Exception as e:                      # noqa: BLE001
            return {"ok": False, "error": "取歌单失败：%s" % str(e)[:80]}
        return {"ok": True, "playlists": rows, "provider": "fn"}

    @_need_json
    async def api_online_playlist(body):
        pid = str(body.get("id") or "")
        try:
            rows = await asyncio.to_thread(fn.playlist_tracks, pid)
        except Exception as e:                      # noqa: BLE001
            return {"ok": False, "error": "取歌单曲目失败：%s" % str(e)[:80]}
        if not rows:
            return {"ok": False,
                    "error": "这个歌单的曲目库里没有（在线歌单的列表由扩展动态生成）"}
        return {"ok": True, "tracks": rows, "name": body.get("name") or "",
                "provider": "fn"}

    @_need_json
    async def api_online_daily(body):
        try:
            rows = await asyncio.to_thread(fn.daily, bool(body.get("force")))
        except Exception as e:                      # noqa: BLE001
            return {"ok": False, "error": "取每日推荐失败：%s" % str(e)[:80]}
        if not rows:
            return {"ok": False,
                    "error": "每日推荐的曲目由扩展在线生成，控制台拿不到列表"}
        return {"ok": True, "tracks": rows}

    @_need_json
    async def api_next(_body):
        _clear_online()
        r = await player.next()
        history.action("下一首", detail=(r or {}).get("now") or (r or {}).get("error"))
        return r

    @_need_json
    async def api_prev(_body):
        _clear_online()
        r = await player.prev()
        history.action("上一首", detail=(r or {}).get("now") or (r or {}).get("error"))
        return r

    @_need_json
    async def api_stop(_body):
        _clear_online()
        r = await player.stop("手动停止")
        history.action("停止播放")
        return r

    async def api_pause(request):
        # 设备端（listen.sh）录音前会调这里暂停音乐。必须按 dev 切上下文，
        # 否则唤醒 A 会把 B 正在放的歌按停。dev 走 query 或 body 都行。
        try:
            body = await request.json()
        except Exception:
            body = {}
        dev = str(request.query.get("dev") or (body or {}).get("dev") or "").strip()
        prev_cur, prev_did = bridge._cur, getattr(bridge, "_cur_did", "")
        c = getattr(bridge, "_ctxs", {}).get(dev) if dev else None
        if c:
            bridge._cur, bridge._cur_did = c, dev
        try:
            return web.json_response(await bridge.player.pause("手动暂停"))
        finally:
            bridge._cur, bridge._cur_did = prev_cur, prev_did

    async def api_resume(request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        dev = str(request.query.get("dev") or (body or {}).get("dev") or "").strip()
        prev_cur, prev_did = bridge._cur, getattr(bridge, "_cur_did", "")
        c = getattr(bridge, "_ctxs", {}).get(dev) if dev else None
        if c:
            bridge._cur, bridge._cur_did = c, dev
        try:
            # 设备端 listen.sh 每轮收尾都无条件打这里。用户刚说过「暂停播放」
            # 时，resume() 会直接把暂停撤销 —— 表现为「回了『好』，歌还在响」
            # （2026-11-25 17:13 实测）。改走 resume_if_we_paused：只有这次
            # 暂停确实是播报临时按的，才接回来。
            # 控制台界面上的「继续播放」是用户主动点击，带 manual 标记，
            # 必须无条件接回 —— 否则手动暂停后按继续没反应（既有缺陷）。
            if (body or {}).get("manual"):
                return web.json_response(
                    await bridge.player.resume("控制台继续播放"))
            return web.json_response(await bridge.player.resume_if_we_paused())
        finally:
            bridge._cur, bridge._cur_did = prev_cur, prev_did

    @_need_json
    async def api_seek(body):
        """拖动进度条：{sec: 90} → 从第 90 秒重新推流

        小爱不支持设备端 seek，所以这里不是改播放位置，而是按新起点
        重推一条音频（本地切片 / 在线 ?start=N），听感上是从那一刻接着放。
        """
        try:
            sec = int(float((body or {}).get("sec") or 0))
        except (TypeError, ValueError):
            sec = 0
        r = await player.seek(sec)
        history.action("进度拖到 %ds" % max(0, sec), detail=(r or {}).get("now") or "")
        return r

    @_need_json
    async def api_jump(body):
        r = await player.jump(body.get("index"))
        history.action(f"跳到第 {body.get('index')} 首",
                       detail=(r or {}).get("now") or (r or {}).get("error"))
        return r

    @_need_json
    async def api_mode(body):
        mode = body.get("mode")
        r = await player.set_mode(mode)
        if r.get("ok"):
            cfg.set("music", "mode", value=mode)
            cfg.save()
            history.action(f"播放模式 → {mode}")
        return r

    @_need_json
    async def api_volume(body):
        if "volume" in body:
            r = await speaker.set_volume(body["volume"])
            history.action(f"音量 → {body['volume']}", ok=bool(r.get("ok")))
            return r
        st = await speaker.get_state(ttl=0)
        return {"ok": True, "volume": st.get("volume")}

    # ---------- 播报音量 ----------
    def _speak_view():
        try:
            sv = int(cfg.speak.get("speech_volume") or 0)
        except (TypeError, ValueError):
            sv = 0
        return {
            "ok": True,
            "speech_volume": sv,
            "edge_volume": str(cfg.speak.get("edge_volume") or "+100%"),
            "edge_voice": str(cfg.speak.get("edge_voice") or DEFAULT_VOICE),
            "tts_mode": str(cfg.speak.get("tts_mode") or "edge"),
            "voices": EDGE_VOICES,
        }

    async def api_speak_get(_request):
        return web.json_response(_speak_view())

    @_need_json
    async def api_speak_save(body):
        """播报音量：speech_volume 是播报时临时抬到多少（0=不动音箱音量）"""
        if "speech_volume" in body:
            try:
                v = int(body["speech_volume"])
            except (TypeError, ValueError):
                return {"ok": False, "error": "播报音量要填 0–100 的数字"}
            if not 0 <= v <= 100:
                return {"ok": False, "error": "播报音量要在 0–100 之间"}
            cfg.set("speak", "speech_volume", value=v)
        if "edge_volume" in body:
            ev = str(body["edge_volume"]).strip()
            if not re.fullmatch(r"[+-]\d{1,3}%", ev):
                return {"ok": False, "error": "增益写成 +0% / +50% 这种格式"}
            cfg.set("speak", "edge_volume", value=ev)
        if "tts_mode" in body:
            m = str(body["tts_mode"]).strip().lower()
            if m not in ("edge", "xiaomi"):
                return {"ok": False, "error": "TTS 通道只能是 edge（云端合成）或 xiaomi（设备本地）"}
            # 走接口改会同时更新内存里的配置，不必重启容器
            cfg.set("speak", "tts_mode", value=m)
        if "edge_voice" in body:
            v = str(body["edge_voice"]).strip()
            if v not in EDGE_VOICE_IDS:
                return {"ok": False, "error": "不认识的音色：%s" % v}
            cfg.set("speak", "edge_voice", value=v)
        cfg.save()
        v = _speak_view()
        history.action("播报设置 → 通道 %s / 音色 %s / 播报音量 %s（合成增益 %s）"
                       % ("云端合成" if v["tts_mode"] == "edge" else "小米原生",
                          v["edge_voice"], v["speech_volume"], v["edge_volume"]))
        return v

    # ---------- 歌曲画像 ----------
    tagger = bridge.tagger

    async def api_tags(_request):
        return web.json_response(tagger.status() if tagger else {"ok": False})

    @_need_json
    async def api_tags_build(body):
        if not tagger:
            return {"ok": False, "error": "画像模块没初始化"}
        r = tagger.start(force=bool(body.get("force")))
        if r.get("ok"):
            history.action("歌曲画像生成已开始", detail="force=%s" % bool(body.get("force")))
        return r

    async def api_tags_one(request):
        """看某首歌被标成什么样（排查用）"""
        tid = (request.query.get("id") or "").strip()
        t = bridge.library.get(tid) if tid else None
        if not t:
            return web.json_response({"ok": False, "error": "没有这首歌"})
        return web.json_response({"ok": True, "track": t.as_dict(),
                                  "tags": tagger.tags_of(t) if tagger else None})

    # ---------- 打赏 ----------
    # 两个来源，conf 优先：
    #   conf/donate.png          用户自己的收款码（整目录挂载，卸载重装也保留）
    #   bridge/donate.png        随包带来的那张（作者本人的），装完即可扫码
    # 之前只认 conf，所以全新安装后卡片是空的，得手工放文件才有内容。
    DONATE_IMG = cfg.abspath("./conf/donate.png")
    DONATE_BUILTIN = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "donate.png")

    def _donate_file():
        for p in (DONATE_IMG, DONATE_BUILTIN):
            if p and os.path.isfile(p):
                return p
        return ""

    async def api_donate(_request):
        return web.json_response({"ok": True, "has": bool(_donate_file())})

    async def api_donate_qr(_request):
        p = _donate_file()
        if not p:
            raise web.HTTPNotFound()
        return web.FileResponse(p)

    # ---------- AI 模型（直连 OpenAI 兼容端点） ----------
    def _llm_view():
        d = llm.status() if llm else {"enabled": False, "configured": False}
        d["ok"] = True
        return d

    async def api_llm_get(_request):
        return web.json_response(_llm_view())

    @_need_json
    async def api_llm_save(body):
        """base_url / 模型名 / 密钥 / 开关。密钥留空 = 不修改，clear_key 才清空"""
        if "enabled" in body:
            cfg.set("llm", "enabled", value=bool(body["enabled"]))
        if "base_url" in body:
            cfg.set("llm", "base_url", value=str(body["base_url"]).strip())
        if "model" in body:
            cfg.set("llm", "model", value=str(body["model"]).strip())
        if body.get("clear_key"):
            cfg.set("llm", "api_key", value="")
        elif str(body.get("api_key") or "").strip():
            cfg.set("llm", "api_key", value=str(body["api_key"]).strip())
        if "timeout" in body:
            try:
                t = float(body["timeout"])
            except (TypeError, ValueError):
                t = 20.0
            cfg.set("llm", "timeout", value=max(3.0, min(t, 300.0)))
        if "system" in body:
            cfg.set("llm", "system", value=str(body["system"]).strip())
        cfg.save()
        llm.apply()
        history.action("AI 模型配置已保存：%s / %s"
                       % (llm.model or "未填模型", llm.base_raw or "未填地址"))
        return _llm_view()

    @_need_json
    async def api_llm_test(body):
        """测的不是「接口通不通」，而是「这句话音箱有没有真的念出来」

        先让模型回一句，再把这句交给播报通道（与语音链路同一个 speaker.say，
        同样走 edge-tts / 原生 TTS 那套合成与推流）。只回 HTTP 200 不能说明
        链路可用：地址填错、模型名写错都能连上，只有念出声音才算通。
        speak=false 时退化成原来的纯接口测速。
        """
        text = str(body.get("text") or TEST_PROMPT)
        speak = body.get("speak")
        speak = True if speak is None else bool(speak)
        r = await model_test(llm, speaker, text, speak)
        if r.get("spoke"):
            history.action("模型测试（音箱播报）：%s · 模型 %s ms · 播报 %.1fs"
                           % (r.get("reply", "")[:20], r.get("ms"),
                              (r.get("say_ms") or 0) / 1000.0))
        return r

    # ---------- 模型对话记录（页面看的 = 模型能看到的）----------
    chatlog = getattr(bridge, "chatlog", None)

    async def api_llm_chat(request):
        if not chatlog:
            return web.json_response({"ok": False, "error": "对话记录没启用"})
        try:
            limit = int(request.query.get("limit", 80))
        except (TypeError, ValueError):
            limit = 80
        return web.json_response({
            "ok": True,
            "items": chatlog.turns(max(1, min(limit, 300))),
            "count": chatlog.count(),
            "last_at": chatlog.last_at(),
        })

    @_need_json
    async def api_llm_chat_clear(_body):
        if not chatlog:
            return {"ok": False, "error": "对话记录没启用"}
        n = chatlog.clear()
        history.action("清空模型对话记录：%d 轮" % n)
        return {"ok": True, "cleared": n}

    # ---------- 会话模式（喊一次，连着聊）----------
    sess = getattr(bridge, "session", None)
    wkr = getattr(bridge, "waker", None)

    def _session_view():
        st = sess.status() if sess else {"enabled": False, "active": False}
        st["wake"] = wkr.status() if wkr else {}
        if sess:
            # 进入/退出时说的那两句，页面上可改
            st["enter_reply"] = sess.enter_reply
            st["exit_reply"] = sess.exit_reply
        return st

    async def api_session_get(_request):
        return web.json_response(_session_view())

    @_need_json
    async def api_session(body):
        """进入/退出会话、改空闲时长与进出语句。

        网页上「进入」只是把状态置上，不会真的去叫醒设备 —— 叫醒要用户对着
        音箱说话才有意义，这里只是给一个不用说话就能退出的出口。
        """
        if not sess:
            return {"ok": False, "error": "会话模块没启用"}
        act = str(body.get("action") or "").strip()
        if act == "enter":
            sess.enter()
            history.action("会话模式：网页手动进入")
        elif act == "exit":
            sess.exit("网页退出")
            # 退出会话必须立刻撒手。压制任务是跨轮持续的（上限 105 秒），
            # 只把 active 置 False 不会停它 —— 2026-11-17 19:09 实测网页退出后
            # 又按满 105 秒、给设备发了 128 次 stop，用户在会话外正常用小爱
            # 也会被反复打断。
            await speaker.release_hold()
            # 会话散了顺手把为播报停下的音乐接回来（聊天轮次故意不接）
            await bridge._release_music()
            history.action("会话模式：网页手动退出")
        if "enabled" in body:
            sess.enabled = bool(body["enabled"])
            if not sess.enabled and sess.active:
                sess.exit("已关闭")
                await speaker.release_hold()
                await bridge._release_music()
            cfg.set("session", "enabled", value=sess.enabled)
        if body.get("idle_sec") not in (None, ""):
            try:
                val = float(body["idle_sec"])
            except (TypeError, ValueError):
                return {"ok": False, "error": "空闲秒数要填数字"}
            sess.idle_sec = max(15.0, min(1800.0, val))
            cfg.set("session", "idle_sec", value=int(sess.idle_sec))
        if body.get("enter_reply") is not None:
            # 这两句是唤醒后立刻播的，太长会把用户接话的头几个字盖掉
            # （播报期间麦克风是关的），所以限 20 字
            v = str(body["enter_reply"]).strip()[:20]
            sess.enter_reply = v or ENTER_REPLY
            cfg.set("session", "enter_reply", value=sess.enter_reply)
        if body.get("exit_reply") is not None:
            v = str(body["exit_reply"]).strip()[:20]
            sess.exit_reply = v or EXIT_REPLY
            cfg.set("session", "exit_reply", value=sess.exit_reply)
        if "hold" in body:
            # 会话里要不要压住小爱自己的回答。关掉：它能照常应答，我们的推流
            # 上去才截断它；打开：一句都不许它说，但等模型期间完全没声音。
            sess.hold = bool(body["hold"])
            cfg.set("session", "hold", value=sess.hold)
        if "auto_enter" in body:
            # 喊一句唤醒词就进连续对话（不必先说「进入对话」）
            sess.auto_enter = bool(body["auto_enter"])
            cfg.set("session", "auto_enter", value=sess.auto_enter)
        if "proactive" in body:
            # 会话里安静太久要不要主动问一句（问完把麦克风续上）
            sess.proactive = bool(body["proactive"])
            cfg.set("session", "proactive", value=sess.proactive)
        if body.get("proactive_sec") not in (None, ""):
            try:
                val = float(body["proactive_sec"])
            except (TypeError, ValueError):
                return {"ok": False, "error": "主动搭话秒数要填数字"}
            sess.proactive_sec = max(5.0, min(300.0, val))
            cfg.set("session", "proactive_sec", value=int(sess.proactive_sec))
        if body.get("proactive_max") not in (None, ""):
            try:
                cnt = int(body["proactive_max"])
            except (TypeError, ValueError):
                return {"ok": False, "error": "主动搭话次数要填整数"}
            sess.proactive_max = max(0, min(10, cnt))
            cfg.set("session", "proactive_max", value=sess.proactive_max)
        for key, attr in (("enter", "enter_phrases"), ("exit", "exit_phrases")):
            vals = body.get(key)
            if isinstance(vals, list):
                setattr(sess, attr, type(sess)._phrases(vals, getattr(sess, attr)))
                cfg.set("session", key, value=list(getattr(sess, attr)))
        cfg.save()
        return _session_view()

    # ---------- 有线输入（AUX）模式 ----------
    @_need_json
    async def api_player_aux(body):
        """电脑用音频线接管音箱时打开：本机不再自动续播、播报结束也不接回

        音箱只有一条播放通路，被外部打断（整点报时等）后本机若继续推流，
        设备就留在网络播放上，AUX 回不去。打开这个开关等于「设备让给电脑」。
        """
        on = bool(body.get("aux"))
        r = await player.set_aux(on)
        history.action("有线输入模式：%s" % ("开" if on else "关"))
        return r

    # ---------- 曲库 / 音乐路径 ----------
    @_need_json
    async def api_search(body):
        tracks = library.search(body.get("query", ""), int(body.get("limit", 30)))
        return {"ok": True, "count": len(tracks),
                "tracks": [t.as_dict() for t in tracks]}

    async def api_artists(_request):
        library.scan()
        counts = {}
        for t in library.tracks:
            key = t.artist or "未知"
            counts[key] = counts.get(key, 0) + 1
        items = sorted(counts.items(), key=lambda kv: -kv[1])
        return web.json_response({
            "ok": True, "count": len(items),
            "artists": [{"name": n, "count": c} for n, c in items],
        })

    @_need_json
    async def api_rescan(_body):
        n = await bridge.scan_library(force=True)
        history.action(f"重建曲库索引：{n} 首")
        return {"ok": True, "count": n}

    async def api_roots(_request):
        return web.json_response({"ok": True, "roots": library.roots_info()})

    @_need_json
    async def api_roots_add(body):
        r = library.add_root(body.get("path", ""), force=bool(body.get("force")))
        if r.get("ok"):
            n = await bridge.scan_library(force=True)
            r["count"] = n
            history.action(f"新增音乐目录 {body.get('path')}（{n} 首）")
        return r

    @_need_json
    async def api_roots_del(body):
        r = library.remove_root(body.get("path", ""))
        if r.get("ok"):
            n = await bridge.scan_library(force=True)
            r["count"] = n
            history.action(f"移除音乐目录 {body.get('path')}")
        return r

    # ---------- 小米账号 ----------
    async def api_mi(_request):
        return web.json_response({
            "ok": True,
            "account": auth.status(),
            "login": bridge.mi_login.status(),
        })

    @_need_json
    async def api_mi_qr(_body):
        r = await bridge.mi_login.start()
        return r

    @_need_json
    async def api_mi_refresh(_body):
        """立即用 passToken 换一次 serviceToken（账号页 / 排查用）"""
        before = auth.service_token
        ok = await auth._refresh_once("手动")
        st = auth.status()
        return {"ok": bool(ok),
                "changed": bool(ok) and auth.service_token != before,
                "user_id": st.get("user_id", ""),
                "error": "" if ok else st.get("auth_error", ""),
                "token_updated": st.get("token_updated", 0)}

    @_need_json
    async def api_mi_health(_body):
        """Probe the real device API without rotating a healthy credential."""
        await auth._probe_once()
        st = auth.status()
        try:
            devices = await auth.device_list()
        except Exception as e:
            return {"ok": False, "error": str(e)[:160],
                    "account": st}
        return {"ok": True, "devices": len(devices or []),
                "account": st}

    async def api_mi_qr_poll(_request):
        st = bridge.mi_login.status()
        if st["state"] == "ok" and not getattr(bridge, "_mi_applied", False):
            await auth.reload()
            bridge._mi_applied = True
            history.action(f"小米账号登录成功（{st['user_id']}）")
        elif st["state"] != "ok":
            bridge._mi_applied = False
        return web.json_response({"ok": True, **st, "account": auth.status()})

    @_need_json
    async def api_mi_password(body):
        r = await auth.login_password(body.get("account", "").strip(),
                                      body.get("password", ""))
        history.action("账号密码登录", ok=bool(r.get("ok")),
                       detail=r.get("error") or r.get("user_id"))
        return r

    @_need_json
    async def api_mi_devices(_body):
        try:
            devices = await auth.device_list() or []
        except Exception as e:
            return {"ok": False, "error": str(e)}
        cur = str(cfg.device.get("device_id") or "")
        # 监听列表：配了 devices 就看它，没配就只有当前这一台
        watched = {str(d.get("device_id") or "")
                   for d in (cfg.device.get("devices") or [])
                   if isinstance(d, dict) and d.get("device_id")}
        return {"ok": True, "devices": [
            {"name": d.get("name", ""), "hardware": d.get("hardware", ""),
             "device_id": d.get("deviceID", ""),
             "current": d.get("deviceID") == cur,
             "enabled": (d.get("deviceID") in watched) if watched
                        else (d.get("deviceID") == cur)}
            for d in devices]}

    @_need_json
    async def api_mi_device(body):
        """把某台音箱设为默认设备，并确保它在监听列表里

        多设备下 speaker / listener 都是按设备各建一份、构造时就绑死了
        device_id，所以这里只改配置，真正生效要重启（返回值里已经说明）。
        """
        did = (body.get("device_id") or "").strip()
        hw = (body.get("hardware") or "").strip()
        if not did:
            return {"ok": False, "error": "缺少 device_id"}
        name = (body.get("name") or "").strip()
        cfg.set("device", "device_id", value=did)
        if hw:
            cfg.set("device", "hardware", value=hw)
        if name:
            cfg.set("device", "name", value=name)
        # 同步监听列表：这台如果不在里面就补进去
        devs = cfg.device.get("devices")
        if isinstance(devs, list) and devs:
            for d in devs:
                if isinstance(d, dict) and str(d.get("device_id") or "") == did:
                    if hw:
                        d["hardware"] = hw
                    if name:
                        d["name"] = name
                    break
            else:
                devs.append({"device_id": did, "hardware": hw, "name": name})
        cfg.save()
        history.action(f"切换设备 → {name or did}")
        return {"ok": True, "device_id": did, "need_restart": True}

    # ---------- 自定义指令 ----------
    async def api_commands(_request):
        return web.json_response({
            "ok": True,
            "commands": router.store.list(),
            "action_types": [
                {"type": "play", "label": "播放（搜索词）",
                 "params": ["query", "mode", "limit"]},
                {"type": "play_folder", "label": "只播某个文件夹",
                 "params": ["path", "query", "mode", "limit"]},
                {"type": "play_track", "label": "播放固定曲目", "params": ["id"]},
                {"type": "play_playlist", "label": "播放飞牛歌单",
                 "params": ["name", "mode"]},
                {"type": "play_daily", "label": "播放每日推荐"},
                {"type": "play_online", "label": "在线搜歌播放（飞牛音乐）",
                 "params": ["query", "limit", "mode"]},
                {"type": "pause", "label": "暂停"},
                {"type": "resume", "label": "继续"},
                {"type": "next", "label": "下一首"},
                {"type": "prev", "label": "上一首"},
                {"type": "stop", "label": "停止"},
                {"type": "volume", "label": "音量", "params": ["value", "delta"]},
                {"type": "mode", "label": "播放模式", "params": ["mode"]},
                {"type": "say", "label": "只说一句", "params": ["text"]},
                {"type": "status", "label": "报当前播放"},
                {"type": "rescan", "label": "重建曲库索引"},
                {"type": "openclaw", "label": "转给 OpenClaw（NAS 类问题）"},
            ],
        })

    @_need_json
    async def api_command_save(body):
        try:
            cid = body.get("id")
            if cid:
                cmd = router.store.update(cid, body)
                if not cmd:
                    return {"ok": False, "error": "指令不存在"}
            else:
                cmd = router.store.add(body)
            history.action(f"保存自定义指令「{cmd['name']}」")
            return {"ok": True, "command": cmd}
        except ValueError as e:
            return {"ok": False, "error": str(e)}

    @_need_json
    async def api_command_del(body):
        ok = router.store.delete(body.get("id", ""))
        if ok:
            history.action("删除自定义指令")
        return {"ok": ok, "error": "" if ok else "指令不存在"}

    @_need_json
    async def api_route_test(body):
        """WebUI 里的"试一句"：看它会被谁处理，可选真的执行

        必须跟 handle() 用同一套判定，否则「试一句」会给出与真实链路相反的
        答案：会话开着时真实链路走控制台模型，这里却调 router.plan()，
        于是「让小龙虾跟我对话」显示「交给 OpenClaw」（2026-11-17 20:0x 用户
        就是照这个提示判定路由不对的）。判定顺序照抄 handle：
        进入/退出 → 会话内 chat_plan → 平时 plan/bare_plan。
        """
        text = (body.get("text") or "").strip()
        if not text:
            return {"ok": False, "error": "先说一句话"}
        hit, intent = bridge.matcher.match(text)
        scope = getattr(bridge.matcher, "last_scope", None)
        sess = getattr(bridge, "session", None)
        bare = False
        out_intent = intent

        # 进出会话的判定先剥掉自定义唤醒词（跟 handle 的 probe 一致）
        probe = intent if (hit and intent and scope != "openclaw") else text
        if sess and sess.enabled:
            if sess.active and sess.is_exit(probe):
                return {"ok": True, "hit": hit, "intent": probe, "session": "exit",
                        "wake_name": getattr(bridge.matcher, "last_name", None),
                        "wake_scope": scope,
                        "plan": {"source": "session", "note": "会话模式：退出",
                                 "reply": sess.exit_reply, "handled": True}}
            if not sess.active and sess.is_enter(probe):
                return {"ok": True, "hit": hit, "intent": probe, "session": "enter",
                        "wake_name": getattr(bridge.matcher, "last_name", None),
                        "wake_scope": scope,
                        "plan": {"source": "session", "note": "会话模式：进入",
                                 "reply": sess.enter_reply, "handled": True}}
        if sess and sess.active:
            # 会话里等于已经叫过名字，整句都算指令（含剥唤醒词，与 handle 一致）
            body_text = strip_device_wake(normalize(text))
            if body_text:
                _h2, _b2 = bridge.matcher.match(body_text)
                if _h2 and _b2:
                    body_text = _b2
            out_intent = body_text or intent
            plan = await router.chat_plan(out_intent)
        elif not hit:
            # 跟真实链路一致：没叫名字时，看能不能靠自定义指令兜住
            plan = router.bare_plan(text)
            if not plan:
                return {"ok": True, "hit": False, "intent": intent,
                        "note": "没命中唤醒词，真实场景下不会处理"}
            bare = True
            out_intent = strip_device_wake(normalize(text)) or normalize(text)
        else:
            plan = await router.plan(
                intent,
                wake_scope=scope,
                wake_name=getattr(bridge.matcher, "last_name", None))
        out = {"ok": True, "hit": True, "bare": bare, "intent": out_intent,
               "wake_name": getattr(bridge.matcher, "last_name", None),
               "wake_scope": scope,
               "in_session": bool(sess and sess.active),
               "plan": plan.as_dict() if plan else None}
        if body.get("execute"):
            if plan and not plan.handled and getattr(plan, "source", "") == "chat":
                # 会话闲聊在真实链路里不走 _run_plan（它只执行本地动作）
                t = time.perf_counter()
                reply = await bridge._chat_reply(out_intent)
                out["executed"] = True
                out["reply"] = reply
                out["ms"] = int((time.perf_counter() - t) * 1000)
                if reply and bridge.session.log:
                    bridge.session.log.append(out_intent, reply, ms=out["ms"])
            else:
                reply, ms = await bridge._run_plan(plan)
                out["executed"] = True
                out["reply"] = reply
                out["ms"] = ms
            history.action(f"测试指令「{text}」→ {plan.source if plan else '-'}",
                           detail=out.get("reply") or "")
        return out

    # ---------- OpenClaw ----------
    def _oc_config_view():
        """读 openclaw.json 里的 mcp.servers（只读挂载，打码后展示）"""
        try:
            with open(OC_CONFIG, encoding="utf-8") as f:
                data = json.load(f)
            servers = (data.get("mcp") or {}).get("servers") or {}
            return {"path": OC_CONFIG, "ok": True,
                    "servers": {k: _mask(v) for k, v in servers.items()}}
        except FileNotFoundError:
            return {"path": OC_CONFIG, "ok": False,
                    "error": "未挂载 openclaw 配置（compose 里加 OC_CONFIG 挂载即可查看）"}
        except Exception as e:
            return {"path": OC_CONFIG, "ok": False, "error": str(e)}

    def _oc_log_tail(lines=40):
        try:
            with open(OC_LOG, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 64 * 1024))
                text = f.read().decode("utf-8", "replace")
            return text.splitlines()[-lines:]
        except FileNotFoundError:
            return []
        except Exception as e:
            return [f"读取失败：{e}"]

    async def api_openclaw(_request):
        online = await agent.probe(ttl=15)
        return web.json_response({
            "ok": True,
            "agent": agent.status(),
            "reachable": online,
            "router": {
                "openclaw_mode": cfg.router.get("openclaw_mode", "fallback"),
                "openclaw_keywords": cfg.router.get("openclaw_keywords"),
                "stats": router.stats,
            },
            "openclaw_config": _oc_config_view(),
            "log_tail": _oc_log_tail(30),
            "snippet": {
                "transport": "stdio",
                "command": "/usr/bin/python3",
                "args": [MCP_HOST_SCRIPT],
                "env": {"XIAOAI_BRIDGE_URL": f"http://127.0.0.1:{cfg.server.get('port', 8790)}"},
            },
        })

    @_need_json
    async def api_openclaw_test(body):
        t0 = time.perf_counter()
        if not agent.enabled:
            return {"ok": False, "error": "OpenClaw 已在控制台停用，先打开开关再测"}
        if not agent.configured:
            return {"ok": False, "error": "还没填网关地址"}
        try:
            # 跟随配置的超时（默认不限），不再写死 25s：
            # 网关冷启动时首响应可能 60s+，25s 会误报超时。
            reply = await agent.chat(body.get("text") or "只回两个字：通了")
        except Exception as e:
            return {"ok": False, "error": str(e)}
        ms = int((time.perf_counter() - t0) * 1000)
        # 401/403 这类虽然连上了，但没跑通，别报"连通"
        ok = agent.online is True and not agent.last_error
        err = "" if ok else (agent.last_error or "网关不可达")
        if "401" in err:
            err = "网关拒绝访问（HTTP 401）：Token 不对或为空"
        elif "403" in err:
            err = "网关拒绝访问（HTTP 403）：需要 Token 或权限"
        return {"ok": ok, "ms": ms, "reply": reply, "error": err}

    @_need_json
    async def api_openclaw_config(body):
        c = cfg.raw.setdefault("openclaw", {})
        for key in ("base_url", "agent_id", "session_key"):
            if key in body:
                c[key] = str(body[key]).strip()
        if "model" in body:
            # 存的是"真实模型名"（如 agent2api/deepseek-v4.1-flash）：
            # 对话时 model 字段固定发 openclaw/<agentId>，真实模型走
            # x-openclaw-model 请求头（见网关文档 gateway/index.md）。
            import re as _re
            m = str(body["model"] or "").strip()
            if m:
                c["model"] = m if _re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9._-]+)*$", m) else "openclaw/main"
        if "timeout" in body:
            try:
                v = int(body["timeout"])
            except (TypeError, ValueError):
                v = 0
            # 0 = 不限制。网关有的查询要 30-60s，5s 上限必然被掐断。
            c["timeout"] = 0 if v <= 0 else max(30, min(600, v))
        if "enabled" in body:
            c["enabled"] = bool(body["enabled"])
        if body.get("token"):
            c["token"] = str(body["token"]).strip()      # 留空表示不改
        if "system_prefix" in body:
            c["system_prefix"] = body["system_prefix"]
        cfg._dirty = True
        cfg.save()
        agent.apply(cfg)
        agent._last_probe = 0
        history.action(f"更新 OpenClaw 配置：{c.get('base_url')}")
        return {"ok": True, "agent": agent.status()}

    # ---------- OpenClaw 自动识别 ----------
    async def api_openclaw_discover(_request):
        """探测本机可能跑着的 OpenClaw 网关，供前端一键填入"""
        host = oc_host_ip()
        ports = []
        try:                                    # 从挂载进来的 openclaw.json 里读真实端口
            with open(OC_CONFIG, encoding="utf-8") as f:
                p = (json.load(f).get("gateway") or {}).get("port")
            if p:
                ports.append(int(p))
        except Exception:
            pass
        for p in (48670, 48671, 18789):
            if p not in ports:
                ports.append(p)

        async def probe(urls):
            out = []
            for url in urls:
                ok, ms, err = False, None, ""
                try:
                    t0 = time.perf_counter()
                    # 容器里的 127.0.0.1 是自己，canonical 会换成 host.docker.internal
                    async with agent.session.get(oc_canonical(url) + "/health",
                                                 timeout=3) as r:
                        ok = r.status == 200
                    ms = int((time.perf_counter() - t0) * 1000)
                except Exception as e:
                    err = type(e).__name__
                out.append({"url": url, "ok": ok, "ms": ms, "error": err})
            return out

        # 网关在本机，优先按 127.0.0.1 展示；全都不通再退回宿主 IP 试一遍
        found = await probe([f"http://127.0.0.1:{p}" for p in ports])
        if not any(g["ok"] for g in found):
            found += await probe([f"http://{host}:{p}" for p in ports])

        # 已配置过的地址也带上，方便对照
        old = (cfg.openclaw.get("base_url") or "").rstrip("/")
        old = old.replace("//host.docker.internal", f"//{host}", 1)
        if old and old not in [g["url"] for g in found]:
            found += await probe([old])

        found.sort(key=lambda x: (not x["ok"], x["ms"] or 99999))
        return web.json_response({"ok": True, "gateways": found,
                                  "config_port": ports[0] if ports else None})

    async def autodiscover_openclaw(_app=None):
        """启动自检：网关地址为空时自己识别一次并写盘

        出厂配置从 1.2.1 起不带任何本机地址，所以新装、重装、清空配置之后
        openclaw.base_url 都是空字符串，界面与语音会一路报「未配置 base_url」。
        这里在服务起来后探一次本机常见端口（端口号也读 openclaw.json 里的
        gateway.port），探到就写入配置并立即生效，不必去 8790 页面点按钮。
        """
        if (cfg.openclaw.get("base_url") or "").strip():
            return
        await asyncio.sleep(2)                  # 等网关与端口转发就绪
        ports = []
        try:
            with open(OC_CONFIG, encoding="utf-8") as f:
                p = (json.load(f).get("gateway") or {}).get("port")
            if p:
                ports.append(int(p))
        except Exception:
            pass
        for p in (48670, 48671, 18789):
            if p not in ports:
                ports.append(p)
        for p in ports:
            url = f"http://127.0.0.1:{p}"
            try:
                async with agent.session.get(oc_canonical(url) + "/health",
                                             timeout=3) as r:
                    if r.status != 200:
                        continue
            except Exception:
                continue
            c = cfg.raw.setdefault("openclaw", {})
            c["base_url"] = url
            cfg._dirty = True
            cfg.save()
            agent.apply(cfg)
            agent._last_probe = 0
            log.info("OpenClaw 网关自动识别：%s（已写入配置）", url)
            return
        log.info("OpenClaw 网关未识别到，端口 %s 均不通", ports)

    async def api_openclaw_models(_request):
        """可选模型：只列网关真正接受的 id（openclaw / openclaw/<agent>）

        注意：后端真实模型（hs/…、agent2api/…）不能填在这里，
        网关会直接返回 400 Invalid `model`。这里把它作为提示单独返回。
        """
        cur = (cfg.openclaw.get("model") or "openclaw").strip() or "openclaw"
        models = []
        try:
            if agent.configured:
                async with agent.session.get(
                        f"{agent.base}/v1/models",
                        headers={"Authorization": f"Bearer {agent.token}"},
                        timeout=6) as r:
                    if r.status == 200:
                        models = [m.get("id") for m in (await r.json()).get("data", [])
                                  if m.get("id")]
        except Exception:
            pass

        backend = ""
        try:                                    # 给界面显示"当前后端模型"，只读
            with open(OC_CONFIG, encoding="utf-8") as f:
                d = ((json.load(f).get("agents") or {}).get("defaults") or {})
            m0 = d.get("model")
            if isinstance(m0, dict):
                m0 = m0.get("primary") or ""
            backend = m0 if isinstance(m0, str) else ""
        except Exception:
            pass

        if not models:
            models = ["openclaw"]
        if cur not in models:
            models.insert(0, cur)
        return web.json_response({"ok": True, "models": models, "current": cur,
                                  "backend_model": backend})

    async def api_openclaw_sessions(_request):
        """会话候选：当前配置 + 常用默认值（新增会话直接填新 key）"""
        cur = cfg.openclaw.get("session_key") or ""
        aid = cfg.openclaw.get("agent_id") or "main"
        keys = []
        for k in (cur, "xiaoai:livingroom", f"xiaoai:{aid}", "xiaoai:default"):
            if k and k not in keys:
                keys.append(k)
        return web.json_response({"ok": True, "sessions": keys, "current": cur})

    # ---------- 唤醒词 ----------
    def _wake_view():
        raw_names = cfg.wake.get("names")
        if raw_names is None:
            # 老配置只有正则：能还原的还原成名字，界面上就别再露正则了
            names = names_from_patterns(cfg.wake.get("patterns") or [])
            pats = []
            migrated = True
        else:
            names = [str(n) for n in raw_names if str(n).strip()]
            pats = [str(p) for p in (cfg.wake.get("patterns") or []) if str(p).strip()]
            migrated = False
        return {
            "ok": True,
            "names": names,
            "patterns": pats,
            "effective": list(bridge.matcher.names),
            "migrated": migrated,
            "bare_commands": bool(cfg.wake.get("bare_commands")),
            "sample": f"小爱同学，{(names or ['播放本地'])[0]}放首歌",
        }

    async def api_wake(_request):
        # 必须输出真中文，不能是 \u8ba9\u5c0f 这种转义：设备端 cloud_listen.sh
        # 用 busybox 的 sed 直接抠 "names":[...] 里的字面量当唤醒词，转义串
        # 永远匹配不上中文，于是它退回默认的旧列表、整条链路空跑
        # （2026-11-22 19:36 实测：设备日志停在 18:29，唤醒词仍是「让机器人」）。
        return web.Response(
            text=json.dumps(_wake_view(), ensure_ascii=False),
            content_type="application/json", charset="utf-8")

    @_need_json
    async def api_wake_save(body):
        names = [str(n).strip() for n in (body.get("names") or []) if str(n).strip()]
        pats = [str(p).strip() for p in (body.get("patterns") or []) if str(p).strip()]
        for p in pats:
            try:
                re.compile(p)
            except re.error as e:
                return {"ok": False, "error": f"正则写错了：{p}（{e}）"}
        if not names and not pats:
            return {"ok": False, "error": "至少留一个唤醒词，否则听不到你说话"}
        if len(names) > 8:
            return {"ok": False, "error": "名字最多 8 个，够用了"}
        for n in names:
            if len(n) > 8:
                return {"ok": False, "error": f"「{n}」太长了，名字最多 8 个字"}
        cfg.set("wake", "names", value=names)
        cfg.set("wake", "patterns", value=pats)
        if "bare_commands" in body:
            cfg.set("wake", "bare_commands", value=bool(body["bare_commands"]))
        cfg.save()
        bridge.matcher = WakeMatcher(cfg)      # 立刻生效，不用重启
        history.action("更新唤醒词", detail=" / ".join(names + pats))
        return _wake_view()

    @_need_json
    async def api_wake_test(body):
        text = (body.get("text") or "").strip()
        if not text:
            return {"ok": False, "error": "先说一句话"}
        hit, intent = bridge.matcher.match(text)
        bare = False
        if not hit:
            # 没叫名字时，看看能不能靠自定义指令兜住（跟真实链路一致）
            p = router.bare_plan(text)
            if p:
                hit, bare = True, True
                intent = strip_device_wake(normalize(text)) or normalize(text)
        return {"ok": True, "hit": hit, "bare": bare, "intent": intent,
                "names": list(bridge.matcher.names),
                "bare_enabled": router.bare_enabled}

    @_need_json
    async def api_simulate(body):
        """把一句话当成音箱刚听到的内容，走完整链路（会播报、会真的放歌）

        用于不想对着音箱喊就能验证「唤醒词 → 路由 → 播放」整条链。
        """
        text = (body.get("text") or "").strip()
        if not text:
            return {"ok": False, "error": "先说一句话"}
        asyncio.create_task(bridge.handle({"query": text}))
        history.action(f"模拟说一句「{text}」", detail="走完整链路")
        return {"ok": True, "text": text}

    # ---------- 外部触发：跑一条自定义指令（iOS 快捷指令 / 自动化） ----------
    # 名字形式的控制：手机快捷指令里只记「暂停播放」这种名字，不用记 action 参数
    CTRL_ALIAS = {
        "暂停播放": "pause", "暂停": "pause",
        "继续播放": "resume", "恢复播放": "resume",
        "下一首": "next", "上一首": "prev",
        "停止播放": "stop", "停止": "stop",
    }

    async def api_command_run(request):
        """POST {"id"|"name"|"text"|"action"} 或 GET ?id=/&name=/&text=/&action=

        固定指令用 id/name/text 定位；控制动作可直接给 action（pause/resume/next/prev/stop），
        也可照固定指令的写法给 name（?name=暂停播放），两者等价。
        不给参数时返回可用指令清单，方便在快捷指令里先查再跑。
        """
        if request.method == "POST":
            try:
                body = await request.json()
            except Exception:
                body = {}
        else:
            body = dict(request.query)

        cmds = [c for c in router.store.list() if c.get("enabled", True)]
        ident = str(body.get("id") or "").strip()
        name = str(body.get("name") or "").strip()
        text = str(body.get("text") or "").strip()
        action = str(body.get("action") or "").strip().lower()

        # name 写成「暂停播放」这类控制词时，等价于 action=pause；显式给 action 时以 action 为准
        if not action and name:
            action = CTRL_ALIAS.get(name, "")

        # 控制动作：直接调 player，跟 /api/pause、/api/next 等一致
        if action:
            ctl = {
                "pause": player.pause,
                "resume": player.resume,
                "next": player.next,
                "prev": player.prev,
                "stop": player.stop,
            }
            fn = ctl.get(action)
            if fn is None:
                return web.json_response(
                    {"ok": False, "error": f"不认识的 action：{action}",
                     "hint": "可选 pause/resume/next/prev/stop"}, status=400)
            r = await fn()
            history.action(f"快捷指令·{action}")
            return web.json_response({"ok": True, "action": action, **r})

        if not (ident or name or text):
            return web.json_response({"ok": True, "commands": [
                {"id": c["id"], "name": c.get("name"),
                 "patterns": c.get("patterns"), "type": (c.get("action") or {}).get("type")}
                for c in cmds]})

        cmd = None
        if ident:
            cmd = next((c for c in cmds if c["id"] == ident), None)
        if cmd is None and name:
            cmd = next((c for c in cmds if (c.get("name") or "") == name), None)
        if cmd is None and name:
            cmd = next((c for c in cmds if router._match(c, name)), None)
        if cmd is None and text:
            cmd = next((c for c in cmds if router._match(c, text)), None)
        if cmd is None:
            return web.json_response({"ok": False, "error": "没找到这条指令",
                                      "commands": [{"id": c["id"], "name": c.get("name")}
                                                   for c in cmds]}, status=404)

        intent = (cmd.get("patterns") or [cmd.get("name") or ""])[0]
        plan = router._custom(intent)
        if not plan:
            return web.json_response({"ok": False, "error": "这条指令没法执行"}, status=500)

        reply, ms = await bridge._run_plan(plan)
        history.action(f"外部触发指令「{cmd.get('name')}」", detail=reply)
        return web.json_response({"ok": True, "id": cmd["id"], "command": cmd.get("name"),
                                  "reply": reply, "ms": ms})

    # ---------- iOS 快捷指令配置 ----------
    async def api_shortcuts(request):
        """给控制台「快捷指令」模块生成可直接照抄的 iOS 快捷指令配置。

        每条固定指令 + 常用控制动作，返回：
        - siri: 快捷指令的名字（= 你对 Siri 说的话）
        - url: 请求地址（用 POST，静默执行、不弹网页）
        - body: JSON 请求体（键值对）
        - note: 一句话说明
        """
        # 对外地址：优先读配置 server.shortcuts_host，其次用浏览器访问的 host，
        # 最后用容器启动时注入的宿主局域网地址（XIAOAI_HOST_IP）。
        # 不用 localhost，否则生成的快捷指令手机连不上。
        host = (cfg.server.get("shortcuts_host") or "").strip()
        if not host:
            host = str(request.rel_url.host or "").strip()
        host = host or oc_host_ip()
        base = f"http://{host}:8790/api/command/run"

        items = []
        for c in router.store.list():
            if not c.get("enabled", True):
                continue
            # 与内置控制同名的固定指令不再单列，避免列表里出现两条一样的
            if (c.get("name") or "") in CTRL_ALIAS:
                continue
            items.append({
                "siri": c.get("name") or "播放",
                "url": base,
                # 用 name（指令名）直接填，比 id 好记。后端按名字精确匹配。
                "body": {"name": c.get("name")},
                "note": "执行固定指令「%s」" % c.get("name"),
            })

        controls = [
            ("暂停播放", "暂停当前播放"),
            ("继续播放", "继续播放"),
            ("下一首", "切到下一首"),
            ("上一首", "切到上一首"),
            ("停止播放", "停止播放"),
        ]
        for siri, note in controls:
            # 控制类也走 name，和固定指令一个写法，手机上不用记 action 参数
            items.append({
                "siri": siri, "url": base, "body": {"name": siri}, "note": note,
                "control": True,
            })

        return web.json_response({
            "ok": True, "base": base, "host": host,
            "steps": {
                "name": "为每条指令各建一条快捷指令",
                "actions": [
                    "添加操作：搜「获取 URL 的内容」",
                    "URL 填 base；方法选 POST；请求体选 JSON；按 body 填键值",
                    "把快捷指令名字改成 siri 那栏的值（这就是 Siri 的唤醒话）",
                ],
                "why_post": "用 GET 会打开网页；用 POST + JSON 才会静默后台执行，不弹窗。",
            },
            "items": items,
        })

    # ---------- 路由 / 指令元数据 ----------
    async def api_router(_request):
        return web.json_response({
            "ok": True,
            "openclaw_mode": cfg.router.get("openclaw_mode", "fallback"),
            "openclaw_keywords": cfg.router.get("openclaw_keywords"),
            "openclaw_wakes": cfg.router.get("openclaw_wakes") or [],
            "stats": router.stats,
        })

    @_need_json
    async def api_router_config(body):
        if "openclaw_mode" in body:
            mode = body["openclaw_mode"]
            if mode not in ("fallback", "keyword_only", "off"):
                return {"ok": False, "error": "模式只能是 fallback / keyword_only / off"}
            cfg.set("router", "openclaw_mode", value=mode)
        if "openclaw_keywords" in body:
            kws = [k.strip() for k in body["openclaw_keywords"] if k.strip()]
            cfg.set("router", "openclaw_keywords", value=kws)
        if "openclaw_wakes" in body:
            # OpenClaw 触发词（独立于本地唤醒词）：命中就整句转 agent
            wakes = [str(w).strip() for w in body["openclaw_wakes"] if str(w).strip()]
            if len(wakes) > 8:
                return {"ok": False, "error": "触发词最多 8 个"}
            for w in wakes:
                if len(w) > 12:
                    return {"ok": False, "error": f"「{w}」太长了，最多 12 个字"}
            cfg.set("router", "openclaw_wakes", value=wakes)
        cfg.save()
        bridge.matcher = WakeMatcher(cfg)      # 触发词参与匹配，立刻生效
        history.action("更新 OpenClaw 触发词")
        return {"ok": True, "router": {
            "openclaw_mode": cfg.router.get("openclaw_mode", "fallback"),
            "openclaw_keywords": cfg.router.get("openclaw_keywords"),
            "openclaw_wakes": cfg.router.get("openclaw_wakes") or [],
        }}

    # ---------- MCP 工具 ----------
    async def api_mcp(_request):
        try:
            import mcp_server
            tools = [{"name": t["name"], "description": t.get("description", "")}
                     for t in mcp_server.TOOLS]
        except Exception as e:
            tools = [{"name": "?", "description": f"读取失败：{e}"}]
        oc = _oc_config_view()
        linked = False
        if oc.get("ok"):
            linked = any("xiaoai" in k.lower() for k in oc["servers"])
        return web.json_response({
            "ok": True, "tools": tools, "bridge_url": f"http://127.0.0.1:{cfg.server.get('port', 8790)}",
            "openclaw": oc, "linked": linked,
            "snippet": {"mcpServers": {"xiaoai": {
                "transport": "stdio",
                "command": "/usr/bin/python3",
                "args": [MCP_HOST_SCRIPT],
                "env": {"XIAOAI_BRIDGE_URL": f"http://127.0.0.1:{cfg.server.get('port', 8790)}"},
            }}},
        })

    # ---------- 状态 ----------
    async def api_device_cmd(request):
        """设备来取指令（局域网直连通道）

        设备上的 listen.sh 每隔约一秒用 wget 取一次，返回一行纯文本
        `编号|动作|参数`，没有待办时是 none。动作只有 PLAY / PAUSE / VOL，
        设备端按词映射到本地 ubus，不做任意命令执行。
        st 是设备顺带上报的本地播放状态（1 在响 / 0 停着）：米家登录失效后
        云端查不到状态，它就是控制台唯一的来源。
        """
        return web.Response(text=speaker.lan.take(request.query.get("st"),
                                                 request.remote or ""),
                            content_type="text/plain")

    async def api_link(_request):
        """音响 ↔ NAS 链路面板的数据来源

        面板要的是可核对的事实，不是推断，所以每一项都能指回一条真实请求：
        - 设备 IP   = 设备来取指令那条 HTTP 请求的 remote
        - 心跳      = 最近一次取指令距今秒数（设备每秒来一次）
        - 拉流      = 最近一次被设备请求音频的时间
        这些都取自设备自己发起的连接，所以不存在「NAS 以为通了、其实没通」。
        """
        now = time.time()
        lan = speaker.lan
        try:
            st = await speaker.get_state(ttl=3.0)
        except Exception:
            st = {}
        seen = int(now - lan.last_poll) if lan.last_poll else -1
        last_audio = None
        for ev in reversed(list(lan.events)):
            if ev["kind"] == "audio":
                last_audio = int(now - ev["t"])
                break
        # 设备每秒来取一次，10 秒内都算通；超过 60 秒基本可判定掉线
        poll_ok = 0 <= seen < 10
        # state 三档：ok 通着、idle 从没发生过（不算故障）、bad 断着。
        # 把「没播放过」和「断了」分开，否则面板会红一片，看不出真问题。
        def st3(cond_ok, ever):
            return "ok" if cond_ok else ("bad" if ever else "idle")
        channels = [
            {"name": "唤醒与录音", "path": "音响本地",
             "state": st3(seen >= 0, seen >= 0),
             "detail": "离线唤醒模型跑在音响上，不经过 NAS"},
            {"name": "语音识别", "path": "音响 → NAS 18801",
             "state": st3(seen >= 0, seen >= 0),
             "detail": "录音上传到本地 ASR 服务转成文字"},
            {"name": "指令下发", "path": "音响来 NAS 取件",
             "state": st3(poll_ok, seen >= 0),
             "detail": ("最近一次取件 %d 秒前" % seen) if seen >= 0 else "还没取过件"},
            {"name": "音频回传", "path": "音响 ← NAS 8790",
             "state": st3(last_audio is not None and last_audio < 180,
                          last_audio is not None),
             "detail": ("最近一次拉流 %d 秒前" % last_audio) if last_audio is not None
                       else "还没拉过流"},
        ]
        return web.json_response({
            "ok": True,
            "device": {"ip": lan.last_remote or "—", "seen": seen,
                       "alive": lan.alive(), "status": lan.dev_status,
                       "online": bool(st.get("online")), "volume": st.get("volume")},
            "nas": {"ip": oc_host_ip(), "port": 8790, "asr_port": 18801},
            "channels": channels,
            "events": [{"t": int(ev["t"]), "dir": ev["dir"],
                        "kind": ev["kind"], "text": ev["text"]}
                       for ev in lan.recent(24)],
        })

    async def api_state(_request):
        st = await speaker.get_state(ttl=3.0)
        p = player.status()
        # 设备「离线」有两种完全不同的原因，界面必须分开显示：
        #   ① 登录态失效（passToken 过期）→ 我们根本发不出指令，扫码就能好
        #   ② 音箱真的断网/断电        → 只能等设备恢复
        # 只看 online=false 会把 ① 误报成 ②，让人去查音箱电源。
        acc = auth.status()
        # 注意：status() 的 needs_login 只看「本地还有没有 token 文件」，
        # 失效的旧 token 也会让它报 False。真正判据是 last_auth_error
        # （passToken 失效 / 续期被拒时会被写入）。
        auth_err = (getattr(auth, "last_auth_error", "") or acc.get("auth_error") or "").strip()
        # A rejected refresh credential does not make an already valid
        # serviceToken unusable.  Only report a login failure when the account
        # status itself says it is not usable; expose refresh readiness apart.
        logged_in = bool(acc.get("logged_in"))
        if logged_in and ("passToken" in auth_err or "续期凭据" in auth_err):
            auth_err = ""
        return web.json_response({
            "ok": True,
            "auth": {"needs_login": bool(acc.get("needs_login") or auth_err),
                     "error": auth_err,
                     "refresh_needs_login": bool(acc.get("refresh_needs_login"))},
            # 局域网直连通道：alive=设备在轮询，seen=最近一次取指令距今几秒，
            # status=设备自报的播放状态。米家登录失效时靠它判断通道是否通。
            "lan": {"alive": speaker.lan.alive(),
                    "seen": (int(time.time() - speaker.lan.last_poll)
                             if speaker.lan.last_poll else -1),
                    "status": speaker.lan.dev_status},
            "device": {
                "name": cfg.device.get("name", "小爱音箱"),
                "id": cfg.device.get("device_id", ""),
                "hardware": cfg.device.get("hardware", ""),
                "online": st.get("online", False),
                "status": st.get("status", -1),
                "volume": st.get("volume"),
            },
            "player": p,
            "speak": _speak_view(),
            "library": {
                "count": len(library.tracks),
                "roots": library.roots,
                "roots_info": library.roots_info(),
                "genre_covered": sum(1 for t in library.tracks if t.genre),
                "genres": [{"name": k, "count": v}
                           for k, v in library.genres()[:12]],
                "scanned_at": library.loaded_at,
            },
            "account": {
                "logged_in": auth.has_service_token,
                "user_id": auth.user_id,
            },
            "openclaw": {
                "configured": agent.configured,
                "enabled": agent.enabled,
                "online": agent.online,
                "base_url": agent.base_raw,
                "last_ms": agent.last_ms,
            },
            "engine": {
                "session": cfg.openclaw.get("session_key") or "",
                "poll_sec": cfg.listen.get("poll_sec", 0.5),
                "public_base": speaker.public_base,
                "uptime": int(time.time() - STARTED_AT),
                "mode": player.mode,
            },
            "router": router.stats,
            "stats": history.stats(),
        })

    async def api_status(request):
        # 设备端收尾会查这个决定要不要把歌接回来，必须按 dev 查自己的状态，
        # 否则唤醒 A 时看到的是 B 的播放状态，接回/不接回全乱。
        dev = (request.query.get("dev") or "").strip()
        prev_cur = getattr(bridge, "_cur", None)
        prev_did = getattr(bridge, "_cur_did", "")
        c = getattr(bridge, "_ctxs", {}).get(dev) if dev else None
        if c:
            bridge._cur, bridge._cur_did = c, dev
        try:
            return web.json_response(bridge.player.status())
        finally:
            bridge._cur, bridge._cur_did = prev_cur, prev_did

    async def api_queue(_request):
        return web.json_response({"ok": True, "queue": player.queue_list(),
                                  "cursor": player.cursor,
                                  "mode": player.mode})

    async def api_history(request):
        limit = int(request.query.get("limit", 40))
        return web.json_response({"ok": True,
                                  "items": history.list(limit=limit)})

    async def api_memory(request):
        """记忆面板：看它到底记住了什么、会喂给模型什么"""
        m = getattr(bridge, "memory", None)
        if not m:
            return web.json_response({"ok": False, "error": "记忆未启用"})
        try:
            recent = [{"name": n, "artist": a, "action": act}
                      for n, a, act in m.recent_plays(12)]
            turns = [{"query": q, "reply": r} for q, r in m.recent_turns(5)]
            liked = [{"artist": k, "score": round(v, 1)}
                     for k, v, _ in m._decayed("artist", 1, 8)]
            disliked = [{"artist": k, "score": round(v, 1), "hits": h}
                        for k, v, h in m._decayed("artist", -1, 5)]
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)[:120]})
        return web.json_response({"ok": True, "stats": m.stats(),
                                  "context": m.context(), "recent": recent,
                                  "turns": turns, "liked": liked,
                                  "disliked": disliked})

    async def api_config(_request):
        """只暴露安全的展示字段，token/密码一律不出网关"""
        c = json.loads(json.dumps(cfg.raw))
        mi = dict(c.get("mi") or {})
        mi["has_password"] = bool(mi.get("password"))
        mi.pop("password", None)
        oc = dict(c.get("openclaw") or {})
        oc["has_token"] = bool(oc.get("token"))
        oc.pop("token", None)
        c["mi"], c["openclaw"] = mi, oc
        return web.json_response({"ok": True, "config": c})

    async def index(request):
        path = os.path.join(web_dir, "index.html")
        if not os.path.isfile(path):
            return web.Response(text="WebUI 未安装", content_type="text/plain")
        return _serve_static(request, path)

    async def api_backend_models(_request):
        """后端真实模型清单（openclaw.json 的 models.providers）

        网关只认 openclaw / openclaw/<agent>；真正换模型是改
        agents.defaults.model.primary，这里列出可选值。
        """
        try:
            with open(OC_CONFIG, encoding="utf-8") as f:
                d = json.load(f)
        except Exception as e:
            return web.json_response({"ok": False, "error": "读不到 openclaw.json：%s" % e})

        providers = ((d.get("models") or {}).get("providers") or {})
        options = []
        for pname, pv in providers.items():
            for m in (pv.get("models") or []):
                mid = str(m.get("id") or "").strip()
                if not mid:
                    continue
                options.append({"value": "%s/%s" % (pname, mid),
                                "provider": pname, "model": mid,
                                "label": "%s · %s" % (pname, mid)})

        m0 = ((d.get("agents") or {}).get("defaults") or {}).get("model")
        if isinstance(m0, dict):
            m0 = m0.get("primary") or ""
        return web.json_response({"ok": True, "current": m0 or "",
                                  "options": options, "path": OC_CONFIG})

    @_need_json
    async def api_backend_model_set(body):
        want = str(body.get("model") or "").strip()
        if not want:
            return {"ok": False, "error": "缺少 model"}
        try:
            with open(OC_CONFIG, encoding="utf-8") as f:
                d = json.load(f)
        except Exception as e:
            return {"ok": False, "error": "读不到 openclaw.json：%s" % e}

        providers = ((d.get("models") or {}).get("providers") or {})
        allowed = {"%s/%s" % (p, m.get("id")) for p, v in providers.items()
                   for m in (v.get("models") or [])}
        # 配置里的大小写不一定和 provider key 一致（如 agent2api vs Agent2API）
        by_lower = {k.lower(): k for k in allowed}
        want = by_lower.get(want.lower(), want)
        if want not in allowed:
            return {"ok": False, "error": "不认识的模型：%s" % want}

        node = d.setdefault("agents", {}).setdefault("defaults", {})
        cur = node.get("model")
        if isinstance(cur, dict):
            cur["primary"] = want
        else:
            node["model"] = {"primary": want}

        try:
            st = os.stat(OC_CONFIG)
            with open(OC_CONFIG, encoding="utf-8") as f:
                src = f.read()
            # 备份放到自己的 conf 里（openclaw 的目录别塞杂物）
            bak_dir = "/app/conf"
            if not os.path.isdir(bak_dir):
                bak_dir = os.path.dirname(OC_CONFIG)
            try:
                with open(os.path.join(bak_dir, "openclaw.json.bak-model-"
                                       + time.strftime("%Y%m%d-%H%M%S")),
                          "w", encoding="utf-8") as f:
                    f.write(src)
            except Exception:
                pass
            # 原地写（保留 inode，网关 watch 才会触发热加载）
            with open(OC_CONFIG, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=2)
            try:
                os.chown(OC_CONFIG, st.st_uid, st.st_gid)
            except Exception:
                pass
        except OSError as e:
            if getattr(e, "errno", None) == 30:
                return {"ok": False,
                        "error": "写入失败：%s 是只读挂载，无法切换" % OC_CONFIG}
            return {"ok": False, "error": "写入失败：%s" % e}
        except Exception as e:
            return {"ok": False, "error": "写入失败：%s" % e}

        log.info("后端模型切换为 %s", want)
        return {"ok": True, "model": want, "note": "网关会自动热加载，几秒内生效"}

    app.router.add_post("/api/auth/login", security.api_login)
    app.router.add_get("/media/{name}", media)
    app.router.add_get("/audio/{name}", audio)
    app.router.add_get("/m/{name}", short_audio)
    app.router.add_get("/on/{name}", online_audio)
    app.router.add_get("/api/music/{what}", api_music_lib)
    app.router.add_get("/api/online/me", api_online_me)
    app.router.add_get("/api/online/providers", api_online_providers)
    app.router.add_post("/api/online/search", api_online_search)
    app.router.add_post("/api/online/play", api_online_play)
    app.router.add_post("/api/online/play_batch", api_online_play_batch)
    app.router.add_post("/api/online/playlists", api_online_playlists)
    app.router.add_post("/api/online/playlist", api_online_playlist)
    app.router.add_post("/api/online/daily", api_online_daily)
    app.router.add_get("/api/fn/audio", api_fn_audio)
    app.router.add_get("/health", lambda r: web.json_response(
        {"ok": True, "uptime": int(time.time() - STARTED_AT)}))
    app.router.add_get("/api/device/cmd", api_device_cmd)
    app.router.add_get("/api/link", api_link)
    app.router.add_post("/api/say", api_say)
    app.router.add_post("/api/speech/in", api_speech_in)
    app.router.add_post("/api/play_local", api_play_local)
    app.router.add_post("/api/play_id", api_play_id)
    app.router.add_post("/api/next", api_next)
    app.router.add_post("/api/prev", api_prev)
    app.router.add_post("/api/stop", api_stop)
    app.router.add_post("/api/pause", api_pause)
    app.router.add_post("/api/resume", api_resume)
    app.router.add_post("/api/seek", api_seek)
    app.router.add_post("/api/jump", api_jump)
    app.router.add_post("/api/mode", api_mode)
    app.router.add_post("/api/volume", api_volume)
    app.router.add_get("/api/speak", api_speak_get)
    app.router.add_post("/api/speak", api_speak_save)
    app.router.add_post("/api/search", api_search)
    app.router.add_post("/api/library/rescan", api_rescan)
    app.router.add_get("/api/library/roots", api_roots)
    app.router.add_post("/api/library/roots", api_roots_add)
    app.router.add_post("/api/library/roots/remove", api_roots_del)
    app.router.add_get("/api/mi", api_mi)
    app.router.add_post("/api/mi/qr", api_mi_qr)
    app.router.add_get("/api/mi/qr", api_mi_qr_poll)
    app.router.add_post("/api/mi/refresh", api_mi_refresh)
    app.router.add_post("/api/mi/health", api_mi_health)
    app.router.add_post("/api/mi/password", api_mi_password)
    app.router.add_post("/api/mi/devices", api_mi_devices)
    app.router.add_post("/api/mi/device", api_mi_device)
    app.router.add_get("/api/commands", api_commands)
    app.router.add_get("/api/wake", api_wake)
    app.router.add_post("/api/wake", api_wake_save)
    app.router.add_post("/api/wake/test", api_wake_test)
    app.router.add_post("/api/simulate", api_simulate)
    app.router.add_post("/api/commands", api_command_save)
    app.router.add_post("/api/commands/delete", api_command_del)
    app.router.add_post("/api/route/test", api_route_test)
    app.router.add_post("/api/command/run", api_command_run)
    app.router.add_get("/api/command/run", api_command_run)
    app.router.add_get("/api/shortcuts", api_shortcuts)
    app.router.add_get("/api/router", api_router)
    app.router.add_post("/api/router", api_router_config)
    app.router.add_get("/api/openclaw", api_openclaw)
    app.router.add_post("/api/openclaw/test", api_openclaw_test)
    app.router.add_post("/api/openclaw/config", api_openclaw_config)
    app.router.add_get("/api/openclaw/discover", api_openclaw_discover)
    app.on_startup.append(autodiscover_openclaw)
    app.router.add_get("/api/openclaw/models", api_openclaw_models)
    app.router.add_get("/api/openclaw/backend-models", api_backend_models)
    app.router.add_post("/api/openclaw/backend-model", api_backend_model_set)
    app.router.add_get("/api/openclaw/sessions", api_openclaw_sessions)
    app.router.add_get("/api/tags", api_tags)
    app.router.add_post("/api/tags/build", api_tags_build)
    app.router.add_get("/api/tags/one", api_tags_one)
    app.router.add_get("/api/donate", api_donate)
    app.router.add_get("/api/donate/qr", api_donate_qr)
    app.router.add_get("/api/llm", api_llm_get)
    app.router.add_post("/api/llm/config", api_llm_save)
    app.router.add_post("/api/llm/test", api_llm_test)
    app.router.add_get("/api/llm/chat", api_llm_chat)
    app.router.add_post("/api/llm/chat/clear", api_llm_chat_clear)
    app.router.add_get("/api/session", api_session_get)
    app.router.add_post("/api/session", api_session)
    app.router.add_post("/api/player/aux", api_player_aux)
    app.router.add_get("/api/mcp", api_mcp)
    app.router.add_get("/api/state", api_state)
    app.router.add_get("/api/status", api_status)

    async def api_devices_online(_request):
        """每台设备是否在线（能不能问出播放状态）。

        页面用它做「自动跟随」：某台被拔电后，前端不该继续把请求发过去，
        否则看着有状态（缓存）、操作全落空（2026-11-22 18:45 实测：
        拔掉 LX01 后页面仍停在 LX01，L06A 放的歌看不见也控制不了）。
        """
        items = list((getattr(bridge, "_ctxs", {}) or {}).items())

        async def _one(did, c):
            sp = c.get("speaker")
            ok = False
            if sp is not None:
                try:
                    st = await asyncio.wait_for(sp.is_playing(), timeout=2.0)
                    ok = st is not None
                except Exception:
                    ok = False
            return {"device_id": did, "name": c.get("name") or did,
                    "hardware": c.get("hardware") or "", "online": ok}

        res = await asyncio.gather(*[_one(d, c) for d, c in items],
                                   return_exceptions=True)
        out = [r for r in res if isinstance(r, dict)]
        return web.json_response({"ok": True, "devices": out})

    app.router.add_get("/api/devices/online", api_devices_online)
    app.router.add_get("/api/queue", api_queue)
    app.router.add_get("/api/history", api_history)
    app.router.add_get("/api/memory", api_memory)
    app.router.add_get("/api/artists", api_artists)
    app.router.add_get("/api/config", api_config)
    # ---------- 米家设备（控制台自己的 xiaomiio 通道，不经过任何外部服务） ----------
    # 总开关默认关：关着就不建实例、不 import 模块，接口一律回「未启用」。
    # 打开后第一次用到再建，用户不必为此重启控制台。
    if cfg.mijia_on:
        if getattr(bridge, "_mijia", None) is None:
            from .mijia import Mijia
            bridge._mijia = Mijia(auth, cfg)
        mijia = bridge._mijia
    else:
        mijia = None

    def _mj_off(err="米家设备未启用"):
        return {"ok": False, "enabled": False, "error": err}

    async def _mi_dev_spec(did):
        """did → (设备, 规格)。规格带 siid/piid，面板与接口都靠它定位"""
        if mijia is None:
            return None, None, _mj_off()
        devs = await mijia.devices()
        if not devs.get("ok"):
            return None, None, devs
        dev = next((d for d in devs["items"]
                    if str(d.get("did")) == str(did)), None)
        if dev is None:
            return None, None, {"ok": False, "error": "没有这个 did 的设备"}
        sp = await mijia.spec(str(dev.get("model") or ""))
        if not sp.get("ok"):
            return dev, None, sp
        return dev, sp, None

    async def api_mijia_state(_request):
        """开关状态 + 设备概况。关着也回 enabled=False，页面据此渲染「未启用」"""
        if mijia is None:
            return web.json_response({"ok": False, "enabled": False,
                                      "has_token": False, "count": 0,
                                      "error": "米家设备未启用"})
        devs = await mijia.devices()
        return web.json_response({
            "ok": bool(devs.get("ok")),
            "enabled": True,
            "has_token": mijia._has_token(),
            "count": len(devs.get("items") or []),
            "error": devs.get("error") or "",
        })

    async def api_mijia_devices(_request):
        if mijia is None:
            return web.json_response(_mj_off())
        r = await mijia.devices()
        return web.json_response({"ok": bool(r.get("ok")),
                                  "items": r.get("items") or [],
                                  "error": r.get("error") or ""})

    async def api_mijia_props(request):
        """一台设备的属性定义 + 当前值，一条请求供面板渲染卡片"""
        did = (request.query.get("did") or "").strip()
        if not did:
            return web.json_response({"ok": False, "error": "缺少 did"}, status=400)
        dev, sp, err = await _mi_dev_spec(did)
        if err:
            return web.json_response(err)
        props = sp.get("properties") or []
        rv = await mijia.read(did, props)
        vals = (rv.get("values") or {}) if rv.get("ok") else {}
        out = []
        for p in props[:24]:
            out.append({"prop": p["name"], "as": p.get("en") or "",
                        "type": p.get("type"),
                        "rw": p.get("rw") or "",
                        "now": vals.get(p["name"]),
                        "options": [{"value": o["value"], "zh": o["zh"]}
                                    for o in (p.get("options") or [])[:10]]})
        return web.json_response({"ok": True, "values": vals, "properties": out,
                                  "actions": [{"name": x["name"]}
                                              for x in (sp.get("actions") or [])[:8]],
                                  "error": rv.get("error") or ""})

    @_need_json
    async def api_mijia_set(body):
        """按属性名写值：面板只传 prop，siid/piid 在这里查"""
        did = str(body.get("did") or "").strip()
        prop = str(body.get("prop") or "").strip()
        if not did or not prop:
            return {"ok": False, "error": "缺少 did 或 prop"}
        dev, sp, err = await _mi_dev_spec(did)
        if err:
            return err
        p = mijia.pick_prop(sp.get("properties") or [], prop)
        if p is None:
            return {"ok": False, "error": "这台设备没有属性「%s」" % prop}
        if "w" not in str(p.get("rw") or ""):
            return {"ok": False, "error": "「%s」是只读的" % p["name"]}
        try:
            val = mijia.coerce(p, body.get("value"))
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        r = await mijia.write(did, p["siid"], p["piid"], val)
        return {"ok": bool(r.get("ok")), "value": val,
                "error": r.get("error") or ""}

    @_need_json
    async def api_mijia_action(body):
        did = str(body.get("did") or "").strip()
        act = str(body.get("action") or "").strip()
        if not did or not act:
            return {"ok": False, "error": "缺少 did 或 action"}
        dev, sp, err = await _mi_dev_spec(did)
        if err:
            return err
        a = mijia.pick_action(sp.get("actions") or [], act)
        if a is None:
            return {"ok": False, "error": "这台设备没有动作「%s」" % act}
        r = await mijia.do(did, a["siid"], a["aiid"])
        return {"ok": bool(r.get("ok")), "error": r.get("error") or ""}

    @_need_json
    async def api_mijia_enable(body):
        """米家总开关（默认关）：关掉后 mi_* 四条工具不再下发给模型，
        实例与设备/规格缓存一并丢掉；打开则就地建实例，不用重启。"""
        nonlocal mijia
        on = body.get("enabled")
        on = (not cfg.mijia_on) if on is None else bool(on)
        cfg.set("mijia", "enabled", value=on)
        cfg.save()
        if not on:
            bridge._mijia = None
            mijia = None
        elif mijia is None:
            from .mijia import Mijia
            mijia = bridge._mijia = Mijia(auth, cfg)
        log.info("米家开关 → %s", "开" if on else "关")
        return {"ok": True, "enabled": bool(on)}

    # ---------- 场景：一句话触发一组设备动作 ----------
    # 页面只负责「看 / 删 / 试跑」，写规则走模型（说一句话让它建）。
    # 这里仍做一遍校验：页面手填的规则同样要落到真设备真属性上。
    scenes = getattr(bridge, "scenes", None)
    if scenes is None:
        from .scenes import Scenes
        scenes = Scenes(cfg)
        bridge.scenes = scenes

    async def api_scenes(_request):
        items = scenes.all()
        out = []
        for it in items:
            do = []
            for x in it.get("actions") or []:
                if x.get("action"):
                    do.append("%s · %s" % (x.get("dev"), x.get("action")))
                else:
                    do.append("%s · %s = %s" % (x.get("dev"), x.get("prop"),
                                               x.get("value")))
            out.append({"id": it.get("id"), "phrase": it.get("phrase"),
                        "do": do,
                        # 原始动作也回给页面：手写编辑要按它回填表单，
                        # 只给一句「卧室灯 · on = True」是拼不回下拉框的。
                        "actions": it.get("actions") or [],
                        "say": it.get("say") or "",
                        "runs": int(it.get("runs") or 0),
                        "last": int(it.get("last") or 0),
                        "last_ok": bool(it.get("last_ok", True))})
        return web.json_response({"ok": True, "count": len(out), "items": out})

    @_need_json
    async def api_scenes_add(body):
        """手填一条场景（面板备用入口，正常由模型调 scene_add 建）"""
        from .llmtools import _scene_check
        phrase = str(body.get("phrase") or "").strip()
        if not phrase:
            return {"ok": False, "error": "缺少 phrase"}
        chk = await _scene_check(body.get("actions"), bridge)
        if not chk.get("ok"):
            return chk
        r = scenes.add(phrase, chk["actions"], body.get("say") or "")
        if not r.get("ok"):
            return r
        return {"ok": True, "scene": r["scene"], "replaced": r.get("replaced")}

    @_need_json
    async def api_scenes_del(body):
        r = scenes.remove(str(body.get("phrase") or body.get("id") or ""))
        return {"ok": bool(r.get("ok")), "error": r.get("error") or "",
                "removed": r.get("removed") or {}}

    @_need_json
    async def api_scenes_run(body):
        """页面上试跑一条。默认不播报：人在看页面，不需要音箱开口。"""
        if mijia is None:
            return _mj_off("米家设备未启用，场景跑不了")
        it = scenes.get(str(body.get("phrase") or body.get("id") or ""))
        if not it:
            return {"ok": False, "error": "没有这条场景"}
        speak = bool(body.get("speak"))
        runner = getattr(bridge, "_run_scene", None)
        if runner is not None:
            r = await runner(it, it.get("phrase") or "", speak=speak)
        else:
            r = await scenes.run(it, mijia)
        return {"ok": bool(r.get("ok")), "done": r.get("done") or [],
                "failed": r.get("failed") or [], "say": r.get("say") or ""}

    # ---------- 最近播放 ----------
    async def api_playlog(request):
        """播放清单。列表要能直接点播，所以在线曲也带 sid / provider。"""
        pl = getattr(bridge, "playlog", None)
        if pl is None:
            return web.json_response({"ok": True, "count": 0, "items": []})
        try:
            limit = max(1, min(int(request.query.get("limit") or 50), 200))
        except (TypeError, ValueError):
            limit = 50
        items = pl.items(limit)
        for it in items:
            it["when"] = playlog_mod.when_text(it.get("ts"))
        return web.json_response({"ok": True, "count": len(items), "items": items})

    @_need_json
    async def api_playlog_play(body):
        pl = getattr(bridge, "playlog", None)
        tid = str(body.get("tid") or "").strip()
        if pl is None or not tid:
            return {"ok": False, "error": "缺 tid"}
        rec = pl.get(tid)
        if not rec:
            return {"ok": False, "error": "这条记录不在了"}
        r = await bridge.player.play_logged(rec)
        return {"ok": bool(r.get("ok")), "error": r.get("error") or "",
                "now": r.get("now") or ""}

    @_need_json
    async def api_playlog_del(body):
        pl = getattr(bridge, "playlog", None)
        if pl is None:
            return {"ok": False, "error": "播放清单未初始化"}
        n = pl.forget(str(body.get("tid") or ""))
        return {"ok": True, "removed": n}

    @_need_json
    async def api_playlog_clear(_body):
        pl = getattr(bridge, "playlog", None)
        if pl is None:
            return {"ok": False, "error": "播放清单未初始化"}
        return {"ok": True, "cleared": pl.clear()}

    # ---------- 听歌统计 ----------
    async def api_stats(request):
        """听歌数据统计：每次起播一条事件，按天聚合

        days=0 表示全部；只认 0/7/30/90/365 这几个档，其他值一律按 30。
        前端只在打开统计页时拉一次，不做轮询 —— 事件是本地 JSONL，
        聚合一次几千行的开销可以忽略。
        """
        try:
            days = int(request.query.get("days") or 30)
        except (TypeError, ValueError):
            days = 30
        if days not in (0, 7, 30, 90, 365):
            days = 30
        st = getattr(bridge, "stats", None)
        if st is None:
            return web.json_response({"ok": False, "error": "统计模块未加载"})
        try:
            return web.json_response(st.summary(days=days))
        except Exception as e:                   # noqa: BLE001
            log.exception("听歌统计聚合失败")
            return web.json_response({"ok": False, "error": str(e)[:120]})

    # ---------- 定时 ----------
    async def api_schedules(_request):
        tb = getattr(bridge, "schedules", None)
        if tb is None:
            return web.json_response({"ok": True, "count": 0, "items": []})
        items = tb.briefs()
        return web.json_response({"ok": True, "count": len(items), "items": items})

    @_need_json
    async def api_schedules_add(body):
        tb = getattr(bridge, "schedules", None)
        if tb is None:
            return {"ok": False, "error": "定时表未初始化"}
        r = tb.add(body.get("kind") or "daily",
                   body.get("at") or "",
                   body.get("action") or {},
                   body.get("say") or "",
                   body.get("date") or "",
                   body.get("minutes") or 0)
        return r

    @_need_json
    async def api_schedules_del(body):
        tb = getattr(bridge, "schedules", None)
        if tb is None:
            return {"ok": False, "error": "定时表未初始化"}
        return tb.remove(body.get("id") or body.get("key") or "")

    @_need_json
    async def api_schedules_toggle(body):
        tb = getattr(bridge, "schedules", None)
        if tb is None:
            return {"ok": False, "error": "定时表未初始化"}
        return tb.toggle(body.get("id") or "", body.get("enabled"))

    @_need_json
    async def api_schedules_run(body):
        """立即试跑一条（不改它的时间，只看动作能不能成）"""
        tb = getattr(bridge, "schedules", None)
        if tb is None:
            return {"ok": False, "error": "定时表未初始化"}
        job = tb.get(body.get("id") or "")
        if not job:
            return {"ok": False, "error": "没有这条定时"}
        sched = getattr(bridge, "scheduler", None)
        if sched is None:
            from .schedule import Scheduler
            sched = Scheduler(bridge)
        r = await sched.run_job(job)
        return {"ok": bool(r.get("ok")), "note": r.get("note") or "",
                "error": "" if r.get("ok") else (r.get("note") or "没跑成")}

    # ---------- 音响组 ----------
    def _group_devices():
        """页面用的设备清单：型号、在线、在播、属于哪些组

        在线状态来自最近一次探测（speaker.is_playing 有 2 秒超时，
        放进这个列表接口会让页面首屏等十几秒），所以这里只报「有没有在播」，
        真正的在线探测仍走 /api/devices/online。
        """
        ctxs = getattr(bridge, "_ctxs", {}) or {}
        gs = getattr(bridge, "groups", None)
        groups = gs.list() if gs is not None else []
        out = []
        for did, c in ctxs.items():
            pl = c.get("player")
            st = pl.status() if pl is not None else {}
            out.append({
                "device_id": did,
                "name": c.get("name") or did,
                "hardware": c.get("hardware") or "",
                "aliases": c.get("aliases") or [],
                "playing": bool(st.get("playing")),
                "now": st.get("now") or "",
                "groups": [g["name"] for g in groups if did in g["members"]],
                "current": did == str(cfg.device.get("device_id") or ""),
            })
        return out

    async def api_groups(_request):
        gs = getattr(bridge, "groups", None)
        if gs is None:
            return web.json_response({"ok": True, "groups": [], "devices": []})
        return web.json_response({"ok": True,
                                  "groups": gs.list(),
                                  "devices": _group_devices(),
                                  "playing": gs.playing()})

    @_need_json
    async def api_groups_save(body):
        gs = getattr(bridge, "groups", None)
        if gs is None:
            return {"ok": False, "error": "音响组未初始化"}
        try:
            g = gs.save(body)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        history.action(f"音响组「{g['name']}」（{len(g['members'])} 台）")
        return {"ok": True, "group": g}

    @_need_json
    async def api_groups_del(body):
        gs = getattr(bridge, "groups", None)
        if gs is None:
            return {"ok": False, "error": "音响组未初始化"}
        ok = gs.delete(body.get("id") or "")
        return {"ok": ok, "error": "" if ok else "这组不存在"}

    @_need_json
    async def api_groups_play(body):
        """组播：按组名、组 id，或临时勾选的设备号列表开播

        query 为空就是「随便放点」（曲库随机），和单台播放同一口径。
        """
        gs = getattr(bridge, "groups", None)
        if gs is None:
            return {"ok": False, "error": "音响组未初始化"}
        target = (body.get("id") or body.get("name") or body.get("members") or "")
        if not target:
            return {"ok": False, "error": "没说放哪一组"}
        if isinstance(target, str) and not (gs.get(target) or gs.resolve(target)):
            return {"ok": False, "error": f"没有叫「{target}」的组"}
        mode = str(body.get("mode") or "shuffle")
        tracks, err = await gs.pick(body.get("query") or "", mode,
                                    int(body.get("limit") or 20))
        if not tracks:
            return {"ok": False, "error": err or "没有可播放的曲目"}
        r = await gs.play(target, tracks, mode, "页面组播")
        history.action(f"组播 → {r.get('group') or target}",
                       detail=r.get("now") or "")
        return r

    @_need_json
    async def api_groups_control(body):
        """组内广播控制：暂停 / 继续 / 下一首 / 上一首 / 停止 / 音量"""
        gs = getattr(bridge, "groups", None)
        if gs is None:
            return {"ok": False, "error": "音响组未初始化"}
        act = str(body.get("action") or "").strip()
        if act == "volume":
            gid = body.get("id") or ""
            g = gs.get(gid) if gid else gs.resolve(body.get("name") or "")
            if not g:
                return {"ok": False, "error": "这组不存在"}
            try:
                v = int(body.get("value"))
            except (TypeError, ValueError):
                return {"ok": False, "error": "没说音量调到多少"}
            return await gs.volume(g["id"], v)
        table = {"pause": gs.pause, "resume": gs.resume,
                 "next": gs.next, "prev": gs.prev, "stop": gs.stop}
        fn = table.get(act)
        if fn is None:
            return {"ok": False, "error": f"不认识的动作：{act}"}
        r = await fn()
        if r.get("ok"):
            history.action(f"组播控制 · {act}")
        return r

    @_need_json
    async def api_groups_sync(body):
        """对齐实况：播放头、每台偏移、延迟样本、闸门统计

        页面每几秒拉一次，看见「偏移 +23ms」才知道到底有没有对上。
        """
        gs = getattr(bridge, "groups", None)
        if gs is None:
            return {"ok": False, "error": "音响组未初始化"}
        return {"ok": True, "playing": bool(gs.active), "sync": gs.sync_report(),
                "cfg": {"pre_roll_sec": gs.sync.pre_roll,
                        "poll_sec": gs.sync.poll_sec,
                        "fix_ms": gs.sync.bad_ms,
                        "assume_lat_ms": int(gs.sync.assume_lat_ms),
                        "correct": gs.sync.correct}}

    @_need_json
    async def api_groups_realign(body):
        """整组重新对齐：按当前播放头重来一遍（用户听出回声时点这个）"""
        gs = getattr(bridge, "groups", None)
        if gs is None:
            return {"ok": False, "error": "音响组未初始化"}
        r = await gs.realign()
        if r.get("ok"):
            history.action("组播 · 重新对齐")
        return r

    @_need_json
    async def api_groups_join(body):
        """把一台设备中途加进正在播的组"""
        gs = getattr(bridge, "groups", None)
        if gs is None:
            return {"ok": False, "error": "音响组未初始化"}
        did = str(body.get("device_id") or "").strip()
        if not did:
            return {"ok": False, "error": "没说加哪一台"}
        return await gs.join(did)

    app.router.add_get("/api/groups", api_groups)
    app.router.add_post("/api/groups/save", api_groups_save)
    app.router.add_post("/api/groups/del", api_groups_del)
    app.router.add_post("/api/groups/play", api_groups_play)
    app.router.add_post("/api/groups/control", api_groups_control)
    app.router.add_post("/api/groups/sync", api_groups_sync)
    app.router.add_get("/api/groups/sync", api_groups_sync)
    app.router.add_post("/api/groups/realign", api_groups_realign)
    app.router.add_post("/api/groups/join", api_groups_join)

    app.router.add_get("/api/mijia/state", api_mijia_state)
    app.router.add_get("/api/mijia/devices", api_mijia_devices)
    app.router.add_get("/api/mijia/props", api_mijia_props)
    app.router.add_post("/api/mijia/set", api_mijia_set)
    app.router.add_post("/api/mijia/action", api_mijia_action)
    app.router.add_post("/api/mijia/enable", api_mijia_enable)
    app.router.add_get("/api/scenes", api_scenes)
    app.router.add_post("/api/scenes/add", api_scenes_add)
    app.router.add_post("/api/scenes/del", api_scenes_del)
    app.router.add_post("/api/scenes/run", api_scenes_run)
    app.router.add_get("/api/playlog", api_playlog)
    app.router.add_get("/api/stats", api_stats)
    app.router.add_post("/api/playlog/play", api_playlog_play)
    app.router.add_post("/api/playlog/del", api_playlog_del)
    app.router.add_post("/api/playlog/clear", api_playlog_clear)
    app.router.add_get("/api/schedules", api_schedules)
    app.router.add_post("/api/schedules/add", api_schedules_add)
    app.router.add_post("/api/schedules/del", api_schedules_del)
    app.router.add_post("/api/schedules/toggle", api_schedules_toggle)
    app.router.add_post("/api/schedules/run", api_schedules_run)

    app.router.add_get("/", index)

    # /ui/ 下走自定义静态：gzip + 长缓存；目录请求回 index.html，
    # 不再因为 show_index=False 直接甩 403（原来 /ui/ 和 /ui 都是 403）。
    async def _ui_static(request):
        tail = request.match_info.get("tail") or ""
        rel = tail.lstrip("/")
        rel = os.path.normpath(rel) if rel else "index.html"
        if rel.startswith("..") or os.path.isabs(rel):
            raise web.HTTPNotFound()
        return _serve_static(request, os.path.join(web_dir, rel), versioned=True)

    async def _ui_root(_request):
        raise web.HTTPFound("/ui/index.html")

    app.router.add_get("/ui", _ui_root)
    app.router.add_get("/ui/{tail:.*}", _ui_static)

    # 根下的静态兜底：从 "/" 打开页面时，index.html 用的是相对路径
    # （app.js、style.css、qrcode.min.js、images/…），而静态目录只挂在
    # /ui/ 上，这些请求会 404，页面只剩 HTML 骨架、一篇空白。
    # 2026-11-29 实测：装完统计页后 8790 根地址的 app.js 返回 404。
    # 这里只补根下的这几个入口，不动 /ui/ 那条（安装包里的 hub 用的是
    # 另一份 UI 目录，走自己的路径解析）。
    def _one_file(path):
        async def _h(request):
            return _serve_static(request, path)
        return _h

    for _n in ("app.js", "style.css", "qrcode.min.js", "mijia.html"):
        _p = os.path.join(web_dir, _n)
        if os.path.isfile(_p):
            app.router.add_get("/" + _n, _one_file(_p))
    _img = os.path.join(web_dir, "images")
    if os.path.isdir(_img):
        async def _img_static(request):
            rel = (request.match_info.get("tail") or "").lstrip("/")
            rel = os.path.normpath(rel) if rel else "index.html"
            if rel.startswith("..") or os.path.isabs(rel):
                raise web.HTTPNotFound()
            return _serve_static(request, os.path.join(_img, rel))
        app.router.add_get("/images/{tail:.*}", _img_static)
    log.info("WebUI 挂载于 / （目录 %s）", web_dir)
