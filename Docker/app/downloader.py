# -*- coding: utf-8 -*-
"""NAS 下载器 —— 多线程分段下载引擎

实现要点：
1. 先用 Range: bytes=0-0 探测是否支持断点续传，并取得文件总大小；
2. 支持续传的文件按 N 个分片（默认 8）并发下载，每个分片一条线程；
3. 分片直接写入预分配的 .part 文件（seek + write），因此可直接续传；
4. 分片状态保存在 .part.json 中，进程重启 / 手动停止后仍可续传；
5. 服务器不支持 Range 时自动退化为单线程顺序下载。
"""

import json
import os
import re
import shutil
import sqlite3
import threading
import time
from urllib.parse import unquote, urlparse

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")
# 部分镜像站会拒掉浏览器 UA（清华源对 ISO 直接 403），按顺序回退
UA_ALTS = ["curl/8.5.0", "Wget/1.21.3", "Mozilla/5.0"]

_ua_cache = {}          # host -> 该站点实测可用的 UA
_ua_lock = threading.Lock()


def http_hint(code):
    """把裸状态码翻译成人能看懂的原因"""
    if code == 412:
        return ("HTTP 412 直链被 CDN 拒绝。这类直链（夸克、百度、迅雷等）带一次性签名，"
                "并发请求多了、或者放太久就会失效。重新抓一条链接，"
                "并在「选项 → 站点分片上限」里给该站设 1–2 片再试")
    if code == 403:
        return ("HTTP 403 服务器拒绝访问。多半是防盗链，缺 UA / Referer / Cookie，"
                "看看「插件设置」里有没有对应站点的插件")
    if code == 404:
        return "HTTP 404 链接已失效，重新抓一次"
    if code in (429, 503):
        return "HTTP %s 服务器限流，等一会儿或把分片数调小再试" % code
    return "HTTP %s" % code


def ua_for(url, custom=""):
    """优先用户自定义，其次该站点上次成功的 UA，最后内置链"""
    if custom:
        return [custom] + [u for u in UA_ALTS if u != custom]
    host = (urlparse(url).hostname or "").lower()
    with _ua_lock:
        hit = _ua_cache.get(host)
    chain = [UA] + UA_ALTS
    return ([hit] + [u for u in chain if u != hit]) if hit else chain


def remember_ua(url, ua):
    host = (urlparse(url).hostname or "").lower()
    with _ua_lock:
        _ua_cache[host] = ua
CHUNK = 256 * 1024          # 每次读取的块大小
MIN_SEG = 1024 * 1024       # 小于 1MB 不分片
MAX_RETRY = 8               # 单个分片最大重试次数
START_CONN = 4              # 渐进并发的起点：先开 4 条连接
GROW_STEP = 1.5             # 每稳跑这么久，加一条连接
GROW_PAUSE = 10.0           # 撞到 412/限流后，这么久之内不许加
THROTTLE_SLEEP = 8.0        # 撞到 412 后全队先歇 8s，再翻倍，最多 120s
MAX_SEGMENTS = 64           # 允许的最大分片数（可为奇数）
MAX_ACTIVE_LIMIT = 32       # 同时下载任务数的上限


class StopRequested(Exception):
    """用户主动停止"""


class Throttled(Exception):
    """被 CDN 限流（412 / 429 / 503），歇一会儿再试，不算普通失败"""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


# --------------------------------------------------------------------------- #
# 文件名处理
# --------------------------------------------------------------------------- #
def safe_name(name: str) -> str:
    name = (name or "").strip().replace("\x00", "")
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name)
    name = name.strip(" .")
    return (name or "download")[:180]


def guess_name(url: str, resp=None) -> str:
    """优先用 Content-Disposition，其次用 URL 最后一段"""
    if resp is not None:
        cd = resp.headers.get("Content-Disposition", "") or ""
        if cd:
            val = None
            m = re.search(r"filename\*\s*=\s*([^;]+)", cd, re.I)
            if m:
                val = m.group(1).strip().strip('"')
                if "''" in val:
                    val = val.split("''", 1)[1]
            else:
                m = (re.search(r'filename\s*=\s*"([^"]+)"', cd, re.I)
                     or re.search(r"filename\s*=\s*([^;]+)", cd, re.I))
                if m:
                    val = m.group(1).strip().strip('"')
            if val:
                try:
                    val = unquote(val)
                except Exception:
                    pass
                n = safe_name(val)
                if n and n != "download":
                    return n
    path = unquote(urlparse(url).path or "")
    base = os.path.basename(path.rstrip("/"))
    if base:
        return safe_name(base)
    return safe_name("download_" + (urlparse(url).netloc or "file"))


def unique_path(folder: str, name: str) -> str:
    base, ext = os.path.splitext(name)
    cand = os.path.join(folder, name)
    i = 1
    while os.path.exists(cand) or os.path.exists(cand + ".part"):
        cand = os.path.join(folder, "%s (%d)%s" % (base, i, ext))
        i += 1
    return cand


