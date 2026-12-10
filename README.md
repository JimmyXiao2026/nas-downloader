# NAS 下载器

运行在群晖 DSM 7 Docker 里的下载器，仿 IDM 的操作逻辑与界面，仿 FDM 的多线程分片下载。

主要能力：

- 批量导入链接（一行一个），单任务默认 32 线程分片并发下载
- 「选项」里可按站点限制单个文件的最大分片数，支持奇数
- 断点续传：停止、容器重启后都能接着下，分片进度写在 `.part.json` 里
- 服务器不支持 `Range` 时自动退化为单线程顺序下载
- 任务持久化在 SQLite，重启后列表还在
- 资源管理器式多选：单击单选、Ctrl 点选、Shift 连选、空白处拖框框选
- 右键菜单：打开、打开文件夹、重命名、移动、继续下载、停止下载、删除任务
- 插件系统：改主题、加工具栏按钮、改写下载地址，每个插件独立设置；入口在「选项 → 插件设置」

## 更新日志

**v1.0.1**

- 新增插件系统（`pluginhost.py`）与首个插件 GitHub 加速下载
- 插件设置改为三级入口：选项 → 插件设置 → 插件列表 → 单项设置，列表内可直接开关
- 任务行显示插件徽标，标明该任务经过哪个插件改写
- `deploy.py` 自动携带插件目录，远端插件目录先清空再上传，路径统一按 POSIX 处理
- `build_release.py` 自动探测插件目录（本仓库 `plugins/` 或同级 `插件/`）并放回 `Docker/app/plugins/`

## 目录结构

```
Docker/                 ← 构建上下文，会进镜像的只有这里
  Dockerfile
  docker-compose.yml
  requirements.txt
  .dockerignore
  app/
    main.py             HTTP API（FastAPI）
    auth.py             DSM 账号登录
    downloader.py       下载引擎（分片调度 / 续传 / 任务库 / 选项）
    pluginhost.py       插件加载器（扫描、匹配、改写链接）
    static/index.html   单页界面（IDM 风格工具栏与列表）
plugins/                ← 插件，和本体分开，一个文件夹一个插件
  github-accelerate/
    plugin.json
    plugin.py
deploy.py               ← 一键发布脚本（本机跑，不进镜像）
发布.bat                ← 双击启动 deploy.py
build_release.py        ← 打包成 zip 放到 ../发布/
README.md               ← 说明文档，不进镜像
```

以后改代码只改 `Docker/app/` 下的文件；临时文件、截图、测试脚本不要放进 `Docker/`，`.dockerignore` 也会拦住常见的临时产物。

## 发版

```bash
python build_release.py 1.0.1              # 打包到 ../发布/NAS下载器-v1.0.1.zip
git tag v1.0.1 && git push origin v1.0.1
gh release create v1.0.1 "../发布/NAS下载器-v1.0.1.zip#NAS下载器-v1.0.1.zip" --title "NAS 下载器 v1.0.1" --notes "改了什么"
```

产品页在 `gh-pages` 分支，源文件是同级的 `网页/` 目录，更新后覆盖推送即可：

```bash
gh api repos/JimmyXiao2026/nas-downloader/pages --jq .html_url   # https://03456789.xyz/nas-downloader/
```

## 部署（DSM 7）

DSM 7.2 及以上、且装了 Container Manager 的机器可以用 compose；**DSM 7.1 没有 compose**，只能用 `docker build` + `docker run`（下面两种都写了）。

国内拉 Docker Hub 会超时，构建时必须指定镜像站：

```bash
BASE=docker.m.daocloud.io/library/python:3.11-slim   # 也可用 docker.1ms.run / docker.1panel.live
```

### 方式零：一键发布（推荐，Windows 本机双击）

双击项目根目录的 **`发布.bat`**（或 `python deploy.py`），全自动完成：连 SSH → 校验 administrators 组 → 取 root → 用 TUI 选部署文件夹 → 上传 → 构建镜像 → 重建容器 → 等服务就绪 → 打开浏览器。

参数改 `deploy.py` 顶部的 `CONFIG`（也可以不改，用环境变量或命令行覆盖）：

