# `codex-auto-switch` 会话存储膨胀缓解：实施指南

- **状态**：可直接施工的实施指南（基于评审修正版 `session-storage-relief_2.md`）
- **日期**：2026-12-23
- **仓库**：`codex-auto-switch`（单文件 Python + slot 隔离后端）
- **实施原则**：**最小改动、按阶段独立合入、每阶段可单独回滚**。不引入新索引 DB，不改造流式重写迁移热路径，不提前做 macOS/Windows 沙箱移植。

## 0. 评审核对结论（2026-12-23，实施前）

对照当前代码逐项核实后的补充，实施时以此为准：

1. **P0 批次备份的切入点**：备份目录在 `slot_migrate_session` 内按调用创建
   （`_slot_backup_dir("slot-migrate")` + 双库备份）。批次化需给该函数加可选的
   共享 `backup_dir` 参数，由 `slot_activate` / `slot sync` 批次循环只创建一次、
   逐会话复用（ledger 追加同文件即可）；消毒备份（`rollout-dedupe-*`）的
   「同哈希已存在则不写」可先由保留期滚动清理兜底，不必首版就做哈希查重。
2. **P0 滚动清理的调用点**：新增 `_prune_backups(cfg)`，在 `slot_activate`
   成功切槽后与 `slot sync` 收尾时调用；清理范围严格限定
   `slot-migrate-*` / `rollout-dedupe-*` 两个前缀，`*​-repair` 一次性备份不自动删。
3. **P2 预置的挂载点**：方式 A 的克隆预置应挂在 daemon 启动前（`slot_start`
   的 host 侧预备步骤）与新槽创建（`slot_init`）两处；登记回仓库放在
   `slot sync` 维护轮与启动预备步骤中顺带做（发现槽内 `releases/<ver>` 不在
   仓库时用 `smart_copy` 登记）。初始种子可直接取自 host
   `~/.codex/packages/app-server-daemon/releases/`（已实测与槽内同版二进制一致）。
4. **P3 索引层已有现成实现**：`_slot_syncable_closed_sessions` 的实时并集扫描
   已覆盖 host + 共享槽 + rowless rollout；`slot list --all` 只需补
   title/cwd/来源槽字段（`_slot_thread_rows` 当前只取四元组，需扩展查询列）。
   `slot sync --days` 的内部参数 `window_days` 已存在，仅差 CLI 暴露。
   `--thread` 需新增：按 id 在允许的源中定位、拒绝仅存在于不共享源的会话、
   子会话自动带上根父会话一起物化。
5. **P1 去重的哈希分组成本**：存量 rollout 动辄上百 MB，逐文件全量哈希在
   12 个槽上是数十 GB 的读盘；先按文件大小分组、只对同大小候选算哈希，
   并把 `packages/releases/` 的同版二进制作为首批主要受益对象。
6. **prod 配置现状**：`slot_migrate_closed_window_days` 未在正式配置中显式设置，
   改 `DEFAULT_CONFIG` 默认值（30→7）即刻生效，无需迁移用户配置。

## 1. 阶段划分与推荐执行顺序

根据“风险最低、见效最快、依赖最清晰”的原则，将工作拆为 **4 个可独立合入的阶段**：

1. **P0（纯配置与清理）**：收窄同步窗口 + 备份改为按批次 + 双阈值滚动清理。**立刻止血，全平台通用。**
2. **P1（最小工具函数）**：实现 `smart_copy(src, dst)` + 离线去重维护命令（`slot dedupe`）。**零侵入迁移热路径，为 P2 预置克隆铺路。**
3. **P2（最大空间收益）**：共享 `packages/app-server-daemon/releases/<version>/`（根目录留槽本地可写）。**先在 Linux `bwrap` 跑通，按需留出跨平台接口。**
4. **P3（彻底消除随切号膨胀）**：复用 `_slot_syncable_closed_sessions` 暴露 `slot list --all`、`slot sync --days <N>` 与 `slot sync --thread <id>`。

> **为什么把 `smart_copy`（原 P2）提到 `releases/` 共享（原 P1）之前？** 因为 `releases/<version>/` 登记回仓库、预置到新槽位时都会用到 `smart_copy`，先落地这个约 50 行的小工具函数，能让后续 P2 逻辑更干净。

## 2. 分阶段施工清单

