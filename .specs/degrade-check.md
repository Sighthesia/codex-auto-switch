# 降智检测（degrade check）

按 `skills/codex-account-check/SKILL.md` 三层判据做工具：连接层（延迟/过载）、
指纹层（Dubias 数值指纹，官方 `lmfpd` CLI 判定，不自造统计口径）、能力层
（luna 与旗舰同题差分），并新增音频输入层。音频层向
`gpt-6.3-astra`（Astra ≥ 6.3）发送 1 秒 WAV `input_audio`；HTTP 400
`Audio input is not supported by this model.`（或 `audio_input_unavailable`）
说明请求被路由到不支持音频的 `gpt-5.6-luna` 池，直接判降智并跳过后续所有层。
能力层对 astra ≥ 6.3 使用 persistent 思考强度（线上取值
`reasoning.effort=disabled`），luna 对照组保持 `medium`；被降智账号会被路由到
不支持 disabled 的 luna 池并返回 `unsupported_value`，persistent 强度不可用即判
降智；被标记的账号返回 `server_is_overloaded` / Selected model is at capacity，
直接判降智。原独立的持久化模式层已撤掉（其固定 `disabled` + `high` 探针无法可靠
区分正常号），强度并入能力层。
手动可查；自动在每次成功切号后按 `degrade_check_layers`（默认全量四层，音频最先、
命中即停）检测一次。

## 硬约束

- 令牌只读、永不打印：默认源 `~/.codex/auth.json` 的 `tokens.access_token`
  （当前 Codex 账号，切号后跟随新账号；只直连 API，不刷新、不轮换）；备选
  `--source pi` 走 Skill 原路径（`pi auth print-bearer-token` + pi auth.json）。
  实测 pi 账号是 CC Switch 默认账号、与当前 Codex provider 不是同一账号，
  故默认不用 pi。结果按 account_id 尾缀标记并尽量映射回 CC Switch 邮箱。
- 每个检测内部串行：同一账号检测期间同一时刻只发一个请求（in-flight = 1），
  不同账号可并发检测（默认最多 `degrade_check_max_concurrent=2` 个）。
  相邻探针请求启动间隔 `degrade_check_request_interval_sec`（默认 2s）为跨进程
  全局节拍（共享 `probe-pace.json` 预约），避免并发放大出口速率。
- 按账号单飞与限频：主工具与独立脚本按账号（slot id；非 slot 后端为 default）
  共用 `STATE_DIR/degrade-check-<账号>.lock` 与 `degrade-check-<账号>-last.json`
  （default 保留旧文件名 `degrade-check.lock`/`degrade-check-last.json`）。同一账号
  检测中或距上次启动不足 `degrade_check_min_interval_sec`（默认 900s）跳过；
  手动触发（`manual`/`tui-manual`/`cli-batch`）不受最小间隔限制，但仍占用同账号
  单飞锁与全局并发许可并刷新时间戳（随后的自动检测仍按间隔跳过）；
  不同账号互不阻塞。所有账号共用并发许可池（`degrade-check-permit-<n>.lock`，
  上限 `degrade_check_max_concurrent` 默认 2，范围 1–8），达到上限时跳过
  （脚本退出码 3），不产生任何网络请求。父进程持锁/许可并通过 `pass_fds` 传给
  子进程，父进程异常退出时锁仍由子进程持有至结束。`check --all-slots` 预筛
  启用且有 access_token 的槽位，按并发上限调度并汇总各槽位结论；停用/缺令牌/
  失败只影响该槽位。
- 自动检测只在切号成功后触发一次，模型来自 `degrade_check_models`：
  非空时用勾选的一个或多个模型（均配 luna 对照），空时自动挑最新代旗舰；
  守护进程内后台单飞执行，不阻塞切号/续跑；手动 CLI 切号在终端同步跑完
  （默认 latency 级别数秒）。
- 自动处置仅通知+存证：判降智/可疑才 `notify()`，证据落
  `STATE_DIR/checks/check-<时间>-<账号尾缀>.json`；绝不切号、绝不改候选池。
  手动 `check` 从不切号、不发通知，只打印报告+存证。
- 任何前置缺失（无令牌、pi/bunx/lmfpd 不可用、网络错误）只记录为该层
  `error/unavailable`，不崩溃、不冒充结论；切号主流程对检测异常免疫。
