# 账号归档与真删除（Account archive / purge）

## 目标与已定取舍

用户反馈「有些账号也废了」，希望把 TUI 的 `x` 从**真删除**改为**归档**（软删除），
以便统计账号历史；真删除另给显式入口。用户已拍板：

- D1 归档账号在 TUI **完全隐藏**（不在账号列表显示），统计走 CLI。
- D2 归档**仅标记、保留 token**：不动 auth.json、不动 Moltskin、不退出登录。
- D3 真删除走 CLI `pool purge <账号>`，输入完整邮箱二次确认，自动备份后再删。

已知现状：当前 `account_backend=slot`，TUI `x` 走 helper `--delete`（只操作
CC Switch OAuth store），slot 账号不在其中 → 报「找不到账号」，既删不掉也无统计。
本改动必须让归档在 slot / cc-switch 两种后端都可用。

## 硬约束

- H1 归档是**可逆**的：提供 `pool unarchive <账号>` 恢复；恢复后重新进入候选与列表。
- H2 归档账号**绝不参与候选选择**：`usable()` 与 `rebuild_quota_view` 的候选集排除之；
  已是 current 的账号不允许归档（与现有 `delete_current`/`shelve_current` 一致）。
- H3 归档账号**保留一切数据**：slot 目录、`auth.json`、CC Switch OAuth 条目、官方卡片、
  Moltskin 配置、额度快照行都不动；只在账号元数据上加归档标记。
- H4 真删除**只由 CLI `pool purge` 触发**，必须：输入完整邮箱确认；备份 `slots.json`
  与整个 `slot-XX/` 目录（或 cc-switch 的 OAuth store / DB）后再删；删除后校验账号表
  不再含该账号。当前账号禁止 purge。
- H5 统计可见：CLI `pool` 列表（含 `--json` 若已有）能显示归档账号数量与归档时间标记；
  新增 `pool archived` 子命令列出归档账号（邮箱、slot、归档时间、原因）。
- H6 兼容：默认配置不含新字段，旧账号视为未归档；cc-switch 后端与 slot 后端行为一致。
- H7 全部改动保持 stdlib-only，不改 helper 的现有 `--delete` 语义（它仍是 CC Switch
  后端的真删除底层）；slot 后端的真删除在主脚本完成。
- H8 TUI 按键提示与中英文案同步：`x` 从「删除」改为「归档」；确认弹窗改为归档语义。

## 数据落点

- **slot 后端**：`~/codex-slots/slot-XX/slot.json` 增加
  `archived: true` / `archived_at: <epoch>` / `archive_reason: <str>`。
  通过 `_slot_update_meta(sid, patch)`（`_slot_lock` + 原子写）落盘。
- **cc-switch 后端**：`config.json` 的 `accounts[<selector>]` 增加同名字段，
  通过 `save_account_cfg(pid, patch)` 落盘（`_patch_account_config` 已支持任意键）。
- `account_cfg_for()` 在 slot 后端已经把 slot.json 的 enabled/disabled 读进 entry，
  需同样转发 `archived` / `archived_at` / `archive_reason`；
  `save_account_cfg()` 需把这三个键转发到 `slot.json`（与 enabled 的处理一致）。

## 实现范围

1. `codex-auto-switch`（主脚本）
   - 配置/元数据：`account_cfg_for` 读归档标记；`save_account_cfg` 写 slot 元数据；
     新增 `is_archived(q, cfg)` 帮助函数。
   - 候选：`usable()` 排除归档；TUI `build_rows` 的 accounts 列表过滤归档行（D1）；
     CLI `pool` 列表（默认）也过滤归档，但 `pool archived` 列出它们（H5）。
   - TUI `x`：文案从删除改归档；确认后只 `save_account_cfg(pid, {archived...})`，
     不再起 `_delete_account_worker`；提示语改为归档完成。
   - CLI：`pool archive <账号>`、`pool unarchive <账号>`、`pool archived`、
     `pool purge <账号>`。archive/unarchive 纯标记；purge 做备份 + 二次确认 + 删除。
   - 中英文案：confirm_delete → confirm_archive 等，keys_account 提示 x=归档。
2. `tools/relogin-moltskin.py`：不改（H7）。
3. 测试：新增 `tests/test_account_archive.py`，覆盖两种后端的标记/取消、候选排除、
   TUI 行过滤、purge 备份与二次确认；全套回归。

## 验收点

- **AC-01** slot 后端 `x` 归档不再报「找不到账号」，`slot.json` 出现归档标记，
  `auth.json` 与 slot 目录原样保留。
- **AC-02** 归档账号在 TUI 账号列表与默认 `pool` 列表均不可见；`usable()` 返回 False，
  不会成为候选；`pool archived` 能看到它。
- **AC-03** `pool unarchive <账号>` 清除标记，账号重新出现在 TUI/pool 并可成为候选。
- **AC-04** `pool purge <账号>` 不带确认或确认串不匹配时拒绝删除；确认后先备份
  `slots.json` 与 `slot-XX/` 再从账号表移除；当前账号拒绝 purge。
- **AC-05** cc-switch 后端归档/取消归档写入 config.json 的 accounts 条目，行为与 slot 一致。
- **AC-06** 现有测试全部通过；新增测试覆盖上述 AC。
