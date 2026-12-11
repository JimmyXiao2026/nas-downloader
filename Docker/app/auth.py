# -*- coding: utf-8 -*-
"""DSM 账户登录

登录时把账号密码交给 DSM 自己的 WebAPI 校验（SYNO.API.Auth），
通过后签发本地会话 cookie，不保存用户密码。

环境变量：
  AUTH_MODE    dsm（默认）| off —— off 时完全跳过认证
  DSM_URL      DSM 的地址，默认 http://172.17.0.1:5000（Docker bridge 网关，即 NAS 本机）
"""

import json
import os
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

AUTH_MODE = (os.getenv("AUTH_MODE", "dsm") or "dsm").strip().lower()
DSM_URL = (os.getenv("DSM_URL", "http://172.17.0.1:5000") or "").rstrip("/")
SESSION_DAYS = int(os.getenv("SESSION_DAYS", "14"))
COOKIE = "nd_auth"

# DSM 常见错误码 -> 中文提示
DSM_ERRORS = {
    400: "账号或密码错误",
    401: "账号或密码错误",
    402: "该账号没有权限",
    403: "该账号开启了两步验证，请改用未开启两步验证的账号",
    404: "该账号两步验证未通过",
    406: "账号被锁定",
    407: "密码已过期，请先在 DSM 里修改密码",
}

FAIL_LIMIT = 6          # 同一 IP 连续失败次数
FAIL_WINDOW = 300       # 统计窗口（秒）
_fails = {}
_fail_lock = threading.Lock()


def enabled() -> bool:
    return AUTH_MODE != "off"


# --------------------------------------------------------------------------- #
# 往 DSM 校验
# --------------------------------------------------------------------------- #
def dsm_login(username: str, password: str):
    """返回 (ok, 消息)。成功时不残留 DSM 会话。"""
    if not username or not password:
        return False, "请输入账号和密码"
    q = urllib.parse.urlencode({
        "api": "SYNO.API.Auth", "version": "6", "method": "login",
        "account": username, "passwd": password,
        "session": "NASDownloader", "format": "sid",
    })
    try:
        with urllib.request.urlopen(DSM_URL + "/webapi/auth.cgi?" + q, timeout=8) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return False, "DSM 返回 HTTP %s，请检查 DSM_URL 配置" % e.code
    except Exception as e:                                   # noqa: BLE001
        return False, "连接不上 DSM（%s），请检查 DSM_URL 配置" % type(e).__name__

    if data.get("success"):
        sid = (data.get("data") or {}).get("sid") or ""
        if not sid:
            return False, "DSM 未返回会话"
        try:
            ok, msg = _in_admin_group(sid, username)
        finally:
            _dsm_logout(sid)
        return ok, msg
    code = ((data.get("error") or {}).get("code")) or 400
    return False, DSM_ERRORS.get(int(code), "登录失败（DSM 错误码 %s）" % code)


ADMIN_GROUP = (os.getenv("ADMIN_GROUP", "administrators") or "administrators").strip()


def _in_admin_group(sid: str, username: str):
    """只有 administrators 组成员能进。

    查询接口本身需要管理员权限：非管理员调用会被拒，正好也算"不是管理员"。
    """
    q = urllib.parse.urlencode({
        "api": "SYNO.Core.Group.Member", "version": "1", "method": "list",
        "group": ADMIN_GROUP, "limit": "4096", "offset": "0",
    })
    try:
        req = urllib.request.Request(DSM_URL + "/webapi/entry.cgi?" + q,
                                     headers={"Cookie": "id=" + sid})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return False, "只有 %s 组的账号可以使用本应用" % ADMIN_GROUP
        return False, "查询账号权限失败（HTTP %s）" % e.code
    except Exception as e:                                   # noqa: BLE001
        return False, "查询账号权限失败（%s）" % type(e).__name__

    if not data.get("success"):
        code = ((data.get("error") or {}).get("code")) or 0
        if code in (105, 106, 119, 402):      # 无权限
            return False, "只有 %s 组的账号可以使用本应用" % ADMIN_GROUP
        return False, "只有 %s 组的账号可以使用本应用" % ADMIN_GROUP
    users = (data.get("data") or {}).get("users") or []
    names = {(u.get("name") or "").strip().lower() for u in users}
    if username.strip().lower() in names:
        return True, ""
    return False, "只有 %s 组的账号可以使用本应用" % ADMIN_GROUP