- 判定不用自创口径冒充 Dubias：指纹结论只采用 `lmfpd --json` 输出字段。

## 配置（DEFAULT_CONFIG，config show/set 可用）

| 键 | 默认 | 说明 |
|---|---|---|
| `degrade_check_on_switch` | `true` | 每次成功切号后自动检测一次 |
| `degrade_check_layers` | 全部四层 | 检测层多选（`audio`/`latency`/`fingerprint`/`capability` 任意非空子集；旧配置里的 `persistent` 会被自动忽略）。固定执行顺序音频→延迟→指纹→能力；音频层为主判据，命中即判降智并早停。显式列表优先，TUI 复选/`config set degrade_check_layers audio,latency`/`--layers a,b` 均可。 |
| `degrade_check_level` | `"latency"` | 旧版单选档位：`latency`/`audio`/`fingerprint`/`full`（仅无显式 `degrade_check_layers` 时生效，设置时清除显式层列表） |
| `degrade_check_models` | `[]` | 检测模型列表（可多选，均配 luna 对照；空=自动最新旗舰） |
| `degrade_check_model` | `null` | 旧单模型键（仍兼容，加载时迁移进 models） |
| `degrade_check_runs` | `2` | 指纹采样条数 1–3（3 才有置信分） |
| `degrade_check_min_interval_sec` | `900` | 自动检测单账号启动最小间隔（0 关闭；不同账号互不影响；手动检测不受限制） |
| `degrade_check_max_concurrent` | `2` | 同时检测的账号数上限 1–8（全局并发许可池） |
| `degrade_check_request_interval_sec` | `2` | 相邻探针请求启动的全局最小间隔秒数（0 关闭） |

## 架构解耦

- 探针与判定全部在独立脚本 `tools/degrade-check.py`（安装为
  `codex-auto-switch-degrade`，仅用标准库）。主脚本只负责配置、调用
  （`--plan --json`，路径可用 `CODEX_AUTO_SWITCH_DEGRADE` 覆盖）、通知与结果
  展示；脚本通过 `--describe` 输出参数 schema，TUI 据此渲染设置行。
  修改检测方法或参数只需改这个脚本。
- 账号维护（重登录/新增/删除）走 `tools/relogin-moltskin.py`，同样通过
  `--describe` 暴露参数；TUI 合并为「账号维护」一个动作，目标选择所有失效账号、
  单个账号或新增账号，配置参数自动转成脚本参数（`_script_config_args`）。
- 结果面板按记录手风琴展示：判定徽标（●/▲/✕/? 分色）+ 展开后的分层面板，
  每行带 ✓/✕/▲/• 图标与颜色，判定依据编号显示。

## 手动命令

```bash
codex-auto-switch check                 # 按配置的检测层（默认全量四层，音频优先）
codex-auto-switch check audio           # 仅音频输入层（astra ≥ 6.3，上传 input_audio 附件）
codex-auto-switch check audio+latency   # 自定义层组合（位置参数 / --layers audio,latency 均可）
codex-auto-switch check latency [模型...]
codex-auto-switch check fingerprint <模型...> [--runs N] [--no-control]
codex-auto-switch check capability [模型...]   # 能力差分题（astra ≥ 6.3 以 persistent 强度探测）
codex-auto-switch check full [模型...] [--runs N]
codex-auto-switch check --all-slots [层/参数...]   # 并发检测全部启用且有令牌的槽位并汇总
codex-auto-switch-degrade --plan --level full --trigger tui-manual --json
codex-auto-switch-degrade --plan --layers audio,fingerprint --json
# 通用: --source codex|pi  --json  --out FILE  --no-save  --progress
```

`--layers`（或位置参数 `a+b`/`a,b`）选任意非空层子集；未选层不发请求。音频层
作为主判据始终最先执行：以 `input_audio` 附件（1 秒 WAV data URL）上传，若返回
不支持音频的 400，立即 `degraded` 并跳过后续层。子集判定互不吞没：能力同错需
指纹判 luna 才互相印证升为 `degraded`，仅能力层最多 `suspicious`；连接层全失败
仅单测连接层时为 `error`。

退出码：0 健康/证据不足但无降智证据，1 判降智，2 前置错误（无令牌等），
3 跳过（已有检测进行中或未到最小间隔，不发起请求）。

## 验收标准

