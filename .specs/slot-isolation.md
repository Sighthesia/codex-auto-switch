# 多账号槽位隔离改造方案（Slot Isolation）

> 状态：Phase 0 探针已通过；Phase 1–3 与 Phase 4 网关契约/渲染器已实现（`account_backend` 默认仍为 `cc-switch`，需手动切到 `slot` 灰度）
> 适用范围：`codex-auto-switch` 及其配套工具（`tools/degrade-check.py`、`tools/relogin-moltskin.py`、`tools/slot-gateway.py`、`tools/slot-probe.py`）
> 决策记录：D1–D4（见 §2）；本机基线与实现交接见 `HANDOFF-slot-isolation.md`

---

## 1. Intent（目标与背景）

当前多账号切换体系由 CC Switch 管理全部官方 OAuth 账号并覆写单一 `~/.codex/auth.json`，存在两类账号关联与稳定性风险：

1. **本地环境与机器指纹共享**：全部官方账号共享同一 `~/.codex/` 目录（同一 `installation_id`、`state_5.sqlite`、`logs_2.sqlite`、`models_cache.json`、`history.jsonl`、`sessions/`）以及宿主机 `/etc/machine-id`、`/var/lib/dbus/machine-id` 与 `hostname`。
2. **四链路出口未闭环**：推理/自动刷新（`codex app-server`）、查额轮换（`cc-switch provider quota`）、降智探测（`degrade-check.py`）和浏览器重登（`relogin-moltskin.py`）走各自独立的网络路径，缺乏按账号绑定的可插拔出口网关与 Fail-closed 熔断。

本改造目标是建立**「一账号一槽位」**的隔离运行时：

- **第一优先（当前即可落地）**：先完整实现并验证**本地环境与指纹隔离**（独立 `CODEX_HOME`、独立 `installation_id`、独立双 `machine-id`、独立运行态与凭据存储、单活槽位切换及跨槽续跑），**不阻塞于单账号固定代理资源**。
- **第二优先（按需插拔启用）**：网络层预先按「单 Podman `sing-box` 路由网关 + 分域 Fail-closed + MoltSkin 绑定同端口」设计好接口与配置契约；待具备单账号静态/住宅代理或粘性代理池后，仅填入上游代理凭据并启用网关即可闭环，无需重构目录或状态格式。

---

## 2. Confirmed Decisions（已拍板决策）

| 编号 | 决策项 | 已选方案 | 关键理由与边界 |
| --- | --- | --- | --- |
| **D1** | 隔离运行形态 | **方案 A（推荐）**：1 活 N 备按需槽位 + `bwrap` 宿主机透传隔离 + 可插拔单 Podman `sing-box` 路由网关 + 复用 MoltSkin | 本机物理内存 14 GiB 级、可用余量仅约 4 GiB，官方账号 10+ 个，单 `app-server` 约 250 MB，不能全员常驻容器；且本机为 Herdr + Codex TUI 本地开发模式（依赖宿主机工具链、`dcg`/`herdr` 钩子与本地 stdio MCP）。若 Phase 0 发现 `bwrap` 存在不可控的网络泄漏，或未来整体迁往 VPS，可按 §5 平滑升级至 **方案 B（纯 Rootless Podman 按需单槽 / `pasta` netns）**。 |
| **D2** | 代理接入节奏 | **先环境隔离，代理层可插拔** | 当前暂无单账号固定代理。Phase 0–3 先以 `proxy_mode: "direct" \| "shared"` 验证本地环境与指纹隔离；槽位元数据与四链路调用均预留 `proxy_mode: "slot_gateway"`，Phase 4 代理资源到位后无痛接入。 |
| **D3** | 非 OpenAI 流量路由 | **分域 Fail-closed 路由** | 启用代理网关后，仅 OpenAI/ChatGPT 及 Codex 遥测域名强制走槽位专属上游代理且**禁止 `direct` 回退（Fail-closed）**；Git、npm、PyPI、包管理及第三方 MCP 走宿主机默认路由/既有分流，避免消耗住宅流量与污染账号 IP。 |
| **D4** | 与 CC Switch 边界 | **官方槽位池由 `codex-auto-switch` 独占托管** | 同一账号不可同时保留在 CC Switch 活跃 OAuth 池和 Slot 池（防止 Refresh Token 双端轮换互踢）。CC Switch 继续作为第三方 API 中转卡及其他端（pi/opencode/claude/agy）的唯一配置源；切到非官方卡时沿用 `pause_on_non_official` 暂停槽位看门狗。 |

---

## 3. Architecture & Data Layout（目标架构与目录契约）

### 3.1 逻辑拓扑

