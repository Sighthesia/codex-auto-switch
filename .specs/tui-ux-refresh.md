# TUI 风格奠基与交互/通知/信息展示重构交接规范

> **状态**：基础风格、横向 Tab 架构、实时运行态提示、降智摘要与即时视图同步，以及 AC-01~AC-07（剩余%口径与分级通知、异步切号与按需重绘、会话过滤/凭据半脱敏/通知枚举与事件回看）均已在 `codex-auto-switch` 落地并通过假 curses 驱动的 112×24 / 80×24 / 英文界面回归测试；本文档为后续迭代与子代理派工的唯一交接基座。

---

## 1. 已确立的基础风格与交互范式（必须沿用，不可破坏）

代码基座位于 `codex-auto-switch` 中的 `_TuiTheme`、`_TuiCanvas` 及 `run_tui()`。所有后续视图、浮层与状态行必须复用这两个类，禁止裸调 `curses.color_pair(...)` 或按字符切片 `str(text)[:w - x]`。

### 1.1 语义色板（Design Tokens）

仅使用便携 4 ANSI 色对（`use_default_colors()`，背景 `-1`，自动适配深/浅/透明终端）+ `A_BOLD` / `A_DIM` / `A_REVERSE`，严禁将黄色滥用于次要信息：

| Token | 底层属性 | 严格语义用途 |
|---|---|---|
| `theme.primary` | `A_BOLD` | 品牌名、当前账号邮箱、强调数值、焦点值 |
| `theme.text` | `0` | 普通正文、常规标签 |
| `theme.muted` | `A_DIM` | 一切次要信息：未选 Tab、进度条底轨 `─`、时间戳、倒计时、副标题、分割线、滚动条轨 `│`、已停用、页脚说明、`tip_merge_off` |
| `theme.accent` / `accent_bold` | `CYAN` (+`BOLD`) | 激活 Tab 与下划线 `━`、分区标题、当前账号 `▶`、健康 5h 条、非零优先级 `pN`、滚动条滑块 `┃`、自动续跑横幅 |
| `theme.ok` / `ok_bold` | `GREEN` (+`BOLD`) | 可用/置顶 `★`/`●`、服务运行中 `●`、开关 `● 开`、健康 7d 条、检测正常/`✓` |
| `theme.warn` / `warn_bold` | `YELLOW` (+`BOLD`) | **仅注意态**：余量 6%–20%、加载/后台 spinner、待确认、`waiting` 横幅、检测可疑 |
| `theme.err` / `err_bold` | `RED` (+`BOLD`) | **仅危险/阻断态**：余量 ≤5% 或低于门槛、已满/失效/不可用 `✕`、失败、检测判降智/`✗`/`[OVERLOADED]` |
| `theme.sel_rail` | `CYAN \| A_BOLD` | 焦点左缘竖轨 `▌ `（跨账号卡全部 3 行，单行项占 1 行） |
| `theme.sel_pill` | `A_REVERSE \| A_BOLD` | 仅作用于焦点行身份/标签（邮箱、设置标签、会话标题），绝不覆盖整行以保住右侧进度条与状态色 |
| `theme.keycap` | `A_BOLD` | 底栏快捷键帽 |

### 1.2 横向 Tab 与组件视觉语法

- **顶栏横向 Tab（`cv.tabbar`，Row 0–1）**：
  - 3 个横向页签：`账号` / `操作` / `设置`（英文 `Accounts` / `Actions` / `Settings`），切换键 `Tab` / `Shift+Tab` / `1`–`3` + 鼠标左键单击 Row 0–1；各 Tab 独立记忆 `tab_sel` / `tab_scroll`。
  - 激活 Tab 使用 `accent_bold` + Row 1 对应下方粗青线 `━`，其余为 `muted` + 细线 `─`；右侧展示服务态圆点 + 当前账号 + 刷新时间（宽屏含缓存截止时间）。
  - Tab 内容分工：
    - **账号**：可选 1 行实时 watcher 横幅（`waiting` 黄色 / 续跑中青色，空闲不占行）+ 账号区标题（右侧带 `可用/总数` 与宽屏 `下选 <email>`）+ 3 行账号卡（左缘 `▌ ` + 语义图标 `▶/★/●/○/✕/⠋` + 5h/7d 按余量变色进度条 + 右对齐百分比；非正常降智结论在对应卡第 3 行附简短徽标 `▲可疑`/`✕降智`；按 `d` 对非当前账号先确认切换再检测）。
    - **操作**：分「账号操作」「系统与服务」两组，支持**动作+内联目标选择器**（`‹ target ›`，`←→` 切换对象，`Enter` 执行）：
      - 账号操作：`降智检测 ‹ 当前 · email ›`（非当前账号需一次 `y/N` 切号确认，因 `cc-switch start codex` 暂不支持托管 ChatGPT 账号独立目录）、`检测结果`（行尾摘要 + 总条数，打开可折叠手风琴列表）、`重登录失效账号 ‹ 全部失效 (N) ›`（`←→` 可切到单个失效/任意账号，传 `--auto --account`）、`新增账号`（启动后自动跳「账号」Tab 聚焦占位卡）。
      - 系统与服务：`服务启停`、`自启动方案 ‹ 方案 ›`、`检查更新 vX.Y.Z`（合并原独立只读「版本」行，去掉冗余「信息」区）。单屏免滚。
    - **设置**：分「切号与续跑」「降智检测」两组单列 16 列标签对齐；bool 用 `● 开`/`○ 关` 且支持 `←→` 切换，枚举/数值用 `‹ 值 ›`。24 行内免滚。
