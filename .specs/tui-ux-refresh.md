# TUI 风格奠基与交互/通知/信息展示重构交接规范

> **状态**：基础风格与样式奠基已在 `codex-auto-switch` 落地并通过宽/窄屏 PTY 验证；本文档作为后续迭代与派工的统一设计基座与交接规范。

---

## 1. 已确立的基础风格与样式规范（必须沿用，不可破坏）

代码基座位于 `codex-auto-switch` 中的 `_TuiTheme`、`_TuiCanvas` 及 `run_tui()` 渲染层。后续所有新增视图、浮层、组件和状态行必须复用这两个类，禁止直接裸调 `curses.color_pair(...)` 或按字符切片 `str(text)[:w - x]`。

### 1.1 语义色板（Design Tokens）

仅使用便携 4 ANSI 色对（`use_default_colors()`，背景 `-1`，天然适配深/浅/透明终端）配合 `A_BOLD` / `A_DIM` / `A_REVERSE`，严禁将黄色滥用于次要信息：

| Token | 底层属性 | 严格语义用途 |
|---|---|---|
| `theme.primary` | `A_BOLD` | 标题、当前账号邮箱、强调数值、焦点值 |
| `theme.text` | `0` | 普通正文、常规标签 |
| `theme.muted` | `A_DIM` | 一切次要信息：进度条底轨 `─`、时间戳、倒计时、套餐/登录日/供应商副标题、分割线、滚动条轨 `│`、已停用状态、页脚说明文字、未开启的 `tip_merge_off` |
| `theme.accent` / `accent_bold` | `CYAN` (+`BOLD`) | 品牌强调、分区标题、当前账号标识 `▶`、健康 5h 进度条、非零优先级 `pN`、滚动条滑块 `┃` |
| `theme.ok` / `ok_bold` | `GREEN` (+`BOLD`) | 可用/置顶 `★`/`●`、服务运行中 `●`、开关 `● 开`、健康 7d 进度条、检测正常/`✓` |
| `theme.warn` / `warn_bold` | `YELLOW` (+`BOLD`) | **仅用于注意态**：余量 6%–20%、加载/后台执行 spinner、待确认提示、检测可疑 |
| `theme.err` / `err_bold` | `RED` (+`BOLD`) | **仅用于危险/阻断态**：余量 ≤5% 或低于门槛、已满/失效/不可用 `✕`、操作失败、检测判降智/`✗`/`[OVERLOADED]` |
| `theme.sel_rail` | `CYAN \| A_BOLD` | 焦点左缘竖轨 `▌ `（跨账号卡全部 3 行，单行项占 1 行） |
| `theme.sel_pill` | `A_REVERSE \| A_BOLD` | 仅作用于焦点行的**身份/标签区**（邮箱、设置标签、会话标题），绝不覆盖整行以保住右侧进度条与状态色 |
| `theme.keycap` | `A_BOLD` | 底栏快捷键帽 |

### 1.2 布局与组件视觉语法

- **顶栏（Row 0–1）**：左 `应用名 + 版本 + 服务圆点(●/○)`，右 `当前账号 + 更新时间 (+ 缓存截止)`；Row 1 固定全宽 `muted` 细线 `─`。
- **分区标题（`cv.section`）**：`标题 ──────...────── 右侧元信息`，标题 `accent_bold`，横线与元信息 `muted`，避让右侧滚动条（`right_pad=2`）。
- **3 行账号卡**：
  - 左缘 2 列固定为 `▌ `（选中）或 `  `（未选）。
  - 第 1 行左：`状态图标(▶/★/●/○/✕/⠋) + 邮箱`；右：`5h/5小时` + 10 格进度条 `━`/`─`（按 `theme.quota_attr(rem, floor, "5h")` 变色）+ 右对齐百分比 `{rem:>3.0f}%` + 6 列倒计时 + 相对更新时间。
  - 第 2 行左：`套餐 · 登录日`（`muted`）；右：`7d/每周` + 10 格进度条（按 `quota_attr(..., "7d")` 变色）+ 右对齐百分比 + 倒计时。
  - 第 3 行左：`供应商数 · 状态徽标(语义色)  pN`（`p0` 为 `muted`，`p>0` 为 `accent`）。
  - 选中态保留右侧全部色彩，确保高信息密度下仍一目了然。
- **单列操作/信息/设置行**：统一 16 显示列标签（`pad_disp`），取消 2 列 bool 网格以消除 `←→` 方向键冲突；bool 显示 `● 开` / `○ 关` 且支持 `←→` 切换；枚举/数值/自启动统一用 `‹ 值 ›` 表达可调性；操作行空闲时**不显示**“按 Enter …”类冗余提示。
- **底部栏与动态上下文页脚（`cv.keybar`）**：
  - `safe()` 强制按显示宽度 `trunc_disp` 截断并避让右下角 `(h-1, w-1)`，杜绝宽字符导致 curses 吞整行。
  - 页脚按焦点行类型（账号 / 占位卡 / 设置 / 操作 / 信息 / 浮层）动态渲染精简键帽，并将末项（`q 退出` / `Esc 返回`）右对齐且保证窄屏必现。