def _dsm_logout(sid: str):
    """用完即销，避免占满 DSM 的会话数"""
    try:
        q = urllib.parse.urlencode({"api": "SYNO.API.Auth", "version": "6",
                                    "method": "logout", "session": "NASDownloader"})
        req = urllib.request.Request(DSM_URL + "/webapi/entry.cgi?" + q,
                                     headers={"Cookie": "id=" + sid})
        urllib.request.urlopen(req, timeout=5).read()
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 本地会话
# --------------------------------------------------------------------------- #
class Sessions:
    def __init__(self, data_dir: str):
        os.makedirs(data_dir, exist_ok=True)
        self.db = sqlite3.connect(os.path.join(data_dir, "tasks.db"),
                                  check_same_thread=False)
        self.lock = threading.RLock()
        with self.lock:
            self.db.execute("""CREATE TABLE IF NOT EXISTS sessions (
                token   TEXT PRIMARY KEY,
                user    TEXT NOT NULL,
                created REAL NOT NULL,
                expires REAL NOT NULL
            )""")
            self.db.commit()

    def create(self, user: str) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self.lock:
            self.db.execute("DELETE FROM sessions WHERE expires < ?", (now,))
            self.db.execute("INSERT INTO sessions(token,user,created,expires) "
                            "VALUES(?,?,?,?)",
                            (token, user, now, now + SESSION_DAYS * 86400))
            self.db.commit()
        return token

    def user(self, token: str):
        if not token:
            return None
        with self.lock:
            r = self.db.execute("SELECT user, expires FROM sessions WHERE token=?",
                                (token,)).fetchone()
        if not r or r[1] < time.time():
            return None
        return r[0]

    def drop(self, token: str):
        with self.lock:
            self.db.execute("DELETE FROM sessions WHERE token=?", (token,))
            self.db.commit()


# --------------------------------------------------------------------------- #
# 失败限速
# --------------------------------------------------------------------------- #
def too_many(ip: str) -> bool:
    now = time.time()
    with _fail_lock:
        marks = [t for t in _fails.get(ip, []) if now - t < FAIL_WINDOW]
        _fails[ip] = marks
        return len(marks) >= FAIL_LIMIT


def record_fail(ip: str):
    with _fail_lock:
        _fails.setdefault(ip, []).append(time.time())


def clear_fail(ip: str):
    with _fail_lock:
        _fails.pop(ip, None)


