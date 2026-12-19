# 注意事项与避坑指南（必看 · v4.0.0）

本文汇总了这套技术栈在 Windows / macOS / Linux / Docker 四端实机运行、纯 Go 单二进制直连与多账号代理隔离中踩过的所有坑，部署或维护前请优先核对以下要点。

---

## 一、账号安全与防风控红线（最重要）

1. **严禁不同套餐账号混池启用**
   - 如果同时导入了 Ultra 号与 Pro / 免费号，请务必在管理后台 `http://127.0.0.1:8083/admin` **只启用同一档位的主力账号**（例如只开启 Ultra 池），把其余档位保持「手动停用」。
   - 混池会导致高档请求被路由到低配号，触发防降级熔断（429 冷却 2 小时）；v4.0.0 起冷却状态持久化写入 SQLite `strict_model_cooldowns` 表，重启不会清空，避免顶风反复撞限流。
2. **多账号建议配置「一账号一独立代理池」并理解出口一致性**
   - 多个主力账号共用同一条出口 IP 高并发请求，一旦该 IP 触发临时风控，同出口的其他账号也会一起受波及。
   - **阻断直连泄漏（v4.0.0 铁律）**：只要代理池已配置代理，哪怕所有代理暂时进入冷却或被禁用，8083 网关与后台轮换也**绝不会回退直连 Google**，避免真实本机 IP 暴露。
   - **严格出口绑定（`strict_proxy_binding`）**：`stack-config.example.json` 与 `bootstrap-stack.py` 默认开启 `strict_binding: true`，防止已绑定独立出口的账号漂移到其他 IP。开启严格绑定时，请确保每个启用账号都绑定了健康代理（可执行 `python tools/bootstrap-stack.py sync-gateway --rebalance-proxies` 按 `weight` 权重自动分配，不触碰停用账号）。
3. **浏览器单主控保活租约（不要手动双端狂刷 Cookie）**
   - v4.0.0 引入 **25 分钟浏览器单主控租约**（`ext_sync_lease_min`，可在 `/admin` 配置）：当你打开着浏览器并使用 `sync-extension` 同步 Cookie 时，网关在租约期内会自动跳过后台主动 `RotateCookies`，避免浏览器和网关抢刷同一批 Cookie 引发风控；关闭浏览器或租约到期后，网关自动无缝接管保活（带 `±30%` 抖动与错峰）。
   - 不要同时把同一批 Cookie 放在两台电脑（或宿主机 + Docker）上高并发跑任务；切换设备前先在旧设备执行 `stop.cmd` / `./stop.sh` / `docker compose stop`。
4. **4 条核心网关参数请保持默认不要乱改**
   - `multi_turn = false`：关闭网页端服务端多轮状态，防止上下文串味和挂死。
   - `strict_model = true`：开启严格防降级校验，防止请求的强模型被网页端悄悄降级成弱模型。
   - `auto_delete_conversation = true`：每次对话后自动清理网页端历史记录，避免历史堆积拖慢接口。
   - 完整套件模式下，`stack-config.json` 保持 `guard_mode = "observe"`、`enable_overflow_400 = false`。
5. **Cookie 失效如何正确处理**
   - 当某账号连续报 `401 / 403 / 302 servicerestricted` 时，先检查代理出口地区是否支持 Gemini（切到美国/日本等支持地区），再在浏览器打开 `https://gemini.google.com` 确认能正常发消息，用 `sync-extension` 点一次「一键同步」即可；**不要用脚本暴力频繁刷号**。

---

## 二、代理与网络避坑（报错 `EOF` / `502` / 超时头号原因）

1. **代理链已全量升级 uTLS + HTTP/2，节点质量依然是头号关键**
   - v4.0.0 起所有 HTTP/HTTPS CONNECT 与 SOCKS5 代理隧道统一走 `tls-client` 浏览器 uTLS + ALPN HTTP/2 指纹；但代理节点抖动、地区受限（如香港出口触发 `302 servicerestricted`）或中途频繁切出口仍会导致 `EOF` / `502` / 首帧超时。
   - 建议使用长期稳定的单一支持地区（如 US / JP / SG）优质节点，并可随时用 `POST http://127.0.0.1:8083/admin/api/proxies/{id}/check` 单独测速。
2. **启动顺序：先开代理，再开网关与客户端**
   - 宿主机默认自动探测 `7897 / 7890 / 10809 / 10808` 代理端口；自定义端口请修改 `stack-config.json` 的 `proxy.url`（直连写 `"none"`）。
   - **Docker 容器访问宿主机代理**：容器内不能用 `127.0.0.1:7897`，请使用 `http://host.docker.internal:7897`（`docker-compose.yml` 已内置 `host-gateway` 映射），同时确保宿主机代理软件开启「允许局域网连接（Allow LAN）」。
3. **代理短暂断网后的自动恢复**
   - 后台看门狗检测到代理端口恢复连通后，会自动重置因网络闪断被临时标记失败的代理节点；但对于因账号配额/风控（`429 / 401 / 403`）引起的冷却锁，看门狗**不会**盲目解锁。

---

## 三、两种模式选型、安全边界与隐私红线

1. **正确区分模式 A（直连 8083）与模式 B（经 8084 中转）**
   - **模式 A（纯 Go 单二进制，`--gateway-only` / `-GatewayOnly` / `GATEWAY_ONLY=1`）**：直接连接 `http://127.0.0.1:8083` 并携带 `api-key.txt`；已内置原生 4 协议（含 `/v1/messages`）和原生只读预算引擎，适合服务器、轻量容器或 Claude Code / Codex 单独使用。
   - **模式 B（Antigravity Lab 完整套件）**：本机所有客户端统一连接 `http://127.0.0.1:8084`；8084 提供 480KB 三层渐进预算、工具契约观察守卫、本机免密、`/admin/*` 与路径穿越 `403` 隔离、32MiB 请求体 `413` 防护及 2MiB 流式溢出显式 `502` 保护（绝不静默截断）。