# --------------------------------------------------------------------------- #
# 运行时任务对象
# --------------------------------------------------------------------------- #
class Task:
    def __init__(self, row):
        self.id = int(row["id"])
        self.url = row["url"]
        self.name = row["name"]
        self.dir = row["dir"]
        self.path = row["path"]
        self.total = int(row["total"] or 0)
        self.status = row["status"]
        self.error = row["error"] or ""
        self.nseg = int(row["segments"] or 8)
        self.created = row["created_at"]
        self.finished = row["finished_at"]
        self.owner = (row["owner"] if "owner" in row.keys() else "") or ""
        # 插件
        self.via = (row["via"] if "via" in row.keys() else "") or ""
        self.extra = {}
        try:
            if "headers" in row.keys() and row["headers"]:
                self.extra = json.loads(row["headers"]) or {}
        except Exception:                       # noqa: BLE001
            self.extra = {}
        # 运行时
        self.speed = 0.0
        self.segs = []
        self.ranges = False
        self.live_segs = set()      # 正在实际接收数据的分片（真实连接数）
        self.resps = {}             # 分片 -> 正在用的 HTTP 响应，停止时直接掐断
        self.prepared = False
        self.streamed = int(row["downloaded"] or 0)   # 未知总大小时的已下载量
        self.stop_flag = threading.Event()
        self.user_stop = False
        self.worker = None
        self.threads = []
        self._lb = 0
        self._lt = 0.0
        # 渐进并发：先开 START_CONN 个，跑顺了再一个个加；遇到 412 就退回来
        self.conn_limit = 0
        self.hit_412 = 0            # 分片线程报告的 412/限流次数
        self.grow_pause = 0.0       # 这个时间点之前不再加连接
        self.throttle_until = 0.0   # 全队统一休息到什么时候（被 CDN 限流时）
        self.conn_lock = threading.Lock()

    def current_bytes(self) -> int:
        if self.total > 0 and self.segs:
            return sum(s["done"] for s in self.segs)
        return self.streamed


def host_match(pattern: str, host: str) -> bool:
    """站点规则匹配：example.com 同时匹配其子域，*.example.com 只匹配子域"""
    p = (pattern or "").strip().lower()
    h = (host or "").strip().lower().split(":")[0]
    if not p or not h:
        return False
    if p.startswith("*."):
        p = p[1:]                       # ".example.com"
        return h.endswith(p)
    return h == p or h.endswith("." + p)


class SlotPool:
    """可动态调整容量的并发槽位，用来控制同时下载的任务数"""

    def __init__(self, n):
        self.n = max(1, int(n))
        self.used = 0
        self.cv = threading.Condition()

    def acquire(self, timeout=None):
        deadline = None if timeout is None else time.time() + timeout
        with self.cv:
            while self.used >= self.n:
                if deadline is None:
                    self.cv.wait(0.5)
                    continue
                left = deadline - time.time()
                if left <= 0:
                    return False
                self.cv.wait(left)
            self.used += 1
            return True

    def release(self):
        with self.cv:
            if self.used > 0:
                self.used -= 1
            self.cv.notify_all()

    def resize(self, n):
        with self.cv:
            self.n = max(1, int(n))
            self.cv.notify_all()


