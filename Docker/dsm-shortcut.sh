#!/bin/sh
# ---------------------------------------------------------------------------
# 在 DSM 主菜单里注册「NAS 下载器」快捷方式（点开后在新标签页打开 Web UI）
#
# 用法（在 NAS 上以 root 执行）：
#   sudo sh dsm-shortcut.sh                       # 默认 http://本机IP:6800/
#   sudo sh dsm-shortcut.sh http://192.168.1.9:6800/
#
# 说明：
#   1. 应用目录放在 /var/packages/NASDownloader/target/ui，
#      再软链到 /usr/syno/synoman/webman/3rdparty/NASDownloader（DSM 套件标准布局）；
#   2. 重新登录 DSM 后，主菜单里就有「NAS 下载器」，可直接拖到桌面；
#   3. DSM 只允许已安装套件使用自定义图标，所以这里显示的是系统默认图标。
#      想换图标就需要打包成 .spk 安装，不是改配置能解决的。
# ---------------------------------------------------------------------------
set -e

URL="${1:-http://$(hostname -i 2>/dev/null || echo 127.0.0.1):6800/}"
APP=NASDownloader
PKG=/var/packages/$APP/target/ui
WEB=/usr/syno/synoman/webman/3rdparty/$APP

mkdir -p "$PKG/images"

cat > "$PKG/config" <<EOF
{".url": {"SYNO.SDS.NASDownloader": {"type": "url", "url": "$URL", "icon": "images/icon.png", "title": "NAS 下载器", "desc": "IDM 风格多线程分片下载器", "allUsers": true}}}
EOF

cat > "$PKG/index.conf" <<EOF
{"app": "SYNO.SDS.NASDownloader", "title": "NAS 下载器", "desc": "IDM 风格多线程分片下载器", "stringset": "", "keywords": ["download", "downloader", "idm"]}
EOF

ln -sfn "$PKG" "$WEB"
chmod -R 755 "$PKG"

/usr/syno/bin/synosystemctl restart nginx >/dev/null 2>&1 || true
echo "已注册：$URL"
echo "重新登录 DSM，主菜单里会出现「NAS 下载器」。"