```python
CONFIG = {
    "host": os.getenv("NAS_HOST", "192.168.1.10"),      # NAS 内网 IP
    "ssh_port": int(os.getenv("NAS_SSH_PORT", "22")),   # SSH 端口
    "user": os.getenv("NAS_USER", "admin"),             # 必须在 administrators 组
    "password": os.getenv("NAS_PASSWORD", ""),          # 留空则运行时提示输入
    "port": int(os.getenv("NAS_PORT", "6800")),         # 部署端口
    "base_image": os.getenv("NAS_BASE_IMAGE", ""),      # 留空自动依次试镜像站
}
```

密码不写死在文件里，留空就运行时提示输入（不回显）。三种覆盖方式任选：

```bash
set NAS_PASSWORD=xxx && 发布.bat                       # 环境变量
发布.bat --host 192.168.1.10 --ssh-port 22 --user admin
```

可用参数：`--host`、`--ssh-port`、`--user`、`--password`、`--port`、`--dir`（跳过 TUI）、`--no-browser`。

选目录的 TUI：最上面是「✔ 选定这个文件夹」，第二项是「.. 上级目录」，之后才是子目录；默认从 `/volume1/` 开始。↑↓ 移动、Enter 确认/进入、Backspace 返回上级、Esc 取消。

选中的目录下会建两个子目录：`NASDownloader`（构建上下文 + `data` 数据库）和 `Downloads`（默认下载目录）。

非交互调试：`python deploy.py --dir /volume1/JimmyXiao/Docker --no-browser`。

脚本对常见故障都有中文提示：密码错误、账号不在 administrators 组、SSH 端口不通、主机密钥变化、Docker 未启动、`docker` 不在 PATH（自动找 `/usr/local/bin/docker`）、镜像站不可用（依次换源）、端口被占用、服务 90 秒未起来。sudo 密码每次都从 stdin 喂（DSM 开了 tty_tickets，非交互会话之间不共享缓存，否则第二次调用会重新要密码）。

### 方式一：SSH 构建并运行（通用，已在 DS918+ / DSM 7.1.1 实测）

```bash
# 1. 把 Docker 文件夹整个传到 NAS，例如 /volume1/JimmyXiao/Docker/Download
cd /volume1/JimmyXiao/Docker/Download

# 2. 构建（务必带 --build-arg，否则会去 registry-1.docker.io 拉基础镜像而超时）
sudo /usr/local/bin/docker build \
  --build-arg BASE_IMAGE=docker.m.daocloud.io/library/python:3.11-slim \
  -t nas-downloader:1.0 .

# 3. 准备目录
sudo mkdir -p /volume1/JimmyXiao/Downloads
sudo mkdir -p /volume1/JimmyXiao/Docker/Download/data

# 4. 运行（注意挂载的是整卷 /volume1，见下方说明）
sudo /usr/local/bin/docker run -d --name nas-downloader --restart unless-stopped \
  -p 6800:6800 \
  -e TZ=Asia/Shanghai \
  -e DOWNLOAD_DIR=/volume1/JimmyXiao/Downloads -e DATA_DIR=/data \
  -v /volume1:/volume1 \
  -v /volume1/JimmyXiao/Docker/Download/data:/data \
  nas-downloader:1.0
```

**为什么挂整卷 `/volume1`**：目录选择器浏览的是容器内部的文件系统，只挂一个目录的话，
选择器里就只看得到那一个目录（其它全是空的）。挂整卷后容器内外路径完全一致，
可以浏览所有共享文件夹、把文件下到任意位置。只想开放某个目录就改成
`-v /volume1/Downloads:/volume1/Downloads`，同时把 `DOWNLOAD_DIR` 换成对应路径。

**安全提醒**：这个 Web 界面没有登录认证，挂整卷后任何能访问 6800 端口的人
都能浏览、下载、删除整个卷。只在内网使用，别做端口映射到公网。
注意：DSM 的非交互 SSH 里 `docker` 不在 PATH，要用 `/usr/local/bin/docker` 全路径或 `sudo`。

改代码后重新部署：重新 build → `sudo /usr/local/bin/docker rm -f nas-downloader` → 再执行第 4 步。

### 方式二：Container Manager 项目（仅 DSM 7.2+）

