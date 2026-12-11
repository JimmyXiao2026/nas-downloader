# -*- coding: utf-8 -*-
"""插件系统

目录约定（构建时整个 app/ 都进镜像）：

    app/plugins/<插件 id>/
        plugin.json     元信息 + 设置项 schema + 链接匹配规则（必需）
        plugin.py       实现（可选，纯主题插件可以只靠 theme() 返回 CSS）

每个插件的状态存在各自独立的地方，互不影响：

    <DATA_DIR>/plugins/<插件 id>/state.json     是否启用、匹配规则
    <DATA_DIR>/plugins/<插件 id>/settings.json  该插件的设置值

两种生效范围（manifest 里的 scope）：

    global  全局生效，不看链接。主题、全局 UI 这类用这个。
    url     只对命中的链接生效，逐行判断，一行命中不影响下一行。

钩子（plugin.py 里按需实现，没有就不用写）：

    transform_url(url, settings, ctx) -> str     改写下载地址，返回原样表示不改
    headers(settings, ctx) -> dict               给这条链接附加请求头
                                                 （Cookie / User-Agent / Referer / Authorization）
    theme(settings) -> str                       返回 CSS，注入页面（scope=global）
    on_button(action, settings, params) -> dict  工具栏按钮被点击时调用（在子线程里跑，可以慢）

匹配规则用通配符，`*` 匹配任意字符（含 `/`），比较时同时尝试带协议和不带协议的形式：

    github.com/*/*/releases/download/*      只认 release 附件
    pan.quark.cn/*                          整个站点
    *.example.com/*                         子域
"""

import fnmatch
import importlib.util
import json
import os
import threading

MANIFEST = "plugin.json"
ENTRY = "plugin.py"


def _strip_scheme(url):
    u = (url or "").strip()
    i = u.find("://")
    if i >= 0:
        u = u[i + 3:]
    return u.split("?")[0].split("#")[0]


def match_url(url, pattern):
    """通配符匹配：带协议 / 不带协议两种写法都认"""
    p = (pattern or "").strip()
    u = (url or "").strip()
    if not p or not u:
        return False
    if p in ("*", "all", "全部"):
        return True
    pl = p.lower()
    return (fnmatch.fnmatchcase(_strip_scheme(u).lower(), pl)
            or fnmatch.fnmatchcase(u.lower(), pl))


class Plugin:
    """一个插件目录"""

    def __init__(self, path, manifest):
        self.dir = path
        self.manifest = manifest
        self.id = str(manifest.get("id") or os.path.basename(path))
        self.name = str(manifest.get("name") or self.id)
        self.version = str(manifest.get("version") or "0.0.0")
        self.author = str(manifest.get("author") or "")
        self.description = str(manifest.get("description") or "")
        self.scope = "global" if manifest.get("scope") == "global" else "url"
        self.match = [str(x) for x in (manifest.get("match") or [])]
        self.schema = manifest.get("settings") or []
        self.buttons = manifest.get("buttons") or []
        self.module = None
        self.error = ""
        self._import()

    def _import(self):
        entry = os.path.join(self.dir, self.manifest.get("entry") or ENTRY)
        if not os.path.exists(entry):
            self.error = "缺少 %s" % ENTRY
            return
        safe = "nasplugin_" + "".join(c if c.isalnum() else "_" for c in self.id)
        try:
            spec = importlib.util.spec_from_file_location(safe, entry)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            self.module = mod
        except Exception as e:                          # noqa: BLE001
            self.error = "%s: %s" % (type(e).__name__, e)

    def fn(self, name):
        return getattr(self.module, name, None) if self.module else None


