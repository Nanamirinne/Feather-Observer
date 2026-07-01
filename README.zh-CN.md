# Feather Observer

语言：[English](README.md) | [中文](README.zh-CN.md)

Feather Observer 是一个轻量本地页面，用来长期观察 Feather unclaimed task 的出现情况。它和主 monitor 分开运行，只负责观察、记录和生成半小时报告，不会 claim task，也不会打开 task 页面。

## 功能

- 本地网页面板，运行在 `127.0.0.1`
- 和主 monitor 独立运行
- 按 campaign 和 batch regex 查询 unclaimed task
- 不 claim task
- 不打开 task 页面
- 不调用 OCR 或 Codex 自动化
- 本地保存 Event log
- 自动生成固定半小时报告
- 历史报告可以重新打开，并按报告专用 tag min/max 临时过滤查看
- 页面可一键清空 Event log
- 页面可一键删除历史 reports
- Windows + Firefox 下可从本机 Firefox profile 自动刷新 Feather cookie

## 安全提示

不要提交或分享 cURL、cookie、Event log、report 文件。这些运行时文件默认放在 `outputs/` 下，并且已经被 `.gitignore` 排除。

本工具使用你自己的 Feather 登录会话。它不是 Feather 或 OpenAI 官方工具。

## 环境要求

- Windows、macOS 或 Linux
- Python 3.10+
- 已登录 Feather 的浏览器会话
- 如果希望自动刷新 cookie，Windows 上推荐使用 Firefox

## 快速部署

```powershell
git clone <your-repo-url>
cd Feather-Observer
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python observer_server.py --port 5173
```

打开：

```text
http://127.0.0.1:5173/observer.html
```

macOS/Linux：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python observer_server.py --port 5173
```

## 首次使用

1. 在浏览器里登录 Feather。
2. 打开一个 Feather campaign 的 task 页面。
3. 打开浏览器 DevTools 的 Network。
4. 找到 `/api/v2/tasks/search` 请求。
5. Copy as cURL，并确保包含 cookies。
6. 粘贴到页面里的 `Request cURL`。
7. 点击 `Save cURL`。
8. 设置 observer filters。
9. 点击 `Start / Restart`。

如果你在 Windows 上使用 Firefox，observer 通常可以在 token 过期后从本机 Firefox cookie 自动刷新，并继续运行。

## 字段说明

- `Search Scope`：实际请求 Feather task search 时使用的 campaign。
- `Batch Regex`：先按 batch 名称正则匹配。
- `Tag Min / Tag Max`：observer 运行时 filter。
- `Interval Min / Interval Max`：随机轮询间隔，单位秒。
- `Page Size`：每个匹配 batch 每轮最多拉取多少条 unclaimed task。
- `Report Campaign Filter`：只影响报告，不影响 observer 搜索。
- `Report Tag Min / Report Tag Max`：只影响报告查看/生成，不影响 observer 搜索。

## 报告

报告保存在：

```text
outputs/observer/reports/
```

报告名称包含：

- 时间窗口
- unique task 数量
- 报告 tag filter 命中的 task 数量
- 总 batch search 次数

示例：

```text
07-01 11:30-12:00 | tasks=16 tagMatched=3 (<= 7) searches=144
```

## 运行时文件

运行时文件保存在：

```text
outputs/observer/
```

这些文件可能包含 cookie、task 元数据或日志，所以默认不会被 Git 提交。

## 常见问题

### 401 或 token expired

Feather cookie 过期了。可以重新复制一次 cURL 保存，或者保持 Firefox 登录，让 observer 从 Firefox cookie 自动刷新。

### ReadTimeout

Feather 偶尔响应较慢。observer 会把它记录为 network retry，并继续运行。

### 没看到 task

可能该 batch 当前没有 unclaimed task，或者报告 filter 把它们排除了。