- **可折叠手风琴列表（`draw_result_overlay` 样板）**：
  - 历史记录按新到旧平铺，默认首条展开（`▼` + 左侧 `│ ` 树导轨 + 语义着色详情），其余折叠为单行摘要（`▶ 时间 · 徽标 · 账号 · 触发`）。
  - 支持 `↑↓/jk` 移动、`Enter/Space/←→` 展开收起、`Tab/Shift+Tab`（或 `n/p`）跨条跳转、`e` 全部展收、鼠标左键单击标题展收、同时展开多条纵向对比。
- **底部栏与动态上下文页脚（`cv.keybar`）**：
  - `safe()` 按显示宽度 `trunc_disp` 截断并避让右下角，绝不丢行。
  - 页脚按焦点行类型动态渲染精简键帽，首项 `Tab/1-3 切页`，末项 `q 退出`（浮层 `Esc 返回`）右对齐保底。
- **浮层一致性**：降智详情（`v`）、会话（`S`）及后续新浮层统一采用 `Row 0 标题+位置` + `Row 1 细线` + 主体（带 `cv.scrollbar`）+ `Row h-1 cv.keybar`。
- **全局热键跨 Tab 可用**：`r`/`R`（刷新）、`S`（会话）、`d`/`v`（降智检测/结果）、`q`（退出）；鼠标滚轮与左键单击（Tab 栏与主体行）已接入。

### 1.3 已验证的设计边界（禁止回退）

- **高频操作直达**：用户已撤回“Enter 弹编号操作菜单”和“`?` 帮助弹窗”（commit `b12bfbd`），禁止再把常用单键藏进二级菜单或加回操作行“按 Enter …”冗余小字。
- **遵循 `AGENTS.md` 不变量**：纯 Python stdlib；所有 UI 文案走 `_STR`/`s()` 中英双语；仓库无账号硬编码；关闭自动合并时保留 `tip_merge_off`（`muted` 克制呈现）。

---

## 2. 交接任务清单与验收标准（AC）

### 已完成（本轮奠基）

- [x] **AC-00a 基础视觉基座**：`_TuiTheme`、`_TuiCanvas`（显示宽度安全绘制/动态页脚/滚动条）、3 行账号卡保色选中与 5h/7d 余量变色、单列设置控件、浮层统一样式。
- [x] **AC-00b 顶栏横向 Tab + 实时态 + 即时重算**：3 页签（`账号`/`操作`/`设置`，`Tab`/`Shift+Tab`/`1`–`3`/鼠标单击，独立焦点与滚动记忆）、`waiting`/续跑横幅、账号区下一候选摘要、`检测结果` 行尾结论与账号卡告警徽标、鼠标左键单击主体行、TUI 改配置/切号后即时 `rebuild_quota_view()` 刷新卡片状态。宽/窄屏中英 PTY 实测通过。
- [x] **AC-00c 动作内联目标选择器 + 版本合并 + 手风琴检测结果列表**：`降智检测`/`重登录失效账号` 支持 `←→` 切换目标对象（含非当前账号切号检测确认、单账号 `--auto --account` 透传）；`版本` 合并进 `检查更新` 并精简为「账号操作 / 系统与服务」两组；`检测结果` 升级为可折叠手风琴历史列表（默认展开最新、多条对比、`Enter/←→/Tab/e`/鼠标单击）。PTY 实测通过。

### 已完成 — P0：口径统一与通知重构

- [x] **AC-01 全链路统一“剩余%”口径 & CLI `status` 对齐**
  - `print_status()` 表头改为 `5h 剩余` / `7d 剩余`（中英双语），进度条与百分比改为显示**剩余%**（`100 - used`），“最佳可切换”同步改为剩余%。
  - `print_status()` 列对齐全面改用 `pad_disp` / `trunc_disp`，修复中文表头偏移与超长邮箱错位。
  - `notify_switch()` 正文改为剩余%（如 `5h 剩 92% · 周 剩 85%`），与 TUI 口径完全一致。
  - `status --json` 保留原 `five`/`seven`（已用%）向后兼容，可附加 `five_remaining`/`seven_remaining`。
