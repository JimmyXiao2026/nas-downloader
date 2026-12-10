# -*- coding: utf-8 -*-
"""NAS 下载器 · 一键发布脚本

用法：双击同目录下的「发布.bat」，或 python deploy.py
      命令行测试：python deploy.py --dir /volume1/xxx --no-browser

下面 CONFIG 里改参数即可，不用动后面的代码。
"""

import base64
import getpass
import os
import posixpath
import shlex
import sys
import time
import urllib.error
import urllib.request
import webbrowser

try:
    import msvcrt  # Windows 下读方向键
except ImportError:  # 非 Windows
    msvcrt = None

# =========================================================================== #
# 配置区：改这里（也可以不改，用环境变量或命令行参数覆盖）
#
#   环境变量：NAS_HOST / NAS_SSH_PORT / NAS_USER / NAS_PASSWORD / NAS_PORT
#   命令行  ：python deploy.py --host 10.0.0.5 --user admin
#
# 密码不要写死在文件里：留空时运行会提示输入（不回显）。
# =========================================================================== #
CONFIG = {
    "host": os.getenv("NAS_HOST", "192.168.1.10"),        # NAS 内网 IP
    "ssh_port": int(os.getenv("NAS_SSH_PORT", "22")),     # SSH 端口
    "user": os.getenv("NAS_USER", "admin"),               # DSM 账号，必须在 administrators 组
    "password": os.getenv("NAS_PASSWORD", ""),            # 留空则运行时提示输入
    "port": int(os.getenv("NAS_PORT", "6800")),           # 部署端口（容器对外）
    "base_image": os.getenv("NAS_BASE_IMAGE", ""),        # 留空自动试镜像源
    "plugins": os.getenv("NAS_PLUGINS", ""),              # 插件目录，留空自动找
}

DEFAULT_DIR = "/volume1"          # TUI 初始目录
APP_NAME = "NASDownloader"        # 在所选目录下建的部署子文件夹
DOWNLOAD_SUBDIR = "Downloads"     # 下载文件默认保存到 <所选目录>/Downloads
CONTAINER = "nas-downloader"
IMAGE = "nas-downloader:1.0"
MAX_ACTIVE = 2
SEGMENTS = 32

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BUILD_CONTEXT = os.path.join(BASE_DIR, "Docker")

IMAGE_MIRRORS = [
    "docker.m.daocloud.io/library/python:3.11-slim",
    "docker.1ms.run/library/python:3.11-slim",
    "docker.1panel.live/library/python:3.11-slim",
    "python:3.11-slim",
]

FILES = [
    "Dockerfile",
    ".dockerignore",
    "requirements.txt",
    "docker-compose.yml",
    "app/main.py",
    "app/auth.py",
    "app/downloader.py",
    "app/pluginhost.py",
    "app/static/index.html",
]


def plugin_root():
    """插件目录在哪

    本体（本仓库）不含插件，插件在独立的 plugins 分支里（分支根下一层就是各插件文件夹）：
      1. --plugins 参数或环境变量 NAS_PLUGINS 指定
      2. 本仓库根下的 plugins/（如果当前分支恰好带插件）
      3. 同级 worktree：../插件（git worktree add ../插件 plugins 检出的目录）
    """
    here = os.path.dirname(BASE_DIR)
    cands = []
    if CONFIG.get("plugins"):
        cands.append(CONFIG["plugins"])
    env = os.getenv("NAS_PLUGINS", "").strip()
    if env:
        cands.append(env)
    cands.append(os.path.join(BASE_DIR, "plugins"))
    cands.append(os.path.join(here, "插件"))
    cands.append(os.path.join(here, "插件", "plugins"))
    for p in cands:
        if p and os.path.isdir(p):
            return os.path.abspath(p)
    return None


def plugin_files():
    """返回 (本地路径, 远端相对路径) 列表，落点是容器的 app/plugins/<插件 id>/

    只认「直接子目录 + 里面有 plugin.json」的文件夹，README、.git 之类不会被带上去。
    """
    root = plugin_root()
    out = []
    if not root:
        return out
    for name in sorted(os.listdir(root)):
        pdir = os.path.join(root, name)
        if name.startswith(".") or not os.path.isdir(pdir):
            continue
        if not os.path.isfile(os.path.join(pdir, "plugin.json")):
            continue
        for dirpath, dirs, files in os.walk(pdir):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for fn in sorted(files):
                if fn.endswith((".pyc", ".pyo")):
                    continue
                local = os.path.join(dirpath, fn)
                rel = os.path.relpath(local, root).replace(os.sep, "/")
                out.append((local, "app/plugins/" + rel))
    return sorted(out, key=lambda x: x[1])