### 阶段 P0：写入端止血与备份瘦身（预计改动最小、收益最稳）

1. **调整默认同步窗口**：
   - 修改 `DEFAULT_CONFIG["slot_migrate_closed_window_days"]`：`30` → **`7`**（文档中注明设为 `0` 可仅迁移当前打开的面板会话）。
   - 因生产配置未显式覆盖该键，改默认值即生效。
2. **重构 `slot-migrate-*` 备份粒度**：
   - 原行为：每次迁移**每个会话**生成一份双库备份（已积压 860 个目录）。
   - 新行为：每次切换批次（或单次 `slot sync` 调用）只生成一份双库备份；备份前确保目标槽 daemon 已停止，或显式执行 SQLite WAL checkpoint，保证副本一致。
   - 对 `rollout-dedupe-*`：仅当目标文件**内容哈希确实发生变化**且需替换时才写入去重备份，写前检查同哈希备份是否已存在。
3. **实现双阈值滚动清理函数 `prune_backups()`**：
   - 按「**保留天数 + 总大小上限**」双重触发（先到者触发），在切槽结束或显式维护命令时调用：
      - `rollout-dedupe-*`：保留 `14` 天，总上限 `2 GB`。
      - `slot-migrate-*`：保留 `14` 天，总上限 `1 GB`，**保底至少保留最近 `5` 个切换批次**（防止高频切号清空最新回滚点）。
   - 一次性修复备份（如 `music-repair`、`lineage-repair`）：不纳入自动删除，建议文档提示用户确认稳定后手动 `zstd` 归档。
4. **验收标准**：
   - 执行清理后备份目录体积显著下降，且至少保留最近 5 个切换批次。
   - 连续同步 10 个会话时，`slot-migrate-*` 仅新增 **1 个**批次目录。

### 阶段 P1：`smart_copy` 与离线去重维护命令

1. **定位严格收窄**：
   - **不改造**迁移热路径（creator 剥离、拼平、头元数据修复本就是流式重写）。
   - 仅服务于：存量重复文件离线去重、纯文件备份、`releases/<version>/` 仓库预置克隆。
2. **实现 `smart_copy(src: Path, dst: Path)`**：
   - 流程：同目录创建临时文件 → 按平台尽力 CoW 克隆（失败无缝回退）→ `fsync` → 原子 `os.replace`。
   - 平台策略：
      - Linux（btrfs / XFS reflink）：`fcntl.ioctl(FICLONE)`；失败（跨子卷、ext4）回退 `shutil.copyfile`。
      - macOS（APFS）：`ctypes` 调用 `libc.clonefile`（或 `cp -c`）；失败回退 `shutil.copyfile`。
      - Windows（NTFS）：直接 `shutil.copyfile`（ReFS 块克隆可留作后续可选优化，不作为阻塞项）。
   - 异常兜底：任何失败必须清理临时文件，不得留下半成品。
3. **新增维护命令 `slot dedupe [--dry-run]`**：
   - **仅对非活跃槽位**运行（或要求先停目标槽 daemon）。
   - 扫描 `sessions/` 与 `packages/app-server-daemon/releases/`，按「文件大小 → 内容哈希」找出完全相同的重复文件，通过 `smart_copy` 原地替换以共享盘区段。
   - `--dry-run` 模式仅打印预计释放字节数与命中文件数，不执行任何写入。
4. **验收标准**：
   - btrfs 上执行 `slot dedupe --dry-run` 输出可信；实际执行后用 `btrfs filesystem du` 确认独占空间下降。
   - 任取一个去重后的大 rollout 在目标槽追加写入，验证源槽文件大小与哈希不变。
   - 单元测试覆盖：CoW 不可用时自动回退普通复制、异常时临时文件已清理。

### 阶段 P2：`packages/app-server-daemon/releases/<version>/` 共享

1. **严格守住实测边界**：
   - **共享范围**：仅共享不可变的 `releases/<version>/` 子目录。
   - **每槽本地保留**：`app-server-daemon/` 根目录及其中的 `install.lock`、`auto-update-version`、`selection-history` 必须保持每槽本地可写。
