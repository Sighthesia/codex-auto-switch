# Slot 会话存储膨胀：跨平台通用缓解方案交接文档

- 状态：修订版提案稿（未实现代码改动），待跨平台实施评审
- 日期：2026-12-23
- 目标平台：Linux（ext4 / btrfs / XFS）、macOS（APFS）、Windows（NTFS）
- 仓库：`codex-auto-switch`（单文件 Python 程序 + slot 隔离后端）
- 替代/演进自：`session-storage-relief.md`（原 btrfs 专属提案，2026-12-23 首版）

## 0. 评审修订说明（与当前代码核对后）

以下修正基于对当前代码与磁盘现状的实测，实施时以此为准：

1. **`packages/` 不可整体只读共享**：`codex-home/packages/app-server-daemon/` 根目录
   含可写文件（`install.lock`、`auto-update-version`、`selection-history`），
   且 daemon 会按槽独立自更新——实测新槽已同时持有 0.179.0（489MB）与
   0.180.0（493MB）两版。可共享的只有不可变的 `releases/<version>/` 子目录；
   根目录必须保持每槽本地可写（方案第二层据此修正）。
2. **slot 后端目前是 Linux/bwrap-only**：`_slot_bwrap_argv` 硬依赖 bwrap，
   macOS/Windows 上 slot 隔离实际不可用（默认 `cc-switch` 后端才跨平台）。
   第四节中 macOS/Windows 一栏是「移植 slot 沙箱前」的未来前提，不是现有能力；
   P0/P2/P3 的纯逻辑改进（备份、窗口、按需物化、普通复制回退）与平台无关，
   可先行；P1 的挂载/联接方式随各平台沙箱落地后再定。
3. **全局索引不需要新建存储**：`_slot_syncable_closed_sessions` 已实时扫描
   host + 所有共享槽的 `threads` 表与 rowless rollout 形成并集。建议的
   `slot list --all` 直接复用该扫描（补 title/cwd 字段），不新增索引 DB，
   避免双写一致性问题。
4. **`smart_copy` 的收益范围有限**：迁移热路径（creator 剥离、拼平、头修复）
   都是流式重写，整文件克隆不适用；reflink/clonefile 的实际收益点是
   ① 存量重复文件离线去重、② `packages/releases/` 预置克隆、③ 纯文件备份。
   P2 应按此定位，不要预期改造迁移热路径。
5. **prod 配置未显式设置同步窗口**（`slot_migrate_closed_window_days` 不在
   配置文件中，走 `DEFAULT_CONFIG`），改默认值即生效，无需迁移用户配置。

## 1. 背景与架构决策

此前提案依赖 Linux btrfs 的 `FICLONE`（reflink）和 `overlayfs` / `fuse-overlayfs`，无法直接迁移到 Linux ext4、macOS 或 Windows NTFS。

为了兼顾三大桌面操作系统并避免引入高风险的中央池并发双写与符号链接审计灾难，**本方案确立以下跨平台通用架构原则**：

1. **放弃强依赖特定文件系统特性的核心逻辑**：不将 `reflink`、`overlayfs` 或跨槽符号链接池作为必选前提；所有核心逻辑必须仅靠标准 POSIX/NTFS 文件操作即可正确运行。
2. **解耦运行时与会话数据**：将占比最大、只读倾向强的 `packages/`（app-server 运行时，约占单槽近 1 GB）与高频变化的 `sessions/` 彻底拆开处理。
3. **以「按需显式物化」替代「全量并集预复制」**：默认只同步极小窗口的已关闭会话；历史会话不再随切号全量铺满所有槽位，而是按需拉取单个线程。
4. **底层 CoW 仅作为「opportunistic（尽力而为）」优化**：在支持 CoW 克隆的系统（Linux btrfs/XFS reflink、macOS APFS）上自动加速并省空间，不支持的系统（Linux ext4、Windows NTFS）无缝降级为普通复制，业务语义完全一致。

## 2. 仍须守住的不变量

任何跨平台实现都不得违反以下约束：