```text
                ┌───────────────────────────────────────────────────────┐
                │  codex-auto-switch (槽位编排：选号/切换/查额/检测/续跑) │
                └──────┬──────────────────┬────────────────────┬────────┘
                       │                  │                    │
       ① 活跃推理(仅1槽)│   ② 查额/探测     │    ③ 登录/重登      │
                       ▼                  ▼                    ▼
          ┌───────────────────────┐  经 slot_proxy_url   ┌──────────────────────┐
          │ bwrap 隔离活跃槽位     │                     │ MoltSkin Profile #N  │
          │ codex app-server      │                     │ 保留指纹/密码/TOTP    │
          │ - 双 machine-id 隔离   │                     │ (网关模式下绑 281xx)  │
          │ - 独立 CODEX_HOME      │                     └──────────┬───────────┘
          │ - 独立 installation_id │                                │
          │ - 透传宿主机项目/工具   │                                │
          └───────────┬───────────┘                                │
                      │ (direct/shared 模式直走现网；               │
                      │  slot_gateway 模式走 127.0.0.1:281xx)       │
                      ▼                                            ▼
    ┌─────────────────────────────────────────────────────────────────────────┐
    │ [Phase 4 可选，按需启用] Rootless Podman: codex-proxy-gateway (sing-box) │
    │   127.0.0.1:28101 ──▶ Slot 01 专属上游 (OpenAI 域 Fail-closed, 禁 IPv6) │
    │   127.0.0.1:28102 ──▶ Slot 02 专属上游 (OpenAI 域 Fail-closed, 禁 IPv6) │
    │   ... (非 OpenAI 开发流量经网关 direct 出口走宿主机默认路由)             │
    └─────────────────────────────────────────────────────────────────────────┘
```

### 3.2 槽位目录布局（`~/codex-slots/`）

所有槽位状态与身份文件收口至独立目录（根路径可通过环境变量 `CODEX_SLOTS_DIR` 覆盖，便于测试隔离）。目录权限 `0700`，所有含凭据或账号标识的文件权限 `0600`。

```text
~/codex-slots/
├── slots.json                     # 槽位索引与全局 active_slot 指针（不含凭据）
├── slots.lock                     # slots.json / active_slot 变更的跨进程互斥锁
├── shared/
│   └── base-config.toml           # 无身份通用配置（UI/theme/MCP/hooks/projects/approval）
├── gateway/                       # Phase 4 启用，单 Podman sing-box 网关
│   ├── compose.yaml               # 或 systemd Quadlet 单元
│   └── sing-box.json              # 由各槽位 slot.json + proxy.secret.json 自动渲染
├── slot-01/
│   ├── slot.json                  # 槽位元数据（不含 token/代理密码，见 §3.3）
│   ├── proxy.secret.json          # 上游代理凭据（可选，0600，绝不入明文仓）
│   ├── machine-id                 # 固定 32 位小写 hex（无关联随机生成，0600）
│   ├── auth.lock                  # 该槽位 OAuth Refresh Token 轮换的跨进程锁
│   └── codex-home/                # 该槽位独立 CODEX_HOME
│       ├── auth.json              # 该账号唯一 OAuth 令牌（0600）
│       ├── installation_id        # 该槽位独立 UUID（首次初始化写入后固定）
│       ├── config.toml            # 由 shared/base-config.toml 合成
│       ├── AGENTS.md -> ~/.agents/AGENTS.md
│       ├── themes/ -> ~/.codex/themes
│       ├── sessions/              # 该槽位独立 rollout 目录
│       ├── state_5.sqlite         # 该槽位独立线程库
│       ├── logs_2.sqlite          # 该槽位独立日志库
│       ├── history.jsonl
│       ├── models_cache.json
│       └── (Codex 自动生成的其它运行态：app-server-control/、app-server-daemon/、goals_*.sqlite、memories_*.sqlite 等)
└── slot-02/ ...
```

- **单活约束**：所有槽位的 `codex-home/` 可同时存在，但任意时刻仅允许 **1 个**槽位拥有运行中的 `codex app-server`；由 `slots.lock` + 槽位进程校验共同保证。
- **运行态目录**：`~/.local/state/codex-auto-switch/` 继续保存看门狗状态、日志与快照；`state.json` 中记录 `account_backend`、`active_slot`、`slot_quota_ledger` 等编排态，不把槽位身份写入 CC Switch DB。
- **回滚/备份**：所有对 `slot.json`、`slots.json`、`auth.json`、`state_5.sqlite` 的写操作必须先落临时文件再 `os.replace` 原子替换；会话迁移前在 `STATE_DIR/backups/` 保留源库副本与原始 meta 行账本。

### 3.3 `slot.json` 与配套 JSON 契约

#### `slots.json`（槽位索引，唯一权威指针）

```json
{
  "schema_version": 1,
  "active_slot": "slot-01",
  "slots": ["slot-01", "slot-02"]
}
```

- `active_slot` 可为 `null`（未激活任何槽位）；写入必须持 `slots.lock` 并原子替换。
- `slots` 仅列出已初始化槽位目录名；每个槽位的详细元数据以 `<slot>/slot.json` 为准。

#### `slot-01/slot.json`（最小完整契约）

