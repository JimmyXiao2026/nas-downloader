# -*- coding: utf-8 -*-
"""夸克直链：只补请求头，不改链接。

夸克的 CDN 会校验三样东西，缺任意一样都返回 403：
  1. 客户端 UA（quark-cloud-drive/...）
  2. Referer: https://pan.quark.cn/
  3. Cookie（至少 __puus）

IDM 能下是因为 LinkSwift 把这三样一起推给它了。这里做同样的事。
"""

DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) quark-cloud-drive/2.5.20 Chrome/100.0.4896.160 "
              "Electron/18.3.5.4-b478491100 Safari/537.36 Channel/pckk_other_ch")


def _g(values, key, default=""):
    v = (values or {}).get(key)
    if v is None:
        v = default
    return str(v).strip()


def transform_url(url, values, ctx):
    """链接原样返回；headers() 才是这个插件干活的地方。"""
    return url


def headers(values, ctx):
    h = {}

    # LinkSwift 推给 IDM 的 Request Headers 就是这个组合（standHeaders + 任务自带头）
    h["Accept"] = "*/*"

    ua = _g(values, "user_agent") or DEFAULT_UA
    h["User-Agent"] = ua

    referer = _g(values, "referer")
    if referer:
        h["Referer"] = referer

    origin = _g(values, "origin")
    if origin:
        h["Origin"] = origin

    cookie = _g(values, "cookie")
    if cookie:
        # 用户可能整条粘进来，带 Cookie: 前缀也能用
        if cookie.lower().startswith("cookie:"):
            cookie = cookie.split(":", 1)[1].strip()
        h["Cookie"] = cookie

    return h