# =========================================================================== #
# 输出
# =========================================================================== #
CYAN, GREEN, YELLOW, RED, DIM, RESET = (
    "\033[36m", "\033[32m", "\033[33m", "\033[31m", "\033[2m", "\033[0m")

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def say(msg=""):
    print(msg, flush=True)


def step(msg):
    print("\n%s▶ %s%s" % (CYAN, msg, RESET), flush=True)


def ok(msg):
    print("  %s✔%s %s" % (GREEN, RESET, msg), flush=True)


def warn(msg):
    print("  %s!%s %s" % (YELLOW, RESET, msg), flush=True)


def bad(msg):
    print("  %s✘%s %s" % (RED, RESET, msg), flush=True)


class DeployError(Exception):
    """带建议的失败"""

    def __init__(self, msg, hint=""):
        Exception.__init__(self, msg)
        self.msg = msg
        self.hint = hint


# =========================================================================== #
# 依赖
# =========================================================================== #
def ensure_paramiko():
    try:
        import paramiko  # noqa: F401
        return
    except ImportError:
        pass
    warn("缺少 paramiko，正在自动安装……")
    import subprocess
    for idx in ("https://mirrors.aliyun.com/pypi/simple/",
                "https://pypi.tuna.tsinghua.edu.cn/simple",
                None):
        cmd = [sys.executable, "-m", "pip", "install", "paramiko"]
        if idx:
            cmd += ["-i", idx]
        if subprocess.call(cmd) == 0:
            break
    try:
        import paramiko  # noqa: F401
    except ImportError:
        raise DeployError("自动安装 paramiko 失败",
                          "请手动执行：pip install paramiko")