- **浮层一致性**：所有浮层（降智结果 `draw_result_overlay`、会话 `draw_sessions`、未来事件回看）均采用 `Row 0 标题+位置` + `Row 1 细线` + 主体（带 `cv.scrollbar`）+ `Row h-1 cv.keybar`。

### 1.3 已验证的设计边界（禁止回退）

- **高频操作直达**：用户已明确撤回“Enter 弹编号操作菜单”和“`?` 帮助弹窗”（见 commit `b12bfbd`），后续禁止再把常用单键藏进二级菜单或加回冗余按键说明小字。
- **遵循 `AGENTS.md` 不变量**：纯 Python stdlib；所有 UI 文案走 `_STR`/`s()` 中英双语；账号不硬编码；自动合并关闭时保留 `tip_merge_off`（已降噪为 `muted`）。

---

## 2. 后续交接任务与验收标准（AC）

### 已完成（本轮奠基）

- [x] **AC-00** 基础视觉系统奠基：`_TuiTheme`、`_TuiCanvas`（显示宽度安全 `safe`/`segs`/`section`/`keybar`/`scrollbar`）、顶栏+细线、3 行账号卡保色选中与 5h/7d 余量变色、单列设置控件（`● 开`/`○ 关`/`‹ val ›` + bool `←→` 切换）、动态上下文页脚（末项右对齐保底）、结果/会话浮层统一样式。已在 112x32 宽屏、80x24 窄屏、英文模式 PTY 实测通过。

### P0：口径统一、即时反馈与通知重构（优先承接）

- [ ] **AC-01 全链路统一“剩余%”口径 & CLI `status` 对齐**
  - `print_status()` 表格列头明确 `5h 剩余` / `7d 剩余`（中英双语），进度条与百分比改为显示**剩余%**（`100 - used`），“最佳可切换”同步改为剩余%并带明确语义。
  - `print_status()` 表格列宽统一改用 `pad_disp` / `trunc_disp`，修复中文表头偏移与超长邮箱撑歪列对齐。
  - `notify_switch()` 通知正文改为剩余%（例如 `5h 剩 92% · 周 剩 85%`），彻底消除与 TUI 的反直觉冲突。
  - `status --json` 原始字段 `five` / `seven`（已用%）保持向后兼容，可按需附加 `five_remaining` / `seven_remaining`。
- [ ] **AC-02 TUI 改配置后卡片状态即时重算**
  - 在 TUI 按 `Space`/`e`（启停）、`p`（置顶）、`←→` 调 `min_five_hour_remaining`/`min_weekly_remaining`、`selection` 策略变更后，立即调用 `rebuild_quota_view(results, load_config())`，卡片状态徽标、图标与顶部 `avail/total` 计数零延迟同步，不再滞留在旧 `snap_state`。
- [ ] **AC-03 通知机制降噪、原地替换与防截断**
  - `notify()` 默认 `urgency` 改为 `"normal"`；仅**需人工介入**事件使用 `"critical"`（全池耗尽阻塞会话、切号失败/熔断、降智判 `degraded`）；系统可自愈或告知类（正在切号进度、自动切号成功、无头续跑完成、定时查额偶发失败）用 `"normal"`/`"low"` 并附合理超时（Linux `notify-send -t 5000`）。
  - Linux `notify-send` 支持可选 `category` 参数，通过 `-h string:x-canonical-private-synchronous:codex-auto-switch-<category>` 让“切号结果”原地覆盖“正在切号进度”，同类告警原地更新不堆积。
  - 精炼全部通知正文为 2 行紧凑结构（≤45 字/行：第 1 行结论+关键数据，第 2 行影响或下一步动作），防桌面 Toast 截断。
  - `_notify_windows()` 对 `title`/`body` 做 XML 转义（`xml.sax.saxutils.escape`），防止 `<`/`&` 导致 PowerShell `LoadXml` 静默丢通知。
  - TUI 内手动按 `Enter` 切号时不重复弹高打扰桌面通知（或仅发 `low` 级别，可配置）。

### P1：后台态可见、降智增强、导航与性能

- [ ] **AC-04 顶栏与上下文条展示后台 watcher 运行态**
  - 读取 `STATE_FILE`（只读、异常静默回退）：当存在 `waiting` 时，在主列表顶部展示 1 条 `warn` 语义横幅（等待会话数 + 最早恢复时间/倒计时）；当存在活跃 `resume_watch`/`exec_running` 时展示续跑中计数；空闲时不占行。
  - 账号分区右侧元信息补充下一顺位最佳候选（宽屏下，如 `2/6 可用 · 下选 bob@…`）。