# --------------------------------------------------------------------------- #
# 登录页
# --------------------------------------------------------------------------- #
LOGIN_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录 · NAS 下载器</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAyNCAyNCI+PHJlY3QgeD0iMi4yIiB5PSIyLjIiIHdpZHRoPSIxOS42IiBoZWlnaHQ9IjE5LjYiIHJ4PSI1IiBmaWxsPSIjMmQ3ZmY5Ii8+PHBhdGggZD0iTTEyIDYuNnY4LjJtMCAwIDMuMi0zLjJNMTIgMTQuOCA4LjggMTEuNiIgc3Ryb2tlPSIjZmZmIiBzdHJva2Utd2lkdGg9IjEuOSIgc3Ryb2tlLWxpbmVjYXA9InJvdW5kIiBzdHJva2UtbGluZWpvaW49InJvdW5kIiBmaWxsPSJub25lIi8+PHBhdGggZD0iTTYuOCAxNy42aDEwLjQiIHN0cm9rZT0iI2ZmZiIgc3Ryb2tlLXdpZHRoPSIxLjkiIHN0cm9rZS1saW5lY2FwPSJyb3VuZCIvPjwvc3ZnPg==">
<style>
  * { box-sizing: border-box; }
  body { margin:0; height:100vh; display:flex; align-items:center; justify-content:center;
         background:linear-gradient(160deg,#eef2f6,#dfe6ed);
         font:13px/1.6 "Segoe UI","Microsoft YaHei",system-ui,sans-serif; color:#2c3e50; }
  .card { width:340px; background:#fff; border:1px solid #c9d3dc; border-radius:6px;
          box-shadow:0 10px 30px rgba(40,60,80,.14); overflow:hidden; }
  .head { display:flex; align-items:center; gap:9px; padding:12px 16px;
          background:linear-gradient(#f7f9fb,#e9eef3); border-bottom:1px solid #d6dce2;
          font-weight:600; font-size:14px; }
  .head svg { width:20px; height:20px; }
  .body { padding:18px 16px 8px; }
  label { display:block; font-size:12px; color:#5f6f7d; margin:0 0 5px; }
  input { width:100%; padding:8px 10px; border:1px solid #bcc6d0; border-radius:4px;
          font-size:13px; outline:none; background:#fff; margin-bottom:13px; }
  input:focus { border-color:#2d7ff9; box-shadow:0 0 0 3px rgba(45,127,249,.13); }
  .foot { display:flex; align-items:center; justify-content:space-between;
          padding:0 16px 16px; }
  .warn { color:#c9302c; font-size:12px; min-height:17px; }
  button { padding:8px 22px; border:1px solid #1f6fe0; border-radius:4px; cursor:pointer;
           background:linear-gradient(#3f8dfa,#2d7ff9); color:#fff; font-size:13px; }
  button:disabled { opacity:.6; cursor:default; }
  .tip { padding:0 16px 14px; font-size:11px; color:#8b96a0; }
</style></head><body>
<div class="card">
  <div class="head">
    <svg viewBox="0 0 24 24"><rect x="2.2" y="2.2" width="19.6" height="19.6" rx="5"
      fill="#2d7ff9"/><path d="M12 6.6v8.2m0 0 3.2-3.2M12 14.8 8.8 11.6"
      stroke="#fff" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"
      fill="none"/><path d="M6.8 17.6h10.4" stroke="#fff" stroke-width="1.9"
      stroke-linecap="round"/></svg>
    NAS 下载器
  </div>
  <form class="body" id="f" autocomplete="on">
    <label for="u">DSM 账号</label>
    <input id="u" name="username" autocomplete="username" autofocus>
    <label for="p">密码</label>
    <input id="p" name="password" type="password" autocomplete="current-password">
  </form>
  <div class="foot">
    <span class="warn" id="w"></span>
    <button id="b">登录</button>
  </div>
  <div class="tip">使用群晖 DSM 的账号密码登录，本应用不保存密码。</div>
</div>
<script>
  const b = document.getElementById('b'), w = document.getElementById('w');
  async function go() {
    const u = document.getElementById('u').value.trim();
    const p = document.getElementById('p').value;
    if (!u || !p) { w.textContent = '请填写账号和密码'; return; }
    b.disabled = true; w.textContent = '';
    try {
      const r = await fetch('/api/login', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({username: u, password: p})
      });
      const d = await r.json().catch(() => ({}));
      if (r.ok && d.ok) {
        // 保留地址栏参数（比如推送过来的 ?add=...），登录完直接回到那一步
        const back = (location.pathname === '/login' || location.pathname === '/login/')
          ? '/' : (location.pathname + location.search);
        location.replace(back);
        return;
      }
      w.textContent = d.detail || '登录失败';
    } catch (e) { w.textContent = '网络错误'; }
    b.disabled = false;
  }
  b.addEventListener('click', go);
  document.getElementById('f').addEventListener('submit', (e) => { e.preventDefault(); go(); });
  ['u', 'p'].forEach((id) => document.getElementById(id).addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); if (!b.disabled) go(); }
  }));
</script>
</body></html>"""