```json
{
  "schema_version": 1,
  "slot_id": "slot-01",
  "label": "acct-01",
  "account_email": "user@example.com",
  "account_id": "chatgpt-account-uuid",
  "moltskin_profile_id": "profile-uuid-or-null",
  "hostname": "ws-slot01",
  "tz": "UTC",
  "lang": "en_US.UTF-8",
  "proxy_mode": "direct",
  "gateway_port": 28101,
  "enabled": true,
  "created_at": "2026-12-19T00:00:00Z",
  "updated_at": "2026-12-19T00:00:00Z"
}
```

| 字段 | 类型 | 必填 | 说明与校验 |
| --- | --- | --- | --- |
| `schema_version` | int | 是 | 当前固定 `1`；读取时未知字段可忽略，未知主版本拒绝加载并提示迁移。 |
| `slot_id` | string | 是 | 必须等于目录名，格式 `^slot-[0-9]{2,}$`。 |
| `label` | string | 是 | 本地显示标签，不含凭据；默认等于 `slot_id`。 |
| `account_email` | string | 是 | 运行时本地元数据（不得出现在代码仓库/日志）；用于展示和 CC Switch 去重校验。 |
| `account_id` | string | 是 | ChatGPT account UUID；与 `auth.json` 的 `tokens.account_id` 一致性校验。 |
| `moltskin_profile_id` | string\|null | 是 | MoltSkin Profile 主键；未绑定前为 `null`，首次 `relogin --slot` 成功后回填。 |
| `hostname` | string | 是 | `bwrap --hostname` 值，默认 `ws-<slot_id>`；`--unshare-uts` 不可用时记录降级警告但保留字段。 |
| `tz` | string | 是 | 槽位进程 `TZ`，Phase 4 启用代理后应与出口地区对齐。 |
| `lang` | string | 是 | 槽位进程 `LANG`（UTF-8 locale，如 `en_US.UTF-8`），避免跨槽共享语言指纹。 |
| `proxy_mode` | enum | 是 | `"direct"` / `"shared"` / `"slot_gateway"`，见下。 |
| `gateway_port` | int\|null | 条件 | `slot_gateway` 模式必填，范围 `28101–28199` 且全池唯一；非网关模式可为 `null`。 |
| `enabled` | bool | 是 | `false` 时保留身份与令牌，但排除出自动选号、查额轮换与自动切换。 |
| `created_at` / `updated_at` | string | 是 | RFC3339 UTC 时间戳；每次元数据变更更新 `updated_at`。 |

`proxy_mode` 语义与四链路注入规则：

- `"direct"`：不注入槽位代理环境变量，沿用当前宿主机网络（Phase 1–3 环境隔离验证默认）。
- `"shared"`：四条链路统一走 `codex-auto-switch` 配置的 `slot_shared_proxy_url`；该配置缺失或非法时 fail-closed（报错并禁止发起 OpenAI 请求），不得静默回退 `direct`。
- `"slot_gateway"`：四条链路强制走 `http://127.0.0.1:<gateway_port>`（Phase 4 启用）。启动前必须校验本地网关监听健康，否则该槽位标记不可用而非直连。

#### `slot-01/proxy.secret.json`（Phase 4 启用；可选）

```json
{
  "schema_version": 1,
  "type": "http",
  "host": "proxy.example.net",
  "port": 8080,
  "username": "secret-user",
  "password": "secret-password"
}
```

- 仅存放单个槽位的上游代理凭据，`0600`，不得复制进 `sing-box.json` 明文日志或 git；网关渲染脚本只引用该文件/只读挂载。
- 缺省视为该槽位尚未配置上游，`slot_gateway` 模式下视为不可用（Fail-closed）。

### 3.4 指纹与环境隔离清单（7 项）

| 维度 | 隔离实现 | 说明 |
| --- | --- | --- |
| `/etc/machine-id` | `bwrap --ro-bind <slot>/machine-id /etc/machine-id` | 槽位创建时随机生成一次（`systemd-id128 new` 或等价 32 位 hex）并永久固定 |
| `/var/lib/dbus/machine-id` | `bwrap --ro-bind <slot>/machine-id /var/lib/dbus/machine-id` | 实测 `codex 0.179.0` 二进制引用该路径（宿主机上为 `/etc/machine-id` 软链），必须同步隔离 |
| `$CODEX_HOME/installation_id` | 独立 `codex-home/`，首次初始化写入独立 UUIDv4 | 彻底拆开当前多号共用的 `installation_id` |
| 本地状态与缓存 | 独立 `auth.json`、`state_5.sqlite`、`logs_2.sqlite`、`models_cache.json`、`history.jsonl`、`sessions/` | 避免跨账号日志/缓存/线程元数据串号；`CODEX_HOME` 内所有 Codex 状态都不共享 |
| `TZ` / `LANG` | `bwrap --setenv TZ ... --setenv LANG ...` | 启用专属代理后与出口 IP 所在时区对齐；Phase 1–3 也固定写入避免宿主环境漂移 |
| `hostname` | `bwrap --unshare-uts --hostname <slot.hostname>` | 视 Phase 0 用户命名空间权限结果启用（无权限时记录 WARN 并保留 `slot.json` 字段） |
| 浏览器指纹 | MoltSkin 独立 Profile 1:1 绑定 | 复用现有指纹补丁、密码与 TOTP；启用网关后在 `proxies` 表为该 Profile 绑定 `127.0.0.1:<gateway_port>`，WebRTC 仅代理，禁止直连暴露 |