- [x] AC-01 手动 `check latency <单模型>` 真实冒烟：五项记录齐全、存证落盘；
      全部请求串行（代码路径无并发调用）。
- [x] AC-02 指纹经 `bunx --bun lmfpd@latest --input … --json` 解析出
      prediction/前三/声称分/luna 排名与分数；夹具验证解析器；lmfpd 不可用
      时标记 unavailable 而非报错崩溃。
- [x] AC-03 能力层 6 题（327×289 类题单照 Skill：347×289=100283、水箱=15、
      逻辑题=B、算式=498、十词、球拍=0.05）scorer 对夹具文本判定正确；
      逻辑题题面经穷举验证唯一解为 B。
- [x] AC-04 综合判定：过载体单独定降智；否则指纹判 luna 且能力错误模式与
      luna 一致才定降智；同族近邻代混淆不判降智；luna 对照组判错时指纹层
      标 inconclusive。逐层结论不互相吞没，均写入存证。
- [x] AC-05 切号后自动检测：watcher 与手动 `switch` 两条成功路径均触发
      单模型串行检测；dry-run 不触发；检测在跑时第二次切号跳过（单飞）；
      处置仅 notify+存证（代码审查：无 switch/pool 写路径）。
- [x] AC-06 新配置键可 config set/get，非法值回退默认；config show 可见。
- [x] AC-07 文档：README（中英）check 用法+配置行，SKILL.md 增工具指针。
- [x] AC-08 `py_compile` 通过；`--once --dry-run`、`config show` 无回归；
      安装拷贝+服务重启后 journal 无 ERROR。
- [x] AC-09 TUI 操作区有「降智检测」行（Enter 或 d 后台跑旗舰+luna 聚焦三层、
      消息行显示阶段、完成自动打开详情面板；与自动检测共享单飞）；设置区有
      切号后自动检测/层级/采样数/模型/代理五行，键盘可改并写入配置，空文本
      回落 None；修复滚动遗漏顶部账号标题行导致的末行不可见（pty 冒烟验证）。
- [x] AC-10 TUI 快捷键 `d` 触发当前账号检测（旗舰+luna 三层聚焦集）、完成后自动
      打开可滚动结果详情面板；`v`/「检测结果」动作行随时重看最近一次证据；
      面板支持 ↑↓/j/k、PgUp/PgDn/Home/End、滚轮、Esc；pty 冒烟验证面板内容与
      滚动、Esc 返回、`d` 触发阶段提示。
- [x] AC-11（已撤回）`?` 帮助面板、精简页脚、账号 Enter 编号操作菜单的实验性
      简化经用户反馈撤回（revert commit）。保留的优化：操作区空闲时不显示按键
      说明文字（“按 Enter …”类冗余提示清空），仅保留运行/服务状态；pty 冒烟
      验证各操作行只剩标签与状态。
- [x] AC-12 持久化强度并入能力层（独立持久化模式层已撤掉）：能力层对
      astra ≥ 6.3 以 `reasoning.effort=disabled` 探测，luna 对照组保持
      `medium`；被路由到 luna 池的降智号首个请求即返回 400
      `unsupported_value` → 该模型直接判降智并停止后续题；出现
      `server_is_overloaded` / Selected model is at capacity → 账号已被标记，
      判降智；其他过载/网络异常记为无法确认、不改变结论。`degrade_check_layers`
      仅含四层，旧配置中的 `persistent` 自动忽略；能力层证据记录每个模型的
      effort 与 outcome，CLI 报告与 TUI 证据面板展示强度列与拒绝原因。
      `tests/test_degrade_layers.py` 覆盖 effort 选择、错误分类、单探针早停、
      verdict 与旧配置兼容。
