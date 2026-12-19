# 注意事项与避坑指南（必看）

本文汇总了这套技术栈在 Windows / macOS / Linux / Docker 四端实机运行与多账号代理隔离中踩过的所有坑，部署或维护前请优先核对以下要点。

---

## 一、账号安全与防风控红线（最重要）

1. **严禁不同套餐账号混池启用**
   - 如果同时导入了 Ultra 号与 Pro / 免费号，请务必在管理后台 `http://127.0.0.1:8083/admin` **只启用同一档位的主力账号**（例如只开启 Ultra 池），把其余档位保持「手动停用」。
   - 混池会导致高档请求被路由到低配号，不仅回复质量波动，还会频繁触发防降级熔断（429 冷却 2 小时）。
2. **多账号建议配置「一账号一独立代理池」防连坐**
   - 多个主力账号共用同一条出口 IP 高并发请求，一旦该 IP 触发临时风控，同出口的其他账号也会一起受波及。
   - **推荐做法**：在 `stack-config.json` 的 `proxy.pool` 配置多路稳定代理，然后执行 `python tools/bootstrap-stack.py sync-gateway --rebalance-proxies` 为已启用账号均匀分配独立出口（该操作不会触碰已停用账号）。
   - 如果你开启了 `proxy.strict_binding: true`，请确保每个启用账号都绑定了健康代理，否则无健康绑定代理的账号将不会被路由兜底。
3. **不要两台电脑同时高频共用同一批账号**
   - 把同一套 Cookie 同时放在两台电脑（或宿主机 + Docker）上高并发跑任务，极易因多出口 IP / 高频并发触发 Google 限流。
   - **正确做法**：切换设备前，先在旧设备执行 `stop.cmd` / `./stop.sh` / `docker compose stop` 停掉后台服务。
4. **4 条核心网关参数请保持默认不要乱改**
   - `multi_turn = false`：关闭网页端服务端多轮状态，防止上下文串味和挂死。
   - `strict_model = true`：开启严格防降级校验，防止请求的强模型被网页端悄悄降级成弱模型。
   - `auto_delete_conversation = true`：每次对话后自动清理网页端历史记录，避免历史堆积拖慢接口。
   - `stack-config.json` 中保持 `guard_mode = "observe"`、`enable_overflow_400 = false`：不要随意开启激进自动重试或强制 400 拦截。
5. **Cookie 失效如何正确处理**
   - 当某账号连续报 `401 / 403 / 登录失效` 时，先在浏览器打开 `https://gemini.google.com` 刷新并确认能正常发消息，再用 `sync-extension` 点一次「一键同步」即可；**不要用脚本暴力频繁刷号**。

---

## 二、代理与网络避坑（报错 `EOF` / `502` / 卡死头号原因）

1. **使用稳定干净的代理节点（推荐规则模式）**
   - `oauth2.googleapis.com/token: EOF`、`upstream returned no content frame` 等报错绝大多数源于代理节点抖动、频繁切出口 IP 或透明代理不稳定。
   - 建议使用长期稳定的单一地区优质节点，不要在跑长任务中途反复切换出口。
   - 可随时通过 `POST http://127.0.0.1:8083/admin/api/proxies/{id}/check` 单独测速某条代理节点，排查节点延迟或假死。
2. **启动顺序：先开代理，再开网关与客户端**
   - 宿主机默认自动探测 `7897 / 7890 / 10809 / 10808` 代理端口；自定义端口请修改 `stack-config.json` 的 `proxy.url`（直连写 `"none"`）。
   - **Docker 容器访问宿主机代理**：容器内不能用 `127.0.0.1:7897`，请使用 `http://host.docker.internal:7897`（`docker-compose.yml` 已内置 `host-gateway` 映射），同时确保宿主机代理软件开启了「允许局域网连接（Allow LAN）」。
3. **代理短暂断网后的自动恢复**
   - 后台看门狗检测到代理端口恢复连通后，会自动重置因网络闪断被临时标记失败的代理节点；但对于因账号配额/风控（`429 / 401 / 403`）引起的冷却锁，看门狗**不会**盲目解锁，避免顶风撞限流。

---

## 三、四端部署与隐私安全边界

1. **宿主机路径与换行符注意事项**
   - Windows 建议克隆到不含中文和空格的纯英文短路径（如 `D:\AI\antigravity-gemini-web-stack`）。
   - macOS / Linux 的 `.sh` 脚本要求严格 **LF** 换行；仓库已通过 `.gitattributes` 锁定 `*.sh text eol=lf`，如手动跨系统拷贝脚本导致报 `$'\r': command not found`，请用 `sed -i 's/\r$//' *.sh scripts/*.sh` 修正。
   - Docker 镜像以非 root（`uid=10001, gid=10001`）运行，Linux 宿主机首次挂载 `./data` 前请先执行 `mkdir -p ./data && chown -R 10001:10001 ./data`，避免写 `gemini.db` 报 `Permission denied`。
2. **本地私密文件绝不可外传或提交 Git**
   - 以下文件在每台机器/容器自动生成且已被 `.gitignore` 忽略，**切勿上传到公开仓库或发给他人**：
     - `api-key.txt`（本机接口密钥）
     - `admin-token.txt`（本机管理后台密码）
     - `data/gemini.db`（内含个人 Google Cookie、代理凭据与使用日志）
     - `stack-config.json` / `config.json` / `relay-observe.jsonl` / `*.log`
   - **换设备推荐做法**：在新设备跑 `install.cmd` / `./install.sh` 重新生成独立密钥，再用浏览器同步扩展导入账号，不建议跨机直接拷贝旧密钥。