### 3.5 四链路统一闭环与活跃槽位切换

1. **活跃 `codex app-server`（单槽互斥）**：
   - 新增槽位运行器（建议 `tools/slot_runner.py` 或主程序 `slot` 子命令），对外提供统一接口：`start_slot(slot)`、`stop_slot(slot)`、`slot_status(slot)`（含 `daemon version` 探活）、`slot_env(slot)`。Phase 1 由 `bwrap` 实现，方案 B 升级时仅替换该运行器实现。
   - 运行器持 `slots.lock`，以槽位 `CODEX_HOME`、双 `machine-id` 绑定、`TZ`/`LANG`、可选 `hostname` 和代理环境变量拉起该槽位 `codex app-server`；保留宿主机项目工作区、`/usr` 工具链、`dcg`/`herdr` hooks 与本地 stdio MCP。
   - 对外暴露**固定 Control Socket 路径**（由 Phase 0 验证采用 `--listen unix://<fixed-path>` 或 `app-server-control.sock` 软链切换），确保已运行的 Herdr Codex TUI 无需重启即可在切号后重连新槽位。注意当前代码中 `~/.codex/app-server-control`、`~/.codex/app-server-daemon` 与 `/tmp/codex-daemon-<uid>` 的路径假设必须参数化并经 P0-3 实测，禁止误删宿主机活跃 socket。
2. **原生槽位查额（替代 `cc-switch provider quota`）**：
   - 读 `<slot>/codex-home/auth.json`，经 `slot_proxy_url(slot)` 请求 `GET https://chatgpt.com/backend-api/wham/usage`。
   - 遇 401/token 即将过期时，持 `<slot>/auth.lock` 经同一代理向 `https://auth.openai.com/oauth/token` 刷新并原子写回 `auth.json`（不打印任何 token）；解析并兼容 `five_hour` / `seven_day` / `30_day` / 仅 `seven_day` 窗口，查额结果接入现有 `quota_ledger` smart 决策。
   - 该链路禁止读写 CC Switch DB 与 `codex_oauth_auth.json`。
3. **降智探测（`tools/degrade-check.py`）**：
   - 增加 `--slot <slot-id>`（或 `--auth-file <path>`）：读取目标槽位 `auth.json`，查询目标槽位 `state_5.sqlite` 的账号信息，并按 `slot_proxy_url(slot)` 传入 `--proxy`；`slot_gateway` 模式下未配置有效网关时 fail-closed，不得回退环境变量直连。
4. **登录 / 重登 / 新增（`tools/relogin-moltskin.py`）**：
   - 增加 `--slot <slot-id>`：完成 MoltSkin 网页登录 + 浏览器 OAuth 回调后，原子写入 `<slot>/codex-home/auth.json` 并更新 `slot.json`（`account_email`/`account_id`/`moltskin_profile_id`/`updated_at`），**不触碰 CC Switch DB 与 GUI**。
   - `slot_gateway` 模式下，在拉起 Profile 前自动校验/更新 MoltSkin `proxies` 表使该 Profile 指向 `127.0.0.1:<gateway_port>`；新增槽位时自动创建/绑定独立 Profile（独立指纹、密码、TOTP）。
5. **跨账号续跑桥接（Session Handoff）**：
   - 切号时：停止旧槽 `bwrap app-server`（确认进程退出）→ 若存在待续跑的 Herdr pane / `exec` 会话，仅把目标 `session_id` 的 rollout 文件与 `threads` 摘要行从旧槽导出 → 复用现有 `merge_sessions` 的 `creator_*` 剥离与 fork parent byte-offset 修正逻辑 → 导入新槽 `codex-home`（先备份、schema/offset 校验）→ 拉起新槽 `bwrap app-server` → 验证 `daemon version` → 发送 `continue`。
   - 不共享整个 `sessions/` 或 `state_5.sqlite`，只按需搬运当前活跃对话；正在写入/未关闭的 session 不搬运。

---

## 4. Constraints & Invariants（硬约束与不变量）

