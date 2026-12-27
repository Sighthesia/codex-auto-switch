# codex-auto-switch

[English](README.md) | [简体中文](README.zh-CN.md)

Codex 账号自动添加和验证，限流/降智时自动切号并续跑会话，登录失效自动重登，并可用隔离槽位让每个账号独立运行、环境隔离，可进行账号静置。

![TUI 演示](docs/tui-demo.png)

## 功能

- **全自动加号接码** — 一条命令 `email---password---2FA` 建 Moltskin 浏览器
  配置、自动填密码+TOTP 登录、走浏览器 OAuth 拿令牌、建官方账号卡
  （slot 模式下直接进隔离槽位）；短信/邮箱验证码、CAPTCHA 需人工过一次，
  通过后自动继续。
- **隔离运行环境** — 可选 slot 后端：每账号一个 `bwrap` 沙箱槽位（见下节），
  独立 `CODEX_HOME`、machine-id、主机名、时区与代理，单活 daemon 切换。
- **降智 / 限流检测** — 事件驱动识别 `usage_limit_exceeded` 与
  「Selected model is at capacity」；`check` 四层探针（音频/延迟/指纹/能力差分，
  luna 对照；延迟层复用指纹层响应，不额外发请求）判降智，被标记账号自动标注停用、不再被选中。
- **自动切号续跑** — 切到额度最健康的账号，重启 app-server daemon，
  关掉限额弹窗给 Herdr pane 发 `continue`（无 Herdr 时无头 `codex exec resume`）；
  全部耗尽时通知一次并等任一恢复后自动切。跨账号会话可迁移/合并，
  原生会话选择器也能看到全部历史。
- **自动重登与账号静置** — 登录失效时用浏览器配置自动重登（`g` 单个 / `G` 全部失效）；
  `z` 静置账号：网页登出 + 服务端吊销 refresh token、保留卡片、退出候选，
  取消静置自动重新登录。
- **额度总览、体检报表与 TUI** — `status` 看全部账号 5h/7d 余量与重置时间；
  `pool report`（TUI 报表页）列出废号（含归档与静置）、按隔离方式/出口/套餐
  分组统计，并把 30 分钟内同期被标记的账号归为连带嫌疑；TUI 两页
  （账号卡片+总览表格 / 设置）管理池、策略、检测与账号运维。

## 依赖与选型理由