# =========================================================================== #
# SSH
# =========================================================================== #
class SSH:
    def __init__(self, host, port, user, password):
        self.host, self.port, self.user, self.password = host, port, user, password
        self.client = None
        self.sudo_ready = False
        self.docker = None

    # ---------------- 连接 ----------------
    def connect(self):
        import socket
        import paramiko
        self.client = paramiko.SSHClient()
        self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            self.client.connect(self.host, port=self.port, username=self.user,
                                password=self.password, timeout=12,
                                allow_agent=False, look_for_keys=False)
        except paramiko.AuthenticationException:
            raise DeployError(
                "SSH 登录失败：用户名或密码不对",
                "确认 CONFIG 里的 user / password，以及该账号能登录 DSM")
        except paramiko.BadHostKeyException:
            raise DeployError("SSH 主机密钥异常", "删除本机 known_hosts 里该 IP 的记录后重试")
        except socket.timeout:
            raise DeployError(
                "连接 %s:%s 超时" % (self.host, self.port),
                "检查 IP 是否正确、NAS 是否开机、SSH 端口是否改成 %s" % self.port)
        except ConnectionRefusedError:
            raise DeployError(
                "%s:%s 拒绝连接" % (self.host, self.port),
                "DSM 里「控制面板 > 终端机和 SNMP > 启用 SSH 功能」是否打开？端口是不是改了？")
        except OSError as e:
            raise DeployError("无法连接 %s:%s（%s）" % (self.host, self.port, e),
                              "确认和 NAS 在同一个局域网，IP 没变")
        except Exception as e:                                   # noqa: BLE001
            raise DeployError("SSH 连接失败：%s" % e,
                              "检查网络、SSH 服务、账号是否被锁定")

    def close(self):
        if self.client:
            try:
                self.client.close()
            except Exception:
                pass

    # ---------------- 执行 ----------------
    def run(self, cmd, stdin_text=None, timeout=120):
        stdin, stdout, stderr = self.client.exec_command(cmd, timeout=timeout)
        if stdin_text:
            stdin.write(stdin_text)
            try:
                stdin.flush()
            except Exception:
                pass
        try:
            stdin.channel.shutdown_write()
        except Exception:
            pass
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        rc = stdout.channel.recv_exit_status()
        return rc, out, err

    def run_sudo(self, cmd, timeout=120, retried=False):
        """以 root 执行。

        DSM 的 sudo 开了 tty_tickets，非交互会话之间不共享缓存，
        所以每次都把密码从 stdin 喂给 sudo -S，避免"第二次又要密码"。
        """
        rc, out, err = self.run("sudo -S -p '' sh -c %s" % shlex.quote(cmd),
                                stdin_text=self.password + "\n", timeout=timeout)
        wrong = ("incorrect password" in err.lower()
                 or "sorry, try again" in err.lower()
                 or "密码" in err)
        if rc != 0 and wrong and not retried:
            self.authorize_sudo(force=True)
            return self.run_sudo(cmd, timeout=timeout, retried=True)
        return rc, out, err

    # ---------------- root ----------------
    def authorize_sudo(self, force=False):
        rc, out, err = self.run("sudo -S -p '' true", stdin_text=self.password + "\n")
        if rc == 0:
            self.sudo_ready = True
            return "已用登录密码取得 root 权限"
        # 交互环境里再问一次（sudo 密码可能和登录密码不同）
        if sys.stdin and sys.stdin.isatty():
            for _ in range(2):
                warn("sudo 密码和登录密码不一致？")
                try:
                    pwd = getpass.getpass("  请输入 %s 的 sudo 密码（直接回车跳过）：" % self.user)
                except Exception:
                    break
                if not pwd:
                    break
                rc, out, err = self.run("sudo -S -p '' true", stdin_text=pwd + "\n")
                if rc == 0:
                    self.password = pwd
                    self.sudo_ready = True
                    return "已取得 root 权限"
        raise DeployError(
            "无法取得 root 权限",
            "该账号可能不在 administrators 组（DSM 控制面板 > 用户与群组 > 编辑 > 群组），"
            "或者 sudo 密码与登录密码不同")

    # ---------------- 环境检查 ----------------
    def check_admin_group(self):
        rc, out, err = self.run("id -Gn %s 2>&1" % shlex.quote(self.user))
        groups = (out or "").split()
        if rc != 0:
            warn("无法读取账号群组：%s" % (err or out).strip()[:120])
            return False
        if "administrators" not in groups:
            raise DeployError(
                "账号 %s 不在 administrators 组" % self.user,
                "DSM 控制面板 > 用户与群组 > 选中账号 > 编辑 > 群组，勾选 administrators 后重新登录")
        return True

    def find_docker(self):
        rc, out, _ = self.run("command -v docker 2>/dev/null || "
                              "ls /usr/local/bin/docker 2>/dev/null")
        path = (out or "").strip().splitlines()
        path = path[0].strip() if path else ""
        if not path:
            raise DeployError(
                "NAS 上找不到 docker 命令",
                "先在 DSM 里安装「Container Manager（原 Docker）」套件")
        self.docker = path
        rc, out, err = self.run_sudo("%s version --format '{{.Server.Version}}'" % path)
        if rc != 0:
            raise DeployError("docker 无法使用：%s" % ((err or out).strip()[:200]),
                              "确认 Container Manager 已启动，且账号有管理员权限")
        return out.strip()

    # ---------------- 文件 ----------------
    def list_dirs(self, path):
        rc, out, err = self.run(
            "ls -1p %s 2>/dev/null" % shlex.quote(path), timeout=30)
        if rc != 0:
            return []
        dirs = []
        for line in out.splitlines():
            line = line.strip()
            if line.endswith("/") and line not in ("@eaDir/",):
                dirs.append(line.rstrip("/"))
        return sorted(dirs, key=lambda s: s.lower())

    def put_file(self, local, remote):
        # 远端是 Linux，路径必须用 /，绝不能带 Windows 的 \
        remote = remote.replace("\\", "/")
        if "\\" in remote or not remote.startswith("/"):
            raise DeployError("远端路径不合法：%s" % remote,
                              "部署目标是 Linux，路径必须形如 /volume1/xxx")
        with open(local, "rb") as f:
            data = f.read()
        b64 = base64.b64encode(data).decode()
        tmp = "/tmp/.nd_upload_%d_%d.b64" % (os.getpid(), int(time.time() * 1000) % 100000)
        self.run("rm -f %s" % tmp)
        step_len = 12000
        for i in range(0, len(b64), step_len):
            chunk = b64[i:i + step_len]
            rc, _, err = self.run("printf '%%s' '%s' >> %s" % (chunk, tmp))
            if rc != 0:
                raise DeployError("上传 %s 失败（写入临时文件）" % os.path.basename(remote),
                                  (err or "").strip()[:200])
        cmd = ("mkdir -p %s && base64 -d %s > %s && rm -f %s"
               % (shlex.quote(posixpath.dirname(remote)), tmp,
                  shlex.quote(remote), tmp))
        rc, out, err = self.run_sudo(cmd)
        if rc != 0:
            raise DeployError(
                "写入 %s 失败" % remote,
                (err or out).strip()[:300] or "目标目录可能只读或没有权限")