- **零敏感信息入库**：仓库代码、`.specs/` 与日志禁止出现任何真实邮箱、账号 ID、OAuth token、代理账号密码或个人绝对路径；`auth.json`、`proxy.secret.json` 与 `slot.json` 权限强制 `0600`（目录 `0700`）。
- **单活内存硬上限**：任意时刻最多只有 **1 个活跃槽位**运行 `codex app-server`（由 `slots.lock` 与进程校验保证），切号必须先确认旧槽退出再拉起新槽。
- **单源防互踢**：同一账号进入槽位并验证生效后，必须从 CC Switch 活跃 OAuth 存储中移除；严禁双端并发刷新同一 Refresh Token。每槽 OAuth 刷新必须持 `<slot>/auth.lock` 并原子落盘。
- **双后端可回滚**：在全量迁移完成前，配置提供 `account_backend: "cc-switch" | "slot"`（默认 `"cc-switch"`），灰度测试或排障期间可一键回退；切换后端不得破坏现有 CC Switch 状态。
- **Fail-closed 与宿主机旁路（Phase 4）**：`sing-box` 网关的 OpenAI 域名规则绝不配置 `direct` 回退；网关容器禁用 IPv6 出站；宿主机 Clash Verge / Mihomo TUN 必须对上游代理地址配置 `route-exclude-address`，避免二次劫持；网关或上游不可用时 OpenAI 请求必须失败而非直连。
- **不破坏宿主机工具链与守护逻辑**：`bwrap` 隔离仅覆盖身份/配置视图（双 `machine-id`、`CODEX_HOME`、`TZ`/`LANG`、可选 `hostname`），项目工作区、`/usr` 工具链、`dcg`、`herdr` 与本地 MCP 保持原生可用；所有 daemon socket 清理/终止逻辑必须按槽位路径参数化，绝不 unlink 宿主机活跃 app-server/updater socket。
- **Phase 0 不触碰生产状态**：所有探针仅在 `/tmp/codex-slot-spike/` 与隔离 `CODEX_HOME`/`CODEX_SLOTS_DIR`/`CODEX_AUTO_SWITCH_STATE_DIR` 中进行，不停止、不重启当前生产 app-server/看门狗，不改 CC Switch DB 与真实 `~/.codex/auth.json`。
- **可审计的验证**：AC-01–AC-10 的每条结论必须由可复跑脚本/命令及留存日志/输出证明；不得以人工印象或抽样代替。

---

## 5. Upgrade Path to Scheme B（向方案 B 的平滑升级路径）

方案 B（纯 Rootless Podman 按需单槽或独立网络命名空间）在**内核级网络防泄漏**与**直接迁往 VPS** 方面理论更彻底。本设计保留以下无痛升级条件与路径：

- **触发升级的两种场景**：
  1. Phase 0 探针证明 `codex` 二进制或其子进程存在绕过 `HTTPS_PROXY`/`ALL_PROXY` 直连 OpenAI（含 UDP/QUIC、WebSocket 或硬编码 DNS）的流量，无法靠环境变量封死。
  2. 未来决定把整套多账号池迁移至独立 VPS 无头运行，不再依赖宿主机桌面与本地工具链。
- **零迁移成本保证**：
  - 数据与契约不变：`~/codex-slots/` 目录结构、`slots.json`、`slot.json` schema、`machine-id`、`codex-home/`（含 `auth.json` 与 `installation_id`）、`proxy.secret.json` 与四链路接口全部保持原样。
  - 编排层只依赖 §3.5 定义的 `SlotRunner` 抽象；升级时仅新增/替换运行器实现，不迁移账号数据、不改状态格式、不重登任何账号：
    - 本地开发防泄漏升级：以 `pasta` + 独立 user/netns 包裹同一 `codex-home/` 与 `machine-id`（或改用按需单槽 Rootless Podman 容器，绑定挂载同一目录并保持写回 UID 映射一致），OpenAI 域透明代理/拦截，非 OpenAI 域走宿主默认路由。
    - 迁往 VPS 升级：为 `~/codex-slots/slot-xx/` 生成按需 `compose.yaml`（`proxy` + `app`），沿用同一份 `machine-id`、`codex-home/` 与 `proxy.secret.json`，`SlotRunner` 换为 Podman 驱动即可。
  - 升级验收沿用 AC-01–AC-10；在方案 B 落地前方案 A 的输出始终可作为回滚基线。

---

## 6. Phased Refactoring Plan（分阶段改造计划）

### Phase 0：技术假设探针（只测不改生产，先验证再写代码）

在独立临时目录 `/tmp/codex-slot-spike/` 中验证 4 个底层前提，并把实测结论回填本文件与交接文档：

1. **P0-1 `bwrap` 隔离与权限实测**：验证非 root `bwrap` 同时 ro-bind `/etc/machine-id` 与 `/var/lib/dbus/machine-id`、`--unshare-uts --hostname`、`CODEX_HOME` 注入，以及在其中启动 `codex`（含 `danger-full-access`、本地 shell 工具、`dcg` hook、`herdr` hook、`codegraph` MCP）无权限报错；同时确认隔离 `CODEX_HOME` 下 `app-server-control/`、`app-server-daemon/` 的落点与 `installation_id` 独立生成。
2. **P0-2 Codex 代理严密性实测**：指向本地抓包/日志代理（`HTTPS_PROXY`/`ALL_PROXY` 及大小写变体），运行一次完整对话、工具调用和 OAuth 刷新；再用不可达代理端口复测，确认无 OpenAI 直连泄漏（UDP/QUIC/WebSocket/DNS），决定是否需要在 Phase 1 提前引入 `pasta`/netns。
3. **P0-3 固定 Control Socket 热切换实测**：优先用前台 `codex app-server --listen unix://<tmp-socket>` 验证两个不同 `CODEX_HOME` 间停旧起新、控制 socket 固定路径/软链切换后，既有 Herdr Codex TUI 能否透明重连并响应 `continue`；同时确认 `/tmp/codex-daemon-<uid>` 与 daemon pid/lock 是否会跨槽冲突（在确认不干扰生产 daemon 前禁止调用生产 `daemon stop/restart`）。
4. **P0-4 单 Session 跨槽剥离续跑实测**：复制一个真实非活跃 session 的 rollout + `threads` 记录到临时第二个 `CODEX_HOME`，套用现有 `merge_sessions` 的 `creator_*` 剥离与 fork parent byte-offset 修正逻辑后执行 `codex resume`，验证无 `cutoff byte offset is past the source rollout` 或鉴权归属冲突。