# --------------------------------------------------------------------------- #
# 引擎
# --------------------------------------------------------------------------- #
class Engine:
    def __init__(self, data_dir: str, download_dir: str, max_active=2, segments=32):
        self.download_dir = os.path.abspath(download_dir)
        os.makedirs(self.download_dir, exist_ok=True)
        os.makedirs(data_dir, exist_ok=True)
        self.max_active = max(1, min(MAX_ACTIVE_LIMIT, int(max_active)))
        self.default_segments = max(1, min(MAX_SEGMENTS, int(segments)))
        self.db = sqlite3.connect(os.path.join(data_dir, "tasks.db"), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.dblock = threading.RLock()
        self.lock = threading.RLock()
        self.rt = {}

        with self.dblock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    url         TEXT NOT NULL,
                    name        TEXT NOT NULL,
                    dir         TEXT NOT NULL,
                    path        TEXT NOT NULL,
                    total       INTEGER DEFAULT 0,
                    downloaded  INTEGER DEFAULT 0,
                    status      TEXT DEFAULT 'queued',
                    error       TEXT DEFAULT '',
                    segments    INTEGER DEFAULT 32,
                    created_at  REAL,
                    finished_at REAL,
                    owner       TEXT DEFAULT ''
                )""")
            # 老库补列
            cols = [r[1] for r in self.db.execute("PRAGMA table_info(tasks)").fetchall()]
            for col, ddl in (("owner", "TEXT DEFAULT ''"),
                             ("headers", "TEXT DEFAULT ''"),     # 插件附加的请求头(JSON)
                             ("via", "TEXT DEFAULT ''")):        # 命中的插件 id，逗号分隔
                if col not in cols:
                    self.db.execute("ALTER TABLE tasks ADD COLUMN %s %s" % (col, ddl))
            self.db.execute("CREATE TABLE IF NOT EXISTS settings ("
                            "k TEXT PRIMARY KEY, v TEXT)")
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS site_rules (
                    id       INTEGER PRIMARY KEY AUTOINCREMENT,
                    pattern  TEXT NOT NULL,
                    segments INTEGER NOT NULL
                )""")
            if not self.db.execute(
                    "SELECT 1 FROM settings WHERE k='default_segments'").fetchone():
                self.db.execute("INSERT INTO settings(k,v) VALUES('default_segments',?)",
                                (str(self.default_segments),))
            if not self.db.execute(
                    "SELECT 1 FROM settings WHERE k='max_active'").fetchone():
                self.db.execute("INSERT INTO settings(k,v) VALUES('max_active',?)",
                                (str(self.max_active),))
            # 容器重启后，上次未跑完的任务统一回到「已停止」，可手动继续
            self.db.execute("UPDATE tasks SET status='stopped' "
                            "WHERE status IN ('downloading','queued')")
            self.db.commit()

        self.default_segments = max(1, min(
            MAX_SEGMENTS, self._read_int("default_segments", self.default_segments)))
        self.max_active = max(1, min(
            MAX_ACTIVE_LIMIT, self._read_int("max_active", self.max_active)))
        self.slots = SlotPool(self.max_active)
        threading.Thread(target=self._monitor, daemon=True, name="monitor").start()

    # ---------------- 选项 ----------------
    def _read_int(self, key, default):
        with self.dblock:
            r = self.db.execute("SELECT v FROM settings WHERE k=?", (key,)).fetchone()
        try:
            return int(r["v"]) if r else default
        except (TypeError, ValueError):
            return default

    def _read_str(self, key, default=""):
        with self.dblock:
            r = self.db.execute("SELECT v FROM settings WHERE k=?", (key,)).fetchone()
        return (r["v"] if r and r["v"] is not None else default)

    # 上次使用的保存目录，按账户分开记
    def last_dir(self, owner=""):
        d = self._read_str("last_dir:" + (owner or ""), "")
        if d and os.path.isdir(d):
            return d
        return ""

    def set_last_dir(self, owner, folder):
        if not owner:
            return
        with self.dblock:
            self.db.execute("INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)",
                            ("last_dir:" + owner, folder or ""))
            self.db.commit()

    def site_rules(self):
        with self.dblock:
            rows = self.db.execute(
                "SELECT id,pattern,segments FROM site_rules ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def segments_for_url(self, url):
        """站点规则优先，未命中用默认值；结果钳制到 1..MAX_SEGMENTS（允许奇数）"""
        host = urlparse(url).netloc or ""
        rules = sorted(self.site_rules(), key=lambda r: len(r["pattern"]), reverse=True)
        for r in rules:
            if host_match(r["pattern"], host):
                return max(1, min(MAX_SEGMENTS, int(r["segments"])))
        return max(1, min(MAX_SEGMENTS, int(self.default_segments)))

    def get_options(self):
        return {"default_segments": int(self.default_segments),
                "max_active": int(self.max_active),
                "site_rules": self.site_rules(),
                "user_agent": self._read_str("user_agent", ""),
                "max_segments": MAX_SEGMENTS,
                "max_active_limit": MAX_ACTIVE_LIMIT,
                "active_now": self.slots.used}

    def save_options(self, default_segments, rules, max_active=None, user_agent=""):
        try:
            ds = int(default_segments)
        except (TypeError, ValueError):
            raise ValueError("默认分片数不合法")
        if not 1 <= ds <= MAX_SEGMENTS:
            raise ValueError("默认分片数需在 1–%d 之间" % MAX_SEGMENTS)
        if max_active is None:
            ma = self.max_active
        else:
            try:
                ma = int(max_active)
            except (TypeError, ValueError):
                raise ValueError("同时下载任务数不合法")
            if not 1 <= ma <= MAX_ACTIVE_LIMIT:
                raise ValueError("同时下载任务数需在 1–%d 之间" % MAX_ACTIVE_LIMIT)
        clean, seen = [], set()
        for r in rules or []:
            p = (r.get("pattern") or "").strip().lower()
            if not p:
                continue
            try:
                s = int(r.get("segments"))
            except (TypeError, ValueError):
                raise ValueError("站点 %s 的分片数不合法" % p)
            if not 1 <= s <= MAX_SEGMENTS:
                raise ValueError("站点 %s 的分片数需在 1–%d 之间" % (p, MAX_SEGMENTS))
            if p in seen:
                continue
            seen.add(p)
            clean.append((p, s))
        with self.dblock:
            self.db.execute("INSERT OR REPLACE INTO settings(k,v) VALUES('default_segments',?)",
                            (str(ds),))
            self.db.execute("INSERT OR REPLACE INTO settings(k,v) VALUES('max_active',?)",
                            (str(ma),))
            self.db.execute("DELETE FROM site_rules")
            self.db.executemany(
                "INSERT INTO site_rules(pattern,segments) VALUES(?,?)", clean)
            self.db.execute("INSERT OR REPLACE INTO settings(k,v) VALUES('user_agent',?)",
                            ((user_agent or "").strip(),))
            self.db.commit()
        self.default_segments = ds
        # 立即生效：调大立刻放行排队任务，调小不影响已在跑的，新任务排队
        self.max_active = ma
        self.slots.resize(ma)
        return self.get_options()

    # ---------------- 数据库 ----------------
    def _update(self, tid, **kw):
        if not kw:
            return
        cols = ", ".join("%s=?" % k for k in kw)
        with self.dblock:
            self.db.execute("UPDATE tasks SET %s WHERE id=?" % cols,
                            list(kw.values()) + [tid])
            self.db.commit()

    def _row(self, tid, owner=None):
        with self.dblock:
            r = self.db.execute("SELECT * FROM tasks WHERE id=?", (int(tid),)).fetchone()
        if not r:
            return None
        d = dict(r)
        if owner is not None and (d.get("owner") or "") != owner:
            return None
        return d

    def list_tasks(self, owner=None):
        with self.dblock:
            if owner is None:
                rows = [dict(r) for r in self.db.execute(
                    "SELECT * FROM tasks ORDER BY id DESC").fetchall()]
            else:
                rows = [dict(r) for r in self.db.execute(
                    "SELECT * FROM tasks WHERE owner=? ORDER BY id DESC",
                    (owner,)).fetchall()]
        out = []
        for d in rows:
            t = self.rt.get(d["id"])
            if t:
                d["status"] = t.status
                d["downloaded"] = t.current_bytes()
                d["speed"] = round(t.speed, 1)
                d["error"] = t.error
                d["conn"] = len(t.live_segs)
                d["conn_total"] = len(t.segs) if t.segs else 0
            else:
                d["speed"] = 0
                d["conn"] = 0
                d["conn_total"] = 0
            d["exists"] = os.path.exists(d["path"])
            out.append(d)
        return out

    # ---------------- 新建 ----------------
    def add_tasks(self, urls, folder=None, owner="", resolver=None):
        """resolver(url) -> (新url, [插件id], headers)，用来让插件改写链接"""
        folder = os.path.abspath(folder) if folder else self.download_dir
        os.makedirs(folder, exist_ok=True)
        ids = []
        for raw in urls:
            u = (raw or "").strip()
            if not u:
                continue
            if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", u):
                u = "http://" + u
            if not re.match(r"^https?://", u, re.I):
                continue
            via, extra = "", {}
            if resolver:
                try:
                    nu, used, hdr = resolver(u)
                    if nu:
                        u = nu
                    via = ",".join(used or [])
                    extra = hdr or {}
                except Exception:               # noqa: BLE001
                    pass
            name = guess_name(u)
            nseg = self.segments_for_url(u)
            with self.dblock:
                cur = self.db.execute(
                    "INSERT INTO tasks(url,name,dir,path,total,downloaded,status,"
                    "error,segments,created_at,finished_at,owner,headers,via) "
                    "VALUES(?,?,?,?,0,0,'queued','',?,?,NULL,?,?,?)",
                    (u, name, folder, os.path.join(folder, name),
                     nseg, time.time(), owner or "",
                     json.dumps(extra, ensure_ascii=False) if extra else "", via))
                self.db.commit()
                tid = cur.lastrowid
            ids.append(tid)
            self._start(tid)
        return ids

    # ---------------- 启动 / 调度 ----------------
    def _start(self, tid):
        with self.lock:
            cur = self.rt.get(tid)
            if cur and cur.worker and cur.worker.is_alive():
                return
            row = self._row(tid)
            if not row:
                return
            t = cur or Task(row)
            t.stop_flag = threading.Event()
            t.user_stop = False
            t.error = ""
            t.speed = 0.0
            t.status = "queued"
            t._lb = t._lt = 0.0
            t.worker = threading.Thread(target=self._run, args=(t,),
                                        daemon=True, name="task-%d" % tid)
            self.rt[tid] = t
        self._update(tid, status="queued", error="")
        t.worker.start()

    def _run(self, t):
        acquired = False
        try:
            if not t.prepared or not t.segs:
                self._prepare(t)
            if t.stop_flag.is_set():
                raise StopRequested()
            while True:
                if t.stop_flag.is_set():
                    raise StopRequested()
                if self.slots.acquire(timeout=0.3):
                    acquired = True
                    break
            self._set_status(t, "downloading")
            self._download(t)
            self._finish(t, "completed")
        except StopRequested:
            self._finish(t, "stopped")
        except Exception as e:                       # noqa: BLE001
            if t.user_stop or t.stop_flag.is_set():
                self._finish(t, "stopped")
            else:
                t.error = str(e)
                self._finish(t, "error")
        finally:
            if acquired:
                self.slots.release()

    def _set_status(self, t, status):
        if t.status != status:
            t.status = status
            self._update(t.id, status=status)

    def _finish(self, t, status):
        t.status = status
        t.speed = 0.0
        t.live_segs.clear()
        if status == "completed":
            self._update(t.id, status="completed", downloaded=t.total,
                         error="", finished_at=time.time())
        elif status == "stopped":
            self._save_meta(t)
            row = self._row(t.id)
            done = max(int(row["downloaded"] or 0) if row else 0, t.current_bytes())
            self._update(t.id, status="stopped", error="", downloaded=done)
        else:
            self._save_meta(t)
            row = self._row(t.id)
            done = max(int(row["downloaded"] or 0) if row else 0, t.current_bytes())
            self._update(t.id, status="error", downloaded=done,
                         error=(t.error or "")[:500])

    # ---------------- 准备：探测大小、分片 ----------------
    # ---------------- 插件请求头 ----------------
    def _ua_chain(self, t):
        """插件指定了 UA 就用它，否则走全局 UA 回退链"""
        extra = t.extra or {}
        for k in ("User-Agent", "user-agent"):
            if extra.get(k):
                return [str(extra[k])]
        return ua_for(t.url, self._read_str("user_agent", ""))

    @staticmethod
    def _headers_for(t, ua):
        h = {"User-Agent": ua, "Accept-Encoding": "identity"}
        for k, v in (t.extra or {}).items():
            if k.lower() in ("user-agent", "accept-encoding"):
                continue
            h[k] = v
        return h

    def _prepare(self, t):
        part = t.path + ".part"
        meta_path = part + ".json"

        # 已有分片状态 -> 续传
        if os.path.exists(part) and os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                segs = meta.get("segments") or []
                if segs:
                    t.segs = segs
                    t.total = int(meta.get("total") or 0)
                    t.url = meta.get("url") or t.url
                    t.ranges = bool(meta.get("ranges", True))
                    t.name = meta.get("name") or t.name
                    t.path = meta.get("path") or t.path
                    t.dir = os.path.dirname(t.path)
                    t.prepared = True
                    t.streamed = int(meta.get("downloaded") or 0)
                    return
            except Exception:
                pass

        sess = requests.Session()
        ua_chain = self._ua_chain(t)
        resp, last_code = None, None
        for ua in ua_chain:
            sess = requests.Session()
            sess.headers.update(self._headers_for(t, ua))
            resp = sess.get(t.url, stream=True, allow_redirects=True,
                            headers={"Range": "bytes=0-0"}, timeout=(20, 40))
            if resp.status_code in (401, 403):
                last_code = resp.status_code
                resp.close()
                sess.close()
                resp = None
                continue
            remember_ua(t.url, ua)
            break
        if resp is None:
            raise RuntimeError("服务器返回 HTTP %s（已尝试 %d 个 User-Agent）"
                               % (last_code or 403, len(ua_chain)))
        try:
            code = resp.status_code
            total, ranges = 0, False
            if code == 206:
                # 必须真的从第 0 字节开始、只回 1 个字节，才算 Range 生效
                cr = resp.headers.get("Content-Range", "")
                m = re.match(r"bytes\s+(\d+)-(\d+)\s*/\s*(\d+|\*)", cr.strip(), re.I)
                if m:
                    total = int(m.group(3)) if m.group(3) != "*" else 0
                    ranges = (total > 0 and int(m.group(1)) == 0
                              and int(m.group(2)) == 0)
                else:
                    # 没给 Content-Range 的信息不可信，按单线程处理
                    total, ranges = 0, False
            elif code == 200:
                total = int(resp.headers.get("Content-Length") or 0)
                ranges = (resp.headers.get("Accept-Ranges", "").lower() == "bytes"
                          and total > 0)
            else:
                raise RuntimeError(http_hint(code))
            if code == 200 and total == 0:
                ranges = False
            name = guess_name(resp.url, resp)
        finally:
            resp.close()
            sess.close()

        final = unique_path(t.dir, safe_name(name))
        t.name = os.path.basename(final)
        t.path = final
        t.total = total
        t.ranges = ranges
        t.streamed = 0

        if ranges and total > MIN_SEG * 2:
            n = min(t.nseg, max(1, total // MIN_SEG))
            step = total // n
            segs = []
            for i in range(n):
                s = i * step
                e = total - 1 if i == n - 1 else (i + 1) * step - 1
                segs.append({"start": s, "end": e, "done": 0})
        else:
            segs = [{"start": 0, "end": max(total - 1, -1), "done": 0}]
        t.segs = segs

        with open(final + ".part", "wb") as f:
            if total > 0:
                f.truncate(total)
        self._save_meta(t)
        t.prepared = True
        self._update(t.id, url=t.url, name=t.name, path=t.path, total=total)

    def _save_meta(self, t):
        if t.total <= 0 or not t.segs:
            return
        try:
            meta = {"url": t.url, "name": t.name, "path": t.path,
                    "total": t.total, "ranges": t.ranges,
                    "segments": t.segs, "downloaded": t.current_bytes(),
                    "updated": time.time()}
            tmp = t.path + ".part.json.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(meta, f)
            os.replace(tmp, t.path + ".part.json")
        except Exception:
            pass

    # ---------------- 下载 ----------------
    def _download(self, t):
        self._save_meta(t)
        if t.total <= 0:
            self._stream_download(t)
            if t.stop_flag.is_set():
                raise StopRequested()
            self._finalize(t)
            return

        pend = [seg for seg in t.segs
                if seg["done"] < seg["end"] - seg["start"] + 1]
        if not pend:
            self._finalize(t)
            return

        # 先开 START_CONN 条，跑顺了再一点点加；撞到 412 就退回来
        t.conn_limit = min(START_CONN, len(pend))
        t.hit_412 = 0
        t.grow_pause = time.time() + GROW_STEP
        seen_412 = 0
        alive = []
        try:
            while pend or any(th.is_alive() for th in alive):
                if t.stop_flag.is_set():
                    raise StopRequested()
                alive = [th for th in alive if th.is_alive()]

                # 启动新分片，不超过当前并发上限
                while pend and len(alive) < t.conn_limit:
                    seg = pend.pop(0)
                    th = threading.Thread(target=self._seg_worker, args=(t, seg),
                                          daemon=True)
                    th.start()
                    alive.append(th)

                now = time.time()
                if t.hit_412 > seen_412:
                    # 被限流：直接退回单连接，全队一起歇，别一个接一个去撞
                    seen_412 = t.hit_412
                    t.conn_limit = 1
                    t.grow_pause = now + GROW_PAUSE * 3
                    if pend:
                        pend.insert(0, pend.pop())      # 换一个分片试试
                elif now >= t.grow_pause and t.conn_limit < len(t.segs) and pend:
                    step = GROW_STEP * 6 if seen_412 else GROW_STEP
                    t.conn_limit += 1
                    t.grow_pause = now + step

                t.threads = alive
                time.sleep(0.25)
        finally:
            t.threads = alive
        if t.stop_flag.is_set():
            raise StopRequested()
        if t.error:
            raise RuntimeError(t.error)
        for seg in t.segs:
            if seg["done"] < seg["end"] - seg["start"] + 1:
                raise RuntimeError("分片下载不完整，请重新继续任务")
        self._finalize(t)

    def _wait_slot(self, t, seg):
        """等一个连接名额：受 conn_limit 和全队退避双重约束"""
        while not t.stop_flag.is_set():
            wait_to = t.throttle_until - time.time()
            if wait_to > 0:
                time.sleep(min(wait_to, 3.0))
                continue
            with t.conn_lock:
                if len(t.live_segs) < max(1, t.conn_limit):
                    t.live_segs.add(seg["start"])
                    return True
            time.sleep(0.15)
        return False

    def _seg_worker(self, t, seg):
        """单个分片下载线程"""
        part = t.path + ".part"
        need = seg["end"] - seg["start"] + 1
        ua_chain = self._ua_chain(t)
        ua_idx = 0
        sess = requests.Session()
        sess.headers.update(self._headers_for(t, ua_chain[0]))
        f = open(part, "r+b")
        try:
            attempt = 0
            thr_n = 0
            while seg["done"] < need:
                if t.stop_flag.is_set():
                    return
                start = seg["start"] + seg["done"]
                if not self._wait_slot(t, seg):
                    return
                try:
                    r = sess.get(t.url, stream=True, timeout=(20, 40),
                                 headers={"Range": "bytes=%d-%d" % (start, seg["end"])})
                    t.resps[seg["start"]] = r
                    if r.status_code == 200 and start > 0:
                        r.close()
                        raise RuntimeError("服务器不支持断点续传")
                    if r.status_code in (401, 403) and ua_idx + 1 < len(ua_chain):
                        r.close()
                        ua_idx += 1
                        sess.headers["User-Agent"] = ua_chain[ua_idx]
                        remember_ua(t.url, ua_chain[ua_idx])
                        continue
                    if r.status_code not in (200, 206):
                        code = r.status_code
                        r.close()
                        if code in (412, 429, 503):
                            raise Throttled(code)
                        raise RuntimeError(http_hint(code))
                    f.seek(start)
                    for chunk in r.iter_content(CHUNK):
                        if t.stop_flag.is_set():
                            r.close()
                            return
                        if not chunk:
                            continue
                        room = need - seg["done"]
                        if len(chunk) > room:
                            chunk = chunk[:room]
                        f.write(chunk)
                        seg["done"] += len(chunk)
                        if seg["done"] >= need:
                            break
                    r.close()
                    attempt = 0
                except Throttled as e:                  # 被 CDN 限流
                    if t.stop_flag.is_set():
                        return
                    t.hit_412 += 1
                    thr_n += 1
                    if thr_n > 8:
                        t.error = "分片 %d 连续被限流：%s" % (seg["start"],
                                                    http_hint(e.code))
                        t.stop_flag.set()
                        return
                    # 指数退避，全队同步等待，避免并发越打越死
                    back = min(THROTTLE_SLEEP * (2 ** (thr_n - 1)), 120.0)
                    t.throttle_until = max(t.throttle_until, time.time() + back)
                except Exception as e:                  # noqa: BLE001
                    if t.stop_flag.is_set():
                        return
                    attempt += 1
                    if attempt > MAX_RETRY:
                        t.error = "分片 %d 下载失败：%s" % (seg["start"], e)
                        t.stop_flag.set()
                        return
                    time.sleep(min(1.5 * attempt, 8))
                finally:
                    t.resps.pop(seg["start"], None)
                    t.live_segs.discard(seg["start"])
        finally:
            f.close()
            sess.close()

    def _stream_download(self, t):
        """未知总大小 / 不支持分段时的单线程下载"""
        part = t.path + ".part"
        start = os.path.getsize(part) if os.path.exists(part) else 0
        headers = {"Range": "bytes=%d-" % start} if start else {}
        r, sess, last_code = None, None, None
        for ua in self._ua_chain(t):
            sess = requests.Session()
            sess.headers.update(self._headers_for(t, ua))
            r = sess.get(t.url, stream=True, headers=headers, timeout=(20, 60))
            if r.status_code in (401, 403):
                last_code = r.status_code
                r.close()
                sess.close()
                r = None
                continue
            remember_ua(t.url, ua)
            break
        if r is None:
            raise RuntimeError("HTTP %s" % (last_code or 403))
        if r.status_code not in (200, 206):
            code = r.status_code
            r.close()
            sess.close()
            raise RuntimeError(http_hint(code))
        if start and r.status_code != 206:
            start = 0
        done = start
        t.streamed = done
        t.live_segs.add(0)
        t.resps[0] = r
        with open(part, "ab" if start else "wb") as f:
            try:
                for chunk in r.iter_content(CHUNK):
                    if t.stop_flag.is_set():
                        break
                    if not chunk:
                        continue
                    f.write(chunk)
                    done += len(chunk)
                    t.streamed = done
            finally:
                r.close()
                sess.close()
                t.resps.pop(0, None)
                t.live_segs.discard(0)

    def _finalize(self, t):
        part = t.path + ".part"
        if t.total > 0 and os.path.exists(part) and os.path.getsize(part) != t.total:
            with open(part, "r+b") as f:
                f.truncate(t.total)
        os.makedirs(os.path.dirname(t.path) or ".", exist_ok=True)
        if os.path.exists(part):
            os.replace(part, t.path)
        try:
            os.remove(part + ".json")
        except Exception:
            pass
        t.prepared = False

    # ---------------- 控制 ----------------
    def stop(self, tid, wait=False, owner=None):
        tid = int(tid)
        if self._row(tid, owner) is None:
            return False
        with self.lock:
            t = self.rt.get(tid)
        row = self._row(tid)
        if t and t.worker and t.worker.is_alive():
            t.user_stop = True
            t.stop_flag.set()
            # 直接掐断正在传输的连接，不必等线程自己走到检查点
            for r in list(t.resps.values()):
                try:
                    r.close()
                except Exception:
                    pass
            t.resps.clear()
            t.live_segs.clear()
            t.speed = 0.0
            # 状态立即落地，界面不用等线程收尾
            t.status = "stopped"
            done = max(int(row["downloaded"] or 0), t.current_bytes()) if row else 0
            self._update(tid, status="stopped", downloaded=done)
            if wait:
                t.worker.join(timeout=15)
            return True
        if row and row["status"] in ("downloading", "queued"):
            self._update(tid, status="stopped")
            return True
        return False

    def stop_all(self, owner=None):
        n = 0
        with self.dblock:
            if owner is None:
                rows = self.db.execute(
                    "SELECT id FROM tasks WHERE status IN ('downloading','queued')").fetchall()
            else:
                rows = self.db.execute(
                    "SELECT id FROM tasks WHERE status IN ('downloading','queued') "
                    "AND owner=?", (owner,)).fetchall()
        for r in rows:
            if self.stop(r["id"]):
                n += 1
        return n

    def resume(self, tid, owner=None):
        tid = int(tid)
        row = self._row(tid, owner)
        if not row:
            return False
        if row["status"] not in ("stopped", "error"):
            return False
        # 刚停止时旧线程可能还没完全退出，等它一下再重启
        with self.lock:
            t = self.rt.get(tid)
        if t and t.worker and t.worker.is_alive() and t.stop_flag.is_set():
            t.worker.join(timeout=10)
        self._start(tid)
        return True

    # ---------------- 增删改 ----------------
    def delete(self, ids, remove_files=True, owner=None):
        n = 0
        for tid in ids:
            tid = int(tid)
            if self._row(tid, owner) is None:
                continue
            self.stop(tid, wait=True)
            row = self._row(tid)
            if not row:
                continue
            if remove_files:
                for p in (row["path"], row["path"] + ".part",
                          row["path"] + ".part.json"):
                    try:
                        if os.path.isfile(p):
                            os.remove(p)
                    except Exception:
                        pass
            with self.dblock:
                self.db.execute("DELETE FROM tasks WHERE id=?", (tid,))
                self.db.commit()
            with self.lock:
                self.rt.pop(tid, None)
            n += 1
        return n

    def delete_completed(self, remove_files=True, owner=None):
        with self.dblock:
            if owner is None:
                rows = self.db.execute(
                    "SELECT id FROM tasks WHERE status='completed'").fetchall()
            else:
                rows = self.db.execute(
                    "SELECT id FROM tasks WHERE status='completed' AND owner=?",
                    (owner,)).fetchall()
        return self.delete([r["id"] for r in rows], remove_files)

    def _move_files(self, src, dst):
        for a, b in ((src, dst),
                     (src + ".part", dst + ".part"),
                     (src + ".part.json", dst + ".part.json")):
            if os.path.exists(a):
                os.makedirs(os.path.dirname(b) or ".", exist_ok=True)
                shutil.move(a, b)
        mp = dst + ".part.json"
        if os.path.exists(mp):
            try:
                with open(mp, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                meta["path"] = dst
                meta["name"] = os.path.basename(dst)
                with open(mp, "w", encoding="utf-8") as f:
                    json.dump(meta, f)
            except Exception:
                pass

    def rename(self, tid, newname, owner=None):
        tid = int(tid)
        row = self._row(tid, owner)
        if not row:
            raise ValueError("任务不存在")
        newname = safe_name(newname)
        if not newname or newname in (".", ".."):
            raise ValueError("文件名不合法")
        newpath = os.path.join(row["dir"], newname)
        if os.path.abspath(newpath) == os.path.abspath(row["path"]):
            return
        self.stop(tid, wait=True)
        if os.path.exists(newpath):
            raise ValueError("目标目录已存在同名文件")
        self._move_files(row["path"], newpath)
        self._update(tid, name=newname, path=newpath)
        with self.lock:
            t = self.rt.get(tid)
            if t:
                t.name = newname
                t.path = newpath
                t.prepared = False
                t.segs = []
                t.status = "stopped"

    def move(self, ids, newdir, owner=None):
        newdir = os.path.abspath(newdir)
        os.makedirs(newdir, exist_ok=True)
        n = 0
        for tid in ids:
            tid = int(tid)
            row = self._row(tid, owner)
            if not row:
                continue
            self.stop(tid, wait=True)
            dst = os.path.join(newdir, row["name"])
            if os.path.abspath(dst) == os.path.abspath(row["path"]):
                self._update(tid, dir=newdir)
                continue
            if os.path.exists(dst):
                raise ValueError("目标目录已存在同名文件：%s" % row["name"])
            self._move_files(row["path"], dst)
            self._update(tid, dir=newdir, path=dst)
            with self.lock:
                t = self.rt.get(tid)
                if t:
                    t.dir = newdir
                    t.path = dst
                    t.prepared = False
                    t.segs = []
                    t.status = "stopped"
            n += 1
        return n

    # ---------------- 监控 ----------------
    def _monitor(self):
        tick = 0
        while True:
            time.sleep(1.0)
            tick += 1
            now = time.time()
            with self.lock:
                items = list(self.rt.values())
            for t in items:
                if t.status not in ("downloading", "queued"):
                    continue
                cur = t.current_bytes()
                if t._lt:
                    dt = now - t._lt
                    if dt > 0:
                        inst = max(0.0, (cur - t._lb) / dt)
                        t.speed = inst if t.speed <= 0 else t.speed * 0.55 + inst * 0.45
                t._lb, t._lt = cur, now
                if tick % 3 == 0 and t.status == "downloading":
                    self._update(t.id, downloaded=cur)
                    self._save_meta(t)
            # 定期把 WAL 合并回主库，避免容器被强杀时丢掉任务记录
            if tick % 5 == 0:
                try:
                    with self.dblock:
                        self.db.execute("PRAGMA wal_checkpoint(PASSIVE)")
                except Exception:
                    pass