2. **中央不可变版本仓库路径**：
   - Linux / macOS：`~/.local/share/codex-auto-switch/runtime/releases/<version>/`
   - Windows：`%LOCALAPPDATA%\codex-auto-switch\runtime\releases\<version>\`
3. **Linux（当前 `bwrap` 后端）挂载与自更新策略**：
   - **不要将整个 `packages/` 或整个 `releases/` 长期 `--ro-bind` 死**——否则新版本无法在槽内自更新落盘。
   - 推荐做法（二选一）：
      - **方式 A（最稳妥、无自更新冲突，推荐优先）**：每个槽的 `releases/<version>/` 仍为真实目录，但用 P1 的 `smart_copy` 从中央仓库克隆预置（在 btrfs/APFS 上几乎零额外物理占用），并在 `slot-migrate`/维护周期把任一槽新下载的 `<new_version>` 登记回中央仓库供其他槽克隆。
      - **方式 B（严格只读挂载）**：仅对**已存在且不在当前下载中**的特定 `<version>` 子目录做 `--ro-bind`，同时确保 `releases/` 父目录本身可写以便 daemon 创建新版本目录。
4. **回收策略**：
   - 仅当没有任何槽位（含 host）的 `selection-history` 或现有 `releases/` 引用某个旧版本时，才允许清理中央仓库中的该版本目录。
5. **验收标准**：
   - 在目标槽完成一次完整会话请求、查额与 daemon 启动，确认 `install.lock`、`auto-update-version`、`selection-history` 正常更新无权限报错。
   - 模拟两个槽位分别运行 `0.179.0` 与 `0.180.0`，验证互不干扰。

### 阶段 P3：复用现有扫描实现按需显式物化

1. **不新增索引数据库**：
   - 直接复用 `_slot_syncable_closed_sessions` 的实时并集扫描，为返回结构补齐 `title`、`cwd`、来源槽位标识等展示字段。
   - 确保 `share_sessions=false` 的会话继续在扫描阶段被过滤，绝不出现在跨槽列表或被其他槽拉取。
2. **暴露 3 个 CLI 子命令**：
   - `slot list --all`：展示所有共享域内可恢复的历史会话（含来源槽位、标题、工作目录、更新时间）。
   - `slot sync --days <N>`：将已有内部参数暴露到 CLI，供用户按需批量补齐。
   - `slot sync --thread <thread_id>`：仅物化指定线程及其必要的 `history_base` fork 父链到当前活跃槽位（完整走既有剥键、拼平、偏移修正逻辑）。
3. **坚持“不搞假列表”**：
   - 未物化到目标槽位 `CODEX_HOME` 的历史会话**不写入**该槽位 `threads` 表。
4. **验收标准**：
   - 构造包含 fork 链与跨会话 fork 的测试线程，执行 `slot sync --thread <child_id>` 后能在目标槽正常 resume，且无 `cutoff byte offset` 报错。
   - `share_sessions=false` 的会话在 `slot list --all` 中不可见，且强制 `--thread` 拉取时必须报错拒绝。

## 3. 实施期间红线与回滚预案

- **操作红线**：
   1. 绝不对 `sessions/` 使用硬链接（追加写会穿透隔离边界）。
   2. Windows 路径下绝不默认依赖符号链接（若未来移植，优先 Junction 或普通复制）。
   3. 离线去重（`slot dedupe`）绝不能在目标槽 daemon 运行期间执行。
4. **分阶段回滚**：
   - **P0**：将 `slot_migrate_closed_window_days` 改回 `30`；已清理的超期备份不可逆，但正在使用的槽位数据不受影响。
   - **P1**：`smart_copy` 与 `slot dedupe` 不改变逻辑文件内容，若出现异常直接停用维护命令即可。
   - **P2**：方式 A 下各槽 `releases/<version>/` 本就是独立目录，直接停止同步新版本即可回滚；方式 B 下移除 `bwrap` 的 `--ro-bind` 参数即可恢复本地写入。
   - **P3**：仅新增 CLI 子命令，不影响既有自动切号流程。

## 4. 回归测试 checklist

合入每个阶段后，均需确认以下测试通过：

- 既有套件：`tests/test_slot_isolation.py`、manual-interrupt、degrade-carry、lineage-dedupe。
- 新增单元测试：
   - 双阈值滚动清理（天数触发、容量触发、保底批次保留）。
   - `smart_copy`（CoW 克隆隔离、回退普通复制、临时文件清理）。
   - `slot sync --thread`（fork 父链补齐、`creator_*` 剥离、`share_sessions=false` 拒绝拉取）。
