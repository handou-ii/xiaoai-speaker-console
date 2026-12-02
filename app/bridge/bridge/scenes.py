"""场景：一句话触发一组米家设备动作

和「米家 App 里的自动化」不是一回事，这里做的是**手动场景**：
用户说一句固定的口令（「我起床了」），控制台按预设顺序把几条动作依次下发。

为什么不在执行时让模型去理解：
  * 模型一轮要 5~10 秒，而单条 miot_set_props 多数 0.2 秒就回（见 mijia.write 的注释）；
    预存好动作就等于把这段等待整段砍掉。
  * 同一句话每次动作必须完全一致，不能让模型今天多开一盏、明天漏关一盏。
所以模型只负责「把用户的话翻成这张表」（见 llmtools 的 scene_add），
执行永远走这里，不经过模型。

存 conf/scenes.json。写文件走「临时文件 + 原子替换」，断电最多丢最后一次编辑。
"""
import asyncio
import json
import logging
import os
import re
import tempfile
import threading
import time

log = logging.getLogger("scenes")

DEFAULT_PATH = "./conf/scenes.json"
MAX_SCENES = 60
MAX_ACTIONS = 12
MIN_PHRASE = 2          # 短语太短（「开灯」）会误伤日常对话，宁可不认

_PUNCT = re.compile(r"[\s\u3000，。！？、,.!?~～…：:；;“”\"'（）()]+")


def norm(s):
    """比对用的归一化：去空白与标点，统一小写"""
    return _PUNCT.sub("", str(s or "").strip().lower())


