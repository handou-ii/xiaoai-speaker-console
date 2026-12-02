"""控制台模型的对话记录

为什么单独落盘：原因有两个。

  1. `Session.history` 在进入/退出会话时会被清空，退出一次上文就没了，
     用户看到的是「聊几轮就断片」。这张表跨会话、跨重启都在。
  2. 这份记录不只是给人看的：模型每次回答都要把它当上文喂进去
     （见 Session.messages），页面上的「对话记录」和模型看到的是同一份。

存 JSON 不存 sqlite：条数有上限（默认 300 轮），整文件重写也就几十 KB，
比再开一张表、再管一次迁移省事。写文件走「临时文件 + 原子替换」，
断电最多丢最后一句，不会留下半个坏文件。
"""
import json
import logging
import os
import tempfile
import threading
import time

log = logging.getLogger("chatlog")

DEFAULT_PATH = "./conf/chatlog.json"
DEFAULT_LIMIT = 300


class ChatLog:
    def __init__(self, cfg):
        s = (cfg.get("session") or {}) if cfg else {}
        self.path = cfg.abspath(str(s.get("log") or DEFAULT_PATH)) if cfg else DEFAULT_PATH
        try:
            self.limit = max(20, int(s.get("log_limit") or DEFAULT_LIMIT))
        except (TypeError, ValueError):
            self.limit = DEFAULT_LIMIT
        self._lock = threading.Lock()
        self._items = self._load()

    # ---------- 落盘 ----------
    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, list):
                return [x for x in d
                        if isinstance(x, dict) and (x.get("q") or x.get("a"))]
        except FileNotFoundError:
            return []
        except Exception as e:                       # noqa: BLE001
            log.warning("对话记录读取失败（%s），这次从空开始", e)
        return []

    def _save(self):
        d = os.path.dirname(self.path) or "."
        try:
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".chatlog.", dir=d)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._items, f, ensure_ascii=False, indent=1)
                f.write("\n")
            os.replace(tmp, self.path)
        except Exception as e:                       # noqa: BLE001
            # 记不下来也不能影响这一轮问答
            log.warning("对话记录写入失败：%s", e)

    # ---------- 读写 ----------
    def append(self, q, a, ms=0, ok=True):
        q = str(q or "").strip()
        a = str(a or "").strip()
        if not (q or a):
            return None
        item = {"ts": int(time.time()), "q": q, "a": a,
                "ms": int(ms or 0), "ok": bool(ok)}
        with self._lock:
            self._items.append(item)
            if len(self._items) > self.limit:
                del self._items[:len(self._items) - self.limit]
            self._save()
        return item

    def _find(self, item):
        """按身份找下标。不能用 ==：两条内容一样的轮次会被认成同一条。"""
        for i, x in enumerate(self._items):
            if x is item:
                return i
        return -1

    def fill(self, item, a, ms=0, ok=True):
        """给占位那条补上回答。

        占位是为了让页面上「我说的那句」先出现，回答晚几秒到也不影响用户
        确认它已经听清了（2026-11-30 15:31 用户要求）。
        """
        if not item:
            return None
        a = str(a or "").strip()
        with self._lock:
            if self._find(item) < 0:
                return None
            item["a"] = a
            item["ms"] = int(ms or 0)
            item["ok"] = bool(ok) and bool(a)
            self._save()
        return item

    def remove(self, item):
        """撤掉占位：这一轮最后不是模型聊天（放歌 / 场景 / 会话口令），不留记录"""
        if not item:
            return False
        with self._lock:
            i = self._find(item)
            if i < 0:
                return False
            del self._items[i]
            self._save()
        return True

    def turns(self, limit=50):
        n = max(1, int(limit or 50))
        with self._lock:
            return [dict(x) for x in self._items[-n:]]

    def messages(self, limit=12):
        """给模型的上文：最近 limit 轮，按 user/assistant 展开"""
        out = []
        for it in self.turns(limit):
            if it.get("q"):
                out.append({"role": "user", "content": it["q"]})
            if it.get("a"):
                out.append({"role": "assistant", "content": it["a"]})
        return out

    def clear(self):
        with self._lock:
            n = len(self._items)
            self._items = []
            self._save()
        return n

    def count(self):
        with self._lock:
            return len(self._items)

    def last_at(self):
        with self._lock:
            return int(self._items[-1].get("ts") or 0) if self._items else 0
