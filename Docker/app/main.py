# -*- coding: utf-8 -*-
"""NAS 下载器 —— HTTP API 服务"""

import os

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

import auth
from downloader import Engine
from pluginhost import PluginManager

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.getenv("DATA_DIR", os.path.join(BASE, "data"))
DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", os.path.join(BASE, "downloads"))
MAX_ACTIVE = int(os.getenv("MAX_ACTIVE", "2"))
SEGMENTS = int(os.getenv("SEGMENTS", "32"))
PORT = int(os.getenv("PORT", "6800"))

engine = Engine(DATA_DIR, DOWNLOAD_DIR, MAX_ACTIVE, SEGMENTS)
plugins = PluginManager(os.path.join(BASE, "plugins"), DATA_DIR)
sessions = auth.Sessions(DATA_DIR)

app = FastAPI(title="NAS Downloader", docs_url=None, redoc_url=None)

app.mount("/static", StaticFiles(directory=os.path.join(BASE, "static")), name="static")

PUBLIC = {"/api/login", "/favicon.ico", "/login"}


def current_user(request: Request):
    """会话身份：优先 cookie，也接受 Authorization: Bearer 和 ?token=

    Bearer 这条是给油猴脚本/第三方客户端用的——跨站请求拿不到 cookie，
    所以登录接口会把同一个 token 一起返回，由调用方自己带。
    """
    token = request.cookies.get(auth.COOKIE, "")
    if not token:
        h = (request.headers.get("authorization") or "").strip()
        if h[:7].lower() == "bearer ":
            token = h[7:].strip()
    if not token:
        token = request.query_params.get("token") or ""
    return sessions.user(token)


def me(request: Request) -> str:
    """当前账户名；认证关闭时返回空串（单用户模式）"""
    if not auth.enabled():
        return ""
    u = current_user(request)
    if not u:
        raise HTTPException(401, "未登录")
    return u


@app.middleware("http")
async def guard(request: Request, call_next):
    if not auth.enabled():
        return await call_next(request)
    path = request.url.path
    if path in PUBLIC:
        return await call_next(request)
    cookie_token = request.cookies.get(auth.COOKIE, "")
    query_token = request.query_params.get("token") or ""
    if current_user(request):
        resp = await call_next(request)
        if path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        # 用 ?token= 打开页面（油猴推送后自动跳转）时，把 token 落成 cookie，
        # 之后的页面请求就不用再带参数了
        if query_token and not sessions.user(cookie_token):
            resp.set_cookie(auth.COOKIE, query_token, max_age=auth.SESSION_DAYS * 86400,
                            httponly=True, samesite="lax", path="/")
        return resp
    if path.startswith("/api/"):
        return JSONResponse({"detail": "未登录"}, status_code=401)
    return HTMLResponse(auth.LOGIN_PAGE, status_code=200,
                        headers={"Cache-Control": "no-store"})


@app.post("/api/login")
async def login(request: Request, payload: dict = Body(...)):
    if not auth.enabled():
        return {"ok": True}
    ip = (request.client.host if request.client else "") or "-"
    if auth.too_many(ip):
        raise HTTPException(429, "尝试次数过多，请稍后再试")
    user = (payload.get("username") or "").strip()
    pwd = payload.get("password") or ""
    ok, msg = auth.dsm_login(user, pwd)
    if not ok:
        auth.record_fail(ip)
        raise HTTPException(401, msg or "登录失败")
    auth.clear_fail(ip)
    token = sessions.create(user)
    resp = JSONResponse({"ok": True, "user": user, "token": token})
    resp.set_cookie(auth.COOKIE, token, max_age=auth.SESSION_DAYS * 86400,
                    httponly=True, samesite="lax", path="/")
    return resp


@app.post("/api/logout")
async def logout(request: Request):
    sessions.drop(request.cookies.get(auth.COOKIE, ""))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE, path="/")
    return resp


@app.get("/api/whoami")
def whoami(request: Request):
    return {"user": current_user(request) or "", "auth": auth.enabled()}


@app.get("/")
def index():
    return FileResponse(os.path.join(BASE, "static", "index.html"),
                        headers={"Cache-Control": "no-cache"})


@app.get("/login")
def login_page():
    """书签/登录入口：已登录就回主页，否则给登录页"""
    return HTMLResponse(auth.LOGIN_PAGE, headers={"Cache-Control": "no-store"})


FAVICON_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
    b'<rect x="2.2" y="2.2" width="19.6" height="19.6" rx="5" fill="#2d7ff9"/>'
    b'<path d="M12 6.6v8.2m0 0 3.2-3.2M12 14.8 8.8 11.6" stroke="#fff" '
    b'stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" fill="none"/>'
    b'<path d="M6.8 17.6h10.4" stroke="#fff" stroke-width="1.9" '
    b'stroke-linecap="round"/></svg>')


@app.get("/favicon.ico")
def favicon():
    return Response(FAVICON_SVG, media_type="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=86400"})


# --------------------------------------------------------------------------- #
@app.get("/api/config")
def config(request: Request):
    u = me(request)
    return {"download_dir": engine.download_dir,
            "last_dir": engine.last_dir(u),
            "max_active": engine.max_active,
            "segments": engine.default_segments}


@app.get("/api/options")
def get_options():
    return engine.get_options()


@app.post("/api/options")
def save_options(payload: dict = Body(...)):
    try:
        return engine.save_options(payload.get("default_segments"),
                                   payload.get("site_rules") or [],
                                   payload.get("max_active"),
                                   payload.get("user_agent") or "")
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/tasks")
def list_tasks(request: Request):
    return engine.list_tasks(me(request))