- [ ] **AC-05 降智结果前置摘要与历史记录翻看**
  - 「检测结果」动作行右侧显示最近一次检测的简短结论与时间（如 `正常 · 18:12`、`⚠ 可疑 · 18:12`、`✗ 降智 · 18:12`，套用 `theme.ok`/`warn`/`err`）；若最近一次记录匹配某个账号，在该账号卡第 3 行附紧凑结论徽标。
  - 结果详情面板（`v`）支持 `[`/`]`（或 `←`/`→`）翻看 `STATE_DIR/checks/check-*.json` 历史记录，并在标题行显示 `第 k/N 次`。
- [ ] **AC-06 区块快速导航（兼顾 10+ 账号场景）**
  - 默认实现 `Tab` / `Shift+Tab` 在「账号 / 操作 / 信息 / 设置」四个区块首行之间循环跳转，并同步更新动态页脚提示。
  - （可选，若用户确认拆分）支持顶栏双 Tab（`账号与状态` / `设置与系统`），共享同一 `_TuiCanvas` Chrome。
- [ ] **AC-07 手动切号后台异步化**
  - TUI 按 `Enter` 确认切号改为后台 worker 线程执行 `cc-switch provider switch` + `restart_daemon_verified()` + `_schedule_degrade_check()`，期间复用底部 spinner，不冻结 UI；成功后立即更新 `results` 的 `current` 并调用 `rebuild_quota_view()`。
- [ ] **AC-08 按需事件驱动重绘**
  - 移除静态空转期间每秒 4 次全屏 `clearok(True)` 与 `load_config()`/`_load_pending_adds()` 读盘；仅在按键、活跃 worker/spinner、配置文件/pending 文件 mtime 变化或分钟跳变时触发 `draw()`，仅在 `KEY_RESIZE` 或开关浮层时调用 `clearok(True)`。

### P2：进阶交互与可观测性

- [ ] **AC-09 鼠标左键单击选中**
  - 主列表与浮层响应 `curses.BUTTON1_CLICKED`，根据 `span_by_si` 和 `scroll` 精准映射到被点击的账号卡/动作行/设置行并移动焦点。
- [ ] **AC-10 会话浮层（`S`）实时过滤与账号归属标识**
  - 会话浮层支持 `/` 进入增量过滤（匹配标题/账号/ID 前缀，Esc 清空过滤再 Esc 退出）；属于当前账号的会话高亮标示，便于判断是否跨账号。
- [ ] **AC-11 凭据半脱敏输入 & 确认文案精简**
  - `edit_text_line()` 支持 `Ctrl+U` 清空、`Ctrl+A`/`Ctrl+E` 首尾跳转、超宽水平滚动，新增 `mask="credential"` 模式：分隔符 `---` 之前（邮箱）明文显示，之后（密码与 2FA）显示 `*`。
  - 精简 `confirm_delete` / `confirm_switch` 文案至 ≤50 显示列（如 `删除 {email}？（保留 Moltskin） [y/N]`），避免窄屏截断。
- [ ] **AC-12 分级通知开关、低可用池预警与 TUI 事件回看**
  - `notify` 配置兼容布尔值并扩展支持 `"all"` / `"important"` / `"off"`（TUI 改为枚举项）。
  - 巡检发现池内可用账号 ≤1 且存在 `st_unavail_expired` 账号时，发一次长冷却提醒引导重登录。
  - TUI 新增 `L` 键打开轻量事件回看浮层（复用 `draw_result_overlay` 同款 Chrome，展示最近 30 条切号/续跑/降智/告警日志）。

---

## 3. 并行派工建议

后续拆给子代理时，因均为单文件 `codex-auto-switch`，建议**按顺序分 2~3 个逻辑提交**（或使用独立 worktree 避免合并冲突）：
1. **批次 1（P0）**：AC-01 + AC-02 + AC-03（改动集中于 `print_status`、`notify*`、TUI 按键回调，单次验证闭环）。
2. **批次 2（P1）**：AC-04 + AC-05 + AC-06 + AC-07 + AC-08（改动集中于 `run_tui` 状态汇总、导航、worker 与重绘循环）。
3. **批次 3（P2）**：AC-09 ~ AC-12（独立增量交互项，按需逐个合入）。

---

## 4. 验证与同步清单（每个提交必跑）

```bash
python3 -m py_compile codex-auto-switch
./codex-auto-switch status
CODEX_AUTO_SWITCH_CONFIG=/tmp/test-config.json ./codex-auto-switch config show
CODEX_AUTO_SWITCH_STATE_DIR=/tmp/test-cas-state CODEX_AUTO_SWITCH_CONFIG=/tmp/test-config.json ./codex-auto-switch --once --dry-run
```

TUI 改动必须额外跑 112x32 宽屏 + 80x24 窄屏 + 英文模式 PTY 冒烟（隔离 `CODEX_AUTO_SWITCH_CONFIG`、`CODEX_AUTO_SWITCH_STATE_DIR`、`CC_SWITCH_DB`，禁止写用户真实配置/数据库）。

代码稳定后按 `AGENTS.md` 同步安装并重启用户服务：

```bash
install -m 0755 codex-auto-switch ~/.local/bin/codex-auto-switch
systemctl --user daemon-reload
systemctl --user restart codex-auto-switch.service
```
