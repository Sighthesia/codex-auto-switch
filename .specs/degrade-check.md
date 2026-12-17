# 降智检测（degrade check）

按 `skills/codex-account-check/SKILL.md` 三层判据做工具：连接层（延迟/过载）、
指纹层（Dubias 数值指纹，官方 `lmfpd` CLI 判定，不自造统计口径）、能力层
（luna 与旗舰同题差分）。手动可查；自动在每次成功切号后检测一次。

## 硬约束

- 令牌只读、永不打印：默认源 `~/.codex/auth.json` 的 `tokens.access_token`
  （当前 Codex 账号，切号后跟随新账号；只直连 API，不刷新、不轮换）；备选
  `--source pi` 走 Skill 原路径（`pi auth print-bearer-token` + pi auth.json）。
  实测 pi 账号是 CC Switch 默认账号、与当前 Codex provider 不是同一账号，
  故默认不用 pi。结果按 account_id 尾缀标记并尽量映射回 CC Switch 邮箱。
- 串行：同一时刻只发一个请求（检测期间 in-flight = 1），禁止并发探针。
- 自动检测只在切号成功后触发一次，单个模型（`degrade_check_model`，缺省自动
  挑最新代旗舰），守护进程内后台单飞执行，不阻塞切号/续跑；手动 CLI 切号
  在终端同步跑完（默认 latency 级别数秒）。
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
| `degrade_check_level` | `"latency"` | `latency`/`fingerprint`/`full`（仍只测一个模型） |
| `degrade_check_model` | `null` | 自动检测模型；null = 最新代旗舰（自动挑选） |
| `degrade_check_runs` | `2` | 指纹采样条数 1–3（3 才有置信分） |

## 手动命令

```bash
codex-auto-switch check                 # 全量三层（串行）
codex-auto-switch check latency [模型...]
codex-auto-switch check fingerprint <模型...> [--runs N] [--no-control]
codex-auto-switch check capability [模型...]
codex-auto-switch check full [模型...] [--runs N]
# 通用: --source codex|pi  --json  --out FILE
```

退出码：0 健康/证据不足但无降智证据，1 判降智，2 前置错误（无令牌等）。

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
- [x] AC-09 TUI 操作区有「降智检测」行（Enter 后台跑全量三层、消息行显示阶段、
      完成显示结论摘要；与自动检测共享单飞）；设置区有切号后自动检测/层级/
      采样数/模型/代理五行，键盘可改并写入配置，空文本回落 None；修复滚动
      遗漏顶部账号标题行导致的末行不可见（pty 冒烟验证）。
- [x] AC-10 TUI 快捷键 `d` 触发当前账号检测（旗舰+luna 三层聚焦集）、完成后自动
      打开可滚动结果详情面板；`v`/「检测结果」动作行随时重看最近一次证据；
      面板支持 ↑↓/j/k、PgUp/PgDn/Home/End、滚轮、Esc；pty 冒烟验证面板内容与
      滚动、Esc 返回、`d` 触发阶段提示。
- [x] AC-11 TUI 交互简化：页脚只留最常用键（↑↓/Enter/空格/?/q）；`?`/F1 打开
      可滚动快速上手帮助面板；选中账号 Enter 弹出编号操作菜单（切换/降智检测/
      置顶/启用停用/刷新额度/删除/取消，↑↓+Enter、数字键直选、Esc 取消，不可用项
      标灰说明），保留 p/x/空格等快捷方式；pty 冒烟验证帮助、菜单打开/取消、
      菜单执行落盘配置。
