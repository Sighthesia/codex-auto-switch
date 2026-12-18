# 静置账号（Shelve account）

## Intent

给账号增加“静置”能力：一键把账号完全退出登录——CC Switch 侧吊销 refresh
token、Moltskin 侧退出 ChatGPT 网页登录——使其停止被使用/轮换，状态显示
“静置”；取消静置时一键用 Moltskin 已存凭据自动重登录回来。解决账号池中
capacity 标记/额度用尽账号长期带活 token、被其他路径继续消耗的问题。

## Design（方案 C，用户已选）

- **静置标记（主程序配置）**：账号配置新增 `shelved: true` + `shelved_at`，
  与 enabled/disabled_reason 并存；静置后 `usable()` 为假，永不参与候选/切换，
  状态文案 `st_shelved`（静置）优先于停用标记显示。
- **静置动作（helper `--shelve <email>`）**：
  1. 拒绝当前账号（主程序与 helper 双重校验：当前供应商卡 / live auth marker）。
  2. 停 CC Switch GUI（真实存储时；`--no-restart-gui` 则拒绝）。
  3. Moltskin 网页退出：启动配置、打开 chatgpt.com、点头像→Log out→确认，
     校验已登录出；失败回退清 cookies（仅脚本启动的配置）；无配置则警告跳过。
  4. 持 `quota.lock`+`state-mutation.lock` 复读 OAuth 存储校验 token 未轮换，
     备份存储后网络吊销 refresh token
     （`POST https://auth.openai.com/oauth/revoke`，JSON
     `{token, token_type_hint, client_id}`，不打印 token），再清空该账号
     `refresh_token`/`id_token` 并原子落盘；卡片与账号记录保留。
  5. 重启 GUI。
- **入口**：TUI 账号行 `z` 静置/取消静置；CLI `pool shelve <selector>` /
  `pool unshelve <selector>`。静置在 TUI 先写配置标记再跑后台 worker，
  失败回滚标记；CLI 前台流式输出，失败回滚。
- **恢复**：TUI 对静置行按 `z` 或 `g`、CLI `pool unshelve` 均走现有
  `--auto --account` 重登录链路（网页自动登录已存密码/TOTP→OAuth 写回）；
  成功后经 `_enable_account` 一并清除 `shelved`、停用标注与 flag。
  手动 `pool enable`/空格启用也会清静置标记（token 仍失效，行显示登录失效，
  按 `g` 重登录）——可接受，文档注明。
- **非目标（v1）**：不做定时自动取消静置/自动重登录；不删卡片与 OAuth 记录
  （那是 `x` 删除）；不跳过额度扫描对该卡的查询（token 已空，查询快速失败）。

## Constraints / Invariants

- 不打印、不记录任何 token/密码；吊销请求体仅含 refresh token 与 client_id。
- GUI 内存防回写：沿用删除/提交流程的停 GUI + 双锁 + 备份 + CAS 复读模式。
- 当前账号禁止静置（与删除账号一致）。
- 恢复链路不新增凭据来源：只用 Moltskin 已存密码/TOTP。

## Acceptance Criteria

- AC-01 `pool shelve <selector>` 对非当前账号：helper 吊销并清空 token、
  Moltskin 网页登录退出、配置 `shelved=true` 落盘，返回成功；对当前账号拒绝。
- AC-02 helper 吊销失败时 OAuth 存储 token 不变、主程序回滚静置标记。
- AC-03 静置账号 `usable()=False`，不进候选；`status`/TUI/详情显示“静置”，
  快照 `snap_state=st_shelved`（含 token 失效行）。
- AC-04 TUI `z` 可静置（后台 worker 流式进度，失败回滚）；对静置行 `z`/`g`
  触发重登录，成功后静置与标记清除、额度行刷新。
- AC-05 `pool unshelve` 成功后清除静置/停用/flag；失败时保持静置。
- AC-06 吊销网络请求为 `POST /oauth/revoke` JSON，不含日志输出的 token；
  存储备份存在且权限 0600。
- AC-07 全部既有测试 + 新增静置测试（主程序与 helper）通过；编译通过；
  安装副本同步哈希一致；README 中英、AGENTS.md 同步更新。