# =========================================================================== #
# TUI 选目录
# =========================================================================== #
def _clear():
    sys.stdout.write("\033[2J\033[H")
    sys.stdout.flush()


def _getkey():
    if msvcrt is None:
        return input("输入序号（直接回车=选定当前目录）：").strip() or "enter"
    ch = msvcrt.getwch()
    if ch in ("\x00", "\xe0"):
        ch2 = msvcrt.getwch()
        return {"H": "up", "P": "down"}.get(ch2, "")
    if ch in ("\r", "\n"):
        return "enter"
    if ch == "\x1b":
        return "esc"
    if ch in ("\x08", "\x7f"):
        return "back"
    if ch == " ":
        return "enter"
    return ch.lower()


def tui_pick_dir(ssh, start=DEFAULT_DIR):
    """最上面「选定」，其次「..」，然后是子目录"""
    path = start if start.startswith("/") else "/" + start
    idx, top = 0, 0
    cache = {}
    rows = 16

    while True:
        if path not in cache:
            cache[path] = ssh.list_dirs(path)
        subdirs = cache[path]
        items = [("pick", "✔ 选定这个文件夹")]
        if path != "/":
            items.append(("up", ".. 上级目录"))
        for d in subdirs:
            items.append(("dir", d + "/"))

        if idx >= len(items):
            idx = len(items) - 1
        if idx < 0:
            idx = 0
        if idx < top:
            top = idx
        if idx >= top + rows:
            top = idx - rows + 1

        _clear()
        say("%sNAS 下载器 · 选择部署位置%s" % (CYAN, RESET))
        say("%s↑↓ 移动   Enter 确认/进入   Backspace 返回上级   Esc 取消%s" % (DIM, RESET))
        say("")
        say("  当前目录：%s%s%s" % (GREEN, path, RESET))
        say("  " + "─" * 56)
        for i in range(top, min(len(items), top + rows)):
            kind, name = items[i]
            label = name if kind != "dir" else "📁 " + name
            if i == idx:
                say("  \033[7m %-52s \033[0m" % label[:52])
            else:
                say("    %-52s" % label[:52])
        if len(items) > rows:
            say("  %s… 共 %d 项，第 %d 项%s" % (DIM, len(items), idx + 1, RESET))
        say("")

        key = _getkey()
        if key == "up":
            idx -= 1
        elif key == "down":
            idx += 1
        elif key == "esc":
            raise DeployError("已取消", "没有做任何改动")
        elif key == "back":
            if path != "/":
                path = os.path.dirname(path.rstrip("/")) or "/"
                idx, top = 0, 0
        elif key == "enter":
            kind = items[idx][0]
            if kind == "pick":
                _clear()
                return path
            if kind == "up":
                path = os.path.dirname(path.rstrip("/")) or "/"
            else:
                path = posixpath.join(path, items[idx][1].rstrip("/"))
            idx, top = 0, 0