- [x] **AC-02 通知分级降噪、原地替换与防截断**
  - `notify()` 默认 `urgency` 改为 `"normal"`；仅**需人工介入**事件使用 `"critical"`（全池耗尽阻塞会话、切号失败/熔断、降智判 `degraded`）；进度、自动切号成功、无头续跑完成、定时查额偶发失败（自愈重试）降为 `"normal"`/`"low"` 并附超时（Linux `notify-send -t 5000`）。
  - Linux `notify-send` 支持可选 `category` 参数，加 `-h string:x-canonical-private-synchronous:codex-auto-switch-<category>`，让“切号结果”原地替换“正在切号进度”，避免弹窗堆积。
  - 全部通知正文精炼为 2 行紧凑模板（≤45 字/行：第 1 行结论+关键数据，第 2 行影响或下一步），防桌面 Toast 截断。
  - `_notify_windows()` 对 `title`/`body` 做 XML 转义（`xml.sax.saxutils.escape`），防 `<`/`&` 导致静默丢通知。
  - TUI 手动 `Enter` 切号不重复弹高打扰桌面通知（或仅发 `low`）。

### 已完成 — P1：异步切号与渲染节能

- [x] **AC-03 手动切号后台异步化**
  - TUI 按 `Enter` 确认切号改为后台 worker 执行 `cc-switch provider switch` + `restart_daemon_verified()` + `_schedule_degrade_check()`，复用底部 spinner 不冻结 UI；完成后原地更新 `results` 的 `current` 并调用 `_sync_local_view()`。
- [x] **AC-04 按需事件驱动重绘**
  - 移除静止空转时每秒 4 次全屏 `clearok(True)` 与磁盘读取；仅在按键、活跃 worker/spinner、配置文件/`state.json`/pending 文件 mtime 变化或分钟跳变时触发 `draw()`，仅在 `KEY_RESIZE` 或开关浮层时调用 `clearok(True)`。

### 已完成 — P2：进阶交互与通知扩展

- [x] **AC-05 会话浮层（`S`）实时过滤与当前账号标识**
  - 支持 `/` 实时过滤（匹配标题/账号/ID 前缀，Esc 清空过滤再 Esc 退出）；属于当前账号的会话高亮标示；支持鼠标左键单击选行。
- [x] **AC-06 凭据半脱敏输入 & 精简确认文案**
  - `edit_text_line()` 支持 `Ctrl+U` 清空、`Ctrl+A`/`Ctrl+E` 首尾跳转、超宽水平滚动，新增 `mask="credential"`：分隔符 `---` 之前（邮箱）明文显示，之后（密码与 2FA）显示 `*`。
  - 精简 `confirm_delete` / `confirm_switch` 文案至 ≤50 显示列（如 `删除 {email}？（保留 Moltskin） [y/N]`）。
- [x] **AC-07 分级通知开关、低可用池预警与 TUI 事件回看**
  - `notify` 配置兼容布尔值并扩展支持 `"all"` / `"important"` / `"off"`（TUI「设置」Tab 改为枚举项 `‹ all ›`）。
  - 巡检发现可用账号 ≤1 且存在 `st_unavail_expired` 账号时，发一次长冷却提醒引导重登录。
  - TUI 新增 `L` 键打开轻量事件回看浮层（复用手风琴/浮层 Chrome，展示最近 30 条切号/续跑/降智/告警日志）。

---

## 3. 派工与验证清单

因主体为单文件 `codex-auto-switch`，建议按批次串行提交（或独立 worktree）：
1. **批次 1（P0）**：AC-01 + AC-02（`print_status` + `notify*`）。
2. **批次 2（P1）**：AC-03 + AC-04（异步切号 + 按需重绘）。
3. **批次 3（P2）**：AC-05 + AC-06 + AC-07（按需增补）。

每次提交前必跑：

```bash
python3 -m py_compile codex-auto-switch
./codex-auto-switch status
CODEX_AUTO_SWITCH_CONFIG=/tmp/test-config.json ./codex-auto-switch config show
CODEX_AUTO_SWITCH_STATE_DIR=/tmp/test-cas-state CODEX_AUTO_SWITCH_CONFIG=/tmp/test-config.json ./codex-auto-switch --once --dry-run
```

TUI 改动另跑 112×24 宽屏 + 80×24 窄屏 + 英文模式 PTY 冒烟（隔离 `CODEX_AUTO_SWITCH_CONFIG` / `CODEX_AUTO_SWITCH_STATE_DIR` / `CC_SWITCH_DB`）。完成后同步安装并重启服务：

```bash
install -m 0755 codex-auto-switch ~/.local/bin/codex-auto-switch
systemctl --user daemon-reload
systemctl --user restart codex-auto-switch.service
```
