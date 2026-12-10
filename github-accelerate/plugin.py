# -*- coding: utf-8 -*-
"""GitHub 加速下载

把 GitHub 的文件链接改写成「加速前缀 + 原链接」，例如：

    https://github.com/user/repo/releases/download/v1.0.0/app.zip
 -> https://fastgit.cc/https://github.com/user/repo/releases/download/v1.0.0/app.zip

只认文件，不认网页：仓库主页、/blob/、/tree/、issue、PR 一律原样返回。
"""

import re
from urllib.parse import urlparse

# 这些域名下的东西都是文件
FILE_HOSTS = (
    "raw.githubusercontent.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
    "gist.githubusercontent.com",
)

# github.com 上属于「文件下载」的路径
FILE_PATH = re.compile(
    r"^/[^/]+/[^/]+/(releases/download|releases/expanded_assets|archive|raw|suites)/",
    re.I,
)


def is_file_url(url):
    try:
        u = urlparse(url)
    except Exception:                                   # noqa: BLE001
        return False
    host = (u.hostname or "").lower()
    if host in FILE_HOSTS:
        return True
    if host in ("github.com", "www.github.com"):
        return bool(FILE_PATH.match(u.path or ""))
    return False


def _already(url, prefix):
    return url.lower().startswith(prefix.lower())


def transform_url(url, settings, ctx):
    prefix = (settings.get("prefix") or "").strip()
    if not prefix:
        return url
    if not prefix.endswith("/"):
        prefix += "/"
    if _already(url, prefix):
        return url                        # 已经加速过，别套娃

    # 额外站点：命中就不再判断是不是文件
    extra = [x.strip() for x in (settings.get("extra_hosts") or "").splitlines() if x.strip()]
    if extra:
        import fnmatch
        plain = re.sub(r"^https?://", "", url, flags=re.I)
        if any(fnmatch.fnmatchcase(plain.lower(), p.lower()) for p in extra):
            return prefix + url

    if not is_file_url(url):
        return url                        # 只允许文件

    if settings.get("keep_scheme", True):
        target = url
    else:
        target = re.sub(r"^https?://", "", url, flags=re.I)
    return prefix + target


def headers(settings, ctx):
    h = {}
    ua = (settings.get("user_agent") or "").strip()
    if ua:
        h["User-Agent"] = ua
    ck = (settings.get("cookie") or "").strip()
    if ck:
        h["Cookie"] = ck
    ref = (settings.get("referer") or "").strip()
    if ref:
        h["Referer"] = ref
    return h