1. 项目 → 新增，路径选上传的 `Docker` 文件夹，来源选「使用现有的 docker-compose.yml」
2. 把 `docker-compose.yml` 里的卷映射改成自己的目录
3. 端口 `6800`，直接完成

浏览器打开 `http://NAS地址:6800`。
## 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DOWNLOAD_DIR` | `/downloads` | 默认下载目录 |
| `DATA_DIR` | `/data` | 任务数据库目录（必须持久化） |
| `MAX_ACTIVE` | `2` | 首次启动写入的默认并发任务数（1–32），之后以「选项」里的值为准 |
| `SEGMENTS` | `32` | 首次启动时写入的默认分片数（1–64），之后以「选项」里的值为准 |
| `AUTH_MODE` | `dsm` | `dsm` = 必须用 DSM 账号密码登录；`off` = 关闭鉴权（仅内网可信时用） |
| `DSM_URL` | `http://172.17.0.1:5000` | 校验账号用的 DSM 地址，默认走 bridge 网关；网关变了就改成 `http://<NAS_IP>:5000` |
| `SESSION_DAYS` | `14` | 登录态有效期（天） |
| `ADMIN_GROUP` | `administrators` | 允许登录的 DSM 群组名 |

分片数不是越大越好：机械盘建议 4–16，SSD 或万兆环境可以开到 32。分片数可以是奇数，切片时最后一片吃掉余数，不会丢字节。

## 选项

工具栏最右侧的「选项」里有三组设置：

**同时下载任务数（MAX_ACTIVE）**：1–32，超出的任务自动排队。保存后立即生效——调大立刻放行排队任务；调小不会打断正在下载的任务，只是不再放行新的，等它们自然结束。

**默认分片数**：1–64，奇数也可以（比如 7、15、31）。只影响之后新建的任务，已有任务保持创建时的分片数。

**站点分片上限**：给某个站点单独设一个上限，优先于默认值。匹配规则：

| 写法 | 匹配范围 |
| --- | --- |
| `example.com` | `example.com` 及其所有子域 |
| `*.example.com` | 只匹配子域，不含 `example.com` 本身 |

同一域名有多个规则时，越具体的（字符串更长）优先；都没命中就用默认分片数。上限同样限制在 1–64，并且只影响新建任务——已经排在队列里或正在跑的任务不会被改。

配置存在 `DATA_DIR` 下的 SQLite 里，容器重启不丢。

## 登录（DSM 账号）

默认 `AUTH_MODE=dsm`：打开页面先看到登录页，必须填 NAS 上真实存在的 DSM 账号密码才能进。应用不保存密码——登录时拿账号密码去问 DSM 的 `SYNO.API.Auth`，验证通过后立刻注销那个临时会话，只在本地 SQLite 里留一个随机 token（`HttpOnly` cookie，`SESSION_DAYS` 天有效）。

细节：

- **只有 `administrators` 组**的 DSM 账号能登录。密码对了但不在该组，会提示「只有 administrators 组的账号可以使用本应用」。改别的组用 `-e ADMIN_GROUP=xxx`。
- **每个账户只看得到自己建的任务**，别人的任务在列表里根本不存在；即使手改请求里的任务 id，服务端也会当成不存在（停止/继续/删除/重命名/移动全部按 owner 过滤）。
- **「上次保存目录」按账户各记各的**，新建任务时自动回填。
- 选项里的「默认分片数 / 站点规则 / 同时下载任务数 / User-Agent」仍是全局设置，所有人共享（并发槽位是整机资源，按人分开没有意义）。
- 开启了**两步验证**的账号会登录失败并提示改用未开两步验证的账号——目前不支持输入 OTP。
- 同一 IP 5 分钟内失败 6 次会被暂时挡下，防止暴力试密码。
- 工具栏右侧显示「用户名 · 退出」，退出后 token 立即失效。
- 忘了密码/换账号：清掉浏览器 cookie 即可回到登录页。
- 完全不要鉴权（例如只在内网、只给自用）：`-e AUTH_MODE=off`，此时所有任务不区分账户。

因为现在要登录了，把整卷 `-v /volume1:/volume1` 挂进去的风险比之前小一些，但仍建议不要把这个端口映射到公网。

## 在 DSM 主菜单加一个入口

