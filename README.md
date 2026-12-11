# 本地工具管理面板 使用说明

## 这是什么

一个本地网管工具，用来统一管理你自己做的三个小工具：

| 工具 | 端口 | 说明 |
|------|------|------|
| Claude 知识库 | 8788 | 本地文档检索问答 |
| LLM 代理 | 8899 | LLM API 转发代理 |
| 账号工具 | 8765 | 本地账号密码本 |

## 怎么用

### 启动面板（双击即可）

| 方式 | 文件 | 说明 |
|------|------|------|
| **App（推荐）** | `~/tools-launcher/网管面板.app` | 双击启动，**不弹终端窗口**，自动打开浏览器 |
| 命令脚本 | `~/tools-launcher/启动面板.command` | 双击启动，会弹出终端显示启动过程 |
| 终端 | `bash ~/tools-launcher/start.sh` | 命令行直接启动 |

三种方式做的是同一件事，逻辑都在 `start.sh`：

1. 面板已在运行 → 直接打开浏览器
2. 没运行 → 先交给 launchd 托管（可开机自启、崩溃自动重启）
3. launchd 接管不了 → 直接后台启动脚本
4. 启动成功自动打开浏览器；失败则显示最近日志

> 可以把 `网管面板.app` 拖到「程序坞」或桌面，之后一键启动。

### 打开面板

浏览器访问 **http://127.0.0.1:8888**

### 面板能做啥

- **启动 / 停止**：每个工具卡片右上角有按钮，一键启停（点击后立刻显示加载状态，按钮自动禁用防重复点击）
- **开机自启**：卡片上的开关，控制该工具是否随开机自动启动
- **状态查看**：实时显示运行状态、端口、内存占用、PID
- **打开链接**：点「打开 ↗」直达该工具的网页界面
- **添加工具**：右上角「＋ 添加工具」，只填服务地址即可纳管（见下）
- **移除工具**：卡片上的「移除」按钮，两步确认；只解除纳管，**不会停止服务本身**

## 添加工具（新增）

右上角点「＋ 添加工具」，填入服务地址后点「检测」：

| 支持的写法 | 示例 |
|-----------|------|
| 完整地址 | `http://127.0.0.1:9000` |
| 省略协议 | `localhost:9000`、`127.0.0.1:9000/api` |
| 仅端口 | `9000` |

面板会自动探测并展示：**端口、运行状态、PID、内存占用、启动脚本、工作目录、建议名称**。

### 两种添加模式

| 模式 | 触发条件 | 能力 |
|------|---------|------|
| **完全管理** | 成功识别启动脚本（如 `python3 xxx/server.py`） | 启动 / 停止 / 开机自启 全部可用，并自动生成 LaunchAgent 配置 |
| **仅监控** | 未能识别启动命令（如用 `java -jar`、`npm start`、二进制启动，或服务当前未运行） | 可查看状态与内存、可停止；**无法由面板启动**，卡片上会标注「仅监控」 |

> 提示：想获得"完全管理"，建议**先把服务跑起来再添加**——这样面板才能探测到它的启动命令。

**安全限制**：只接受本地地址（`127.0.0.1` / `localhost`），拒绝外部地址，避免误纳管公网服务。

**面板自身不能纳管**：端口 8888 是面板自己，添加时会被拒绝；即使配置里存在该条目，启停操作也会被拦截（否则会出现「停止自己」的按钮，把面板杀掉）。

## 文件都在哪

```
~/tools-launcher/
├── 网管面板.app     # 双击启动（App 版，不弹终端窗口）
├── 启动面板.command  # 双击启动（脚本版，弹终端显示过程）
├── start.sh         # 启动逻辑（上面两者都调用它）
├── server.py        # 管理服务后端（Python 标准库，无依赖）
├── index.html       # 管理面板前端
├── tools.json       # 工具清单配置
└── logs/            # 日志

~/Library/LaunchAgents/
├── com.local.toolsmanager.plist   # 管理面板自身（开机自启）
├── com.local.accounttool.plist    # 账号工具（默认不自启）
├── com.local.claudekb.server.plist  # 知识库（已有）
├── com.local.claudekb.ingest.plist  # 知识库定时索引（已有）
└── com.shiyu.llm-proxy.plist        # LLM 代理（已有）
```

## 开机自启策略（你选的「保持现状」）

- 现有三个 launchd 配置**未改动**，保持原样
- 只**新增**了账号工具（8765）的配置 `com.local.accounttool.plist`
- 管理面板自身默认开机自启，这样一直能用

## 命令行入口（可选）

对应 API，也可以直接 curl 控制：

```bash
# 查所有工具状态
curl http://127.0.0.1:8888/api/tools

# 启动 / 停止
curl -X POST http://127.0.0.1:8888/api/control \
  -H 'Content-Type: application/json' \
  -d '{"id":"account-tool","action":"start"}'

# 探测一个地址（不写入配置）
curl -X POST http://127.0.0.1:8888/api/tools/discover \
  -H 'Content-Type: application/json' -d '{"url":"9000"}'

# 纳管一个服务
curl -X POST http://127.0.0.1:8888/api/tools/add \
  -H 'Content-Type: application/json' -d '{"url":"http://127.0.0.1:9000","name":"我的服务"}'

# 解除纳管（不停止服务）
curl -X POST http://127.0.0.1:8888/api/tools/remove \
  -H 'Content-Type: application/json' -d '{"id":"svc-9000"}'
```

## 工具配置格式

`tools.json` 里每个工具的字段：

```json
{
  "id": "svc-9000",
  "name": "我的服务",
  "port": 9000,
  "url": "http://127.0.0.1:9000",
  "launchdLabel": "com.local.svc9000",
  "description": "",
  "interpreter": "/usr/bin/python3",
  "script": "/path/to/server.py",
  "cwd": "/path/to"
}
```

`interpreter` + `script` 决定面板能否启动它；缺失则自动降级为「仅监控」模式。
