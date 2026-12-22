# codex-auto-switch

[English](README.md) | [简体中文](README.zh-CN.md)

当 Codex 当前 ChatGPT 账号撞到用量上限时，自动在 [CC Switch](https://github.com/farion1231/cc-switch)
里切换到其他官方账号，重启 Codex app-server daemon，并续跑被打断的会话——所有账号都没额度时还会通知并等待恢复。

**自动切换才是核心。** 全部账号的额度视图（`status`）只是辅助功能，方便你看清为什么切、切到了谁。

![codex-auto-switch TUI 演示](docs/tui-demo.png)

*TUI 界面（演示用假账号，由 `tools/render_demo.py` 渲染）。*

> 为什么要做这个工具？CC Switch 原生无法轮换官方 ChatGPT 账号：官方账号不进故障转移队列
> （[文档](https://github.com/farion1231/cc-switch/blob/main/docs/user-manual/en/4-proxy/4.3-failover.md)，
> [issue #8077](https://github.com/farion1231/cc-switch/issues/8077) 仍未关闭），其"额度保护"
> （[PR #8395](https://github.com/farion1231/cc-switch/commit/aa42a93d52b2b18d26e58e9b7872a3966738f6e2)）
> 只在本地代理路由官方请求时**暂停**请求，从不切换账号。本看门狗通过 CC Switch 自己的 CLI 驱动它，
> 因此 CC Switch 仍是账号与额度的唯一数据源。

## 功能

- **事件驱动检测** — 监听已注册 Codex 会话是否有回合以 `usage_limit_exceeded` 失败结束
  （rollout 文件里的 `event_msg` / `task_complete`），并与终端 pane 的限额对话框、
  CC Switch 额度（当前账号确已 100%）交叉确认。没有盲目轮询、没有被聊天文本误触发。
- **自动故障转移** — 选择最健康的官方账号（5 小时用量最低，其次 7 天用量最低），用
  `cc-switch provider switch` 切换，重启 `codex app-server daemon`，关掉限额对话框，
  并给每个受影响的 [Herdr](https://github.com/herdrdev/herdr) pane 发送 `continue`。
  每次成功切换（自动或手动）都会发桌面通知，显示新账号及其额度（受 `notify` 开关控制）。
- **无可用账号时等待** — 所有账号额度耗尽时只通知一次，并每 2 分钟复查；
  任一账号恢复额度后自动切换并续跑。
- **降智检测** — `codex-auto-switch check`（转发给独立脚本
  `codex-auto-switch-degrade`）按四层判据查当前账号是否降智/坏号：
  连接层（逐模型延迟与过载体）、音频层（向 GPT-6.3 Astra 发送 1 秒 WAV
  `input_audio`；400「不支持音频输入」说明请求被路由到不支持音频的 luna 池，
  直接判降智并跳过后续层）、指纹层（Dubias 数值采样 + 官方 `lmfpd` 判定，
  含 luna 对照组）、能力层（luna 与旗舰同题差分；Astra ≥ 6.3 以 persistent
  思考强度 `reasoning.effort=disabled` 探测，被路由到 luna 池会返回
  `unsupported_value`、被标记账号返回 `server_is_overloaded`，均判降智；
  luna 对照组保持 `medium`）。
  出现 "Selected model is at capacity"（Codex 对 `server_is_overloaded` 的措辞）
  说明账号已被标记：检测层判降智；看门狗在 rollout/pane 检测到该错误（或切号后
  检测判降智）时会把当前账号记为已标记（6 小时内不参与自动选择），并在配置中
  自动停用并标注（`enabled:false` + `disabled_reason`/`disabled_at`，
  status/TUI/pool 显示「已停用·降智」「已停用·capacity标记」等），切换到最佳未标记
  可用账号并续跑受影响会话。正在重试（working）的 pane 出现显式容量重试横幅
  （`Reconnecting... · Selected model is at capacity`）时立即按同样流程标注、停用
  并切号，不等 `task_complete`。手动 `check` / TUI 检测判降智时同样会标注并自动
  停用；重新启用账号（`pool enable` 或 TUI 空格）会恢复候选资格但保留标记
  （卡片显示「已标记·降智」等），标记只能由 `pool unflag <账号>`（仅 CLI；TUI
  不提供逐账号取消标记）清除；再次检测到仍会重新标记并停用。手动可跑全量或单层，
  探针串行且带请求间隔（`degrade_check_request_interval_sec`，默认 2s，跨进程全局节拍）；
  所有入口（看门狗/TUI/CLI）按账号独立加锁与限频（`degrade_check_min_interval_sec`，
  默认 900s，同一账号进行中或过近时跳过，其他账号不受影响；手动 CLI/TUI/批量检测不受
  间隔限制，仍占用同账号单飞锁与并发许可并刷新时间戳），不同槽位可同时检测，
  全局并发上限 `degrade_check_max_concurrent`（默认 2），进行中或超限时直接跳过且不发
  任何请求。`check --all-slots` 会并发检测所有启用且持有令牌的槽位并汇总输出。
  TUI 账号页建议总览的「并发」徽标以极简 `当前/历史峰值` 展示（如 `0/2`，前者当前并发、
  后者历史测到的最大并发）；`status`、`check --concurrency [--json]` 与批量输出
  显示当前运行数/上限、运行中账号与触发方式，以及持久化的历史最高并发
  （含时间与当时账号）；正在检测的账号卡会显示「⏳ 检测中」。每次成功切号后按配置方案（`auto` 为最新 astra/sol 旗舰，`manual`
  为勾选的一个或多个模型）与 luna 对照组做检测（默认 full 四层全量），只通知 +
  存证（`~/.local/state/codex-auto-switch/checks/`）；判降智时看门狗会把该账号
  记为已标记并切走（见上）。探针令牌只读：
  默认当前 Codex 账号，`--source pi` 走 pi 的 openai-codex 令牌。探针与判定逻辑
  独立在仅用标准库的脚本 `tools/degrade-check.py`（安装为
  `codex-auto-switch-degrade`）中，可直接单独修改检测方法，不必改动看门狗/TUI。
- **续跑通知** — 切号通知会列出正在续跑的 session（标题 + 短 ID）；Herdr pane
  只有在本次续跑对应的 rollout 中出现新的 `task_complete` 事件后才发完成通知，
  无头 `codex exec resume` 则按进程退出确认；再次撞限额、明显未启动或超时会分别
  提示，避免续跑耗时较长时被误认为失效或过早通知完成。
- **按需启动** — 默认不在登录时常驻：一个每分钟触发的 timer 在 Codex 启动时拉起它，
  Codex 关闭一段时间后它自行退出。
- **跨账号会话** — Codex 原生续聊列表只显示当前账号创建的会话。`codex-auto-switch sessions`
  可列出并续聊所有账号的会话；`sessions merge` 可清除创建者标签（跳过打开中/刚活跃的
  session、带备份账本与回滚），让原生列表重新显示全部会话。看门狗可在每次切换后自动执行
  这个合并（`merge_sessions_on_switch`）。
- **额度总览** — `codex-auto-switch status` 打印每个官方账号的 5 小时与 7 天用量及重置时间
  （本地时区 + 倒计时）。`--watch` 原地刷新，`--json` 输出机读格式。
  （CC Switch CLI 只能逐个查询单个 provider 的额度，这里补齐了全量视图。）
- **自动重新登录** — TUI 账号页的 `g`（选中账号）/ `G`（全部失效账号）或
  `tools/relogin-moltskin.py --auto --all` 会驱动与账号邮箱同名的 Moltskin
  浏览器配置，先用配置已存的密码/2FA 自动完成 ChatGPT 网页登录（会话失效时），
  再走与 CC Switch 相同的浏览器 OAuth 流程（不使用设备码，支持 Team
  工作区），校验身份后带备份/CAS 原子更新 CC Switch OAuth 存储，并临时重启 CC
  Switch GUI 避免旧内存 token 覆盖新登录。也支持剪贴板模式，消费 CC Switch GUI
  复制的登录链接。`--add 邮箱---密码---2FA密钥` 一键创建 Moltskin 配置、完成 ChatGPT
  登录（手机/邮箱/人机验证会在可见窗口等待人工完成）并把账号与官方卡加入 CC Switch；
  CC Switch 4.0.56 起不再因 OAuth 存储变化自动建卡，`--add` 会在停 GUI + 持锁 + 备份下
  直接建卡，遇到只有 OAuth 记录、没有卡片的同邮箱账号则复用并补建；`--ensure-cards`
  可随时批量补齐缺失卡片。TUI 在账号页直接提供新增（`a` 或底部新增行）、重登录选中账号（`g`）
  与重登录全部失效账号（`G`），账号脚本通过 `--describe` 公布可配置参数，由 TUI 在设置页
  「账号维护」分区直接渲染。
- **同源额度与 token 安全** — 额度只来自 `cc-switch provider quota`；实时查询用
  跨进程 `quota.lock` 串行化，服务每次启动强制实时检查一次并把结果写入决策账本。
  默认 `smart` 刷新模式从缓存账本里选候选，只在切换前对选中的账号做一次实时核验
  （一次查询代替全量查询）；额度耗尽的账号按真正卡住它的窗口（5h、周额度或配置门槛）
  计算恢复时刻，到点只单查该账号。`live` 模式恢复每次决策全量实时扫描 +
  `quota_rescan_min_sec` 突发复用。支持 business 工作区仅返回 `30_day` 档位的额度解析。
- **daemon 生命周期** — 切号后的 daemon 重启用 `daemon version` 校验（必要时回退
  stop + start）；`daemon restart` 失败时不会被仍在运行的旧/非托管 app server
  蒙混过去：若 CLI 报「not managed」，只终止占用控制 socket 的
  `app-server --managed-daemon` 进程再启动新的托管 daemon。绝不删除仍在使用的
  daemon/updater socket；systemd 单元使用 `KillMode=process`，watcher 停止/重启
  不会连带杀掉 Codex daemon；卡在重连失败横幅的 pane 会先确保 daemon 运行再发
  Ctrl+R，最多每分钟重试一次。当前账号若出现在 `flagged_accounts`（即使是其它
  进程如手动检测写入），watcher 下一轮会保留其标注原因并切换到其他账号。
- **守卫措施** — 单实例锁、每 pane 触发冷却、每小时最多切换 3 次、干跑模式。
- **可配置** — 账号池启用/停用与置顶、每账号额度门槛、候选选择策略、自定义续跑提示词、
  daemon 重启与通知开关。配置每轮热加载，改策略不用重启服务。交互式 `tui` 在一个界面里管理账号与策略。

## 工作原理

```
rollout task_complete (usage_limit_exceeded) ─┐
pane 显示限额对话框 ───────────────────────────┼─► 用 quota 复核确认
                                                │   cc-switch quota = 100%
                                                ▼
                              扫描全部官方账号
                               ├─ 有可用 ─► 切换 ─► 重启 daemon
                               │                └─► 关对话框 ─► 发送 "continue"
                               └─ 无可用 ─► 通知 ─► 等待 ─► 复查 ─► (循环)
```

## 依赖

- Python 3.10+（仅标准库），支持 Linux、macOS、Windows
- [CC Switch](https://github.com/farion1231/cc-switch)
  - CLI 在 `PATH` 中（开发测试基于 5.13.0）：额度查询、切换、账号/token 存储操作
  - 桌面 GUI（测试基于 4.0.54）：管理官方账号卡与浏览器登录流程；自动重登录写入
    时会临时重启运行中的 GUI，避免其内存里的 token 缓存与磁盘不一致
- Codex CLI（官方版，ChatGPT 登录）在 `PATH` 中（测试基于 0.177.4，托管
  app-server daemon 0.178.0）
- 自动重新登录（TUI 的 `g`/`G` 快捷键或 `tools/relogin-moltskin.py`）：需要
  [Moltskin](https://github.com/yushui2022/Moltskin-Browser) 浏览器、与每个账号
  邮箱完全同名的浏览器配置，以及 Moltskin 本地 API 服务（未运行时会自动执行
  `moltskin --serve`）；剪贴板模式另需 `wl-paste`（wl-clipboard）或 `xclip`。
  `--auto` 不需要点击 CC Switch GUI，复用 `localhost:1455` 回调。Linux 已实测；
  macOS/Windows 上自动模式不会关闭/重启正在运行的 CC Switch GUI，请先手动关闭
  GUI 或使用剪贴板模式
- Linux 服务安装使用 systemd 用户单元（`codex-auto-switch.service` 含
  `KillMode=process`、`-ensure.service`、`.timer`）；macOS 用 `packaging/macos/`
  的 launchd 模板；Windows 用 `packaging/windows/install.ps1` 的任务计划
- 可选：[Herdr](https://herdr.dev)（实现 TUI 内无缝续跑；没有它时会话走无头 `codex exec resume` 续跑）；桌面通知
  （Linux 用 `notify-send`、macOS 用 `osascript`、Windows 用 PowerShell 弹窗，均为尽力而为）

## 平台支持

核心逻辑（通过 CLI 查额度/切换、rollout 事件解析、status/TUI）与平台无关。
只有服务管理、客户端进程检测、单实例锁和通知各平台不同：

| 平台 | 服务管理 | 客户端检测 | 测试状态 |
|---|---|---|---|
| Linux | systemd 用户单元（`install.sh`） | `/proc` 扫描 | ✅ 参考平台，已实测 |
| macOS | launchd 模板（`packaging/macos/`） | `pgrep`/`ps` | 代码已审查，未在真机验证 |
| Windows | 任务计划（`packaging/windows/install.ps1`）+ 分离进程看门狗 | PowerShell CIM 进程查询 | 代码已审查，未在真机验证 |

## 安装

```bash
git clone https://github.com/Sighthesia/codex-auto-switch.git
cd codex-auto-switch
./install.sh        # 安装脚本与单元，启用按需 timer
```

或不安装直接运行：`./codex-auto-switch status`

### macOS

```bash
cp codex-auto-switch ~/.local/bin/codex-auto-switch && chmod +x ~/.local/bin/codex-auto-switch
mkdir -p ~/.local/state/codex-auto-switch ~/Library/LaunchAgents
printf '{\n "exit_when_idle": true\n}\n' > ~/.config/codex-auto-switch/config.json  # 先 mkdir -p 其目录
for f in packaging/macos/com.sighthesia.codex-auto-switch*.plist; do
  sed "s/REPLACE_ME/$USER/g" "$f" > ~/Library/LaunchAgents/"$(basename "$f")"
done
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.sighthesia.codex-auto-switch.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.sighthesia.codex-auto-switch-ensure.plist
```

（plist 里的 `/usr/bin/python3` 若你的 Python 在别处（例如 `/opt/homebrew/bin/python3`），请改掉。）

### Windows

```powershell
powershell -ExecutionPolicy Bypass -File packaging\windows\install.ps1
```

它会把脚本复制到 `%LOCALAPPDATA%\Programs\codex-auto-switch\`，在
`%APPDATA%\codex-auto-switch\config.json` 写入 `exit_when_idle: true`（如不存在），
并注册一个每分钟运行 `--ensure` 的计划任务（Codex 在跑时才拉起分离进程看门狗）。

## 用法

```bash
codex-auto-switch status            # 全部官方账号：5h/7d 剩余 + 重置时间
codex-auto-switch status --watch    # 每 30 秒原地刷新
codex-auto-switch status --json     # 机读输出
codex-auto-switch check             # 降智检测全量四层（串行，手动）
codex-auto-switch-degrade --plan --level full --json   # 直接调用检测脚本（机读输出）
codex-auto-switch-degrade full gpt-6.2-sol gpt-6.3-astra  # 显式指定模型，不按配置方案
codex-auto-switch check audio [模型...]       # 只测音频输入层（astra ≥ 6.3，主判据）
codex-auto-switch check full --slot slot-01   # 直接检测指定槽位（不切换当前账号）
codex-auto-switch check --all-slots           # 并发检测全部启用且有令牌的槽位
codex-auto-switch check --concurrency         # 查看当前降智并发状态与历史最高并发（--json 可机读）
codex-auto-switch check audio+latency --all-slots  # 批量检测并指定层组合
codex-auto-switch check audio+latency         # 自定义层组合（音频层始终最先执行）
codex-auto-switch check --layers audio,capability  # 等价写法，逗号分隔
codex-auto-switch check latency [模型...]     # 只测连接层（延迟/过载）
codex-auto-switch check fingerprint <模型>    # 数值指纹 + Dubias 官方判定
codex-auto-switch check capability [模型...]  # 能力差分题（luna 对照，astra ≥ 6.3 用 persistent 强度）
codex-auto-switch pool              # 账号池：启用/优先级/门槛 + 每账号隔离方式/环境位置
codex-auto-switch pool disable <账号>   # 排除出自动切换候选
codex-auto-switch pool enable <账号>    # 重新启用为候选（保留检测标记）
codex-auto-switch pool unflag <账号>    # 手动取消降智/capacity 标记（再次检测到仍会重新标记）
codex-auto-switch pool shelve <账号>   # 静置：退出 CC Switch（吊销 token）+ Moltskin 网页登录，保留卡片
codex-auto-switch pool unshelve <账号> # 取消静置：用 Moltskin 已存凭据自动重登录并恢复
codex-auto-switch pool detail <账号>   # 账号详情：隔离环境、标记原因/时间、次数、重置时间、检测历史（支持 --json）
codex-auto-switch pool pin <账号>       # 置顶为优先目标
codex-auto-switch switch <账号>         # 手动立即激活（+重启 daemon）
codex-auto-switch config show       # 当前生效配置
codex-auto-switch config set <键> <值>
codex-auto-switch sessions          # 全部账号会话（可搜索）
codex-auto-switch sessions --search pixhawk
codex-auto-switch sessions resume <id或标题>
codex-auto-switch sessions merge    # 清除创建者标签，让原生列表显示全部（带备份与回滚）
codex-auto-switch tui               # 交互式 TUI：账号与策略同屏管理（S 打开会话列表）
codex-auto-switch                   # 裸命令：终端里开 TUI，否则跑看门狗循环
codex-auto-switch watch             # 看门狗循环（systemd 单元即运行此命令）
codex-auto-switch --once --dry-run  # 单次检测周期，不执行任何动作
```

管理服务：

```bash
systemctl --user status codex-auto-switch
journalctl --user -u codex-auto-switch -f
systemctl --user disable --now codex-auto-switch   # 停止
```

状态与日志位于 `~/.local/state/codex-auto-switch/`。

### 按需启动（默认）

`install.sh` **不会**在登录时启用看门狗服务：

1. `codex-auto-switch.timer` 每分钟触发一次并运行 `--ensure`。
2. `--ensure` 只在检测到 Codex 客户端进程（或 Herdr 已注册的 Codex pane）时才启动服务。
3. 看门狗在无 Codex 客户端持续 `idle_grace_sec`（默认 300 秒）后自行退出
   （`exit_when_idle`，已安装的默认配置开启）。

所以看门狗只在你真正用 Codex 时存在——没有常驻 daemon，也不用手动启动。
想改常驻？`systemctl --user enable --now codex-auto-switch.service`，并把配置设为
`"exit_when_idle": false`。

### Herdr pane 注册

自动续跑面向 Herdr 认知为 Codex 智能体且已绑定 session 的 pane。若某个 pane 的 session
未绑定，续跑后注册一次：

```bash
herdr pane report-agent-session $HERDR_PANE_ID \
  --source herdr:codex --agent codex --agent-session-id <session-uuid>
```

没有 Herdr 时，看门狗直接从最近活跃 thread 的 rollout 里检测新的撞额事件，
并以无头方式续跑这些会话（`resume_backend` 为 `auto`/`exec`）：先终结持有该
会话的 TUI，再由 `codex exec resume` 在后台跑完这一轮——用 `codex resume <id>`
重开即可查看。无头轮次无法应答交互式审批弹窗。若多个 pane 在同一次切号前后
接连撞额，后到的 pane 会在新账号上原地续跑（resume-only），不会被当成误报丢弃。

### 跨账号会话

Codex 给每个新会话打上创建者账号标签，原生续聊列表只显示当前账号的会话。三种绕行方式：

1. **找到并续聊任意会话**——`codex-auto-switch sessions` 列出全部会话及所属账号
   （支持 `--search`、`--account`、`--json`）；`sessions resume <id或标题>` 直接续聊。
   在 TUI 里按 `S` 打开同一列表，回车即在此终端续聊。
2. **合并原生列表**——`codex-auto-switch sessions merge` 清除会话索引与 rollout 头里的
   创建者标签（对话正文不动），原生列表重新显示所有账号的会话。pane 中打开、
   writer-lock 锁定、或最近 2 分钟内修改过的会话会被跳过。改动前先备份
   （state 库副本 + 原始头部账本），`sessions rollback <备份目录>` 可一行还原
   （需先关闭全部 Codex 客户端）。
3. **自动化**——`"merge_sessions_on_switch": true` 让每次自动/手动切换后都执行安全合并，
   上一个账号已关闭的会话会自动回到原生列表。**此项默认关闭**（有些用户偏好严格的
   每账号隔离），可在 TUI 策略区开关；关闭时 TUI 与 `status` 会显示一行引导提示。
   对大多数多账号用户推荐开启。

## 配置

可选 JSON 文件 `~/.config/codex-auto-switch/config.json`
（可用 `CODEX_AUTO_SWITCH_CONFIG` 覆盖）。文件不存在时使用下表默认值。
编辑后下一轮自动生效，无需重启。用 `codex-auto-switch config show|set <键> <值>|path`
和 `pool` 命令管理；<账号> 选择器接受 provider id（或唯一前缀）、邮箱或 provider 名称。

| 键 | 默认值 | 说明 |
|---|---|---|
| `auto_switch` | `true` | 总开关。关 = 只检测 + 通知，永不切换。 |
| `auto_switch_on_limit` | `true` | 限流（额度耗尽）时自动切走；关 = 限流事件只检测 + 通知，不自动切号。 |
| `auto_switch_on_capacity` | `true` | 账号被标记（Selected model is at capacity）时自动切走；已标记账号自动停用并标注，6 小时内不参与自动选择。 |
| `auto_switch_on_degraded` | `false` | 降智检测判降智时默认只标注 + 自动停用，不自动切号；设为 `true` 才同时自动切走。检测中 capacity 类降智判定走 `auto_switch_on_capacity`。 |
| `pause_on_non_official` | `true` | 当前 provider 不是官方 ChatGPT 卡（如在 CC Switch 手动切到的第三方中转）时，看门狗整体暂停：不查额度、不标记、不检测、不切号（手动切换时 waiting 会话仍会续跑）。设为 `false` 则继续监控非官方当前号。 |
| `auto_continue` | `true` | 切换后向恢复的 pane 发送续跑提示词。 |
| `continue_prompt` | `"continue"` | 切换后发送的提示词。占位符：`{account}`、`{previous_account}`、`{pane}`。空字符串 = 不发送。 |
| `restart_daemon` | `true` | 切换后重启 `codex app-server daemon`。 |
| `merge_sessions_on_switch` | `false` | 每次切换后合并已关闭会话的创建者标签，让原生列表跨账号可见（打开中的跳过；备份账本保留）。 |
| `resume_backend` | `"auto"` | 恢复会话的续跑方式：`auto`（Herdr pane 原地续跑；无 pane 会话无头续跑）、`herdr`（仅原地）、`exec`（终结该会话的 TUI 后台 `codex exec resume`，在 daemon 释放 writer 锁期间自动重试；用 `codex resume <id>` 重开查看）、`none`（仅切号）。 |
| `exec_resume_window_sec` | `600` | DB 扫描检测无 pane 会话的时效窗口（仅认该窗口内更新的 thread 中的新鲜撞额事件）。 |
| `quota_cache_ttl_sec` | `120` | `status`/TUI 显示用的落盘额度快照的回退 TTL：快照实际有效至下一次额度重置（查询时刻起最近的 5h/7d 重置时间）；仅当没有可用的未来重置时间时才用此回退值。边界前重开零查询（不旋转 token）；watcher 每次服务启动都会强制实时检查一次并更新快照，WAITING 复查改为在重置时刻触发而非轮询。`0` = 禁用快照（始终实时查询）。 |
| `quota_rescan_min_sec` | `60` | `live` 模式下切换决策在该时间窗口内复用上次实时扫描结果（突发事件合并），把连续多次限额弹窗触发合并为一次查询。`0` = 每次决策都重查全部卡。 |
| `quota_refresh_mode` | `"smart"` | `smart`：从落盘决策账本（由启动全量扫描初始化，每次实时查询都会更新该账号行）里排序候选，切换前只对选中账号做一次实时核验；WAITING 时在阻塞窗口的重置时刻只单查到期账号。`live`：每次决策全量实时扫描全部卡片（旧行为）。 |
| `quota_decision_ttl_sec` | `1800` | `smart` 模式下决策账本最后一次全量扫描的最大有效期：超过它且所有缓存候选实时核验都不可用时，回退一次全量实时扫描（账本缺失/失效时同样回退）。单账号更新不刷新此计时；配置/账号集合变化或手动/外部切号会立即作废账本。 |
| `notify` | `true` | 桌面通知：`"all"`（全部）、`"important"`（仅需人工介入：全池耗尽、切号失败、降智判定）、`"off"`（关闭）；兼容旧布尔值（`true` → `all`，`false` → `off`）。正文最多 2 行紧凑显示；Linux 按类别原地替换，非紧急通知 5 秒超时。 |
| `selection` | `"lowest_five_hour"` | 候选排序：`lowest_five_hour`、`lowest_weekly`、`earliest_reset`、`combined`（0.7·5h+0.3·7d）、`pool_order`（每账号 `priority`，越小越优先）。 |
| `language` | `null`（自动） | `status`/TUI 的界面语言：`"zh"`、`"en"` 或 `null` = 按 locale 自动（`en_*` → 英文，其余中文）。TUI 语言行可切换。日志与桌面通知保持中文。 |
| `pinned_account` | `null` | 置顶账号（id/邮箱/名称），可用时优先选择。用 `pool pin` 或 `switch --pin` 设置。 |
| `min_five_hour_remaining` | `null`（关） | 候选账号的 5 小时剩余额度须 ≥ 此百分比（0–100）；`null` = 无下限。 |
| `min_weekly_remaining` | `null`（关） | 候选账号的 7 天剩余额度须 ≥ 此百分比（0–100）；`null` = 无下限。 |
| `max_switches_per_hour` | `0` | 防抖守卫（`0` = 不开启，默认）。 |
| `poll_sec` / `wait_poll_sec` / `trigger_cooldown_sec` / `quota_periodic_sec` | 15 / 120 / 600 / 300 | 检测循环、无账号复查、每 pane 触发冷却、周期额度警告。 |
| `tui_live_refresh_sec` | `15` | TUI 后台实时刷新当前活跃/本地登录账号额度的间隔（秒；设置区「当前账号实时刷新」可改，`0` 关闭），用号后的额度变化自动显示，无需按 `r`/`R`。刷新失败保留上次正常值、不闪错；切号与手动刷新仍会更新全部账号。 |
| `tui_live_refresh_source` | `local` | 实时刷新来源（设置区「实时刷新来源」可切换）：`local` 读取本地 Codex 会话 rollout 里记录的 `rate_limits`（`event_msg/token_count`），不发起网络请求，已过重置时间的窗口自动归零；`live` 实时请求额度接口。本地记录比当前行更旧时不会覆盖较新的结果。手动 `r`/`R`、首次打开且快照过期、切号后的完整加载仍实时查询。 |
| `exit_when_idle` | 代码默认 `false`，已安装配置默认 `true` | 无 Codex 客户端时退出看门狗循环（与 timer 配合实现按需启动）。 |
| `idle_grace_sec` | `300` | 最后一个 Codex 客户端消失后继续存活的宽限期。 |
| `degrade_check_on_switch` | `true` | 每次成功切号后自动做一次降智检测（后台串行执行，不阻塞切号/续跑；检测进行中再次切号则跳过）。 |
| `degrade_check_layers` | `["audio","latency","fingerprint","capability"]` | 自动检测与 TUI 检测动作的层级多选。音频层最先执行且为主判据：以 `input_audio` 附件上传音频，若返回「不支持音频输入」直接判降智并跳过后续所有层。可选 `audio`、`latency`、`fingerprint`、`capability` 的任意非空子集（TUI 复选或 `config set degrade_check_layers audio,latency`）；显式层列表优先于 `degrade_check_level`；旧配置里的 `persistent` 自动忽略。 |
| `degrade_check_level` | `"full"` | 旧版单选档位：`latency`/`audio`/`fingerprint`/`full`（full = 四层全量，音频优先）。仅当未配置 `degrade_check_layers` 时生效；设置该键会清除显式层选择。 |
| `degrade_check_models` | `[]` | 要检测的模型列表（TUI 可多选，均与 luna 对照比较）。空列表 = 检测脚本自动选最新 astra/sol 旗舰；`degrade_check_model` 保留为旧单模型键，加载时自动迁移。 |
| `degrade_check_runs` | `2` | 指纹采样条数 1–3（3 才有置信分，2 为 partial 判定）。 |
| `degrade_check_min_interval_sec` | `900` | 自动检测单账号启动最小间隔（同一账号跳过，不影响其他账号；手动 `check`/TUI/`--all-slots` 不受限制；`0` 关闭）。跳过时不发任何请求。 |
| `degrade_check_max_concurrent` | `2` | 同时进行的账号检测上限（1–8）；不同槽位的批量/手动检测共享全局并发池，超出时跳过。 |
| `degrade_check_request_interval_sec` | `2` | 跨进程相邻探针请求启动的全局最小间隔（`0` 关闭）。 |
| `degrade_check_proxy` | `null` | 探针请求代理，如 `"http://127.0.0.1:10808"`（systemd 服务通常无环境代理，自动检测需靠它）；环境已设 `https_proxy` 时以环境为准，`null` 且无环境变量则直连。 |
| `relogin_manual_timeout` | `600` | `--add` 遇到手机/邮箱/人机验证时等待人工完成的秒数（TUI：人工验证等待）。 |
| `relogin_email_profile` | `null` | Moltskin 接码邮箱配置 id/名称，用于自动填邮箱验证码（TUI：接码邮箱配置）。 |
| `relogin_no_restart_gui` | `false` | 写入时若 CC Switch GUI 在运行则拒绝写入，不临时关闭/重启 GUI（TUI：写入时不重启 GUI）。 |
| `accounts.<id或邮箱>` | — | 每账号覆盖：`enabled`（false = 永不作为自动切换候选；手动 `switch` 仍可）、`priority`、`min_five_hour_remaining`、`min_weekly_remaining`（显式 `null` = 该账号无下限，覆盖全局）。自动检测还会写入 `disabled_reason`（`degraded` / `capacity` / `flagged`）与 `disabled_at`，重新启用账号时清除。 |

示例：

```json
{
  "continue_prompt": "继续刚才的工作，先汇报进度",
  "selection": "combined",
  "min_five_hour_remaining": 20,
  "min_weekly_remaining": 10,
  "accounts": {
    "you@example.com": { "enabled": true, "priority": 1 },
    "reserve@example.com": { "enabled": false }
  }
}
```

环境变量：`CC_SWITCH_DB`、`CODEX_STATE_DB`、`CC_SWITCH_OAUTH_JSON`（路径），
`CODEX_AUTO_SWITCH_CONFIG`（配置路径）、`CODEX_AUTO_SWITCH_STATE_DIR`（状态目录），
`CODEX_WATCH_DRYRUN=1`（预览模式）。

## TUI

`codex-auto-switch tui` 打开全屏 curses 界面（需交互终端），只有 **账号 / 设置** 两个页签
（`Tab`/`Shift+Tab`/`1`-`2`）。账号页顶部固定一块两行**建议总览看板**：第一行是状态徽标
（`可用 n/总数`、`失效 n`、`已标记 n`、`静置 n`、`新增中 n`、`并发 当前/峰值`，只列非零
问题项），第二行按优先级给出建议（当前账号不可用或 5h 余量 ≤20% 时提示切换到最佳账号、
池内无可用账号时提示最早恢复时间、登录失效 / 新增暂停 / 已停用标记账号 / 无数据 / 静置的快捷处理
提示，或状态正常的确认）。主体区域支持自动纵向滚动（保持选中项完整可见），底部提示、消息与
页脚固定显示，不会覆盖最后一个设置项。额度数据在后台线程异步加载，界面立即渲染
（查询中的账号显示旋转加载图标），加载期间所有配置修改照常可用；`r`/`R` 查询同样不冻结输入。

| 按键 | 功能 |
|---|---|
| `↑`/`↓` 或 `j`/`k` | 选择账号或设置项 |
| `空格` | 账号：启用/停用（重新启用保留检测标记，卡片显示「已标记·降智」等，清除标记用 `pool unflag`） · 布尔设置：切换 |
| `Enter` | 账号：手动切换（需确认）· 底部新增行：新增账号 · 布尔：切换 · 枚举/整数/步进参数：循环/步进 · 文本：编辑（留空 = 自动/无）· 动作行（检查更新 / 服务启停）执行 |
| `a` | 在账号页新增账号（聚焦底部新增行并弹出凭据输入行） |
| `g` | 直接在后台重登录选中账号（`--auto --account <email>`，槽位模式下为 `--slot <id> --auto`）；消息行实时显示阶段日志，成功后自动刷新该账号额度 |
| `G` | 在账号页一键重登录所有登录失效账号（`--auto --all`）；没有失效账号时提示「没有失效账号」 |
| `z` | 静置/取消静置（当前账号不可静置）：静置 = 退出 Moltskin 网页登录 + 在服务端吊销 refresh token 并排除候选（卡片保留）；取消静置 = 自动重登录并恢复 |
| `r` | 查询选中账号（选中非账号行时查询当前账号）；对应行显示加载动画 |
| `R` | 查询全部账号（所有账号行显示加载动画） |
| `p` | 置顶/取消置顶选中账号 |
| `←`/`→` 或 `h`/`l` | 调整优先级（账号）· 循环策略 · 步进门槛（含"关"档） |
| `S` | 打开跨账号会话列表（回车在此终端续聊；`/` 按标题/账号/ID 实时过滤，Esc 先清空过滤再退出） |
| `i` | 打开选中账号详情面板（标记原因/时间、标记与切换次数、额度重置时间、检测历史） |
| `d` | 立即对当前账号做降智检测（旗舰 + luna 对照四层，后台串行；完成后自动打开结果面板） |
| `v` | 打开最近一次降智检测结果详情面板：对齐记录列表 + 固定表头（时间/结论/账号/决定性依据/触发），←→/Enter 折叠展开，`y` 复制当前记录，`m` 打码（邮箱/尾号/令牌/家目录路径），`o` 打开记录所在文件夹，↑↓/PgUp/PgDn/Home/End/滚轮滚动，Esc 返回 |
| `L` | 打开事件回看浮层（最近 30 条切号/续跑/降智/告警日志，可折叠手风琴，Esc 返回） |
| `q` | 退出 |

账号行模仿 CC Switch 布局分三行紧凑显示：首字母头像 + 邮箱、订阅名称 · 登录日期、
供应商数量（附状态/优先级）；右侧对应 5 小时/每周剩余进度条、剩余百分比、5 小时/每周重置倒计时和
相对更新时间（如“3 分钟前”）。账号页由建议总览看板 + 账号卡片 + 底部「新增账号」行组成；设置页
按切号与策略、降智检测设置（切号后自动检测、自动检测层级、指纹采样数、检测模型（空则自动选最新旗舰）、检测代理；参数由检测脚本的 `--describe` 渲染）、账号维护（账号脚本路径与参数）、系统与服务（服务启停、自启动方案、检查更新、配置路径）分区。`d` 快捷键（槽位模式下作用于选中账号，否则作用于当前账号）对当前账号跑配置选出的模型（未勾选时为最新旗舰）+ luna 对照的四层检测（串行，底部消息行实时显示阶段），完成后自动弹出可滚动的结果详情面板（结论、原因、音频层 input_audio 结果、连接层逐模型耗时、指纹层 prediction/top3/luna 排名/样本统计、能力层逐题对错与错答及其 persistent 强度探测结果），随时可用 `v` 重看最近一次；与切号后自动检测共享单飞标志，不会重叠运行。结果列表为手风琴式：固定表头列出时间、结论、账号、决定性依据（如降智时直接显示“不支持音频输入 / at capacity / persistent 不可用”，可疑显示“延迟偏高 4.7s”，正常显示“全部通过”）与触发方式；展开后为分色、按终端宽度换行的详情——结论与决定性依据、账号/时间/模型、精简判定依据（只列非通过原因，通过的折叠为“其余 N 项通过”；音频被拒时在音频层表下显示并换行完整报错内容），以及各层带表头、列对齐的明细表（音频层、连接层、指纹层含逐模型 top3/排名/样本表、能力层含强度列与错题），所有长文本按显示宽度换行，不再被截断；`y` 复制当前记录（含证据文件路径，遵循打码状态），`m` 切换打码（邮箱、账号尾号、Bearer/JWT/API key、家目录路径），`o` 用系统文件管理器打开记录所在文件夹。额度异步加载，
查询中的账号行显示旋转加载图标，`r` 只查询选中账号，`R` 查询全部账号，都不冻结输入。
所有修改即时写入配置文件（看门狗热加载）；TUI 内的手动切换走 `cc-switch provider switch`
加配置的 daemon 重启；切换失败时底部消息显示 `cc-switch` 的真实原因（如
`Refresh Token 失效或已过期`）并提示重登录，登录失效的账号会立即在账号行与额度快照中
标为「登录失效」并移出候选。重登录直接在账号页操作：`g` 重登选中账号（`--auto --account` / 槽位模式 `--auto --slot`），`G` 重登所有失效账号（`--auto --all`）；重登录在后台线程运行，界面保持响应，完成后在底部显示成功/失败摘要。新增用账号页底部新增行或 `a`：弹出半脱敏输入行（`---` 前邮箱明文，密码与 2FA 显示 `*`；`Ctrl+U` 清空、`Ctrl+A`/`Ctrl+E` 跳首尾），粘贴 `邮箱---密码---2FA密钥` 后后台执行 `--add`，遇到人工验证时在浏览器窗口完成后自动继续。脚本参数（`--manual-timeout`、`--email-profile`、`--no-restart-gui`）每次调用都会按配置自动传入。新增/重登录在底部消息行流式显示最新阶段日志与已耗时，新增期间账号区末尾还有一张占位卡（邮箱+当前阶段），完成后列表自动刷新出新卡。`PgUp`/`PgDn`/`Home`/`End` 与鼠标滚轮可翻页移动选择，内容超出视高时右侧显示滚动条。账号行按 `x` **归档**账号（需确认；只标记、保留 token/目录/卡片/Moltskin 全部数据，账号从列表隐藏并退出候选，以便统计历史账号；当前正在使用的账号拒绝归档）。归档账号可用 `codex-auto-switch pool archived` 查看、`pool unarchive <账号>` 恢复；真删除（移出账号表并删槽位目录，自动备份）走 `codex-auto-switch pool purge <账号> <完整邮箱>`，需输入完整邮箱二次确认。
TUI 同时显示解析后的实际路径（主目录折叠为 `~`）：设置页的「降智检测」分区有「检测脚本」行及其后由脚本 `--describe` 渲染的参数，「账号维护」分区有「账号脚本」路径及其参数，「系统与服务」分区有服务启停、自启动方案、检查更新与「配置路径」；选中路径行按 Enter 可在底部消息行查看完整路径。所有脚本参数直接读写配置，修改脚本的 `--describe` 即可让 TUI 显示/调整新参数。界面为中英双语（见 `language` 配置）。

### 一键新增账号

```bash
codex-auto-switch-relogin --add 'email@example.com---PASSWORD---BASE32TOTPSECRET'
# 或同样格式从 stdin / 文件输入（避免密钥进入命令历史）
codex-auto-switch-relogin --add < credentials.txt
```

脚本解析 `邮箱---密码---2FA密钥`，创建（或更新）以邮箱命名的 Moltskin 配置
（所属模块设为 AI 网页）并加密保存凭据，
自动完成 ChatGPT 邮箱 -> 密码 -> TOTP 登录；遇到手机/邮箱/人机验证会在可见窗口等待人工完成，
完成后自动继续 OAuth、备份并原子写入 CC Switch 账号存储、重启 GUI，并在停 GUI + 持锁 + 备份下
直接创建官方卡（同时补齐 `meta.providerType=codex_oauth`）。CC Switch 4.0.56 起不再自动建卡，
若同邮箱 OAuth 记录已存在但没有官方卡，`--add` 会复用该账号并更新 token、补建卡片。
`--email-profile <配置>` 可绑定接码邮箱配置自动填充邮箱验证码，`--manual-timeout` 设置人工验证等待时间。

补建缺失的官方卡片（例如 OAuth 存储里有账号但 CC Switch / 本工具看不到）：

```bash
codex-auto-switch-relogin --ensure-cards
codex-auto-switch-relogin --ensure-cards 'email@example.com'
```

会列出没有绑定官方卡的 OAuth 账号，在备份 CC Switch 数据库并临时关闭 GUI 后补建卡片，再重启 GUI；重复执行安全。

删除已有账号（Moltskin 配置保留）：

```bash
codex-auto-switch-relogin --delete 'email@example.com'
```

备份 OAuth 存储与 CC Switch 数据库后，在持锁并临时关闭 CC Switch GUI 的状态下删除该账号登录记录与绑定官方卡片，再重启 GUI；当前正在使用的账号拒绝删除。

## 用 Moltskin 自动重新登录失效账号

`tools/relogin-moltskin.py`（安装为 `codex-auto-switch-relogin`）用每个账号邮箱
同名的 Moltskin 浏览器配置重新登录 token 失效账号，全程不使用设备码登录。工作区
优先选择与该卡已存 workspace ID 一致的那个（Team 账号即 Team 工作区），支持两种模式：

```bash
tools/relogin-moltskin.py --list
# 全自动：脚本自行完成 PKCE 授权链接 + localhost:1455 回调 + token 交换 + 写入
tools/relogin-moltskin.py --auto --account user@example.com
tools/relogin-moltskin.py --auto --all
# 剪贴板模式：消费 CC Switch GUI 复制的登录链接
tools/relogin-moltskin.py --account user@example.com
tools/relogin-moltskin.py --all
```

`--auto` 不需要在 CC Switch GUI 点击：脚本生成与 CC Switch 相同的浏览器授权链接，在邮箱同名的
Moltskin 配置中完成账号与工作区选择，监听 `localhost:1455` 收到回调，用 PKCE 交换 token，
校验用户/工作区身份后原子更新 CC Switch OAuth 存储（保留备份、CAS 校验、持有 `quota.lock` 与
`state-mutation.lock`），并临时重启运行中的 CC Switch GUI，避免其内存里的旧 token 覆盖新登录；
`--no-restart-gui` 则改为 GUI 运行中拒绝写入。同一 ChatGPT 用户的 workspace ID 变化时会更新绑定。
全程不使用设备码登录（Team 工作区禁用）。

两种模式都会先确保配置的 ChatGPT 网页登录（TUI 快捷键 `g`/`G` 与账号维护脚本走的也是这条
`--auto` 路径）：若浏览器会话已失效，脚本用 Moltskin 为该配置保存的密码与 2FA 动态码自动
填写邮箱/密码/验证码并点击继续，登录成功后再打开授权链接完成上面的 OAuth 流程；配置已
登录时这一步几乎不耗时。配置未保存密码时跳过自动登录，授权页停在登录页时需在窗口中手动
登录一次。手机短信、人机验证以及未绑定接码邮箱的邮箱验证码仍需在可见窗口手动完成
（等待上限 `--manual-timeout`，默认 600 秒），完成后自动继续；绑定了接码邮箱配置
（`--email-profile`）时邮箱验证码自动填充。

需要让账号彻底停用一段时间时可用**静置**：TUI 选中账号按 `z`（或
`pool shelve <账号>`）会退出它在 Moltskin 的网页登录、在服务端吊销
CC Switch 中的 refresh token 并标记静置（卡片与 OAuth 记录保留、不参与
候选）；取消静置按 `z`/`g` 或 `pool unshelve <账号>`，自动重登录并恢复。
当前账号不能静置，需先切到其他账号。

非 `--auto` 模式：保持 CC Switch GUI 打开，在授权中心关闭“登录时自动打开浏览器”（或在等待授权
页面点“复制链接”），对目标账号点击“重新登录”并保持等待授权；脚本从剪贴板读取链接（依赖
`wl-paste`/`xclip`），驱动 Moltskin 浏览器并等待 CC Switch 写入。需要 Moltskin 服务在运行
（未运行时会自动执行 `moltskin --serve`），且每个账号有同名浏览器配置。

## 槽位隔离后端（可选）

将配置设为 `account_backend: "slot"` 后，每个官方 ChatGPT 账号运行在独立槽位
`~/codex-slots/slot-XX/`：独立 `CODEX_HOME`/`installation_id`、经 `bwrap` 隔离的
双 `machine-id`、`TZ`/`LANG`/hostname、原生 `wham/usage` 查额与 `auth.lock`
下 OAuth 刷新、单活 daemon 切换与跨槽会话迁移。默认仍为 `"cc-switch"`，
可随时切回且不改动槽位数据。`slot_migrate_sessions_on_switch` 默认 `true`，
仅把受影响的已关闭会话复制到新槽；设为 `false` 时不复制原始 session/state，
而是先从旧 rollout 提取有界、脱敏的纯文本摘要，切换后让 Herdr pane 执行
`/new` 并发送摘要，无头 exec 则启动新的 `codex exec`。
激活槽位后会把宿主的
`~/.codex/app-server-control/app-server-control.sock` 指向活跃槽位
daemon，并改为读取该槽位的 `state_5.sqlite` 做会话/额度监控。
TUI 账号卡、`pool`、`status`、`pool detail` 与 `slot list` 都会显示每个账号的隔离方式
（`bwrap` 沙箱 + 代理模式，或 cc-switch 共享无隔离）和隔离环境位置
（`~/codex-slots/slot-XX/codex-home` 或 `~/.codex`）；详情页额外列出槽位目录、
主机名与 machine-id，路径缺失会明确标出。

```bash
codex-auto-switch slot init slot-01 --email user@example.com --account-id <uuid> --auth-file auth.json
codex-auto-switch slot verify slot-01
codex-auto-switch slot activate slot-01
codex-auto-switch-degrade --slot slot-01
codex-auto-switch-relogin --slot slot-01 --add 'email---password---2FA'
tools/slot-gateway.py render --check    # Phase 4 sing-box 网关（需 proxy.secret.json）
tools/slot-probe.py --json              # 隔离 Phase 0 探针
```

完整目录/`slot.json` 契约、代理 fail-closed 规则（`direct`/`shared`/`slot_gateway`）
与验收标准 AC-01~AC-10 见 `.specs/slot-isolation.md`。

## 局限

- 切号后的 daemon 重启会校验（`daemon version` 必须报告 running，否则回退为
  stop + start）。清理逻辑绝不删除仍在使用的 daemon/updater socket，systemd 单元
  使用 `KillMode=process`，因此停止/重启 watcher（或按需退出）不会连带杀掉它启动的
  Codex daemon，避免 TUI 卡在 "Automatic reconnect failed / timed out"、只能重开
  Codex 才恢复。看到任一重连失败横幅的 pane 会先确保 daemon 已启动（已运行则跳过），
  再发送 Ctrl+R，最多每分钟重试一次。
- 尽力而为检测：事件读取本地 Codex 写的 rollout 文件；若 session 从未写出完成记录，
  仍有 pane 标记与额度确认路径兜底。
- 设计面向 CC Switch **直连（direct）模式**。Routing/聚合模式的请求路径不同，与本看门狗
  的组合未经测试。
- 额度查询只有一个来源：`cc-switch provider quota --json`。看门狗/status 路径绝不自行兑换
  refresh token、不直接请求 `backend-api/wham/usage`、也不写 CC Switch OAuth 存储——
  token 轮换、加锁与落盘由 CC Switch 负责；唯一例外是显式执行的
  `relogin-moltskin.py --auto/--add`，它在持有 `quota.lock` + `state-mutation.lock`、保留备份
  且临时关闭/重启 GUI 的前提下原子更新 OAuth 存储（`--add` 会在同一次停 GUI 的写入里创建官方卡并
  补齐缺失的 `meta.providerType=codex_oauth`；`--ensure-cards` 可补建历史遗留的孤儿账号卡片）。普通看门狗遇到缺 `meta.providerType` 的卡仍走不可用
  路径，需在 CC Switch 里修正卡元数据。若 refresh token 已过期，该账号会显示不可用，需重新登录。
- 每次调用 `cc-switch provider quota` 都可能兑换并轮换该账号的 refresh token；并发或
  高频查询会触发 OpenAI 的 refresh token 复用检测，把整条登录链顶失效。现在实时查询
  通过 `quota.lock` 跨进程串行化，`live` 模式下突发触发在 `quota_rescan_min_sec`
  内复用上次实时扫描；服务每次启动只强制实时检查一次，之后显示快照与决策账本
  （`quota_refresh_mode=smart`）避免重复全量查询：切换前仅对选中账号做实时核验，
  WAITING 在阻塞窗口重置时只单查该账号。账号标签始终按
  卡绑定的 OAuth 账号解析，从不采信卡面名称。每次视图都标注数据来源与查询时间
  （`数据来源 … 更新于 HH:MM:SS`），GUI 与工具不一致时可据此判断是哪侧缓存。
- 单机、自己的账号。切换自己的多个 ChatGPT 账号由你自行承担合规责任。

## 许可证

MIT