跑 `Docker/dsm-shortcut.sh`（root 执行，可传 URL 参数）：

```bash
sudo sh dsm-shortcut.sh http://<NAS_IP>:<端口>/
```

它把应用描述写到 `/var/packages/NASDownloader/target/ui`，再软链到
`/usr/syno/synoman/webman/3rdparty/NASDownloader`，然后重启 nginx。

重新登录 DSM 后，主菜单里就有「NAS 下载器」，点开在新标签页打开 Web UI；
从主菜单把图标拖到桌面，就是桌面快捷方式（DSM 只能手动拖，脚本无法代劳）。

两个已知限制：

- 图标是系统默认的白色图标。DSM 的 `getHDIcon` 只给已安装套件返回自定义图标，
  手工放的 `images/icon_*.png` 会被判空返回 43 字节占位图，要换图标只能打包成 `.spk`。
- DSM 大版本升级可能清掉 webman 下的非套件目录，升级后重新跑一次脚本即可。
## 选项里的 User-Agent

部分镜像站会拒绝浏览器 UA（实测清华源对 Ubuntu ISO 直接返回 403，curl 的 UA 则正常）。
留空时引擎按「浏览器 UA → curl → wget」依次回退，并在进程内记住该站点可用的 UA，后续同一站点的任务直接复用。
遇到个别站点仍被拒，可在这里填死一个 UA。

## 使用说明

**新建任务**：点工具栏「新建任务」→ 文本框一行一个链接 → 左上角「开始」。可以顺手填保存目录，不填就用默认目录。

**工具栏**：

| 按钮 | 行为 |
| --- | --- |
| 新建任务 | 弹出批量导入框 |
| 继续 | 对选中的「已停止 / 出错」任务续传 |
| 停止 | 对选中的「下载中 / 等待中」任务停止 |
| 全部停止 | 停止所有进行中的任务 |

停止是立即的：服务端会直接掐断正在传输的 TCP 连接，状态和速度在同一瞬间归零，不用等分片线程自己走到检查点。已下载的数据保留在 `.part` 里，点「继续」从断点接着下，不会重下。
| 删除任务 | 删除选中的任务（需先选中，未完成的也能删） |
| 删除全部 | 一键删除所有「已完成」任务 |
| 选项 | 调整并发任务数、默认分片数、按站点限制分片上限 |

删除时会弹确认框，可勾选「同时删除已下载的文件」。

**列表排序**：按添加时间倒序，最新任务在最上面。表头不做排序切换。

**「连接」列**：显示 `实际连接数 / 分片总数`，例如 `32/32`。左边是此刻真正在接收数据的连接（线程）数，一边下载一边会自然减少——分片跑完就退出，重试等待期间也不算。服务器不支持分段时是单线程，显示 `1/1`。非下载中的任务这一列留空。

**右键菜单**按状态自动置灰：`继续下载` 只对未完成且已停止的任务可用，`停止下载` 只对未完成且正在下载的任务可用，`打开` 只对已完成任务可用。多选时菜单作用于整个选中集合。

**打开文件夹**：容器里没法唤起 DSM 的文件管理器，所以这里打开的是内置目录浏览器，可以在里面翻目录、双击文件用浏览器打开或下载。

## 手机 / 触屏

- 宽度小于 760px 时工具栏自动收成紧凑排布：按钮 44×44，退出只显示「退出」两字，整行刚好铺满不出现横向滚动。
- 列表在竖屏只保留四列：图标、文件名、进度、速度；其余列（大小、连接、剩余时间、状态、添加时间）自动隐藏，行高加到 42px 方便点。
- 单击选中、多选照旧；**长按某一行 = 右键菜单**（打开 / 打开文件夹 / 重命名 / 移动 / 继续 / 停止 / 删除）。
- 弹窗自动占满宽度，输入框字号 16px，避免 iOS 聚焦时把页面放大。
- 触屏上不启用框选，也不会触发浏览器的长按选择文字。

## 插件

**插件和本体是分开的**：本体在 `Docker/`，插件在仓库根目录的 `plugins/`，一个文件夹一个插件。部署时由 `deploy.py` 把 `plugins/<插件 id>/` 上传到 NAS 上的 `app/plugins/<插件 id>/`，容器启动时自动扫描；升级或删插件只需改 `plugins/`，不用动本体代码。

