# 全局单份会话库（Global Shared Session Store）

## 目标
让所有参与会话共享的账号槽位物理上只存一份对话 rollout 文件，跨号切换/恢复只做
本地 SQLite 索引登记，不再按槽位复制或改写 rollout；跨号恢复任意分叉会话都能看到
完整历史轮次。

## 已验证事实（零 token 实测，Codex 0.180）
1. `codex app-server` 的 `thread/resume` 通过本地 `state_5.sqlite` 的
   `WHERE id = ?` 定位 `rollout_path`；SQL 列表查询不按 `creator_account_id` 过滤。
2. 普通主会话文件原封不动放入共享目录，`sessions` 软链到该共享目录的两个独立
   `CODEX_HOME`（不同槽位）均可 `thread/resume` 载入完整 turns。
3. 带 `creator_account_id` 文件头的会话，文件不改、DB 行 `creator_*` 置空亦可跨号恢复。
4. 分叉链尾段文件若不展平直接 resume，分页 `turns=0`（只见当前段）；自包含规范
   rollout（无 `history_base`、head `payload.id == thread_id`）可完整载入全部轮次
   （实测 85 turns / 9678 items）。
5. bwrap 沙箱会屏蔽其它 `slot-XX` 目录与宿主 `~/.codex/sessions`，但不屏蔽
   `_slots_root()/shared/`；槽位 `codex-home/sessions` 软链到 `shared/sessions`
   在沙箱内外路径一致且可读写。

## 硬约束
- HC-1 物理单份：参与全局库的槽位 `codex-home/sessions` 与 `archived_sessions`
  必须是指向 `_slots_root()/shared/{sessions,archived_sessions}` 的目录软链；
  `slot_init` 对默认共享新槽位直接建立软链。
- HC-2 私密槽位与宿主隔离：`share_sessions=False`（含 `--no-share-sessions`）或
  `slot_global_session_store=false` 的槽位保持独立真实目录；宿主 `~/.codex`
  永远不软链进共享库（宿主 resume 仍走原逻辑）。
- HC-3 规范文件自包含且全局唯一构建：跨槽位登记会话时，确保共享库中存在一份
  规范 rollout（无 `history_base`、head `payload.id == thread_id`、head 无
  `SLOT_CREATOR_KEYS`）。分叉链展平、去 `creator_*` 只在临时 staging 目录中做，
  校验后原子发布到共享目录；已规范的共享内文件直接复用（零拷贝零改写）。
  展平/发布全程持有共享文件锁防并发竞争。
- HC-4 禁止按槽位破坏共享文件：当槽位 `sessions` 是指向共享库的软链时，旧的
  `_slot_quarantine_duplicate_rollouts`、`_slot_flatten_fork_rollout` 对该 home
  必须为 no-op；`_slot_strip_creator_rollout` 在 src 与 dst 解析为同一文件时不得
  打开 dst 覆写；`slot dedupe` 跳过软链形态的 `sessions` 目录。
- HC-5 各槽位 DB 行指向自身视角路径：写入某槽位 `state_5.sqlite` 的
  `rollout_path` 为 `<该槽位 codex-home>/<sub>/<rel_canon>`（经软链解析到共享
  文件），DB 列 `creator_*` 置空；路径变更时重置该 home 的
  `thread_history_1.sqlite` 投影，保证首次 resume 重建完整分页历史。
- HC-6 跨槽位投影收敛：规范文件被更新或新建时，其它全局库槽位中已有该 thread
  行的一并指向规范路径（或重置投影），避免旧分叉尾段导致 `turns=0`。
- HC-7 索引批量备份去重：一次切换批次（同一 `backup_dir`）内 SQLite 备份每库最多
  一次，避免全局共享后纯 DB 登记产生大量重复 DB 备份。
- HC-8 存量迁移安全可逆：提供 `slot global-sessions [--apply] [--slot ID]`，默认
  dry-run 只出计划；`--apply` 时先停正在运行的槽位 daemon，迁移文件用同盘原子
  rename 移入共享库（冲突且内容不同者移入共享区外的冲突备份目录，绝不覆盖丢失），
  完成后替换为软链并刷新索引，最后恢复先前运行中的槽位 daemon。

## 验收标准（AC）
- [x] AC-1 `slot_init` 新建默认共享槽位的 `sessions`/`archived_sessions` 为指向共享
  目录的软链；`share_sessions=False` 与配置关闭时为普通目录。
- [x] AC-2 槽位 A 创建/写入普通会话后，`slot_migrate_session(A, B, tid)` 不复制
  rollout 文件（共享库该会话只有一个物理 inode），B 的 DB 行存在、指向 B 视角
  软链路径、 creator_* 为空，且 `slot_migrate_session` 返回 `ok=True`。
- [x] AC-3 对带 `history_base` 的分叉链会话做跨号迁移，共享库生成的规范文件自包含
  （head 无 `history_base`、无 creator 键、id 正确），重复迁移幂等复用同一规范
  文件，不会按槽位累积副本，也不会把共享文件移走。
- [x] AC-4 `_slot_quarantine_duplicate_rollouts` / `_slot_flatten_fork_rollout` 对
  共享软链 home 不移动、不改写共享文件；`smart_copy`/strip 同源路径不截断源文件。
- [x] AC-5 `slot global-sessions --apply` 把两个含分叉与同名重复文件的旧式独立槽位
  合并进共享库：转换后两者 `sessions` 为软链，原所有非冲突 rollout 可在共享库
  找到，冲突文件在冲突备份目录保留，DB 行指向可解析的规范文件，先前运行的 daemon
  状态被正确恢复（mock）。
- [x] AC-6 宿主目标 `slot_migrate_session(A, "host", tid)` 仍走原有独立拷贝路径，
  不受全局库影响。