# --------------------------------------------------------------------------- #
# 插件
# --------------------------------------------------------------------------- #
@app.get("/api/plugins")
def get_plugins():
    return {"items": plugins.public(),
            "theme": plugins.theme_css(),
            "buttons": plugins.toolbar_buttons()}


@app.post("/api/plugins/{pid}")
def save_plugin(pid: str, payload: dict = Body(...)):
    if pid not in plugins.plugins:
        raise HTTPException(404, "找不到插件 %s" % pid)
    plugins.save(pid, payload)
    return {"ok": True, "items": plugins.public(),
            "theme": plugins.theme_css(),
            "buttons": plugins.toolbar_buttons()}


@app.post("/api/plugins/{pid}/action")
def plugin_action(pid: str, payload: dict = Body(default={})):
    r = plugins.action(pid, payload.get("action") or "", payload.get("params") or {})
    if not r.get("ok"):
        return r
    r["items"] = plugins.public()
    return r


@app.post("/api/plugin-preview")
def plugin_preview(payload: dict = Body(...)):
    """预览一批链接会被改写成什么样（新建任务对话框用）"""
    urls = payload.get("urls") or []
    if isinstance(urls, str):
        urls = urls.replace("\r", "\n").split("\n")
    out = []
    for raw in urls[:200]:
        u = (raw or "").strip()
        if not u:
            continue
        nu, used, hdrs = plugins.apply_url(u)
        out.append({"from": u, "to": nu, "plugins": used,
                    "headers": sorted(hdrs.keys())})
    return {"items": out}


@app.post("/api/tasks")
def add_tasks(request: Request, payload: dict = Body(...)):
    u = me(request)
    urls = payload.get("urls") or []
    if isinstance(urls, str):
        urls = [x for x in urls.replace("\r", "\n").split("\n")]
    folder = (payload.get("dir") or "").strip() or None
    if folder:
        folder = os.path.abspath(os.path.expanduser(folder))
    ids = engine.add_tasks(urls, folder, u, resolver=plugins.apply_url)
    if not ids:
        raise HTTPException(400, "没有有效的下载链接")
    if folder:
        engine.set_last_dir(u, folder)
    return {"added": len(ids), "ids": ids}


@app.post("/api/tasks/stop")
def stop_tasks(request: Request, payload: dict = Body(...)):
    u = me(request)
    n = sum(1 for tid in payload.get("ids") or [] if engine.stop(tid, owner=u))
    return {"stopped": n}


@app.post("/api/tasks/resume")
def resume_tasks(request: Request, payload: dict = Body(...)):
    u = me(request)
    n = sum(1 for tid in payload.get("ids") or [] if engine.resume(tid, u))
    return {"resumed": n}


@app.post("/api/tasks/stop_all")
def stop_all(request: Request):
    return {"stopped": engine.stop_all(me(request))}


@app.post("/api/tasks/delete")
def delete_tasks(request: Request, payload: dict = Body(...)):
    u = me(request)
    ids = payload.get("ids") or []
    if not ids:
        raise HTTPException(400, "没有选中任务")
    return {"deleted": engine.delete(ids, bool(payload.get("remove_files", True)), u)}


@app.post("/api/tasks/delete_completed")
def delete_completed(request: Request, payload: dict = Body(default={})):
    u = me(request)
    remove = True if payload is None else bool(payload.get("remove_files", True))
    return {"deleted": engine.delete_completed(remove, u)}


@app.post("/api/tasks/rename")
def rename_task(request: Request, payload: dict = Body(...)):
    try:
        engine.rename(payload.get("id"), payload.get("name") or "", me(request))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/tasks/move")
def move_tasks(request: Request, payload: dict = Body(...)):
    u = me(request)
    ids = payload.get("ids") or []
    target = (payload.get("dir") or "").strip()
    if not ids:
        raise HTTPException(400, "没有选中任务")
    if not target:
        raise HTTPException(400, "请填写目标目录")
    try:
        n = engine.move(ids, target, u)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"moved": n}


# --------------------------------------------------------------------------- #
@app.get("/api/ls")
def ls(path: str = ""):
    p = os.path.abspath(os.path.expanduser(path or engine.download_dir))
    if not os.path.isdir(p):
        raise HTTPException(400, "目录不存在：%s" % p)
    dirs, files = [], []
    try:
        entries = list(os.scandir(p))
    except PermissionError:
        raise HTTPException(403, "没有访问权限")
    for e in sorted(entries, key=lambda x: (not x.is_dir(), x.name.lower())):
        if e.name.startswith("@") or e.name == "#recycle":
            continue
        if e.is_dir():
            dirs.append({"name": e.name, "path": e.path})
        else:
            try:
                size = e.stat().st_size
            except OSError:
                size = 0
            files.append({"name": e.name, "path": e.path, "size": size})
    return {"path": p, "parent": os.path.dirname(p) or p,
            "dirs": dirs, "files": files}


@app.get("/api/file/{tid}")
def get_file(request: Request, tid: int, download: int = 0):
    row = engine._row(tid, me(request))
    if not row:
        raise HTTPException(404, "任务不存在")
    path = row["path"]
    if not os.path.isfile(path):
        raise HTTPException(404, "文件不存在或尚未下载完成")
    return FileResponse(
        path,
        filename=os.path.basename(path),
        content_disposition_type="attachment" if download else "inline",
    )


@app.get("/api/raw")
def get_raw(path: str):
    p = os.path.abspath(path)
    if not os.path.isfile(p):
        raise HTTPException(404, "文件不存在")
    return FileResponse(p, filename=os.path.basename(p), content_disposition_type="inline")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=PORT)