2. **Docker 与非回环监听安全鉴权（Fail-Closed）**
   - 宿主机 `8083` 和 `8084` **默认且必须仅监听 `127.0.0.1`**，严禁直接暴露公网。
   - 一旦将 `8084` 绑定到 `0.0.0.0`（如 Docker 容器内），`local-relay.py` 会**强制校验 `WEBQUOTA_RELAY_TOKEN`**（未配置则直接拒绝启动，退出码 `2`）。`docker-entrypoint.py` 默认自动把 `/data/api-key.txt` 注入 `WEBQUOTA_RELAY_TOKEN`（也可通过 `RELAY_CLIENT_TOKEN` 自定义），客户端必须携带 `Authorization: Bearer <token>` 或 `x-api-key: <token>`。
   - 容器凭据（`ADMIN_TOKEN` / `API_KEY`）在 v4.0.0 全部通过子进程环境变量注入，绝不以明文命令行参数出现。
3. **本地私密文件绝不可外传或提交 Git**
   - 以下文件在每台机器/容器自动生成且已被 `.gitignore` 忽略，**切勿上传公开仓库或发给他人**：
     - `api-key.txt` / `admin-token.txt`
     - `data/gemini.db`（含个人 Google Cookie、代理凭据与请求日志）
     - `stack-config.json` / `config.json` / `relay-observe.jsonl` / `*.log`
4. **跨平台路径与换行符注意事项**
   - Windows 建议克隆到不含中文和空格的纯英文短路径（如 `D:\AI\antigravity-gemini-web-stack`）。
   - macOS / Linux 的 `.sh` 脚本要求严格 **LF** 换行；仓库已通过 `.gitattributes` 锁定 `*.sh text eol=lf`。
   - Docker 镜像以非 root（`uid=10001, gid=10001`）运行，Linux 宿主机首次挂载 `./data` 前请先执行 `mkdir -p ./data && chown -R 10001:10001 ./data`。

---

## 四、模型选择、并发与长任务实战建议

1. **按场景选模型，速度体验差一倍**
   - **`gemini-4-helium`**（自动兼容 `gemini-4-hydrogen`）：轻量、快、工具闭环最跟手，适合子代理、读文件、巡检、快问快答；
   - **`gemini-4-neon`**：均衡主力，适合日常编码与中等复杂度推理；
   - **`gemini-4-carbon`**：重度推理与深度审查，单步耗时较长，不建议拿来干简单跑腿活。
2. **并发数控制在 2–4 路以内最稳**
   - 尽管网关已具备全路径 `least-in-flight` 公平调度、独立代理隔离、350ms 代理错峰与毫秒级断连释放，但网页端账号池并非无限 QPS 接口，同一时间保持 **2–4 路并发**最稳。
3. **超长对话适时压缩或新开窗口**
   - 单条会话累计超过 **250K–300K** 时，建议主动执行 `/compact` 或新开对话交接。
4. **正确看待网页端固有边界（非代码 Bug）**
   - 网页端高峰期单步响应 8–20 秒属正常现象；画图（Nano Banana 2K/透明底）、生视频等耗时工具不会触发 30 秒首帧快切，请耐心等待。
   - 侧栏「网页额度监控」远程实测刷新严格限制 **15 分钟冷却、每小时最多 4 批**；冷却期内显示带时间戳的缓存或本地估算值。

---

## 五、维护、升级与 30 秒标准排障顺序

1. **手动停服或替换文件前，必须走 `stop` 或维护锁**
   - 运行 `stop.cmd` / `./stop.sh` / `python tools/stack-ctl.py stop` 会写入 `maintenance.lock`、排空在途请求并逆序停服，防止看门狗误拉起。
   - 维护完毕重新启动前，如存在 `maintenance.lock`，请先执行 `python tools/stack-ctl.py maintenance off`（或使用 `stack-ctl.py ensure-ready` / `start.cmd`）再启动。
2. **用 `X-Request-ID` 与漂移哨兵 30 秒精准定位问题**
   1. 运行 `health.cmd` 或 `./health.sh`（底层探测 `/_relay/health?deep=1`），确认哪一项 `[FAIL]`；
   2. 查看漂移哨兵 `GET http://127.0.0.1:8083/admin/api/drift`（或 `/admin` 首页卡片），若空帧率/工具解析错误激增，说明 Google 上游结构可能临时变动；
   3. 排查单次失败请求：拿到响应头里的 `X-Request-ID`，同时在 `relay-observe.jsonl`（`rid` 字段）与 `gemini.db`（`requests.request_id` 字段）一键关联两端日志；
   4. 若代理 `[FAIL]` → 检查代理软件端口与出口地区；账号池 `[FAIL]` → 打开 `/admin` 检查账号健康度、代理绑定与单主控租约状态。
3. **升级版本与维护同步纪律**
   - 替换生产 `gemini-web2api-go[.exe]` 前，务必停服并备份 `data/gemini.db` 与旧二进制，确保秒级可回滚。
   - 维护者向公开仓同步代码必须执行 `python scripts/sync-from-prod.py --prod-root <路径> --plugin-root <插件路径> --dry-run` 预检，自动强制 `sidecar.json` 中 `WEBQUOTA_ROOT=""` 并执行全仓隐私零泄露扫描。