3. **端口监听与客户端接入安全红线**
   - 宿主机 `8083` 和 `8084` **必须仅监听 `127.0.0.1`**，严禁改为 `0.0.0.0` 暴露到局域网或公网。
   - Docker 模式下 `8084` 虽在容器内监听 `0.0.0.0` 以供端口转发，但 `docker-compose.yml` 宿主机映射严格锁死 `127.0.0.1:8084:8084`；容器内 `8083` 默认仅听 `127.0.0.1`，仅在需要从宿主机打开 `/admin` 时临时加 `GATEWAY_HOST=0.0.0.0`（仍仅映射宿主机 `127.0.0.1:8083`）。
   - 所有客户端（Antigravity Lab、Claude Code CLI、Codex CLI、Google GenAI SDK）**一律连接 `http://127.0.0.1:8084`**，切勿绕过 `8084` 直连 `8083`——`8084` 负责 480KB 上下文预算、断连秒释、`?key=` 日志脱敏、路径穿越 403 拦截与 `/admin/*` 隔离保护。
4. **侧栏「网页额度监控」插件前提与安全设计**
   - 没装 Node.js 时，`8083 / 8084` 核心模型与 MCP 完全不受影响；如需侧栏监控面板，请安装 **Node.js 22+** 并在安装后**彻底重启一次 Antigravity Lab**。
   - 侧栏的代理状态展示仅以只读方式读取 `proxies` 表的名称/启停/失败数与 `accounts.proxy_id`，**绝不读取包含账密的代理 `url` 列**，也不会额外向 Google 发任何探测请求。

---

## 四、模型选择、并发与长任务实战建议

1. **按场景选模型，速度体验差一倍**
   - **`gemini-4-helium`**（自动兼容 `gemini-4-hydrogen`）：轻量、快、工具闭环最跟手，适合子代理、读文件、巡检、快问快答；
   - **`gemini-4-neon`**：均衡主力，适合日常编码与中等复杂度推理；
   - **`gemini-4-carbon`**：重度推理与深度审查，单步耗时较长，不建议拿来干简单跑腿活。
2. **并发数控制在 2–4 路以内最稳**
   - 尽管 `v3.2.0` 已实现对话与媒体全路径 `least-in-flight` 公平调度、独立代理隔离、350ms 代理错峰与毫秒级断连释放，但网页端账号池并非无限 QPS 接口，同一时间保持 **2–4 路并发**体验最流畅。
3. **超长对话适时压缩或新开窗口**
   - `8084` 内置 480KB 三层渐进式上下文预算，可保住核心指令、报错与原子工具组；但单条会话累计超过 **250K–300K** 时，建议主动执行 `/compact` 或新开对话交接。
4. **正确看待网页端固有边界（非代码 Bug）**
   - 网页端高峰期单步响应 8–20 秒属正常现象；画图（Nano Banana 2K/透明底）、生视频等耗时工具不会触发 30 秒首帧快切，请耐心等待。
   - 侧栏「网页额度监控」为防止触发 Google 风控，远程实测刷新严格限制 **15 分钟冷却、每小时最多 4 批**；冷却期内显示的是带时间戳的缓存值或本地估算值，切勿频繁强刷。

---

## 五、维护、升级与故障排障纪律

1. **手动停服或替换文件前，必须走 `stop` 或维护锁**
   - 后台看门狗每 10 秒巡检一次；直接强杀进程会被看门狗立刻拉起。
   - **正确停服方式**：运行 `stop.cmd`（Windows）或 `./stop.sh`（macOS/Linux），会自动写入 `maintenance.lock`、排空在途请求，再按「看门狗 → 中转 → 网关」逆序停服。
   - 维护完毕重新启动前，如使用了 `stack-ctl.py stop` 或手动开启了 `stack-ctl.py maintenance on`，请先执行 `python tools/stack-ctl.py maintenance off`（或通过 `stack-ctl.py ensure-ready` / `start.cmd`）解锁后再启动。
2. **遇到报错的 30 秒标准自查顺序**
   1. 运行 `health.cmd` 或 `./health.sh`，看具体哪一项 `[FAIL]`；
   2. 代理 `[FAIL]` → 检查本机代理是否开启、端口是否与 `stack-config.json` 一致，多代理场景看 `proxy_pool` 具体哪条节点异常；
   3. 账号池 `[FAIL]` 或全池 429 → 打开 `http://127.0.0.1:8083/admin` 检查账号健康度、代理绑定状态、是否混开低配号，或用浏览器扩展重新同步 Cookie；
   4. 中转或看门狗 `[FAIL]` → 先 `stop` 再 `start`，必要时查看 `start-log.txt` 与 `relay-observe.jsonl`。
3. **升级版本与维护同步纪律**
   - 替换生产 `gemini-web2api-go[.exe]` 或 `tools/` 前，先停服并备份 `data/gemini.db` 与旧二进制，确保随时可秒级回滚。
   - 维护者将本地生产改动同步回公开仓时，必须运行 `python scripts/sync-from-prod.py --prod-root <路径> --plugin-root <插件路径> --dry-run` 预检，自动强制 `sidecar.json` 中 `WEBQUOTA_ROOT=""` 并执行全仓隐私零泄露扫描。