- **Codex 本地扫描约束**：Codex 按 `CODEX_HOME/sessions/` 下的文件名扫描 `history_base.thread_id` 谱系；同一 rollout ID 在同一 home 内必须只有一个文件。
- **字节偏移与文件头约束**：`history_base` 的 byte offset + ordinal 截断必须落在行边界；跨会话 fork 的拼平文件头 `payload.id` 必须是目标线程 ID（`session_id` 保留父会话 ID）。
- **元数据隔离**：迁入时剥除 `creator_*`、`account_scoped` 等账户相关键并修正子会话 byte offset。
- **隐私域隔离**：`share_sessions=false` 的会话不得出现在其他槽位或被共享给其他槽位。
- **双写隔离**：host 桌面 App 是独立写入者，禁止与活跃槽位同时写入同一份 rollout 文件。
- **跨平台安全边界**：
   - 避免在 Windows 上默认依赖创建符号链接（需管理员权限或开启开发者模式）。
   - 禁止对 `sessions/` 使用硬链接（追加写会穿透到所有槽位，破坏隔离性）。

## 3. 通用方案核心设计（四层架构）

### 第一层：写入端止血与备份瘦身（所有平台立即生效）

解决“空间随切号无限增长”的源头问题：

1. **同步窗口收窄**：将 `slot_migrate_closed_window_days` 默认值从 `30` 调整为 `3`–`7` 天（或允许用户设为 `0`，仅迁移当前打开的面板会话）。
2. **备份粒度重构**：
   - 将 `slot-migrate-*` 从「每次迁移每个会话一份双库备份」改为「每次切换批次一份双库备份」。
   - 备份前确保目标槽 daemon 已停止或完成 SQLite WAL checkpoint，保证副本一致性。
3. **双阈值滚动清理**：按「保留天数 + 总大小上限」双重触发（先到者触发），同时为迁移备份保留保底数量：
   - `rollout-dedupe-*`：保留 7–14 天，总上限 1–2 GB；且**仅在内容实际发生变化需要替换时**才写入去重备份，先校验同哈希副本是否已存在。
   - `slot-migrate-*`：保留 7–14 天，总上限 1 GB，且至少保留最近 5–10 个切换批次。
   - 一次性修复备份（如 `*-repair`）：确认稳定后使用 `zstd` 归档压缩（JSONL 与 SQLite 文本重复度高，压缩率显著）。

### 第二层：`packages/` 运行时不可变版本共享（立省 ~11 GB）

12 个槽位中仅 `packages/`（同版本 `0.179.0`）就占去约 12 GB，且与会话逻辑完全无关。