class PluginManager:
    def __init__(self, plugin_dir, data_dir):
        self.dir = plugin_dir
        self.data_dir = os.path.join(data_dir, "plugins")
        os.makedirs(self.data_dir, exist_ok=True)
        self.lock = threading.RLock()
        self.plugins = {}
        self.load()

    # ------------------------------------------------------------------ 磁盘
    def load(self):
        with self.lock:
            self.plugins = {}
            if not os.path.isdir(self.dir):
                return
            for name in sorted(os.listdir(self.dir)):
                pdir = os.path.join(self.dir, name)
                mpath = os.path.join(pdir, MANIFEST)
                if not os.path.isfile(mpath):
                    continue
                try:
                    with open(mpath, "r", encoding="utf-8") as f:
                        manifest = json.load(f)
                except Exception:                        # noqa: BLE001
                    continue
                if not manifest.get("id"):
                    manifest["id"] = name
                p = Plugin(pdir, manifest)
                self.plugins[p.id] = p

    def reload(self):
        self.load()
        return len(self.plugins)

    def _ppath(self, pid, fname):
        d = os.path.join(self.data_dir, pid)
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, fname)

    @staticmethod
    def _read_json(path, default):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:                                # noqa: BLE001
            return default

    @staticmethod
    def _write_json(path, obj):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    # ------------------------------------------------------------------ 状态
    def state(self, p):
        st = self._read_json(self._ppath(p.id, "state.json"), {})
        enabled = st.get("enabled", bool(p.manifest.get("enabled", True)))
        match = st.get("match")
        if not isinstance(match, list):
            match = list(p.match)
        return {"enabled": bool(enabled), "match": [str(x) for x in match]}

    def values(self, p):
        raw = self._read_json(self._ppath(p.id, "settings.json"), {})
        out = {}
        for f in p.schema:
            k = f.get("key")
            if k:
                out[k] = raw.get(k, f.get("default"))
        for k, v in raw.items():
            out.setdefault(k, v)
        return out

    def save(self, pid, payload):
        p = self.plugins.get(pid)
        if not p:
            return False
        with self.lock:
            st = self.state(p)
            if "enabled" in payload:
                st["enabled"] = bool(payload["enabled"])
            if isinstance(payload.get("match"), list):
                st["match"] = [str(x).strip() for x in payload["match"] if str(x).strip()]
            self._write_json(self._ppath(pid, "state.json"), st)
            if isinstance(payload.get("values"), dict):
                cur = self.values(p)
                for k, v in payload["values"].items():
                    cur[k] = v
                self._write_json(self._ppath(pid, "settings.json"), cur)
        return True

    def enabled(self, p):
        return self.state(p)["enabled"] and not p.error

    # ------------------------------------------------------------------ 执行
    def matches(self, p, url):
        if p.scope != "url":
            return False
        st = self.state(p)
        pats = st["match"] or p.match
        return any(match_url(url, x) for x in pats)

    def apply_url(self, url):
        """按顺序让命中的插件改写链接。

        插件可以只改写链接、只加请求头，或两者都做。
        返回 (新链接, [命中的插件 id], 附加请求头)
        """
        u = (url or "").strip()
        used, headers = [], {}
        with self.lock:
            cands = [p for p in self.plugins.values() if self.enabled(p)]
        for p in cands:
            if p.scope != "url" or not self.matches(p, u):
                continue
            hit = False
            fn = p.fn("transform_url")
            if fn:
                try:
                    nu = fn(u, self.values(p), {"url": u})
                except Exception:                        # noqa: BLE001
                    nu = None
                if isinstance(nu, str) and nu.strip() and nu.strip() != u:
                    u = nu.strip()
                    hit = True
            # headers 钩子独立执行：插件可能只加 UA/Referer/Cookie，不改链接
            hfn = p.fn("headers")
            if hfn:
                try:
                    h = hfn(self.values(p), {"url": u}) or {}
                    if isinstance(h, dict):
                        for k, v in h.items():
                            if str(k).strip() and str(v) != "":
                                headers[str(k)] = str(v)
                                hit = True
                except Exception:                        # noqa: BLE001
                    pass
            if hit:
                used.append(p.id)
        return u, used, headers

    def theme_css(self):
        out = []
        for p in self.plugins.values():
            if p.scope != "global" or not self.enabled(p):
                continue
            fn = p.fn("theme")
            try:
                if fn:
                    out.append(fn(self.values(p)) or "")
                elif p.module is not None and getattr(p.module, "CSS", ""):
                    out.append(p.module.CSS)
            except Exception:                            # noqa: BLE001
                continue
        return "\n".join(x for x in out if x)

    def toolbar_buttons(self):
        out = []
        for p in self.plugins.values():
            if not self.enabled(p):
                continue
            for b in p.buttons:
                out.append({
                    "plugin": p.id,
                    "action": b.get("action") or b.get("id") or "",
                    "label": b.get("label") or p.name,
                    "title": b.get("title") or p.description,
                    "icon": b.get("icon") or "",
                    "confirm": b.get("confirm") or "",
                })
        return out

    def action(self, pid, action, params=None):
        p = self.plugins.get(pid)
        if not p:
            return {"ok": False, "error": "找不到插件 %s" % pid}
        if not self.enabled(p):
            return {"ok": False, "error": "插件未启用"}
        fn = p.fn("on_button")
        if not fn:
            return {"ok": False, "error": "该插件没有实现按钮"}
        try:
            r = fn(action, self.values(p), params or {}) or {}
            if not isinstance(r, dict):
                r = {"ok": True, "message": str(r)}
            r.setdefault("ok", True)
            return r
        except Exception as e:                           # noqa: BLE001
            return {"ok": False, "error": str(e)}

    def public(self):
        items = []
        for p in self.plugins.values():
            st = self.state(p)
            items.append({
                "id": p.id,
                "name": p.name,
                "version": p.version,
                "author": p.author,
                "description": p.description,
                "scope": p.scope,
                "enabled": st["enabled"],
                "match": st["match"],
                "schema": p.schema,
                "values": self.values(p),
                "buttons": p.buttons,
                "error": p.error,
            })
        return items