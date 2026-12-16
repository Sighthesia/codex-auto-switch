# TUI：新增进度/占位卡/滚动/删除账号

硬约束：
- 删除只删 CC Switch OAuth 登录记录 + 绑定的官方卡片；邮箱同名 Moltskin 配置保留。
- 删除当前正在使用的账号必须拒绝（先切换）。
- 写 OAuth 存储/CC DB 前：停 GUI、持 quota.lock + state-mutation.lock、备份、原子写（复用 relogin 助手既有模式）。
- 新增/重登录/删除子进程输出流式回传 TUI，最后一条日志行即进度。
- 占位卡只在新增运行期间存在；占位行不可切换/启停/刷新/删除。
- 结尾逐项核验后提交推送，并同步安装副本、重启 watch 服务（AGENTS 约定）。

AC：
- [x] AC-01 --add 运行时 TUI 消息行显示最新日志阶段，完成后显示原有完成/失败摘要且列表自动刷新出新卡。（假助手 pty 端到端验证；`--once --dry-run` 因 watch 单例锁返回 another instance running，非本改动回归）
- [x] AC-02 新增期间账号区末尾有一张 3 行占位卡（邮箱+阶段+耗时），结束后消失。（pty 验证 testfake@example.com 占位与阶段）
- [x] AC-03 PgUp/PgDn/Home/End 与鼠标滚轮可翻页移动选择；超出视高时右侧有滚动条指示。（pty 验证 PgUp/PgDn 与滚动条字符；滚轮代码同路径）
- [x] AC-04 账号行按 x → 确认行（y/n）→ 运行 `--delete`；当前账号被拒绝并给提示；非 gmail 等其它行不受影响。（pty 验证确认与取消；当前账号拒绝在 fixture 与 TUI 代码双重守卫）
- [x] AC-05 `relogin-moltskin.py --delete <邮箱>` 在临时 fixture 上验证：OAuth 记录与绑定卡片消失、其它账号完好、备份生成；不碰真实数据。
- [x] AC-06 py_compile 两文件通过；TUI 在 pty 里启动/翻页/删除确认取消/退出不崩溃。
