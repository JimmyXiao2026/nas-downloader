# -*- coding: utf-8 -*-
"""打包发布：把部署需要的文件打成 zip，输出到 ../发布/

用法：python build_release.py [版本号]
      python build_release.py 1.0.1
"""
import os
import sys
import zipfile

BASE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(os.path.dirname(BASE), "发布")

INCLUDE_FILES = ["deploy.py", "发布.bat", "README.md", "docker-compose.yml"]
INCLUDE_DIRS = ["Docker"]
# 插件在仓库根，打包时要放回 Docker/app/plugins/，和部署后的结构一致
PLUGIN_DIR = "plugins"
PLUGIN_TARGET = "Docker/app/plugins"

# 不打包的东西
SKIP_NAMES = {"__pycache__", ".DS_Store", "data", "downloads"}
SKIP_EXT = {".pyc", ".pyo", ".part", ".log"}


def main():
    ver = sys.argv[1] if len(sys.argv) > 1 else "1.0.0"
    os.makedirs(OUT_DIR, exist_ok=True)
    zpath = os.path.join(OUT_DIR, "NAS下载器-v%s.zip" % ver)

    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for name in ("deploy.py", "发布.bat", "README.md"):
            src = os.path.join(BASE, name)
            if os.path.exists(src):
                z.write(src, name)

        for d in INCLUDE_DIRS:
            root = os.path.join(BASE, d)
            if not os.path.isdir(root):
                continue
            for cur, dirs, files in os.walk(root):
                dirs[:] = [x for x in dirs if x not in SKIP_NAMES]
                for f in files:
                    if f in SKIP_NAMES or os.path.splitext(f)[1] in SKIP_EXT:
                        continue
                    full = os.path.join(cur, f)
                    rel = os.path.relpath(full, BASE).replace(os.sep, "/")
                    z.write(full, rel)

        # 插件：plugins/<插件 id>/... → Docker/app/plugins/<插件 id>/...
        proot = os.path.join(BASE, PLUGIN_DIR)
        if os.path.isdir(proot):
            for cur, dirs, files in os.walk(proot):
                dirs[:] = [x for x in dirs if x not in SKIP_NAMES]
                for f in files:
                    if f in SKIP_NAMES or os.path.splitext(f)[1] in SKIP_EXT:
                        continue
                    full = os.path.join(cur, f)
                    rel = os.path.relpath(full, proot).replace(os.sep, "/")
                    z.write(full, PLUGIN_TARGET + "/" + rel)

    size = os.path.getsize(zpath) / 1024.0
    print("已生成：%s（%.1f KB）" % (zpath, size))
    with zipfile.ZipFile(zpath) as z:
        for n in z.namelist():
            print("  ", n)


if __name__ == "__main__":
    main()