# OpenCode Chat

一个极简的 Web 聊天界面，直接与 [opencode](https://opencode.ai) 服务对话：
左侧是可切换的会话列表，右侧是聊天窗口，回复通过 SSE **流式**实时显示，
右上角可随时切换**模型**（来自已连接的提供方）。

- 每个会话默认只加载最近 **50** 条消息，点顶部“加载更早的消息”继续向前翻；
- 聊天区右下角有悬浮按钮，可一键回到**最顶部/最底部**；
- 发送消息后**立即**显示在聊天区（乐观渲染），无需等待服务端回显；
- 模型列表在后端缓存 60 秒，避免每次刷新都拉取 opencode 的大体积模型目录；
- 所有响应自动 gzip 压缩，HTML/CSS/JS 带 ETag，重复刷新只返回 304；
- SSE 事件流立即回响应头并每 15 秒心跳，弱网下也能快速显示“已连接”。

只依赖 Python 3.6+ 标准库，无需安装任何 npm 包。

## 快速开始

```bash
cd /home/work/opencode-chat
./start.sh
```

然后浏览器打开 <http://127.0.0.1:8080>（若为远程环境，请把 8080 端口转发出来）。

`start.sh` 会：

1. 复用已在 `127.0.0.1:4096` 运行的 opencode 服务，或自动用 `opencode serve` 启动一个；
2. 启动 Python 代理/静态服务器（默认 8080）。

按 `Ctrl+C` 停止 Web 服务，`./stop.sh` 可关闭由本脚本启动的 opencode 服务。

## 配置（环境变量）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `OPENCODE_URL` | `http://127.0.0.1:4096` | 直接指定 opencode 服务地址（指定后不再自动启动） |
| `OC_PORT` | `4096` | 自动启动 opencode 服务使用的端口 |
| `WEB_PORT` | `8080` | Web 界面端口 |
| `WEB_HOST` | `0.0.0.0` | Web 监听地址 |
| `OPENCODE_SERVER_USERNAME` | `admin` | opencode 服务 Basic 认证用户名 |
| `OPENCODE_SERVER_PASSWORD` | `admin` | opencode 服务 Basic 认证密码 |
| `PROVIDER_CACHE_TTL` | `60` | 模型列表缓存秒数（设为 0 关闭缓存） |

例如连接到已有的 opencode 服务：

```bash
OPENCODE_URL=http://127.0.0.1:8000 \
OPENCODE_SERVER_USERNAME=admin OPENCODE_SERVER_PASSWORD=admin \
WEB_PORT=8080 ./start.sh
```

## 工作原理

```
浏览器  <—— SSE/HTTP ——>  server.py  <—— HTTP/SSE ——>  opencode serve
```

- `server.py`：代理 opencode 的 REST API（会话增删查、发送消息、中止、模型列表），
  并把 opencode 的 `/event` 事件流原样以 SSE 转发给浏览器。
- 前端 `static/app.js`：订阅事件，按 `message.part.updated` / `message.part.delta`
  增量渲染助手回复，实现流式输出。
- 会话数据与 opencode 自身共享同一数据库，因此这里能看到/继续已有的 opencode 会话。

## 切换模型

点击右上角的模型按钮，会列出所有 **已连接** 的提供方及其模型（数据来自 opencode 的
`/provider`）。选择后：

- 每个会话的选择会记在浏览器本地（`localStorage`），切回该会话自动恢复；
- 下一条消息会带上 `model: { providerID, modelID }` 发送，opencode 随即用该模型回复，
  同时会话的当前模型也会更新。

> 只会显示 `connected`（已配置凭据）的提供方。若列表为空，请先在 opencode 中登录/配置模型提供方。

## 目录结构

```
opencode-chat/
├── server.py        # 后端：静态文件 + API/SSE 代理
├── static/
│   ├── index.html
│   ├── style.css
│   └── app.js       # 前端逻辑与流式渲染
├── start.sh
├── stop.sh
└── README.md
```