**Phase 0 出口判据**：4 项均有可复跑脚本与原始输出；P0-1/P0-3/P0-4 全部通过（允许记录已声明的 `hostname` 降级），P0-2 结果决定 Phase 1/4 网络层是环境变量代理还是直接升级 `pasta`/方案 B。

### Phase 1：槽位骨架与本地环境隔离灰度（无需独立代理）

- 实现槽位管理命令：`slot init` / `slot list` / `slot inspect` / `slot verify`（根目录遵循 `CODEX_SLOTS_DIR`）。
- 实现 `slots.json` / `slot.json` 读写校验、`slots.lock` 互斥与原子替换；`shared/base-config.toml` 到 `<slot>/codex-home/config.toml` 的合成机制（保留通用 MCP/hooks/theme/projects，不含账号信息）。
- 实现 `SlotRunner`（`bwrap` 驱动）与活跃槽位守护封装：双 `machine-id`、独立 `CODEX_HOME`、`TZ`/`LANG`、可选 `hostname`、固定控制 socket；兼容现有 `daemon version` 探活与异常僵尸进程清理逻辑（路径全部按槽位参数化）。
- **阶段产出**：1–2 个测试槽可在 `proxy_mode: "direct"` 下完全独立运行，指纹检查脚本确认各槽双 `machine-id` 与 `installation_id` 互异且本地开发功能正常。

### Phase 2：槽位后端接入（查额 / 降智探测 / MoltSkin 写槽）

- 在 `codex-auto-switch` 中抽象 `AccountBackend`，支持 `account_backend: "cc-switch" | "slot"`：
  - 实现槽位原生 `wham/usage` 查额与 OAuth Refresh Token 原子轮换（持槽位 `auth.lock`，复用现有 `quota_ledger` 决策与解析兼容窗口）。
  - `tools/degrade-check.py` 支持 `--slot` 读取槽位 `auth.json` 并透传 `slot_proxy_url`。
  - `tools/relogin-moltskin.py` 支持 `--slot` 模式，直接原子写回 `<slot>/codex-home/auth.json` 与 `slot.json`（不触发 CC Switch 写库与 GUI 重启），并维护 MoltSkin Profile 绑定。
  - TUI/status 适配展示槽位模式下的隔离摘要（slot ID、代理模式、健康状态）并保持 `account_backend="cc-switch"` 兼容。
- **阶段产出**：单槽完整跑通「MoltSkin 重登 → 原生查额 → 降智探测」，零触碰 CC Switch。

### Phase 3：活跃槽位切号与跨号续跑

- 改造 `switch_and_resume` / `handle_exhausted` / `handle_flagged` 在 `slot` 后端下的执行链路：停旧槽 → 按需迁移活跃 session（剥离 `creator_*` + fork offset 修正 + 备份）→ 启新槽 → 验证 `daemon version` → 续跑 Herdr pane / `exec` 会话；保留等待/恢复/冷却/标记语义。
- 保留一键切回 `account_backend: "cc-switch"` 的回滚路径，且回滚不丢槽位数据。
- **阶段产出**：2–3 个备用号灰度实测「触发切号 → 旧槽退出 → 新槽启动 → Herdr 无缝 `continue`」，整机常驻内存增量 `< 80 MB`。

### Phase 4：可插拔 Podman `sing-box` 代理网关（待代理资源到位后执行）

- 搭建 `~/codex-slots/gateway/`（Rootless Podman `sing-box` 单容器，宿主仅绑定 `127.0.0.1:28101–28199` + 从槽位生成 `sing-box.json` 的脚本，渲染前校验 `slot_id`/`gateway_port` 唯一）。
- 落地分域 Fail-closed 规则：OpenAI/ChatGPT/Codex 遥测域仅路由到槽位专属 upstream 且无 `direct` 回退；非 OpenAI 域走容器 `direct` 出口回宿主机默认路由；容器/上游禁用 IPv6 出站与泄漏路径；上游故障时 OpenAI 请求必须失败。
- 在 `relogin-moltskin.py` 中增加 `slot_gateway` 模式下自动同步 MoltSkin `proxies` 表绑定 `127.0.0.1:<gateway_port>`、WebRTC 仅代理的逻辑。
- 输出 Clash Verge `route-exclude-address` 所需上游 IP 清单检查工具，并在槽位/网关启动前校验 `proxy_health`。
- **阶段产出**：任意槽位切为 `proxy_mode: "slot_gateway"` 后，四链路出口 IP 100% 一致；上游故障时 OpenAI 请求 100% 熔断失败，不泄露宿主机 IP；非 OpenAI 开发流量不经过槽位上游。