- **目录结构**：建立统一的不可变版本仓库：
   - Linux / macOS：`~/.local/share/codex-auto-switch/runtime/<version>/`
   - Windows：`%LOCALAPPDATA%\codex-auto-switch\runtime\<version>\`
- **各平台挂载/引用策略**（按优先级降级，避免直接软链到可变的 host 目录）：
   - **Linux**：在 `bwrap` 中以 `--ro-bind` 只读挂载对应版本目录至槽位 `codex-home/packages/`。
   - **macOS**：优先使用 APFS `clonefile` 复制到各槽（几乎零额外物理占用），或使用只读符号链接。
   - **Windows**：优先使用 NTFS **Directory Junction（目录联接，无需管理员权限或开发者模式）** 指向不可变版本目录；若运行时需写入个别临时文件，则仅将该子目录留在槽位本地。
- **评审修正（实测）**：`packages/app-server-daemon/` 根目录是**可写**的
  （`install.lock`、`auto-update-version`、`selection-history`），且 daemon 按槽
  独立自更新（部分槽已同时存在 0.179.0 与 0.180.0 两版）。因此只能共享不可变的
  `releases/<version>/` 子目录，根目录保持每槽本地可写；`--ro-bind` 应挂到
  `releases/` 而非整个 `packages/`。新版本由任一槽下载后可登记回 runtime 仓库
  供其他槽克隆预置；整个 `packages/` 只读挂载会破坏自更新流程，不可取。
- **升级安全**：新版本写入 `runtime/<new_version>/`，各槽按配置独立切换；当且仅当没有任何槽位引用旧版本时才回收旧目录。

### 第三层：按需显式物化（Lazy Materialization，取代 C1/C2）

不在切号时复制全部历史会话，也不强推高风险的中央软链池，而是实现「元数据索引 + 单会话按需拉取」：

1. **轻量全局索引（只读元数据，KB 级）**：
   - 维护一个本地只读索引（SQLite 或 JSON），记录跨槽位与 host 的可共享会话元数据（`thread_id`、`title`、所属共享域、来源槽位、`mtime`、文件大小、内容哈希）。
   - 不包含正文内容；`share_sessions=false` 的会话**不写入**跨槽共享索引，从根源杜绝泄漏。
   - **评审修正**：该索引可直接由现有 `_slot_syncable_closed_sessions` 的实时并集扫描
     （host + 共享槽 `threads` 表 + rowless rollout）提供，无需新增索引 DB，
     避免双写一致性与陈旧问题；`slot list --all` 补 `title`/`cwd` 字段即可。
2. **显式 CLI / 面板指令**：
   - `slot list --all`：展示所有共享域内可恢复的历史会话及所在源槽位。
   - `slot sync --thread <thread_id>`：仅将目标线程（及其必要 fork 父链）从源槽位物化（剥键、拼平、校验）到当前活跃槽位，立即可在 Codex 内 resume。
   - `slot sync --days <N>` / `--all`：保留显式批量补齐入口，供用户主动触发。
3. **不搞“假列表”**：未物化到当前槽位 `CODEX_HOME` 的历史会话不写入该槽位的 `threads` 表，避免点击 resume 报找不到文件。

### 第四层：跨平台统一复制抽象（`smart_copy`）

在 Python 代码中封装统一的文件复制函数 `smart_copy(src, dst)`，供迁移、物化与备份调用，自动适配不同操作系统与文件系统：

| 运行平台 / 文件系统 | 优先实现 | 行为与降级策略 |
| --- | --- | --- |
| **macOS（APFS）** | `libc.clonefile`（via `ctypes`）或 `cp -c` | 毫秒级零额外空间克隆；任一方后续写入自动 CoW 分叉 |
| **Linux（btrfs / XFS reflink）** | `fcntl.ioctl(FICLONE)` | 零额外空间克隆；跨子卷或 ext4 失败时自动回退 |
| **Linux（ext4 / tmpfs）** | `shutil.copyfile` + 原子 `os.replace` | 普通复制，依赖第一层窗口收窄与第三层按需物化控容量 |
| **Windows（NTFS / ReFS）** | ReFS 尝试 `FSCTL_DUPLICATE_EXTENTS_TO_FILE`；NTFS 回退 `shutil.copyfile` | 标准原子替换，无管理员权限要求 |

**评审修正**：现有迁移热路径（creator 剥离、拼平拼接、头元数据修复）都是
流式重写而非整文件复制，`smart_copy` 的克隆优化在这些路径上不适用、也不应
强行改造；其实际收益点是存量重复文件的离线去重（`slot dedupe` 类维护操作）
与 `packages/releases/` 的预置克隆。P2 的定位应据此收窄。

## 4. 平台差异适配速查表

| 能力 | Linux（ext4 / btrfs） | macOS（APFS） | Windows（NTFS） |
| --- | --- | --- | --- |
| **运行时共享（`packages/`）** | `bwrap --ro-bind` 挂载不可变版本目录 | APFS `clonefile` 或只读软链 | NTFS Directory Junction（免提权） |
| **会话文件复制（`smart_copy`）** | btrfs/XFS 用 `FICLONE`；ext4 普通复制 | APFS 用 `clonefile`（几乎零成本） | 普通复制（ReFS 可尝试块克隆） |
| **隔离沙箱机制** | `bwrap` 隔离 `HOME` 与遮蔽兄弟槽位 | 独立目录 + `CODEX_HOME` 环境变量（可选 `sandbox-exec`） | 独立目录 + `CODEX_HOME` 环境变量 + 文件权限 ACL |
| **目录路径规范** | `~/.local/share/codex-auto-switch/` | `~/Library/Application Support/codex-auto-switch/` | `%LOCALAPPDATA%\codex-auto-switch\` |
| **锁机制（防并发双写）** | `fcntl.flock`（POSIX） | `fcntl.flock`（POSIX） | `msvcrt.locking`（或跨平台文件锁封装） |

> 注：当前 slot 后端硬依赖 Linux `bwrap`（`_slot_bwrap_argv`），
> macOS/Windows 两列为移植前提而非现有能力；跨平台默认路径仍是
> `cc-switch` 后端。表内运行时共享一行应按第 0 节修正理解：
> 只共享 `releases/<version>/`，根目录锁/选择文件留槽本地。

## 5. 建议推进顺序

1. **P0（纯配置与清理，全平台立即可用）**：
   - 落地第一层：清理超期备份，实现「按天 + 按总大小 + 保底批次」双阈值滚动清理；
   - 将 `slot-migrate` 改为按切换批次双库备份；
   - 默认同步窗口 `slot_migrate_closed_window_days` 降至 `7`（或 `3`）。
2. **P1（最大空间收益，低风险）**：
   - 实测确认 `codex-home/packages/` 是否包含运行时可写临时文件；
   - 落地第二层不可变 `runtime/<version>/` 目录，并在 Linux / macOS / Windows 分别接通 `--ro-bind` / `clonefile` / Junction 引用。
   - **评审修正**：可写文件已实测存在（见第 0 节第 1 条）；改为仅共享
     `releases/<version>/`，`app-server-daemon/` 根目录留槽本地可写，并处理
     自更新下载落点（新版先落槽本地，再登记回 runtime 仓库）。
3. **P2（跨平台复制层抽象）**：
   - 实现 `smart_copy(src, dst)`（含同目录临时文件 → `fsync` → 原子 `os.replace`）并替换现有迁移与备份中的裸复制调用。
   - **评审修正**：迁移热路径为流式重写，不在此列；`smart_copy` 主要用于
     存量去重转换与 `releases/` 预置克隆（见第 0 节第 4 条）。
4. **P3（彻底消除随切号膨胀）**：
   - 落地第三层「轻量只读元数据索引 + `slot sync --thread <id>` 按需显式物化」；
   - 仅当某个平台同时满足「明确需要全量原生列表可见 + 愿意承担单点备份与 `resolve()` 审计成本」时，再单独作为可选插件评估软链池，**不进入默认通用路径**。
   - **评审修正**：索引层无需新建存储，复用现有实时并集扫描
     （`_slot_syncable_closed_sessions`）；`slot sync --days` 的内部参数
     已存在，只差 CLI 暴露；`--thread` 为新增单个入口。

## 6. 验证计划与验收标准

1. **跨平台路径与权限验证**：
   - 确认所有路径拼接均通过 `pathlib.Path` 完成，无硬编码 `/` 或 POSIX 专属目录。
   - 在 Windows **非管理员且未开启开发者模式**的普通账户下，验证 `packages/` 的 Directory Junction 创建、读取与删除正常。
2. **`packages/` 只读共享验证**：
   - 在目标槽位启动 app-server 完成一次完整会话请求与查额，确认运行时无报错、不向共享 `runtime/<version>/` 目录写入任何修改。
   - 模拟切换一个新版本目录，确认旧槽位不受影响。
   - **评审修正**：验收对象应改为「`releases/` 只读共享 + 根目录本地可写」：
     重点验证自更新流程（新版下载落点、锁文件、`selection-history`）与旧版
     槽位的选择逻辑不被只读挂载破坏。
3. **按需物化与隔离验证**：
   - 构造包含 fork 链与跨会话 fork 的测试线程，测试 `slot sync --thread <child_id>` 能自动补齐必要父链、正确剥除 `creator_*` 键并修正 byte offset。
   - 标记 `share_sessions=false` 的会话不得出现在 `slot list --all` 输出中，也不得被其他槽位拉取。
4. **`smart_copy` 回退与原子性验证**：
   - 在支持 CoW 的盘（btrfs / APFS）上验证克隆后追加写入不会影响源槽位文件内容与哈希。
   - 在不支持 CoW 的盘（ext4 / NTFS）上验证自动回退普通复制且无残留临时文件。
5. **回归测试**：
   - 运行既有 `tests/test_slot_isolation.py` 及 manual-interrupt / degrade-carry / lineage-dedupe 套件全绿；新增 `smart_copy` 与备份滚动清理单元测试。
