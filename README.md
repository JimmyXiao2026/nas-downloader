# 插件

这里放 NAS 下载器的插件，一个文件夹一个插件。**本分支只有插件，没有程序本体**——本体在 `main` 分支，自带插件加载接口（`Docker/app/pluginhost.py`）。

## 目录

```
<插件 id>/
├── plugin.json   元信息 + 设置项 + 工具栏按钮
└── plugin.py     钩子实现
```

分支根目录下直接是各个插件文件夹，一个文件夹一个插件。文件夹名要和 `plugin.json` 里的 `id` 一致。

## 怎么用

把插件文件夹拷到 NAS 上的 `app/plugins/` 下（或者用本体仓库里的 `deploy.py --plugins <这个分支的目录>` 部署），重启容器即可。插件自己的设置存在 `data/plugins/<插件 id>/`，跟着数据卷走。

## plugin.json

| 字段 | 说明 |
| --- | --- |
| `id` | 唯一标识，和文件夹名一致 |
| `name` / `version` / `author` / `description` | 展示用 |
| `entry` | 入口文件，通常 `plugin.py` |
| `scope` | `url` = 只对命中的链接生效；`global` = 全局生效（主题、按钮） |
| `match` | `scope=url` 时的默认通配符规则，每行一条，`*` 可以跨 `/` |
| `enabled` | 默认是否启用 |
| `settings` | 设置项数组，每项 `key` / `type` / `label` / `default` / `hint`，`type` 支持 `text` `textarea` `bool` `number` `select` |
| `buttons` | 工具栏按钮，每项 `action` / `label` / `title` / `icon` / `confirm` |

## plugin.py 的钩子

都是可选的，没实现就跳过。

| 钩子 | 作用 |
| --- | --- |
| `transform_url(url, settings, ctx)` | 改写下载链接，返回新链接；返回原样表示不改 |
| `headers(settings, ctx)` | 返回要附加的请求头，如 `{"Cookie": "...", "User-Agent": "..."}`。只实现这一个也能生效，不必改链接 |
| `theme(settings)` | 返回一段 CSS，只有 `scope=global` 的插件会用到 |
| `on_button(action, settings, params)` | 工具栏按钮点击后的回调，返回 `{"ok": True, "message": "..."}` |

## 生效规则

`scope=url` 的插件按通配符**逐行独立匹配**：命中哪一条就只改那一条链接，同一批里的其他链接不受影响。例如 `pan.quark.cn/*` 只处理夸克网盘链接。

## 已收录

- `github-accelerate` —— GitHub 文件下载自动加速，默认前缀 `https://fastgit.cc/`，可在选项里改。只处理 release 附件、`archive`、`raw`、`suites`、`*.githubusercontent.com`、`codeload.github.com` 这些真正的文件链接，仓库主页和 blob 页面不动。
- `quark-direct` —— 夸克网盘直链（LinkSwift 等脚本抓出来的那种）会校验客户端 UA + `Referer: https://pan.quark.cn/` + Cookie，缺一样就 403。这个插件把三样补进请求头，链接本身不改。Cookie 要在插件设置里填（至少要有 `__puus`）。