| 依赖 | 何时需要 | 作用 / 为什么选它 |
|---|---|---|
| Python 3.10+（纯标准库） | 总是 | 单文件零依赖：易审计、易移植、fork 后改一处即可 |
| [Codex CLI](https://github.com/openai/codex)（ChatGPT 登录） | 总是 | 实际客户端：daemon、会话 rollout 都归它管 |
| [CC Switch](https://github.com/farion1231/cc-switch) CLI/GUI | 取决于后端（见下） | 官方账号不进其故障转移队列，cc-switch 后端只能经其 CLI 切号/查额度，令牌轮换由它负责；slot 后端仅只读用于中转暂停信号与旧数据统计 |
| [Moltskin](https://github.com/yushui2022/Moltskin-Browser) | 加号/重登/静置时 | 每账号一个浏览器配置，才能自动网页登录（密码+TOTP）+浏览器 OAuth；设备码登录对 Team 账号不可用，故不用 |
| [Herdr](https://herdr.dev) | 可选 | 有它才能在原 pane 里续跑；没有则无头 `codex exec resume` |
| `bwrap` | slot 后端必需（Linux） | 命名空间隔离：独立 `CODEX_HOME`/machine-id/hostname |
| `sing-box` | 可选（仅 slot 的 `slot_gateway` 出口模式） | 每槽独立出口网关；`shared` 共享出口模式不需要 |
| Bun + `lmfpd` | 可选（指纹检测层） | 官方 Dubias 指纹判定 CLI，经 `bunx lmfpd@latest` 调用，缺失只影响指纹层 |

### CC Switch 的角色与后端选择

- `account_backend: "cc-switch"`（默认）：**核心依赖**。账号池、额度、切号、OAuth 库与令牌轮换都以 CC Switch 为唯一数据源，经 `cc-switch provider quota/switch` 驱动。
- `account_backend: "slot"`：账号、额度、切号、重登、令牌全部走槽位原生（槽内 `auth.json` + `wham/usage` + `slot_activate`），全程不经 CC Switch CLI；但仍有两处**只读** CC Switch：
  1. **中转暂停信号**：`pause_on_non_official` 读 CC Switch 当前 provider 卡判断是否非官方。
  2. **旧数据统计**：`slot import-legacy`、`pool report`、`pool detail` 读取 CC Switch DB/OAuth 库里的隔离前旧账号与历史。
- 两种后端都必需：Python、Codex CLI；做加号/重登/静置还需 Moltskin。

### 切到中转站会冲突吗？

不会，看门狗会自动暂停（默认 `pause_on_non_official: true`）：

- 检测到 CC Switch 当前卡是非官方（中转/自定义）后，整周期暂停：不查额度、不降智检测、不标记、不自动切号，并推进 rollout 偏移避免中转期间的完成事件在切回后误触发；切回官方卡后自动恢复。手动切号（TUI 确认 / `switch`）仍然可用。
- 暂停期间可直接原样敲 `codex resume <id>`（`~/.local/bin/codex` 轻量 shim，其它子命令与 `--last` 原样透传给 `/usr/bin/codex`，设 `CODEX_AUTO_SWITCH_CODEX_SHIM=0` 可临时关闭）：
  - 默认 `resume_on_relay_via: "relay"`：把该会话最新完整副本（含 `history_base` 祖先链）同步到宿主 `~/.codex`（只复制不删槽位文件，写库前自动备份），修复宿主 `threads` 行里失效的 `rollout_path`，并把该行 `model_provider` 绑定为当前中转 provider（Codex 本身拒绝跨 provider 恢复，不改会尝试走官方鉴权），随后用宿主 daemon 在中转站直接续聊，不消耗 GPT 账号额度。若物化失败会自动回退槽位路线。
  - 想改用槽位的官方 GPT 账号续聊：加 `--via slot`（如 `codex resume <id> --via slot`），或 `codex-auto-switch config set resume_on_relay_via slot`（也可在 TUI Settings → 中转时恢复方式 切换）。槽位路线以该槽位 `CODEX_HOME` + `--no-daemon` 拉起，读取槽内 `auth.json`。
  - 停在官方卡时：走正常 daemon 并自动按需把会话迁移到当前活跃槽位。
  - 等价入口：`codex-auto-switch resume <id或标题> [--via relay|slot]`（`sessions resume` 别名，支持标题/前缀）及 TUI Sessions 页 Enter。
- `slot` 后端额外会取消发布宿主 control socket/`auth.json` 软链并停掉当前槽位 daemon，让宿主 Codex 直接使用 CC Switch 写入的中转配置；`cc-switch` 后端只停自动动作（daemon 与 `~/.codex` 配置本就归 CC Switch/Codex 管）。
- 若设为 `false`，自动切号可能把中转配置覆盖回官方卡，建议保持开启。

## 系统适配与安装

核心逻辑（查额度、切号、读 rollout、TUI）跨平台；仅服务管理、客户端
探测、加锁与通知按平台分开（均封装在平台辅助函数里）：

| 平台 | 服务管理 | 客户端探测 | 验证状态 |
|---|---|---|---|
| Linux | systemd user 单元（`install.sh`） | `/proc` 扫描 | 参考平台，实测 |
| macOS | launchd 模板 [`packaging/macos/`](packaging/macos/) | `pgrep`/`ps` | 代码路径已审，未在实机跑通 |
| Windows | 任务计划程序 [`packaging/windows/install.ps1`](packaging/windows/install.ps1) | PowerShell CIM 查询 | 代码路径已审，未在实机跑通 |

```bash
# Linux
git clone https://github.com/Sighthesia/codex-auto-switch.git
cd codex-auto-switch && ./install.sh   # 装主脚本+3 个工具+单元，只启用按需 timer
./codex-auto-switch status             # 或不安装直接跑（macOS/Windows 亦然）
# macOS：按 packaging/macos/*.plist 里的说明 bootstrap 两个 launchd 单元
# Windows：powershell -ExecutionPolicy Bypass -File packaging\windows\install.ps1
```

默认按需启动：timer 每分钟检查，有 Codex 客户端才拉起看门狗，没客户端
宽限后自动退出、不常驻。想要常驻：Linux 执行
`systemctl --user enable --now codex-auto-switch.service` 并把配置里
`exit_when_idle` 设为 `false`。

## 常用命令

```bash
codex-auto-switch                  # 裸命令：终端开 TUI，后台跑看门狗
codex-auto-switch status [--watch|--json]
codex-auto-switch check [--all-slots]        # 降智检测（单层: check audio|latency|...)
codex-auto-switch pool list|detail|pin|enable|disable|unflag|shelve|unshelve|archive
codex-auto-switch pool report [--days 30] [--json]   # 账号体检：废号（含归档）、出口与连带标记相关性
codex-auto-switch switch <account>
codex resume <id> [--via relay|slot]          # 经 ~/.local/bin/codex shim 原样无感恢复（默认走当前中转）
codex-auto-switch resume <id或标题> [--via relay|slot] [--dry-run]  # 等价入口（sessions resume 别名）
codex-auto-switch sessions [--search 词]     # 跨账号会话：resume <id>|merge
codex-auto-switch slot init|add|list|verify|activate|sync|import-host|import-legacy
codex-auto-switch config show|set <key> <value>
codex-auto-switch-relogin --auto --all       # 全部失效账号自动重登
codex-auto-switch-relogin --add 'email---password---2FA'
systemctl --user status codex-auto-switch    # 服务状态（Linux）
```

完整键位见 TUI 设置页；状态与日志在 `~/.local/state/codex-auto-switch/`
（可用 `CODEX_SLOTS_DIR` 改槽位根目录）。

## 工作原理

```
rollout 出现 usage_limit_exceeded / capacity ─┐
                                              ├─► 额度确认 ─► 选最健康账号
                                              │        ├─ 有 ─► 切号+重启 daemon+续跑
                                              │        └─ 无 ─► 通知一次，等恢复后切号
切号后自动降智检测 ─ 判降智 ─► 标注停用该号 ────┘
```

## 隔离运行（slot 后端，可选）

两种后端的取舍：

| | `cc-switch`（默认） | `slot`（可选，Linux） |
|---|---|---|
| 隔离 | 无：共享 `~/.codex`、`auth.json`、state DB | 每账号独立 `codex-home` + 沙箱，互不可见 |
| 账号/额度来源 | CC Switch CLI 与其令牌库 | 槽内 `auth.json` + `wham/usage`（CC Switch 仅作暂停信号与旧数据统计） |
| 切换方式 | `provider switch` + 重启 daemon | 停旧槽、启新槽并原子发布宿主软链 |
| 适用 | 简单、与 CC Switch 完全共存 | 多账号防串扰、需独立代理出口时 |

切回 `cc-switch` 不动任何槽位数据；slot 仅在 Linux 下基于 `bwrap`，其他
平台请用默认后端。设置 `"account_backend": "slot"` 后，每账号独占一个
槽位 `~/codex-slots/slot-XX/`：

- **环境隔离**：`bwrap` 沙箱内独立 `codex-home/`（auth、会话、state DB）、
  双份 machine-id（系统 + dbus）、独立 hostname 与 `TZ`/`LANG`；
  宿主 `~/.codex` 与同机其他槽位以只读空掩码遮蔽，防串号、防误读。
- **网络隔离（fail-closed）**：每槽可设代理模式 `direct`（禁代理变量）/
  `shared`（共享出口 URL，即共享代理）/ `slot_gateway`（本机 sing-box 网关，
  OpenAI 域名只走该槽上游、禁 IPv6 与直连兜底）；配置缺失即拒绝发请求，
  不会静默直连。
- **单活切换**：同时只跑一个槽的 app-server daemon；切换时停旧验活、
  启新槽并验证 `daemon version`，再把宿主控制 socket 与 `auth.json`
  软链原子发布到新槽，已打开的客户端自动重连。
- **会话交接可控**：`share_sessions` 的槽位间默认迁移允许的会话
  （含关闭会话全量同步 `slot sync` 与宿主会话批量导入 `slot import-host`）；
  关闭共享的槽位之间不拷任何会话、也不带摘要，新槽从全新会话开始。
- **全局单份会话库**（`slot_global_session_store` 默认开）：所有 `share_sessions`
  槽位的 `codex-home/sessions` 与 `archived_sessions` 软链到同一共享目录
  （`~/codex-slots/shared/sessions`），每个号仍用自己的 `auth.json`、独立
  daemon、数据库与代理。普通会话直接复用原文件、零拷贝；带分叉链的会话只在共享库
  生成一次自包含规范文件（剥离文件头归属字段、保留完整历史），各号只在本地数据库
  登记索引。跨号切换/恢复不再按槽位复制几十 GB 的会话副本。私密槽位
  （`--no-share-sessions`）与宿主 `~/.codex/sessions` 保持独立目录；把某槽位改为
  `--no-share-sessions` 会自动解链回独立空目录（共享数据不动）。查看/合并存量槽位：
  `codex-auto-switch slot global-sessions`（预览）与
  `codex-auto-switch slot global-sessions --apply`（迁移，自动停启运行中的 daemon，
  迁移前备份各槽位数据库）。
- **原生令牌管理**：槽位 auth 只存槽内 `codex-home/auth.json`，
  额度走 `wham/usage`、刷新走加锁原子写，该路径全程不碰 CC Switch 数据库
  （仅有中转暂停信号与旧数据统计两处只读）。

```bash
codex-auto-switch slot add 'email---password---2FA'   # 一条命令：分配槽位+登录+建卡
codex-auto-switch slot list                          # iso=bwrap · home=...
codex-auto-switch slot verify|activate|sync slot-01
codex-auto-switch slot import-host --dry-run         # 预览把宿主旧会话导入槽位
codex-auto-switch slot import-legacy --dry-run       # 预览把隔离前旧账号（含检测记录）作为归档接入统计
```

## 配置简述

配置文件：Linux/macOS `~/.config/codex-auto-switch/config.json`，
Windows `%APPDATA%\codex-auto-switch\config.json`（可用
`CODEX_AUTO_SWITCH_CONFIG` 覆盖）；看门狗每周期热重载，无需重启。
不写文件即用默认值，`codex-auto-switch config show` 列出当前生效值，
下面只列最常用的几组（完整键名与默认见 `config show` 或 TUI 设置页）：

| 组 | 关键键 | 说明 |
|---|---|---|
| 切号策略 | `auto_switch_on_limit`（默认开）、`auto_switch_on_capacity`（默认开）、`auto_switch_on_degraded`（默认关：只标注停用不切号）、`selection`（候选排序）、`min_five_hour_remaining`/`min_weekly_remaining`（额度地板）、`pinned_account`（优先账号） | 决定何时切、切到谁 |
| 续跑 | `auto_continue`、`continue_prompt`、`merge_sessions_on_switch`、`resume_backend`（`auto/herdr/exec/none`） | 切后怎么接上原会话 |
| 检测 | `degrade_check_on_switch`、`degrade_check_layers`、`degrade_check_max_concurrent`（默认 2）、`degrade_check_min_interval_sec`（默认 900s） | 切号后自动降智检测的强度与节流 |
| 账号池 | `accounts.<账号>.enabled/priority/…`、`pool enable/disable/pin` | 每账号开关、优先级与地板覆盖 |
| 后端/隔离 | `account_backend`（`cc-switch`/`slot`）、`slot_proxy_mode_default`、`slot_shared_proxy_url`、`slot_share_sessions_default`、`slot_global_session_store` | slot 模式才生效，细节见隔离节 |
| 界面 | `notify`、`language`（`zh`/`en`/自动）、`tui_live_refresh_sec` | 通知与 TUI 语言/刷新 |

加号/重登与降智检测的参数不在主配置里写死，而是工具自己用 `--describe`
发布、TUI 渲染进设置页（见开发节）。

```json
{
  "continue_prompt": "继续刚才的工作，先汇报进度",
  "selection": "combined",
  "min_five_hour_remaining": 20,
  "accounts": { "you@example.com": { "enabled": true, "priority": 1 } }
}
```

## 开发与 Fork 自定义须知

- **布局**：主程序是根目录单文件 `codex-auto-switch`（纯标准库）；
  `tools/` 下是独立小工具——`relogin-moltskin.py`（加号/重登/静置）、
  `degrade-check.py`（降智检测）、`slot-gateway.py`（sing-box 网关渲染）、
  `slot-probe.py`（隔离探针），`install.sh` 把它们装成同名命令，
  主程序用 `CODEX_AUTO_SWITCH_DEGRADE` 等环境变量可覆盖其路径。
- **参数只改工具本身**：每个工具用 `--describe` 输出 JSON 参数 schema，
  主程序缓存后渲染进 TUI 设置页。新增/改名参数只改工具脚本，
  不要在主程序里再维护一份副本；工具若要解析 slot 代理，必须自己把
  slot 代理键纳入自己的配置白名单，否则 slot 模式会 fail-closed。
- **不可违反的不变量**（改行为前先读 `AGENTS.md`）：默认后端下 CC Switch
  是账号/额度唯一数据源，主程序不写其库、不管令牌轮换（仅重登工具在锁+备份下
  例外）；额度查询串行加锁；槽位之间永不共享 sessions/state DB；
  切 daemon 必须验活且不删活 socket；仓库里不放任何真实账号、邮箱、令牌或本机路径。
- **验证**：提交前至少跑
  `python3 -m py_compile codex-auto-switch && ./codex-auto-switch status`
  与 `CODEX_AUTO_SWITCH_CONFIG=/tmp/test.json ./codex-auto-switch --once --dry-run`；
  改完主脚本重跑 `./install.sh` 并重启服务后才算生效。
- 其余开发约定、子命令细节、槽位目录契约与验收标准见仓库根目录
  [`AGENTS.md`](AGENTS.md)；槽位设计细节在 `.specs/slot-isolation.md`。

## 界面用语

- **Moltskin** = 浏览器配置（加号/重登/静置用）。
- **续跑** = Herdr 原 pane 续跑（配置 `resume_backend=herdr`）；无 Herdr 时用无头 `codex exec resume`。
- **共享出口** = 槽位代理模式 `shared` 的共享网络出口（共享代理），不是对话共享；会话是否跨槽共享由 `share_sessions` 控制。

## 注意

- 额度统一走 CC Switch CLI 并串行加锁：每次查询可能轮换 refresh token，
  频繁并发查有触发复用检测的风险，工具已内置缓存/节拍化。
- 自动加号/重登从不走设备码登录；验证码等场景会停下等人工，超时可配。
- 本工具只管理你自己的账号；切换是否合规由你负责。

## License

MIT