- [x] AC-13 "Selected model is at capacity" = 账号已被标记：
      检测脚本将其（server_is_overloaded）判为 `capacity` → degraded（连接层同样
      记为过载体判降智）；看门狗在 rollout `task_complete` 错误、pane 文案、
      degrade-check 信号中检测到后，把当前账号写入 `state.flagged_accounts`
      （6h TTL，`FLAGGED_ACCOUNT_TTL_SEC`），候选选择（smart 账本与 live 扫描、
      异常切号/等待恢复/periodic）跳过已标记账号，`handle_flagged` 切到最佳未标记
      可用账号并续跑受影响会话（pane/exec 续跑门禁同时接受限额与 capacity 错误）；
      无可用账号只通知并节流；`auto_switch_on_capacity=false` 时仍标注并自动停用
      （`accounts.<id>.enabled=false` + `disabled_reason`/`disabled_at`），但不切号。
      检测命中时账户在 status/TUI/pool 中显示标注（如「已停用·降智」
      「已停用·capacity标记」）；手动 check/TUI 检测判降智同样标注并自动停用；手动
      重新启用（`pool enable` / TUI 空格）或单独取消标记（`pool unflag` / TUI `u`）
      清除标注与标记（`flagged_cleared` 墓碑防止旧看门狗写回，相关冷却一并清除），
      再次检测到会重新标记。
- [x] AC-14 活跃重试容量横幅：working 状态的 pane 出现显式
      `Reconnecting...` / `Selected model is at capacity` 横幅时立即视为当前账号
      被标记（不等 `task_complete`），自动标注、停用并切号；无 session 绑定的 pane
      先按 cwd 自愈解析并回绑。检测入口跨进程单飞 + 最小间隔，探针串行并设请求
      间隔；被跳过时不发任何请求。
- [x] AC-15 音频输入层：仅对 Astra ≥ 6.3（如 `gpt-6.3-astra`）发送 1 秒 8kHz
      单声道 WAV `input_audio`（进程内生成 `data:audio/wav;base64,` data URL 并缓存）。
      200 且无错误 → 音频输入可用；400 `Audio input is not supported by this model.`
      / `audio_input_unavailable` / `Audio input is not available.` → 请求实际被路由
      到不支持音频的 luna 池，判降智；`server_is_overloaded` / Selected model is at
      capacity → 账号已被标记，判降智；401/403、`token_revoked`、其他 400 与网络
      错误只记 inconclusive，绝不判成不支持音频。`full` 默认先跑音频层，命中即
      写入 `layers.audio` + `verdict=degraded` + `skipped_after_audio=true` 并立即
      返回，不再发连接/指纹/能力探针；`audio` 可单独跑，无适用模型时前置
      失败（退出码 2）。CLI 报告与 TUI 证据面板分行展示（✓ 可用 / ✕ 拒绝或已标记
      判降智 / ▲ 无法确认），早停时提示后续层级未执行。单测覆盖 WAV 解析、Astra
      门槛、错误分类、早停/继续/独立层与报告冒烟；`py_compile` 与全量 tests 通过。
- [x] AC-16 多档/可选层：`degrade_check_layers` 支持 `audio`/`latency`/`fingerprint`/
      `capability` 任意非空子集，TUI 复选（音频输入优先标签、至少保留
      一层）、CLI `--layers`/位置组合（如 `audio+latency`）与主脚本 `--layers` 传递；
      固定顺序音频→延迟→指纹→能力，未选层零请求；音频作为主判据用
      `input_audio` 附件上传并命中即判降智早停；旧 `degrade_check_level` 自动迁移为
      对应层列表，显式列表优先（旧配置里的 `persistent` 忽略）；子集判定规则（能力
      persistent 强度被拒/过载直接 degraded，单独能力全通过为 healthy，单连接层
      全失败为 error）。`tests/test_degrade_layers.py` 覆盖 schema/TUI 行、配置迁移、
      `input_audio` 请求体、层组合与早停/跳过、CLI 校验；py_compile 与全量 tests 通过。
- [x] AC-17 不切换直接检测指定账号（slot 后端）：`codex-auto-switch check <层> --slot <slot-id>`
      读取目标槽位自己的 `auth.json` 与代理策略发起探针，不调用 `slot_activate`，
      不改当前活跃槽位、宿主 auth/socket 链接；判降智时只标注并停用被检测槽位。
      TUI 中按 `d` 或操作区目标选择其他账号时同样直接检测不切换（非 slot 后端保留
      原切换检测流程）。`tools/degrade-check.py` 的层参数识别不受选项顺序影响
      （`--slot slot-01 audio` 与 `audio --slot slot-01` 等价）。单测
      `tests/test_degrade_no_switch.py` 覆盖 CLI/TUI worker 不切换、目标槽位标记与
      层参数解析；全量 tests 通过。