### Phase 5：全量迁移、解耦 CC Switch 与文档收尾

- 逐批把官方账号迁入独立槽位（推荐在新槽位全新指纹下重登，避免复用旧关联会话）。
- 稳定观察数日无互踢/异常后，从 CC Switch 移除已迁移官方账号的 OAuth 记录。
- 同步更新 `AGENTS.md`、`README.md`、`README.zh-CN.md`、本机配置清单与加密灾备方案（将 `proxy.secret.json` 与 `slot.json` 纳入加密层）。

---

## 7. Acceptance Criteria（可验证验收标准）

### 环境隔离阶段（Phase 0–3，不依赖固定代理）

- **AC-01（双 machine-id 与 installation_id 隔离）**：两个不同槽位内执行探针，`cat /etc/machine-id`、`cat /var/lib/dbus/machine-id` 均等于各自 `<slot>/machine-id` 且两槽互异；各自 `$CODEX_HOME/installation_id` 均为独立 UUID 且与宿主机 `~/.codex/installation_id` 不同。
- **AC-02（本地开发体验无回归）**：在活跃槽位 `bwrap` 环境中运行 Codex，确认本地项目读写、`dcg` PreToolUse hook、`herdr-agent-state.sh` SessionStart hook 与本地 stdio MCP（如 `codegraph`）均正常工作。
- **AC-03（单活内存硬约束）**：切号前后进程表仅存在 **1 个**槽位 `codex app-server` 实例，旧槽位进程已完全退出，整机常驻内存相比改造前增量 `< 80 MB`（以可复跑采样脚本与 `ps` 输出为证）。
- **AC-04（槽位原生查额与锁保护）**：`slot` 后端查额直接请求 `wham/usage` 并正确更新 `quota_ledger`；Refresh Token 刷新持 `auth.lock` 原子落盘且权限 `0600`；该链路不读写 CC Switch DB 与 `codex_oauth_auth.json`。
- **AC-05（工具链打通）**：`tools/degrade-check.py --slot <id>` 与 `tools/relogin-moltskin.py --slot <id>` 均可独立工作，日志无明文 token/密码泄露，`relogin --slot` 不触发 CC Switch 写库/GUI。
- **AC-06（跨槽续跑可用）**：人为触发槽位切换后，目标 Herdr pane 经单 session 迁移剥离 `creator_*` 后 `continue` 成功接续，无 `cutoff byte offset` 报错，且两个槽位的 `logs_2.sqlite` / `installation_id` 保持分离。
- **AC-07（双后端可回滚）**：将 `account_backend` 切回 `"cc-switch"` 后，既有测试与看门狗行为完全保持兼容，槽位数据不被破坏。

### 代理网关阶段（Phase 4，待上游代理到位后验收）

- **AC-08（四链路出口闭环）**：在 `slot_gateway` 模式下，同一槽位的推理、查额、降智探测、MoltSkin 浏览器访问 IP 检测页返回的出口 IP 100% 一致，且与网关日志审计记录吻合。
- **AC-09（Fail-closed 防泄漏）**：故意破坏测试槽位上游代理凭据或停用上游端口/网关端口后，该槽位对 OpenAI 域名的 IPv4 与 IPv6 请求均超时或报错退出，**绝不返回宿主机真实公网 IP**，也不回退 `direct`。
- **AC-10（分域不污染开发流量）**：在 `slot_gateway` 模式下，非 OpenAI 开发流量（如访问公共代码仓库/包镜像）走宿主机默认路由，不经过槽位住宅代理通道。

---

## 8. 实现状态与 Phase 0 实测结论（2026-12-19）

- **Phase 0 探针脚本**：`tools/slot-probe.py`（可复跑、隔离目录、默认不触碰生产状态），实测 P0-1~P0-4 全部通过：
  - P0-1：`bwrap` 双 machine-id 路径与两槽互异、`--unshare-uts --hostname` 非 root 可用、独立 `CODEX_HOME`/`installation_id`、宿主工具链可见。
  - **关键实测修正**：宿主机 `/var/lib/dbus/machine-id -> /etc/machine-id` 为软链，`bwrap --ro-bind <file> /var/lib/dbus/machine-id` 会报 `Can't mount on symlink destination`；实现改为维护 `<slot>/dbus/machine-id` 并 `--ro-bind <slot>/dbus /var/lib/dbus`（目录绑定）。
  - P0-2：`codex 0.179.0` 二进制包含大小写 `http_proxy`/`https_proxy`/`all_proxy`/`NO_PROXY` 与 `CODEX_NETWORK_PROXY` 字符串；shared 代理注入与缺失 fail-closed 验证通过；带真实凭据的在线抓包泄漏测试仍需人工按住户账号执行（记录为 manual）。
  - P0-3：单活热切换实测通过：停旧槽（`daemon stop` + 清除残留 `app-server daemon pid-update-loop` 辅助进程）→ 启新槽 → `daemon version` 为 running，`ps` 仅 1 个 managed-daemon。发现并修复：`daemon stop` 不会回收其 `pid-update-loop` 子进程，`slot_stop` 需显式清理。
  - P0-4：合成 fork 谱系（parent + child）跨槽迁移通过：同步迁移 fork parent lineage、剥离 `creator_*`/`account_scoped`、将 parent 剥离产生的字节差传播到 child `history_base.end_byte_offset`、双库备份 + ledger、`logs_2.sqlite` 与 `installation_id` 保持槽位隔离。