# =========================================================================== #
# 部署
# =========================================================================== #
def build_and_deploy(ssh, deploy_dir, download_dir, port, base_image):
    docker = ssh.docker

    step("上传程序文件")
    for rel in FILES:
        local = os.path.join(BUILD_CONTEXT, rel.replace("/", os.sep))
        if not os.path.exists(local):
            raise DeployError("本地缺少文件：%s" % rel,
                              "确认 Docker 文件夹完整（这是构建上下文）")
        remote = posixpath.join(deploy_dir, rel)
        ssh.put_file(local, remote)
        say("  %s→ %s%s" % (DIM, rel, RESET))

    plugs = plugin_files()
    if plugs:
        say("  %s插件目录：%s%s" % (DIM, plugin_root(), RESET))
    else:
        say("  %s没有找到插件目录，只部署本体（可用 --plugins 指定）%s" % (YELLOW, RESET))
    if plugs:
        # 插件目录完全由仓库管理：先清空再上传，避免删掉的插件在 NAS 上残留
        remote_plug = posixpath.join(deploy_dir, "app/plugins")
        rc, out, err = ssh.run_sudo("rm -rf %s && mkdir -p %s"
                                    % (shlex.quote(remote_plug), shlex.quote(remote_plug)))
        if rc != 0:
            raise DeployError("清理远端插件目录失败", (err or out).strip()[:300])
    for local, rel in plugs:
        ssh.put_file(local, posixpath.join(deploy_dir, rel))
        say("  %s→ %s%s" % (DIM, rel, RESET))

    ok("已上传 %d 个文件到 %s（其中插件 %d 个）"
       % (len(FILES) + len(plugs), deploy_dir, len(plugs)))

    step("创建数据目录")
    rc, out, err = ssh.run_sudo(
        "mkdir -p %s %s && chmod 777 %s %s"
        % (shlex.quote(posixpath.join(deploy_dir, "data")),
           shlex.quote(download_dir), shlex.quote(posixpath.join(deploy_dir, "data")),
           shlex.quote(download_dir)))
    if rc != 0:
        raise DeployError("创建目录失败", (err or out).strip()[:300])
    ok(download_dir)

    step("构建镜像（第一次要拉基础镜像，可能几分钟）")
    candidates = [base_image] if base_image else IMAGE_MIRRORS
    last = ""
    built = False
    for img in candidates:
        say("  使用基础镜像：%s" % img)
        cmd = ("cd %s && %s build --build-arg BASE_IMAGE=%s -t %s ."
               % (shlex.quote(deploy_dir), docker, shlex.quote(img), IMAGE))
        rc, out, err = ssh.run_sudo(cmd, timeout=1800)
        if rc == 0:
            built = True
            ok("镜像 %s 构建完成" % IMAGE)
            break
        last = (err or out).strip().splitlines()[-1:] or [""]
        last = last[0][:180]
        warn("这个源不行：%s" % last)
        if "permission denied" in (err or "").lower():
            raise DeployError("构建时权限不足", "确认账号在 administrators 组")
    if not built:
        raise DeployError("镜像构建失败：%s" % last,
                          "检查 NAS 能否上网；或在 CONFIG 里把 base_image 填成可用的镜像源")
    return docker


def recreate_container(ssh, deploy_dir, download_dir, port):
    docker = ssh.docker
    step("重建容器")
    ssh.run_sudo("%s stop %s 2>/dev/null; %s rm -f %s 2>/dev/null"
                 % (docker, CONTAINER, docker, CONTAINER), timeout=180)

    rc, out, _ = ssh.run_sudo("%s ps -a --format '{{.Names}}'" % docker)
    if CONTAINER in (out or "").split():
        raise DeployError("旧容器删不掉", "可能还在停止中，稍后重试")

    rc, out, err = ssh.run_sudo("ss -tln 2>/dev/null | grep -c ':%d '" % port)
    if (out or "0").strip() not in ("0", ""):
        warn("端口 %d 看起来已被占用，继续尝试" % port)

    cmd = (
        "%s run -d --name %s --restart unless-stopped "
        "-p %d:6800 "
        "-v /volume1:/volume1 "
        "-v %s:/data "
        "-e DOWNLOAD_DIR=%s -e DATA_DIR=/data "
        "-e MAX_ACTIVE=%d -e SEGMENTS=%d -e TZ=Asia/Shanghai "
        "%s"
    ) % (docker, CONTAINER, port,
         shlex.quote(posixpath.join(deploy_dir, "data")),
         shlex.quote(download_dir), MAX_ACTIVE, SEGMENTS, IMAGE)
    rc, out, err = ssh.run_sudo(cmd, timeout=180)
    if rc != 0:
        msg = (err or out).strip()[:300]
        if "port is already allocated" in msg or "address already in use" in msg:
            raise DeployError("端口 %d 已被别的程序占用" % port,
                              "改 CONFIG 里的 port，或在 DSM 里停掉占用它的容器")
        raise DeployError("容器启动失败：%s" % msg, "用 docker logs %s 看详细原因" % CONTAINER)
    ok("容器已启动：%s" % out.strip()[:12])


