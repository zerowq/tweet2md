# tweet2md

tweet2md 是一个把单条 X/Twitter 推文导出为本地 Markdown 的命令行工具。它会提取作者、handle、发布时间、正文和图片，把图片下载到本地，并生成适合 Obsidian 或普通 Markdown 使用的笔记文件。

当前版本专注单条推文和 X Article/长文导出，适合把高价值推文沉淀到本地知识库。

## 功能

- 支持 `x.com` 和 `twitter.com` 单条 status 链接。
- 自动清理 `/analytics` 等复制链接后缀。
- 导出 YAML front matter、标题、正文、原始链接和图片。
- 支持普通 Markdown 图片链接和 Obsidian `![[...]]` wikilink。
- 支持连接手动登录的 Chrome，复用已有 X 登录状态。
- 抽取失败时保存页面截图和 HTML 诊断文件。

## 环境要求

- Python 3.10+
- Google Chrome 或 Playwright Chromium
- 可以正常访问 X/Twitter 的网络环境

## 安装依赖

```bash
git clone https://github.com/zerowq/tweet2md.git
cd tweet2md
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m playwright install chromium
```

## 基础用法

```bash
python tweet2md.py "https://x.com/USER/status/1234567890" --output ./tweets
```

默认会输出 Obsidian wikilink 格式。如果你只需要普通 Markdown 图片链接：

```bash
python tweet2md.py "https://x.com/USER/status/1234567890" --output ./tweets --no-obsidian
```

常用参数：

```text
url                  X/Twitter status URL
-o, --output PATH    Markdown 输出目录
--profile-dir PATH   Chrome/Playwright profile 目录
--cdp URL            Chrome DevTools Protocol 地址，默认 http://127.0.0.1:9222
--no-cdp             不连接或自动启动 Chrome CDP，改用 Playwright browser context
--headless           非 CDP 模式下使用无头浏览器
--obsidian           使用 Obsidian 图片 wikilink，默认开启
--no-obsidian        使用普通 Markdown 图片链接
--debug              成功时也保存页面 HTML/截图
--timeout SECONDS    页面导航和抽取超时时间
```

## 推荐方式：连接手动登录的 Chrome

X 可能拒绝 Playwright Chromium 内的登录流程，页面会显示“抱歉，目前不允许你登录”。此时不要反复登录。

在 macOS Terminal 里启动一个独立 Chrome profile：

```bash
mkdir -p "$HOME/.tweet2md-chrome"

open -na "Google Chrome" --args \
  --remote-debugging-port=9222 \
  --user-data-dir="$HOME/.tweet2md-chrome"
```

在这个新开的 Chrome 窗口里：

1. 手动打开 `https://x.com/`。
2. 手动登录 X。
3. 确认普通浏览推文正常。
4. 保持这个 Chrome 窗口打开。

然后运行：

```bash
python tweet2md.py \
  "https://x.com/USER/status/1234567890" \
  --output ./tweets \
  --obsidian \
  --cdp http://127.0.0.1:9222
```

脚本通过 Playwright `connect_over_cdp()` 连接该 Chrome，复用该独立 profile 中已存在的 X 登录状态。脚本结束时不会关闭这个 Chrome 窗口。

> Chrome 136+ 对默认 Chrome profile 的 remote debugging 做了限制，因此这里必须使用单独的 `--user-data-dir`，不要指向日常 Chrome 的默认 `User Data` 目录。

## 普通 Playwright 模式

不需要登录或 X 没有拦截登录时，也可以直接运行：

```bash
python tweet2md.py \
  "https://x.com/USER/status/1234567890" \
  --output ./tweets \
  --obsidian \
  --no-cdp
```

脚本使用 `--profile-dir` 指定的独立目录保存浏览器状态。

登录状态稳定后可使用：

```bash
python tweet2md.py "X_URL" --output ./tweets --headless
```

## URL 处理

误复制 `/analytics` 地址也支持，脚本会自动规范为普通 status URL：

```bash
python tweet2md.py \
  "https://x.com/USER/status/1234567890/analytics" \
  --output ./tweets
```

## 输出

```text
tweets/
├── ai_suxiaole_2026-07-06_2074055523024945321.md
└── assets/
    ├── 2074055523024945321_01.jpg
    ├── 2074055523024945321_02.jpg
    └── ...
```

Markdown 文件会包含类似下面的 front matter：

```yaml
---
title: "推文标题"
author: "作者"
handle: "@user"
date: "2026-07-09 12:00"
source: "https://x.com/USER/status/1234567890"
tweet_id: "1234567890"
tags:
  - x
  - tweet
---
```

失败时会生成：

```text
tweets/.tweet2md-debug/
├── <tweet_id>_debug.png
└── <tweet_id>_debug.html
```

## 安装为本地命令

仓库内提供了一个本地安装脚本，会把 `tweet2md` 命令写入 `~/.local/bin`：

```bash
./install_command.sh
tweet2md "https://x.com/USER/status/1234567890" --output ./tweets
```

脚本默认优先使用当前虚拟环境的 Python，其次使用系统 `python3`。

## 测试

```bash
python tests/test_mvp.py
```

测试覆盖 URL 规范化、目标推文定位、作者/时间/正文抽取、图片去重、长文兜底、图片下载和 Markdown 渲染。

## 当前 MVP 范围

已支持：单条推文、长文本 `tweetText`、长文 DOM fallback、作者、handle、发布时间、图片、本地 Markdown、Obsidian wikilink、CDP 复用手动登录的 Chrome。

暂未支持：整条线程递归导出、视频下载、引用推文结构化展开、Stats。