插件自己的运行时数据存在 `data/plugins/<插件 id>/`（在容器数据卷里，重新部署不会丢）。彻底卸载一个插件，除了删 `plugins/` 下的文件夹，还要删掉 `data/plugins/<插件 id>/`。

**每个插件的数据分开存**，互不影响：

- `data/plugins/<插件 id>/state.json` —— 开关状态、生效链接规则
- `data/plugins/<插件 id>/settings.json` —— 这个插件自己的设置项

**三种生效方式**：

- **全局**（`"scope": "global"`）—— 主题、工具栏按钮这类，装了就生效，比如换配色。
- **按链接**（`"scope": "url"`）—— 只对命中的下载链接生效，用通配符写，`*` 可以跨 `/`。规则是**逐行独立匹配**的：`pan.quark.cn/*` 只改命中这一行的链接，同一批里的其他链接照旧走直连。命中之后还可以顺带给请求加上 Cookie、UA、Referer。
- 两种可以共存，一个插件只管自己声明的那部分。

**插件能干什么**：改主题（往页面注入 CSS）、加工具栏按钮（点了回调后端）、把下载地址改写成别的地址（比如加镜像前缀）、给请求注入自定义请求头、用 curl 语义带 Cookie/UA 拉需要登录的文件。

**目录结构**：

```
plugins/github-accelerate/
├── plugin.json   # 元信息：id / 名称 / 版本 / scope / match / settings / buttons
└── plugin.py     # 钩子实现
```

`plugin.json` 的 `settings` 决定选项弹窗里怎么渲染这个插件的设置项，类型支持 `text`、`textarea`、`bool`、`number`、`select`，每项都有 `key`、`label`、`default`、`hint`。

`plugin.py` 里可以实现的钩子（都是可选，不实现就跳过）：

| 钩子 | 作用 |
| --- | --- |
| `transform_url(url, settings, ctx)` | 改写下载链接，返回新链接；返回原样表示不改 |
| `headers(settings, ctx)` | 返回要附加的请求头字典，如 `{"Cookie": "...", "User-Agent": "..."}` |
| `theme(settings)` | 返回一段 CSS，全局插件用 |
| `on_button(action, settings, params)` | 工具栏按钮点击后的回调，返回 `{"ok": True, "message": "..."}` |

### 自带插件：GitHub 加速下载

把 GitHub 的文件下载链接自动拼上加速前缀，默认 `https://fastgit.cc/`，可在选项里换成别的加速站。

- 只处理**真正的文件**：release 附件、`archive`、`raw`、`suites`、`raw.githubusercontent.com`、`codeload.github.com`、`objects.githubusercontent.com`、`gist.githubusercontent.com`。仓库主页、`blob` 页面、issue 这些不动，避免把网页当文件下下来。
- 默认生成 `https://fastgit.cc/https://github.com/...`（前缀后保留 `https://`），关掉开关则生成 `https://fastgit.cc/github.com/...`，按加速站的要求选。
- 已带前缀的链接不会重复拼接。
- 设置里可以填额外站点通配符、单独的 UA、Cookie、Referer，方便下私有仓库的 release。

任务行文件名前面会出现一个蓝色的插件标记，表示这条链接被插件改写过，鼠标停上去能看到是哪个插件。

## 已知限制

- 只支持 HTTP / HTTPS，不支持 FTP、BT、磁力链、需要登录鉴权的站点
- 不做合并/校验：分片直接写入同一个 `.part` 文件，服务器返回的文件本身就是完整的
- 单任务的分片数在任务创建时确定，之后不会自动调整
- 未做限速、代理、断点续传之外的进阶选项（UA 与站点分片已在选项里）
- 插件只能改写地址、加请求头、注入 CSS、加按钮，不能改下载引擎本身的调度逻辑

## 本地调试

```bash
cd Docker
pip install -r requirements.txt
cd app
DOWNLOAD_DIR=./downloads DATA_DIR=./data python main.py
```

访问 `http://127.0.0.1:6800`。

注意别把 `app/downloads`、`app/data` 这类调试产物留在 `Docker/` 里，`.dockerignore` 已经排除了它们，但手动清掉更干净。