- [x] AC-18 多账号并发检测：按账号独立锁/时间戳与最小间隔，不同槽位可同时检测；全局并发上限 `degrade_check_max_concurrent`（默认 2，TUI 设置行与 config 校验 1–8）；探针启动全局跨进程节拍 `degrade_check_request_interval_sec`；`check --all-slots` 并发调度启用且有令牌的槽位并汇总（停用/缺令牌/失败单独跳过，判降智仅标注该槽位）。`tests/test_degrade_concurrent.py` 覆盖同/异账号锁、并发上限与释放、独立限频、跨进程探针节拍、批量调度汇总与标志，`tests/test_degrade_gate.py` 更新；py_compile 与全量 tests 通过。

- [x] AC-19 检测标记覆盖正常结果：所有已完成检测（含 healthy）都从证据生成按账号的最近检测标记（slot/email/suffix 匹配，带时间），同一账号并发/多账号各自显示最新标记；TUI 账号卡片、`pool` 标记列、`status`（文本与 JSON `last_check`）和账号详情（`last_check`/当前标记）均展示，正常检测不改变启用状态或禁用标记。`tests/test_check_marks.py` 覆盖标记提取/缓存刷新/时间格式/详情/pool/status 与不影响启用状态；全量 tests 通过。

- [x] AC-21 在途请求并发状态与历史最高并发：并发许可持有者写入 `degrade-check-active-<permit>.json`（账号/触发/开始时间/pid），而**并发数口径为实际在途 HTTP 探针请求数**：`_codex_probe` 在 `opener.open` + SSE 读取窗口前后跨进程登记/清除 `degrade-check-inflight-<pid>-<seq>.json`（账号/触发/模型/开始时间/pid），死进程与超 600 s 的残留自动清理；`degrade-check-peak.json` 在保留旧 `peak`（许可级检测峰值）的同时持久化只升不降的 `inflight_peak`（时间/上限/账号）。`_degrade_concurrency_status` 返回 `current`/`inflight`/`active`（在途请求）、`checks`/`check_rows`（运行中检测）、`limit`（检测上限，亦为在途请求上限）、`peak`（在途历史峰值）与 `check_peak`（旧许可峰值）。展示：TUI 总览「状态」行以极简 `在途 当前/上限（峰值 历史峰值）` 展示（如 `在途 0/2（峰值 2）`）、账号卡按 `check_rows` 显示「⏳ 检测中」，`_ui_stamp()` 纳入 `_degrade_concurrency_signature()`，使外部请求/许可变化在 1 s 空闲轮询内触发重绘；`status` 文本行与 JSON `degrade_concurrency`、`check --concurrency [--json]` 详细状态（在途请求/上限、峰值+时间、运行中检测数）、`check --all-slots` 头部与汇总均同步更新。`tests/test_degrade_concurrency_status.py` 覆盖跨脚本在途登记、孤儿清理、峰值持久化、释放清理、文本/JSON/TUI 字符串与重绘签名；`tests/test_degrade_inflight_requests.py` 用本地 HTTP 服务实测两个并发探针被计为 2 在途请求、结束后归零；全量 tests 通过。

- [x] AC-20 结果详情页优化：记录列表固定对齐表头（时间/结论/账号/决定性依据/触发），逐条显示决定性判断（降智音频拒绝显示“不支持音频输入”、at capacity、persistent 不可用；可疑显示延迟偏高；正常显示全部通过；能力层拒绝 persistent 强度同样归为 persistent 不可用）；展开详情由 `format_check_evidence_rich(ev, lang, width, masked)` 按显示宽度换行（含中英文分词与标点避头），折叠通过项为“其余 N 项通过”，各层结果改为带表头、列对齐的表格（音频/连接/指纹/能力），音频被拒在表下完整换行显示 `Audio input is not supported by this model.` 及错误码字段，指纹样本单独成表，能力层仅列错题；`y` 复制当前记录（系统剪贴板或 OSC52 回退，遵循打码）、`m` 打码（邮箱/尾号/令牌/家目录路径，标题显示 [打码]）、`o` 打开记录所在文件夹；终端 resize 时按新宽度重排。`tests/test_degrade_detail_ui.py` 覆盖决定性摘要、换行不超宽、表格表头对齐与末列换行、打码与幂等、错误解析、剪贴板/OSC52/打开文件夹、列宽收缩；全量 tests 与 pty 冒烟（v/m/y/o/Esc 退出、无 Traceback）通过。