- **已实现入口**：
  - 主程序新增 `slot init|list|inspect|verify|activate|start|stop|update`、`account_backend`、`slot_shared_proxy_url`、`slot_gateway_health_timeout_sec`、`slot_switch_grace_sec`、`slot_migrate_sessions_on_switch`；`SlotRunner`（`_slot_bwrap_argv`/`slot_env`/`slot_start`/`slot_stop`/`slot_activate`）、原生 `wham/usage` 查额与 `auth.lock` 下 OAuth 刷新、跨槽 session 迁移、后端分发（provider/quota/profile/switch/degrade/TUI worker）。
  - `tools/degrade-check.py` 支持 `--slot <id>` / `--auth-file <path>`，按 `slot.json` 代理策略 fail-closed。
  - `tools/relogin-moltskin.py` 支持 `--slot <id>`（及 `--slot <id> --add email---password---2FA` 创建/绑定 Profile），原子写 `<slot>/codex-home/auth.json` + `slot.json`，不触碰 CC Switch DB/GUI；`slot_gateway` 时同步 Moltskin `proxies`/`profiles` 绑定。
  - `tools/slot-gateway.py` 渲染/校验 `sing-box.json`（OpenAI 分域仅走槽位上游、无 direct 回退、IPv6 block、其余走 direct）与 `compose.yaml`；缺凭据/重复端口/网关未监听直接失败。
  - `tests/test_slot_isolation.py` 覆盖上述行为；既有测试全绿。
  - 补全单活客户端桥接：`_slot_publish_host_control` 在槽位激活成功后将宿主 `~/.codex/app-server-control/app-server-control.sock` 原子指向活跃槽位 socket；`_state_db_path` 在槽位后端将会话/rollout 监控切到活跃槽位的 `state_5.sqlite`（cc-switch 模式仍用宿主 DB）。
  - 2026-12-20 已正式切换生产：`account_backend=slot`、`slot-01` 激活运行（`slot-02` 备用待命），宿主旧 `~/.codex` daemon 已停；配置备份在 `~/.local/state/codex-auto-switch/backups/config.pre-slot-backend.json`。
  - 同日 P1 加固：bwrap 在可写 `$HOME` 绑定后追加只读空遮蔽（`~/.cc-switch`、兄弟槽位目录、`~/codex-slots/gateway`）以及宿主 `~/.codex` 敏感运行态遮蔽（`auth.json`/state 库/日志/会话目录），并保留 hooks/themes/工作区可读；`tests/test_slot_isolation.py` 新增负向读取校验。槽位 `LANG` 对齐宿主 `zh_CN.UTF-8`、`TZ=Asia/Shanghai`；实测 `slot-01 → slot-02 → slot-01` 单活切换与宿主控制 socket 发布正常。
  - 同日 P0 数据清理与扩容：备份 CC Switch 关键数据（DB + OAuth store）后，移除 `slot-01/02` 在 CC Switch OAuth 存储中的重复记录并重新登录了其中失效的槽位令牌；为 3 个历史官方账号创建 `slot-03/04/05` 并移出其 CC Switch OAuth 记录，旧 refresh token 均已失效；其中两个账号已弃用并停用归档（`enabled=false`），仅保留 `slot-05` 启用待在 Moltskin 完成短信验证重登。
  - 同日跨槽续跑双模式：默认 `slot_migrate_sessions_on_switch=true` 保留单会话迁移；设为 `false` 时启用稳妥模式——切换前从旧槽 rollout 提取有界脱敏纯文本摘要，切换后 Herdr pane 先 `/new` 再发摘要提示，无头 exec 启动全新 `codex exec`（不 `resume` 旧 id、不杀旧 TUI holder），绝不复制原始 rollout/state。`tests/test_slot_isolation.py` 覆盖两种模式及摘要脱敏/新会话命令。
- **仍待人工/资源到位后验收**：AC-02（真实槽位内本地项目读写/dcg/herdr hooks/stdio MCP 端到端）、AC-03 内存增量采样、AC-04/05 真实账号在线查额与浏览器重登（`slot-05` 待 Moltskin 手动登录；`slot-03/04` 已弃用停用）、AC-06 真实 `codex resume` 端到端、AC-08~10 需 Phase 4 上游代理/网关容器实际运行与出口 IP 对照。
