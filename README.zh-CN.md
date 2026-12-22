# codex-auto-switch

[English](README.md) | [简体中文](README.zh-CN.md)

Codex 多账号看门狗：限流/降智时自动切号并续跑会话，登录失效自动重登，
并可用隔离槽位让每个账号独立运行、互不串扰。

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
  luna 对照）判降智，被标记账号自动标注停用、不再被选中。
- **自动切号续跑** — 切到额度最健康的账号，重启 app-server daemon，
  关掉限额弹窗给 Herdr pane 发 `continue`（无 Herdr 时无头 `codex exec resume`）；
  全部耗尽时通知一次并等任一恢复后自动切。跨账号会话可迁移/合并，
  原生会话选择器也能看到全部历史。
- **自动重登与账号静置** — 登录失效时用浏览器配置自动重登（`g` 单个 / `G` 全部）；
  `z` 静置账号：网页登出 + 服务端吊销 refresh token、保留卡片、退出候选，
  取消静置自动重新登录。
- **额度总览与 TUI** — `status` 看全部账号 5h/7d 余量与重置时间；TUI
  两页（账号卡片+建议总览 / 设置）管理池、策略、检测与账号运维。

## 隔离运行（slot 后端，可选）

默认 backend 是 `cc-switch`（共享 `~/.codex`，无隔离）。设置
`"account_backend": "slot"` 后，每账号独占一个槽位 `~/codex-slots/slot-XX/`：

- **环境隔离**：`bwrap` 沙箱内独立 `codex-home/`（auth、会话、state DB）、
  双份 machine-id（系统 + dbus）、独立 hostname 与 `TZ`/`LANG`；
  宿主 `~/.codex` 与同机其他槽位以只读空掩码遮蔽，防串号、防误读。
- **网络隔离（fail-closed）**：每槽可设代理模式 `direct`（禁代理变量）/
  `shared`（共享代理 URL）/ `slot_gateway`（本机 sing-box 网关，
  OpenAI 域名只走该槽上游、禁 IPv6 与直连兜底）；配置缺失即拒绝发请求，
  不会静默直连。
- **单活切换**：同时只跑一个槽的 app-server daemon；切换时停旧验活、
  启新槽并验证 `daemon version`，再把宿主控制 socket 与 `auth.json`
  软链原子发布到新槽，已打开的客户端自动重连。
- **会话交接可控**：`share_sessions` 的槽位间默认迁移允许的会话
  （含关闭会话全量同步 `slot sync` 与宿主会话批量导入 `slot import-host`）；
  关闭共享的槽位之间不拷任何会话、也不带摘要，新槽从全新会话开始。
- **原生令牌管理**：槽位 auth 只存槽内 `codex-home/auth.json`，
  额度走 `wham/usage`、刷新走加锁原子写，全程不碰 CC Switch 数据库。

```bash
codex-auto-switch slot add 'email---password---2FA'   # 一条命令：分配槽位+登录+建卡
codex-auto-switch slot list                          # iso=bwrap · home=...
codex-auto-switch slot verify|activate|sync slot-01
codex-auto-switch slot import-host --dry-run         # 预览把宿主旧会话导入槽位
```

## 工作原理

```
rollout 出现 usage_limit_exceeded / capacity ─┐
                                              ├─► 额度确认 ─► 选最健康账号
                                              │        ├─ 有 ─► 切号+重启 daemon+续跑
                                              │        └─ 无 ─► 通知一次，等恢复后切号
切号后自动降智检测 ─ 判降智 ─► 标注停用该号 ────┘
```

## 安装

要求：Python 3.10+（纯标准库）、[Codex CLI](https://github.com/openai/codex)
（ChatGPT 登录）、[CC Switch](https://github.com/farion1231/cc-switch) CLI/GUI。
自动重登/加号另需 [Moltskin](https://github.com/yushui2022/Moltskin-Browser)。
Linux 为参考平台（systemd user 单元）；macOS / Windows 见
[`packaging/macos/`](packaging/macos/) 与 [`packaging/windows/install.ps1`](packaging/windows/install.ps1)。

```bash
git clone https://github.com/Sighthesia/codex-auto-switch.git
cd codex-auto-switch && ./install.sh   # 装脚本+单元，只启用按需启动的 timer
./codex-auto-switch status             # 或不安装直接跑
```

默认按需启动：timer 每分钟检查，有 Codex 客户端才拉起看门狗，没客户端宽限后自动退出。

## 常用命令

```bash
codex-auto-switch                  # 裸命令：终端开 TUI，后台跑看门狗
codex-auto-switch status [--watch|--json]
codex-auto-switch check [--all-slots]        # 降智检测（单层: check audio|latency|...)
codex-auto-switch pool list|detail|pin|enable|disable|unflag|shelve|unshelve|archive
codex-auto-switch switch <account>
codex-auto-switch sessions [--search 词]     # 跨账号会话：resume <id>|merge
codex-auto-switch slot init|add|list|verify|activate|sync|import-host
codex-auto-switch config show|set <key> <value>
codex-auto-switch-relogin --auto --all       # 全部失效账号自动重登
codex-auto-switch-relogin --add 'email---password---2FA'
systemctl --user status codex-auto-switch    # 服务状态（Linux）
```

完整键位、配置项与检测细节见 `codex-auto-switch config show` 与 TUI 设置页；
配置文件在 `~/.config/codex-auto-switch/config.json`，改动下一周期热生效；
状态与日志在 `~/.local/state/codex-auto-switch/`。

## 注意

- 额度统一走 CC Switch CLI 并串行加锁：每次查询可能轮换 refresh token，
  频繁并发查有触发复用检测的风险，工具已内置缓存/节拍化。
- 自动加号/重登从不走设备码登录；验证码等场景会停下等人工，超时可配。
- 本工具只管理你自己的账号；切换是否合规由你负责。

## License

MIT