def wait_healthy(host, port, timeout=90):
    step("等待服务就绪")
    url = "http://%s:%d/api/config" % (host, port)
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                if r.status in (200, 401):
                    ok("服务已响应（%.1f 秒）" % (time.time() - t0))
                    return
        except urllib.error.HTTPError as e:
            # 401 = 服务活着但要登录，同样算就绪
            if e.code in (200, 401):
                ok("服务已响应（%.1f 秒）" % (time.time() - t0))
                return
        except Exception:
            pass
        time.sleep(1.5)
        sys.stdout.write(".")
        sys.stdout.flush()
    say("")
    raise DeployError("服务没有在 %d 秒内起来" % timeout,
                      "用 docker logs %s --tail 50 看日志" % CONTAINER)


# =========================================================================== #
# 主流程
# =========================================================================== #
def main():
    args = sys.argv[1:]

    def opt(name, default=None):
        if name in args:
            k = args.index(name)
            if k + 1 < len(args):
                return args[k + 1]
        return default

    fixed_dir = opt("--dir")
    open_browser = "--no-browser" not in args

    CONFIG["host"] = opt("--host", CONFIG["host"])
    CONFIG["ssh_port"] = int(opt("--ssh-port", CONFIG["ssh_port"]))
    CONFIG["user"] = opt("--user", CONFIG["user"])
    CONFIG["plugins"] = opt("--plugins", CONFIG["plugins"])
    CONFIG["port"] = int(opt("--port", CONFIG["port"]))
    CONFIG["password"] = opt("--password", CONFIG["password"])

    if not os.path.isdir(BUILD_CONTEXT):
        bad("找不到 Docker 文件夹：%s" % BUILD_CONTEXT)
        say("放有 Dockerfile / app 的 Docker 目录必须和本脚本同级")
        return 2

    ensure_paramiko()

    host, port, user = CONFIG["host"], CONFIG["ssh_port"], CONFIG["user"]
    say("%sNAS 下载器 · 一键发布%s" % (CYAN, RESET))
    say("%s目标：%s@%s:%d，部署端口 %d%s" % (DIM, user, host, port, CONFIG["port"], RESET))

    if not CONFIG["password"]:
        say("")
        try:
            CONFIG["password"] = getpass.getpass("  %s 的密码：" % user)
        except (KeyboardInterrupt, EOFError):
            bad("已取消")
            return 1
        if not CONFIG["password"]:
            bad("没有输入密码")
            return 1

    ssh = SSH(host, port, user, CONFIG["password"])
    try:
        step("连接 NAS")
        ssh.connect()
        ok("SSH 连接成功")

        step("检查账号权限")
        ssh.check_admin_group()
        ok("%s 属于 administrators" % user)

        step("获取 root 权限")
        msg = ssh.authorize_sudo()
        ok(msg)

        ver = ssh.find_docker()
        ok("Docker %s（%s）" % (ver, ssh.docker))

        if fixed_dir:
            # 用户可能从 Windows 习惯敲 \ 或者带反斜杠，这里统一成 Linux 的 /
            deploy_root = fixed_dir.replace("\\", "/").rstrip("/") or "/"
            ok("部署位置：%s" % deploy_root)
        else:
            step("选择部署位置")
            deploy_root = tui_pick_dir(ssh, DEFAULT_DIR)

        deploy_dir = posixpath.join(deploy_root.rstrip("/") or "/", APP_NAME)
        download_dir = posixpath.join(deploy_root.rstrip("/") or "/", DOWNLOAD_SUBDIR)
        say("")
        say("  部署目录：%s" % deploy_dir)
        say("  下载目录：%s" % download_dir)
        say("  访问端口：%d" % CONFIG["port"])

        build_and_deploy(ssh, deploy_dir, download_dir, CONFIG["port"],
                         CONFIG["base_image"])
        recreate_container(ssh, deploy_dir, download_dir, CONFIG["port"])
        wait_healthy(host, CONFIG["port"])

        url = "http://%s:%d/" % (host, CONFIG["port"])
        say("")
        say("%s部署完成：%s%s" % (GREEN, url, RESET))
        say("%s用 DSM 账号登录（仅 administrators 组）%s" % (DIM, RESET))
        if open_browser:
            try:
                webbrowser.open(url)
            except Exception:
                pass
        return 0

    except DeployError as e:
        say("")
        bad(e.msg)
        if e.hint:
            say("    %s建议：%s%s" % (YELLOW, e.hint, RESET))
        return 1
    except KeyboardInterrupt:
        say("\n已中断")
        return 130
    finally:
        ssh.close()


if __name__ == "__main__":
    sys.exit(main())