class Scenes:
    def __init__(self, cfg):
        s = (cfg.get("scenes") or {}) if cfg else {}
        try:
            self.path = cfg.abspath(str(s.get("file") or DEFAULT_PATH)) if cfg else DEFAULT_PATH
        except Exception:                            # noqa: BLE001
            self.path = DEFAULT_PATH
        self._lock = threading.Lock()
        self._items = self._load()

    # ---------- 落盘 ----------
    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                d = d.get("items")
            if isinstance(d, list):
                return [x for x in d
                        if isinstance(x, dict) and x.get("phrase")
                        and isinstance(x.get("actions"), list)]
        except FileNotFoundError:
            return []
        except Exception as e:                       # noqa: BLE001
            log.warning("场景表读取失败（%s），这次从空开始", e)
        return []

    def _save(self):
        d = os.path.dirname(self.path) or "."
        try:
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".scenes.", dir=d)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._items, f, ensure_ascii=False, indent=1)
                f.write("\n")
            os.replace(tmp, self.path)
        except Exception as e:                       # noqa: BLE001
            log.warning("场景表写入失败：%s", e)

    # ---------- 查询 ----------
    def all(self):
        with self._lock:
            return [dict(x) for x in self._items]

    def count(self):
        with self._lock:
            return len(self._items)

    def get(self, key):
        """按短语或 id 找一条"""
        k = norm(key)
        raw = str(key or "").strip()
        with self._lock:
            for it in self._items:
                if it.get("id") == raw or norm(it.get("phrase")) == k:
                    return dict(it)
        return None

    def match(self, text):
        """语音原话 → 命中的场景；取最长短语，避免「起床」抢「我起床了」

        两字短语只认整句相等：场景匹配排在最前面（在唤醒词和路由之前），
        否则一条叫「开灯」的场景会把「把卧室开灯」「开灯了吗」全劫走，
        正常指令再也走不到。三字以上才允许出现在句子里。
        """
        t = norm(text)
        if not t:
            return None
        best, best_len = None, 0
        with self._lock:
            items = list(self._items)
        for it in items:
            p = norm(it.get("phrase"))
            if not p or len(p) < MIN_PHRASE:
                continue
            if not (t == p or (len(p) >= 3 and p in t)):
                continue
            if len(p) > best_len:
                best, best_len = it, len(p)
        return dict(best) if best else None

    # ---------- 编辑 ----------
    def add(self, phrase, actions, say="", replace=True):
        phrase = str(phrase or "").strip()
        if len(norm(phrase)) < MIN_PHRASE:
            return {"ok": False, "error": "短语至少要 %d 个字" % MIN_PHRASE}
        acts = []
        for a in (actions or [])[:MAX_ACTIONS]:
            if not isinstance(a, dict):
                continue
            dev = str(a.get("dev") or a.get("device") or "").strip()
            if not dev:
                continue
            one = {"dev": dev}
            if a.get("action"):
                one["action"] = str(a["action"]).strip()
            else:
                prop = str(a.get("prop") or "").strip()
                if not prop:
                    continue
                one["prop"] = prop
                one["value"] = a.get("value")
            acts.append(one)
        if not acts:
            return {"ok": False, "error": "至少要有一条能执行的动件（设备 + 属性或动作）"}

        with self._lock:
            hit = None
            for it in self._items:
                if norm(it.get("phrase")) == norm(phrase):
                    hit = it
                    break
            if hit is not None:
                if not replace:
                    return {"ok": False, "error": "已经有同名场景「%s」" % hit["phrase"]}
                hit["phrase"] = phrase
                hit["actions"] = acts
                # 覆盖时没给 say 就沿用旧的：模型改一条动作时通常不会把
                # 上次那句自定义播报一起复述一遍，清掉等于悄悄丢了设置。
                hit["say"] = str(say or "").strip() or str(hit.get("say") or "")
                hit["ts"] = int(time.time())
                self._save()
                return {"ok": True, "scene": dict(hit), "replaced": True}
            if len(self._items) >= MAX_SCENES:
                return {"ok": False, "error": "场景最多 %d 条，先删掉不用的" % MAX_SCENES}
            it = {"id": "s%d" % int(time.time() * 1000),
                  "phrase": phrase, "actions": acts,
                  "say": str(say or "").strip(),
                  "ts": int(time.time()), "runs": 0, "last": 0}
            self._items.append(it)
            self._save()
            return {"ok": True, "scene": dict(it), "replaced": False}

    def remove(self, key):
        k = norm(key)
        raw = str(key or "").strip()
        with self._lock:
            for i, it in enumerate(self._items):
                if it.get("id") == raw or norm(it.get("phrase")) == k:
                    gone = self._items.pop(i)
                    self._save()
                    return {"ok": True, "removed": dict(gone)}
        return {"ok": False, "error": "没有这个场景"}

    def clear(self):
        with self._lock:
            n = len(self._items)
            self._items = []
            self._save()
        return n

    def mark_run(self, sc, ok):
        sid = str(sc.get("id") or "")
        with self._lock:
            for it in self._items:
                if it.get("id") == sid:
                    it["runs"] = int(it.get("runs") or 0) + 1
                    it["last"] = int(time.time())
                    it["last_ok"] = bool(ok)
                    self._save()
                    break

    # ---------- 执行 ----------
    async def run(self, sc, mijia, gap=0.15):
        """按顺序执行一条场景，返回逐条结果

        串行而不是并发：同一台设备的多条指令必须有序；不同设备之间即使并发收益
        也有限（单条已经 0.2 秒），串行换来的是「哪条没成」能准确归位。
        """
        acts = list((sc or {}).get("actions") or [])
        done, failed = [], []
        for i, a in enumerate(acts):
            if i:
                await asyncio.sleep(gap)
            ok, text = await self._one(mijia, a)
            (done if ok else failed).append(text)

        say = str((sc or {}).get("say") or "").strip()
        if failed and not done:
            voice = "没办成：%s" % "；".join(failed[:3])
        elif failed:
            voice = (say or ("好的，" + "、".join(done))) + "；" + "；".join(failed[:3])
        else:
            voice = say or ("好的，" + "、".join(done))
        self.mark_run(sc, not failed)
        return {"ok": not failed, "done": done, "failed": failed, "say": voice}

    async def _one(self, mijia, a):
        """执行一条动作，返回 (是否成功, 给人看的一句话)"""
        word = str(a.get("dev") or "").strip()
        try:
            dev, miss = await mijia.find(word)
        except Exception as e:                       # noqa: BLE001
            log.exception("场景执行失败：定位设备 %s", word)
            return False, "%s 查找出错（%s）" % (word, str(e)[:30])
        if dev is None:
            tip = ""
            if isinstance(miss, dict):
                cand = miss.get("candidates") or []
                if cand:
                    names = []
                    for c in cand[:3]:
                        names.append(str(c.get("name") if isinstance(c, dict) else c)[:10])
                    tip = "（是不是 %s）" % "、".join(names)
            return False, "找不到「%s」%s" % (word, tip)

        name = str(dev.get("name") or word)
        did = str(dev.get("did") or "")
        try:
            spec = await mijia.spec(str(dev.get("model") or ""))
        except Exception as e:                       # noqa: BLE001
            log.exception("场景执行失败：取规格 %s", name)
            return False, "%s 读不到能力表（%s）" % (name, str(e)[:30])
        if not spec.get("ok"):
            return False, "%s 读不到能力表" % name
        props = spec.get("properties") or []

        if a.get("action"):
            acts = spec.get("actions") or []
            act = mijia.pick_action(acts, a.get("action")) if acts else None
            if act is None:
                return False, "%s 没有「%s」这个动作" % (name, a.get("action"))
            r = await mijia.do(did, act["siid"], act["aiid"])
            return (bool(r.get("ok")),
                    "%s：%s" % (name, act["name"]) if r.get("ok")
                    else "%s 执行「%s」没成（%s）" % (name, act["name"], r.get("error") or ""))

        prop = mijia.pick_prop(props, a.get("prop"))
        if prop is None:
            return False, "%s 没有「%s」这个属性" % (name, a.get("prop"))
        if "w" not in str(prop.get("rw") or ""):
            return False, "%s 的「%s」是只读的" % (name, prop["name"])
        try:
            val = mijia.coerce(prop, a.get("value"))
        except ValueError as e:
            return False, "%s：%s" % (name, str(e)[:40])
        r = await mijia.write(did, prop["siid"], prop["piid"], val)
        if not r.get("ok"):
            return False, "%s「%s」没成（%s）" % (name, prop["name"], r.get("error") or "")
        if prop.get("type") == "bool":
            on_off = "开" if val else "关"
            if str(prop.get("en") or "").startswith("on"):
                return True, "%s%s" % (name, "打开" if val else "关闭")
            return True, "%s %s%s" % (name, prop["name"], on_off)
        return True, "%s %s调到%s" % (name, prop["name"], val)
