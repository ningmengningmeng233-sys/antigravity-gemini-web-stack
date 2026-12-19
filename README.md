# Antigravity × Gemini Web Stack (v3.1.0)

一套**开箱即用、可跨电脑一键部署、零 Python 第三方依赖**的 Gemini 网页版额度聚合与工程化中转技术栈。

> **上手前必看**：所有账号防风控红线、代理避坑、跨机迁移禁忌与日常维护纪律已完整整理在 **[注意事项与避坑指南（CAUTIONS.md）](./CAUTIONS.md)**，建议新电脑部署前先花 2 分钟扫一眼。版本更新记录详见 **[CHANGELOG.md](./CHANGELOG.md)**。

它把你浏览器里已登录的 Google Gemini 网页版账号（Ultra / Pro 等）安全转化为本机 `127.0.0.1` 的标准 **OpenAI API**、**Anthropic Messages API** 以及 **Nano Banana 2K 生图/搜索 MCP**，并配套 Antigravity Lab 侧栏**「网页额度监控」**插件与单实例后台保活看门狗。

---

## 核心特性一览（v3.1.0）

- **双协议 + 多媒体 MCP 一站式出口（`127.0.0.1:8084`）**
  - **OpenAI 兼容**：`POST /v1/chat/completions`、`GET /v1/models`（自动注入本机密钥、对外声明 1M 上下文与识图能力）。
  - **Anthropic 兼容**：`POST /v1/messages`（支持流式 SSE、思考块与工具调用，可直接接入 Claude Code CLI 等客户端）。
  - **网页多媒体 MCP**：`POST /mcp`，支持 **Nano Banana 2K 超分生图**（支持比例 `aspect_ratio`、透明底 `transparent`、多张 `count`）、音乐/视频生成与网页搜索。
- **480KB 三层渐进式上下文预算（解决长对话“越聊越傻 / 后面不会调工具”）**
  - 优先无损压缩历史中已过期的只读工具结果，充分利用网页端实测验证过的 **480KB 附件可读区**。
  - 超限时严格保护首部指令、最新用户消息、报错日志、文件修改记录及未闭环的原子工具调用组，杜绝“静默丢指令”或工具 ID 错配。
- **v3.1.0 架构解耦、性能跃升与并发加固**
  - **大上下文预处理 ~20x 提速**：8084 中转层完成高内聚模块拆分（`relay_transport` / `relay_observability` / `relay_preprocess` / `relay_anthropic_handler` / `relay_stream`），600KB 负载预处理延迟从 ~484ms 降至 ~25ms（1.5MB 从 ~1463ms 降至 ~66ms）。
  - **账号池 least-in-flight 公平调度与防降级加固**：8083 Go 网关对话主路径接入最少在途请求（`least-in-flight`）动态分派（`Once + defer` 防槽位泄漏）、配额重置判定升级为 `singleflight + CAS` 防雪崩、跨族防降级保留 `isKnownModelFamily` 兜底，支持 `gemini-4-helium`（兼容 `gemini-4-hydrogen`）、`gemini-4-neon`、`gemini-4-carbon`、`gemini-4-argon`。
  - **Anthropic & OpenAI 断连毫秒级释放**：修复 `Connection: close` 场景下 Anthropic `/v1/messages` 流式断连透传问题，客户端断开后 `<100ms` 透传至 8083 记录 `499` 并释放账号槽位，同步完善晚到思考过滤与延迟提交前 `: ping` 防早提交保护。
  - **并发防挂死与附件缓存**：30 秒首字节超时快速切号（不误杀画图/生视频）、20 秒空闲连接清理、同代理 350ms 轻度错峰、大上下文附件 12 小时 SHA-256 内容寻址缓存与流式 `[cite:...]` 引用自动净化。
- **安全与隐私收口**
  - `8083` 与 `8084` 默认**仅监听本机回环地址 `127.0.0.1`**。
  - `8084` 仅放行 5 条推理/探活路由，**严禁代理任何 `/admin/*` 管理接口**。
  - 仓库**不含任何密钥、Cookie、数据库或个人配置**；新电脑安装时自动在本地生成独立随机密码与密钥。
- **Antigravity Lab 侧栏「网页额度监控」插件**
  - 直观查看全池与单账号 5 小时/7 天真实剩余额度与回充倒计时、12 小时/7 天消耗趋势、网页额度增量精算（`0.0001%` 级）与一键启停/体检账号。

---

## 整体架构

```mermaid
flowchart LR
    C1["Antigravity Lab / OpenAI 客户端"] -->|"/v1/chat/completions & /mcp"| R
    C2["Claude Code CLI / Anthropic 客户端"] -->|"/v1/messages"| R
    R["127.0.0.1:8084 Python 中转层\n(480KB 预算 · 工具契约守卫 · 引用净化 · 断连秒释)"] -->|"自动注入 api-key.txt"| G
    G["127.0.0.1:8083 Go 网页网关\n(账号池 · 防降级 · 30s首帧快切 · 附件缓存)"] -->|"本机代理"| W["Google Gemini 网页版"]
    P["Antigravity 侧栏插件\n(web-quota-monitor)"] -->|"只读 SQLite + /admin API"| G
    D["单实例保活看门狗\n(service-watchdog.py)"] -.->|"健康巡检 / 维护锁退让"| G
    D -.-> R
```

---

## 新电脑 5 分钟一键上手（Windows）

### 准备条件
1. **Windows 10 / 11 (x64)**
2. **Python 3.10+**（[官网下载](https://www.python.org/downloads/windows/)，安装时勾选 **Add python.exe to PATH**）
3. **本机代理软件已开启**（自动探测常见端口 `7897` / `7890` / `10809` / `10808`，也可在 `stack-config.json` 手动指定）
4. *（可选）* **Node.js 22+**（仅用于运行 Antigravity 侧栏的「网页额度监控」插件；不装也不影响 `8083/8084` 核心网关）
5. *（无需安装 Go）* 安装脚本会自动从本仓库 GitHub Release 下载校验好的单文件 `gemini-web2api-go.exe`；若想自己编译，也可装 Go 1.24+ 后加 `-FromSource`。

### 第 1 步：获取代码

打开终端（PowerShell），克隆到任意**不含中文和空格**的路径（例如 `D:\AI\antigravity-gemini-web-stack`）：

```powershell
git clone https://github.com/ningmengningmeng233-sys/antigravity-gemini-web-stack.git
cd antigravity-gemini-web-stack
```

> 也可以直接在 GitHub 页面点击 **Code → Download ZIP** 解压到本地目录。

### 第 2 步：一键安装与初始化

双击根目录的 **`install.cmd`**，或在 PowerShell 运行：

```powershell
.\scripts\install.ps1
```

安装脚本会自动完成全部准备工作（全程不覆盖已有配置）：
1. 检查 Python / Node.js 环境；
2. 从 GitHub Release `v3.1.0` 自动下载 `gemini-web2api-go-windows-amd64.exe` 并校验 `SHA256SUMS.txt`；
3. 生成本机配置文件（`config.json`、`stack-config.json`）与独立随机密钥（`api-key.txt`、`admin-token.txt`）；
4. 启动 `8083` 网关 + `8084` 中转 + 单实例看门狗；
5. 自动将 `api-key.txt` 与 `8083` 对齐，并写入 v3.1.0 实机调优参数（`multi_turn=false`、`strict_model=true`、`auto_delete_conversation=true`、`web_channel=true`、`image_upscale=true`、`per_ip_rph=1200`）；
6. 如果这台电脑安装了 **Antigravity Lab**，自动注册 4 档模型、`gemini-web-media` MCP 以及「网页额度监控」侧栏插件（并自动写入这台电脑的真实目录路径）。

> 常用安装参数：
> - 自己从 Go 源码编译：`.\scripts\install.ps1 -FromSource`
> - 纯后端模式（不改 Antigravity Lab 配置）：`.\scripts\install.ps1 -SkipLab`
> - 手动指定代理下载 Release：`.\scripts\install.ps1 -Proxy http://127.0.0.1:7890`

### 第 3 步：导入你的 Google Gemini 网页账号（Cookie 同步扩展）

1. 用你已登录 Gemini（`https://gemini.google.com`）的浏览器（Chrome / Edge / ego 等）打开扩展管理页（如 `chrome://extensions` 或 `edge://extensions`）；
2. 开启右上角 **开发者模式**，点击 **加载已解压的扩展程序**，选中本仓库里的 **`sync-extension`** 文件夹；
3. 打开本仓库根目录自动生成的 **`admin-token.txt`**，复制里面的本机管理密码；
4. 点击浏览器右上角的同步扩展图标 → 填入：
   - 网关地址：`http://127.0.0.1:8083`
   - 管理密码：粘贴刚才复制的 `admin-token.txt` 内容
5. 点击 **一键同步**，然后打开管理后台 [http://127.0.0.1:8083/admin](http://127.0.0.1:8083/admin) 确认账号状态为绿灯即可！

> **混池避坑提示**：如果你同时同步了 Ultra 号和 Pro/免费号，建议在管理后台把非主力档位手动停用（例如只启用 Ultra 号池），避免不同套餐额度混用触发误判或降级。

### 第 4 步：开始使用

- **Antigravity Lab**：重启一次 Lab（或以后直接双击仓库里的 **`launch-lab.vbs`** 静默无黑框拉起全套服务 + Lab），即可在模型下拉框看到 `gemini-4-helium`、`gemini-4-hydrogen`、`gemini-4-neon`、`gemini-4-carbon`，并在右侧栏看到「网页额度监控」。
- **日常启停与体检**：
  - 双击 **`start.cmd`**：启动后台 `8083 + 8084 + 看门狗`
  - 双击 **`stop.cmd`**：安全排空并停止本栈服务
  - 双击 **`health.cmd`**：一键检查代理、网关、账号池、中转、MCP 与看门狗是否全绿

---

## 常用模型选型建议

| 模型 ID | 定位 | 推荐用途 |
|---|---|---|
| `gemini-4-helium` | 极速轻量档（原 `gemini-4-hydrogen` 已自动兼容） | **子代理 / 批量读文件 / 巡检 / 日常快问快答**（实机 2 步工具闭环约 21 秒） |
| `gemini-4-helium-thinking` | 轻量思考档 | 需要少量推理但追求响应速度的脚本/整理任务 |
| `gemini-4-neon` | 均衡主力档 | 常规全栈编码、代码审查、长对话工具调用 |
| `gemini-4-carbon` | 高难攻坚档 | 复杂架构设计、疑难排障、对抗式深度审查 |
| `gemini-4-argon` / `gemini-4-argon-thinking` | Argon 扩展通道 | 特定偏好或备选通道测试 |

完整模型列表可通过 `http://127.0.0.1:8084/v1/models` 查看（默认暴露 25 个模型，含画图/音乐/视频等通道）。

---

## 接入其他客户端示例

### 1. 任何支持 OpenAI 协议的客户端（Cursor / Cherry Studio / OpenAI SDK 等）
- **Base URL**：`http://127.0.0.1:8084/v1`
- **API Key**：随便填任意非空字符串（例如 `local-relay`，8084 会自动替换为本机 `api-key.txt`）
- **模型名**：`gemini-4-helium` / `gemini-4-neon` / `gemini-4-carbon`

### 2. Claude Code CLI（通过内置 Anthropic `/v1/messages` 适配层）
```powershell
$env:ANTHROPIC_BASE_URL = "http://127.0.0.1:8084"
$env:ANTHROPIC_API_KEY  = "local-relay"
claude --model gemini-4-neon
```

### 3. Nano Banana 2K 生图 / 透明底 / 网页搜索 MCP
在任意支持 Streamable HTTP MCP 的客户端里添加：
```json
{
  "mcpServers": {
    "gemini-web-media": {
      "url": "http://127.0.0.1:8084/mcp"
    }
  }
}
```
生图工具 `generate_image` 支持 `prompt`、`aspect_ratio`（如 `16:9` / `1:1` / `9:16`）、`transparent`（透明底抠图）和 `count`（多图）。

---

## 从源码编译与运行测试（面向开发者）

### 本地编译 Go 网关（零 CGO，静态单文件）
```powershell
.\scripts\build-gateway.ps1
```

### 运行全量自动化测试（全部离线运行，不消耗任何 Google 额度）
```powershell
# 1. Go 网关单测
cd gateway
go vet ./...
go test -count=1 ./...

# 2. Python 8084 中转、预算、守卫、Anthropic、初始化与外部 29 项门禁测试
cd ..\tools
pytest -q
python recheck_v2_local.py
python recheck_v21_supp_local.py

# 3. 侧栏额度监控插件与 Cookie 同步扩展单测（需 Node.js 22+）
cd ..\plugins\web-quota-monitor\sidecars\monitor
node --test test_quota_service.mjs test_quota_snapshot.mjs test_quota_contracts.mjs
cd ..\..\..\..\sync-extension
node --test test_sync_extension.mjs
```

### 从本地生产目录防漂移同步（维护者专用）
```powershell
python scripts/sync-from-prod.py --prod-root "<生产目录>" --plugin-root "<监控插件目录>" --dry-run
```
该脚本自动保留仓内独有初始化工具（`bootstrap-stack.py`）、清理废弃脚本、强制保持 `sidecar.json` 中 `WEBQUOTA_ROOT=""`，并执行内置隐私零泄露扫描。

### 无头嵌入其他程序
详见 [EMBEDDING.md](./EMBEDDING.md)。

---

## 关键注意事项速览（完整版见 [CAUTIONS.md](./CAUTIONS.md)）

- **账号池不要混开不同套餐**：在 `http://127.0.0.1:8083/admin` 建议只启用同档位主力号（如纯 Ultra 池），其余保持手动停用；**不要两台电脑同时高并发共用同一批 Cookie**（换机前先在旧电脑双击 `stop.cmd`）。
- **4 条核心参数别乱改**：保持 `multi_turn=false`、`strict_model=true`、`auto_delete_conversation=true`、`guard_mode=observe`。
- **路径与隐私红线**：克隆/解压路径**不要包含中文或空格**；`api-key.txt`、`admin-token.txt`、`data/gemini.db`、`stack-config.json` 严禁外传或提交公开仓库；所有客户端统一连 **`127.0.0.1:8084`**，严禁把 `8083/8084` 暴露到 `0.0.0.0`。
- **代理与插件前提**：先开稳定代理再启服务（非 `7897/7890/10809/10808` 端口请在 `stack-config.json` 修改 `proxy.url`）；侧栏「网页额度监控」需 **Node.js 22+** 并在安装后**重启一次 Antigravity Lab**。
- **停服与升级**：不要直接任务管理器硬杀进程（看门狗会秒拉起），务必用 **`stop.cmd`** 优雅停服；若手动启用了 `maintenance on`，维护完记得 `maintenance off` 解锁。

---

## 常见问题排查

1. **提示代理未连通 / 上游超时**：确认本机代理软件已开启（且允许 `127.0.0.1` 局域网/本机端口连接）。如果代理端口不是默认的 `7897 / 7890 / 10809 / 10808`，编辑根目录 `stack-config.json` 中的 `proxy.url` 后重启即可。
2. **首次升级或维护时如何防止看门狗自动拉起？**
   运行 `python tools/stack-ctl.py maintenance on` 会排空在途请求并写入 `maintenance.lock`；维护结束后运行 `python tools/stack-ctl.py maintenance off` 并启动服务即可。
3. **Antigravity 侧栏找不到「网页额度监控」**：确认已安装 Node.js 22+ 并重启过 Antigravity Lab；也可检查 `%APPDATA%\AGY Lab\gemini\config\plugins\web-quota-monitor\sidecars\monitor\sidecar.json` 里的 `WEBQUOTA_ROOT` 是否指向本仓库实际目录。
4. **如何备份/迁移账号数据？**
   本机账号、代理池与统计记录全部保存在 `data/gemini.db`。**请勿将 `data/gemini.db`、`api-key.txt`、`admin-token.txt` 上传到任何公开仓库或发给他人**；如仅在自己的两台电脑间私下迁移，使用 SQLite 安全备份后通过私密通道拷贝即可。

---

## 开源许可与致谢

本项目采用 [MIT License](./LICENSE) 开源。核心上游项目与集成补丁致谢详见 [THIRD_PARTY_NOTICES.md](./THIRD_PARTY_NOTICES.md)。
