# scorpiofs 长期功能规划

## 文档职责与维护协议

本文是 ScorpioFS 不绑定具体发布日期的长期功能与安全可靠性路线图，定义 ScorpioFS 在 GitMono 五服务体系（Mega2 + Libra + ScorpioFS + MegaUI + Orion2）中的能力边界、固定架构决策、完成判据、跨服务契约与竞品演进要求。具体实现、接口 pin、迁移、测试、发布与回滚均拆入后续日期计划 `docs/plan/plan-YYYYMMDD[-<words>].md`（遵循 [`plan-template.md`](plan-template.md) 规范）。

**首次建立：2026-12-09**（依据全栈竞品审计中确立的长期路线图架构，承接 `GM-FS-01`、`GM-FS-02` 及既有打包计划 [`plan-20260831.md`](plan-20260831.md)）。编号一经引用不得重排；废弃能力保留编号并标记为「已替代」或「不采纳」。

状态定义：

| 状态 | 含义 |
|---|---|
| 候选 | 方向明确，但完整范围、兼容窗口或接口约束仍待日期计划前收口。 |
| 已验证 | 当前源码、配置与测试/审计均已实证存在对应能力缺口或安全暴露。 |
| 已排期 | 已有明确日期计划和任务卡承接，尚未完成全部验收。 |
| 实施中 | 已有部分提交或前置能力落地，但完整判据与安全边界门禁尚未全部通过。 |
| 已实现 | 代码、单元测试/集成/故障注入测试、运维文档与发布检查共同证明完成判据。 |
| 已替代 | 原规划目标由更合适的机制或兄弟服务承接。 |
| 不采纳 | 经架构或合规边界确认不进入 ScorpioFS。 |

> **核验铁律：** 只有当前 checkout 的源码、自动化测试与运行证据共同成立，才可标为「已实现」。跨仓竞品分析只用于提取问题定义、失败模式、契约不变量与测试形状；对于 `GPL-2.0`（`facebook/sapling`）、`BSL-1.1`（`treeverse/lakeFS`）等受限/强传染许可项目，严禁复制源码。

---

## 固定架构决策与五服务角色边界

1. **V3 固定快照工作区模型：** ScorpioFS 通过 `scorpio serve`（HTTP 控制面 `/v3/workspaces/*`）与 `rfuse3` 用户态 FUSE 叠加层，为本地构建/开发工作区提供「只读 MST/2 固定快照下层 + 私有可写上层 + 本地 CAS 缓存」视图；不退回旧版原地刷新或可变 lower tree 模式（见 `src/workspace/http.rs:39-56`）。
2. **与 `Mega2` 的消费边界：** ScorpioFS **只**通过 `Mst2Client` 消费 `Mega2` `[mst2]` 接口（`/api/v2/snapshots` 与 `X-Mega-Snapshot-Lease`），坚持内容摘要 fail-closed 校验；ScorpioFS **不**拥有 Git 对象托管、Cedar RBAC 判定或仓库级权限真相。
3. **与 `Orion2` 的协作边界：** ScorpioFS 可作为 `orion-worker`（`../orion2/`）的远程大仓工作区后端，提供创建、水合、延迟证明、释放与销毁原语；**不**承担构建队列、VM 编排或 CI 调度控制面。
4. **与 `Libra` 的分工边界（严禁合并重构）：** ScorpioFS 服务于「远程 MST/2 只读大仓按需叠加挂载」；`../libra/` 守护本地 VCS 工作树（且 `libra` Wave AE `BAT-03` 已实证其内部 `worktree-fuse` 作构建缓存为 `NO-GO`）。两者无进程内共享协议、互不替代。
5. **与 `MegaUI` 的边界：** `MegaUI` 不直接管理 ScorpioFS；工作区状态与构建可观测性统一经过 `Orion2` / `Mega2`。

### 来源与跨服务基线

| 来源 / 兄弟服务 | 主要职责或参照内容 | 参照路径（只读引用） |
|---|---|---|
| 当前仓架构与 CLI/FUSE 实现 | V3 workspace daemon、`Mst2Client`、`secure_fs`、`cache_retention`、`server/mod.rs` | `README.md`、`Cargo.toml`、`src/**` |
| 发行版打包日期计划 | Arch Linux / Omarchy `-bin` PKGBUILD、`sysusers.d`、systemd unit | [`plan-20260831.md`](plan-20260831.md)、[`plan-template.md`](plan-template.md) |
| Mega2 | `[mst2]` 快照与 lease API（`/api/v2/snapshots`） | `../mega2/docs/plan/plan-long.md` |
| Orion2 | `orion-worker` 对 `scorpiofs` 后端的挂接与双后端重启恢复语义 | `../orion2/docs/plan/plan-long.md` |
| Libra | 本地 VCS 与 worktree（明确不替代 ScorpioFS） | `../libra/docs/development/plan/plan-long.md` |
| MegaUI | 控制台产品面（不直连 ScorpioFS） | `../megaui/docs/plan/plan-long.md` |

---

## 当前能力快照（2026-12-09）

核对基线：`scorpiofs` `main` @ `c0d63895bd4c29fb0d579a3ece11a0786e2a23bc`（crate 版本 `0.4.1`；`plan-long.md` 由 `c0d6389` 建立）。

- **近期已落地演进（自 `790f2362` 起 `+11` 提交）：**
  - V3 工作区接纳阶段延迟根树校验（deferred lazy root proof，`e1c59a8`）。
  - Destroy 时等待被中止的 hydration 事务锁释放，避免竞态销毁失败（`326e48b`）。
  - `Mst2Client` 已禁用 HTTP 自动重定向（`Policy::none()`，防止重定向泄漏 token/lease，见 `src/snapshot/client.rs:90-93`），已实现叶子节点 `O_NOFOLLOW` 工具及目录卸载清理辅助函数 `prepare_current_regular`（`src/snapshot/secure_fs.rs:21-120, 179-260`）。
- **经 2026-12-09 全栈竞品审计确认的核心缺口：**
  1. `src/main.rs:15-17` CLI 默认 `--http-addr` 仍为 `0.0.0.0:2725`，而 `src/workspace/http.rs:41-56` 控制面完全无认证（任何人可达端口即可创删带 `discard_dirty` 的工作区）。
  2. `src/snapshot/client.rs:80-107`（`Mst2Client`）携带 Bearer Token 或 `X-Mega-Snapshot-Lease` 时缺乏「仅允许 `https://` 或显式环回 `http://`」硬校验。
  3. `src/snapshot/secure_fs.rs:21-120` 常规打开/创建/截断辅助（`open_regular` 等）仅对叶子路径设 `O_NOFOLLOW`，尚未统一采用同文件 `prepare_current_regular`（`179-234` 行）已实现的逐级父目录 `O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC` 锚定遍历。
  4. `src/server/mod.rs:92-116` Linux `allow_other(true)` FUSE 挂载未显式声明 `nodev`/`nosuid` 且缺少 `/dev/fuse` 等句柄的 `FD_CLOEXEC` 验证；挂载异常断开后缺少有界指数退避自愈与断路上限。
  5. `src/snapshot/cache_retention.rs` 仅按配额/容量条目数回收，缺少宿主机剩余磁盘绝对空间下限与滞回控制；`src/snapshot/fuse.rs:168-237` 等路径还存在缓存命名空间隔离、停机有界 flush 与 ABA/损坏元数据边界增强空间。

**2026-12-21 全栈竞品审计增补判据（每编号 ≤2）：** `FS-01` 挂载恢复/重连采用有界异步指数退避，连续失败达上限进入显式不可用终态并清理/卸载，注入假 `/dev/fuse` 断开/超时单测稳定；`FS-02` 控制面默认环回且非环回启动告警，`Mst2Client` 仅允许 `https://` 或显式环回 `http://`，`secure_fs` 逐级 `O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC` 锚定并拒绝中间目录 symlink 替换，Linux `allow_other` 显式 `nodev`/`nosuid` 且 `FD_CLOEXEC` 有测试；`FS-03` 增加宿主机可用磁盘绝对下限/滞回，单飞缓存键含稳定租户/命名空间维度，停机有序 flush drain 有界，`DirectoryLoadGate` 防 ABA 与损坏元页返回结构化错误。竞品参照：sapling（FUSE atomic/RPC bound/takeover/recovery retry）、lore（FUSE internal host/packfile retry/prefetch）、dolt（symlink resolution）、go-git（leading symlink/path policy/commondir）、lakeFS（SSRF/TierFS namespace）。

---

## 长期能力总览

| ID | 长期能力 | 优先级 | 状态 | 全栈映射（2026-12-09 审计） | 一句话缺口或当前进展 |
|---|---|---|---|---|---|
| **FS-01** | 挂载异常终止恢复退避与有界断路器 | P1 | 已验证 | `GM-FS-01`（榜单 B #6） | FUSE 挂载或内核连接异常丢失后，缺乏异步指数退避自愈、连续失败上限断路器与显式不可用终态。 |
| **FS-02** | 控制面默认环回、传输安全与路径/挂载隔离 | P0 | 已验证 | **`GM-FS-02`（Top-2 A2）** | 默认绑定 `0.0.0.0:2725` 零认证、`Mst2Client` 未禁非环回明文带密、`secure_fs` 仅叶子 `O_NOFOLLOW`、Linux 挂载未锁 `nodev`/`nosuid` 与 `FD_CLOEXEC`。 |
| **FS-03** | 本地缓存磁盘下限、单飞隔离与并发收口 | P2 | 已验证 | 2026-12-09 Batch A/B 工程基准 | 缺宿主机剩余磁盘空间绝对下限+滞回、单飞缓存键缺租户/命名空间隔离、停机有序 flush drain、`DirectoryLoadGate` 代际防 ABA 与损坏元页回归。 |
| **FS-04** | 发行版打包与生产部署收口 | P2 | 已排期 | [`plan-20260831.md`](plan-20260831.md) | 承接 Arch/Omarchy `-bin` PKGBUILD、`sysusers.d` 与 `/usr/bin` systemd unit，并与 `FS-02` 协调全局默认绑定变更。 |

---

## `FS-01`：挂载异常终止恢复退避与有界断路器

**状态：** 已验证 | **优先级：** P1 | **全栈键：** `GM-FS-01`

### 用户与系统问题

当 FUSE 内核会话因异常终止、`/dev/fuse` 断开或远端临时抖动触发恢复流程（参见 `src/workspace/mount.rs`、`src/util/fuse_platform.rs`）时，若缺少有界的异步退避和失败次数断路器，守护进程可能陷入高频重挂载死循环，或把半残废工作区误报为仍可服务；同时卸载/重载后若缺少清晰的内核 dentry/entry 失效契约，易造成调用方读取陈旧目录视图。

### 竞品问题参照

- `facebook/sapling@920ef3a30721` / `@277ac67f13d3`（GPL-2.0，仅提取失败模式与测试形状）：挂载异常终止与受限恢复测试模型。
- `facebook/sapling@12aee3b6`（GPL-2.0，仅提取不变量）：状态重置/回切后的 dentry / entry invalidation 失效一致性。
- `EpicGames/lore@537ed73d`（MIT）：异步任务指数退避重试样式。

### 完成判据

1. **异步指数退避（带抖动上限）：** 挂载恢复与远端重连路径使用可配置上限的异步指数退避，禁止在 tokio 执行器线程阻塞等待或无休止自旋重试。
2. **有界连续失败断路器：** 达到连续失败次数或总时间窗口上限后，显式触发断路，将该 workspace/generation 标记为不可恢复错误终态（并反映于 `GET /v3/workspaces/{id}`），执行清理与卸载，不再无限重试。
3. **条目失效与状态机单调性：** 恢复或卸载路径保证不复用已 retire 的 generation（延续 `mount.rs:116` 不变量），并在挂载状态变化后完成必要失效通知；注入故障（假 `/dev/fuse` 断开、延迟超时）下的恢复/断路单测稳定通过。

### 依赖与非目标

- **依赖：** 不依赖 `Mega2` / `Orion2` 新协议；与 `FS-02` 正交。
- **非目标：** 不改变 V3 「不可原地 refresh 切换 lower tree」的固定视图语义；不引入分布式锁服务。

---

## `FS-02`：控制面默认环回、传输安全与路径/挂载隔离

**状态：** 已验证 | **优先级：** P0 | **全栈键：** `GM-FS-02`（2026-12-09 全栈审计 **Top-2**）

### 安全暴露实证（2026-12-09）

1. **HTTP 控制面默认全网口零认证裸露：** `src/main.rs:15-17` CLI 全局参数 `--http-addr` 默认值仍为 `0.0.0.0:2725`，而 `src/workspace/http.rs:41-56` 暴露 `/v3/workspaces` 全部创建、取消与 `destroy` 路由，没有任何认证中间件（同网段主机或本地非特权攻击面均可未授权触发 `destroy`）。
2. **`Mst2Client` 缺少明文带密外发阻断：** `src/snapshot/client.rs:80-107` 虽然已设 `Policy::none()` 防重定向并承载 `M2_TOKEN` 与 `X-Mega-Snapshot-Lease`，但未校验非环回（non-loopback）基地址是否使用 `https://`，配置误配或下游广告明文 URL 时存在同网段嗅探 Bearer/Lease 令牌风险。
3. **`secure_fs` 中间目录缺少逐级 `O_NOFOLLOW`：** `src/snapshot/secure_fs.rs:179-234` 的 `prepare_current_regular` 已示范自 `/` 起逐段 `O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC` 遍历，但日常读取与写入原语 `open_regular`、`open_regular_nonblocking`、`open_rw_create`、`open_write_truncate`、`open_append_create`、`open_write`、`open_create_new`（`21-120` 行）仍仅在末段加 `O_NOFOLLOW`，若缓存父目录存在竞争替换，仍有中间目录 symlink 穿越风险。
4. **Linux FUSE 挂载选项与 FD 继承边界不足：** `src/server/mod.rs:92-116` 在 Linux 启用 `allow_other(true)` 时未显式传递 `nodev` / `nosuid` 挂载标志，也缺乏 `/dev/fuse` 等核心文件描述符 `FD_CLOEXEC` 继承防泄漏的自动化断言。

### 竞品对照基准

- `dolthub/dolt@ad558a55dc` / `@c69d57ac05`（Apache-2.0）：服务默认绑定环回接口，非环回部署强制告警。
- `EpicGames/lore@a7e0f6ddf2` / `@13d8f82cc62b`（MIT）：已认证连接拒绝非环回明文 HTTP 及明文/无认证端点广告；`/dev/fuse` 等描述符设置 `FD_CLOEXEC`。
- `go-git/go-git@e977d47f53e6`（Apache-2.0）与 `facebook/sapling@37e65e67`（GPL-2.0 仅取不变量）：目录句柄逐级 `O_DIRECTORY | O_NOFOLLOW` 锚定打开与挂载。
- `facebook/sapling@6517409ef6f`（GPL-2.0 仅取不变量与测试形状）：Linux `allow_other` 挂载强制 `nodev` / `nosuid` 边界。

### 完成判据

1. **控制面默认环回收敛（含兼容窗口说明）：**
   - 将 `scorpio` CLI `--http-addr` 默认值收敛为 `127.0.0.1:2725`（解除 `plan-20260831.md` 非目标第 7 条曾登记的破坏性变更前提；`Dockerfile` `CMD ["serve", "--http-addr", "0.0.0.0:2725"]` 在容器命名空间内继续显式传参，配合 `docker-compose.yml` 宿主机 `127.0.0.1:2725:2725` 映射；`install.sh` 与 `deploy/systemd/*.service` 同步对齐）。
   - 当调用者显式传入非环回 `--http-addr` 且未配置认证/私网防护边界时，启动时输出明确的 `WARN` 安全告警并按明确标志决定是否放行。
2. **`Mst2Client` 强制传输加密与防降级：**
   - 当配置或发送 Bearer Token / `X-Mega-Snapshot-Lease` 凭据时，`Mst2Client` 仅允许 `https://` 或显式 loopback（`127.0.0.1` / `[::1]` / `localhost`）`http://`；拒绝非环回明文请求及服务响应广告的明文/非等价下游地址；所有日志与错误体严格零回显 `M2_TOKEN` 与 lease 原文。
3. **`secure_fs` 统一父目录逐级 `O_NOFOLLOW` 锚定：**
   - 将 `src/snapshot/secure_fs.rs:21-120` 全部常规打开、只读非阻塞、创建、写/截断、追加接口统一为经锚定根目录的逐级 `openat(..., O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)` 打开，随后校验描述符指向类型为常规文件（非 FIFO/符号链接/设备节点）；补充中间目录 symlink 替换拒绝的负向单测。
4. **Linux FUSE 挂载标志与 `FD_CLOEXEC` 门禁：**
   - 在 Linux 下构造 `MountOptions`（`src/server/mod.rs:92-116`）时显式启用 `nodev` 与 `nosuid`（或经 `MountOptions` 支持标志明确锁定）；通过专门集成/单元测试验证 FUSE/工作区 FD 携带 `FD_CLOEXEC`，不会在子进程 exec 时泄漏。

### 依赖与非目标

- **依赖：** 容器/生产 TLS 部署依赖上游 `Mega2` 继续提供 HTTPS MST/2 端点或本地环回/私网隧道；本项落地前需与 `Orion2` `worker-scorpio.toml.example`、`deploy/` 与 `plan-20260831.md` 核对启动参数兼容。
- **非目标：** 不把 ScorpioFS 改造成通用多租户 HTTP SaaS 控制面（企业 RBAC 与网关鉴权继续归 `Mega2` / `Orion2`）。

---

## `FS-03`：本地缓存磁盘下限、单飞隔离与并发收口

**状态：** 已验证 | **优先级：** P2

### 目标与 2026-12-09 审计增强判据

围绕高并发、多工作区共用缓存与资源受限宿主机场景，补齐以下经过竞品对比验证的工程边界：

1. **剩余磁盘空间绝对下限与滞回保护：** `src/snapshot/cache_retention.rs` 除既有容量/条目配额外，增加基于文件系统可用空间（`free_bytes` / 滞回区间）的准入护栏与紧急驱逐，防止宿主机共享磁盘因其它服务占满而被缓存写爆（参照 `EpicGames/lore@52649961`，MIT）。
2. **单飞缓存键命名空间/租户隔离：** 对象/chunk/清单 singleflight 去重键必须包含稳定租户、环境或命名空间维度（若引入多 upstream/多 profile 共享进程），禁止跨边界错误复用并发结果（参照 `treeverse/lakeFS@9ae6d089`，BSL-1.1 仅取不变量）。
3. **停机有序 flush drain：** `src/cli.rs:145-173` 与 `src/workspace/service.rs:969` `shutdown_cleanup` 明确并发刷盘、日志状态收敛与挂载卸载的有序边界与有界超时，确保优雅退出不丢关键状态或挂死（参照 `EpicGames/lore@14df7e15`，MIT）。
4. **`DirectoryLoadGate` 防 ABA 代际与极端边界测试：** 复核 `src/snapshot/fuse.rs:168-237` 的 `DirectoryLoadGate` / `DirectoryLoadOwner` 并发注销与重建是否存在 generation/identity ABA 误清除（参照 `facebook/sapling@21a05bca`）；确保损坏二进制/元数据页一律返回结构化错误而非 panic（参照 `dolthub/dolt@d5b86ad5`）；补充超大对象缓存切片边界单测（参照 `facebook/sapling@9da42706`）。

---

## `FS-04`：发行版打包与生产部署收口

**状态：** 已排期 | **优先级：** P2 | **日期计划：** [`plan-20260831.md`](plan-20260831.md)

### 目标与联动说明

承接 [`plan-20260831.md`](plan-20260831.md)，为 Arch Linux / Omarchy 发行版交付基于预编译发布产物的 `scorpiofs-bin`、`sysusers.d` 与 `/usr/bin` systemd unit（及参照性 `libra-bin` PKGBUILD）。待 `FS-02` 修改 `--http-addr` 全局默认值并合并后，同步清理各发行文档中关于旧默认值 `0.0.0.0:2725` 的历史过渡注记，使代码默认行为与打包服务配置保持同一安全基线。

---

## 横切验收门禁

- **Rust 代码与静态质量：** `cargo fmt --all --check`、`cargo clippy --workspace --all-targets -- -D warnings`、`cargo test --workspace`（及标注需 `/dev/fuse` 宿主环境的 FUSE 专项测试）。
- **凭据与错误处理：** `M2_TOKEN`、`X-Mega-Snapshot-Lease` 及 URL 查询串零明文日志泄漏；所有损坏帧、越界偏移、软链竞争或非预期元页必须返回结构化 `SnapshotError` / `WorkspaceError`，禁止生产路径 `unwrap()` / `panic!`。
- **许可红线：** 严禁将 `facebook/sapling`（`GPL-2.0`）或 `treeverse/lakeFS`（`BSL-1.1`）源码引入 ScorpioFS（`MIT OR Apache-2.0`）；任何竞品借鉴必须以 Clean-Room 方式重构实现并编写自有测试。

## 不进入本长期队列的项

- 本地 VCS 与开发者单机 worktree 状态机（由 `../libra/` 拥有，且已确认不用 ScorpioFS 替代 Libra）。
- 服务端 Git 对象托管、MST/2 真相生成与 Cedar RBAC 授权（由 `../mega2/` 拥有）。
- Orion 构建任务队列、VM 调度与跨租户镜像管理（由 `../orion2/` 拥有）。
- AUR 官方条目长期运营维护（按 [`plan-20260831.md`](plan-20260831.md) 维持 `DEFER-03` 独立决策）。

---

## 日期计划索引

| 日期计划 | 主要归属 | 当前状态 | 说明 |
|---|---|---|---|
| [`plan-20260831.md`](plan-20260831.md) | `FS-04`（打包与 Omarchy 集成） | 已规划 / 待执行 | ScorpioFS + Libra Arch `-bin` PKGBUILD、`sysusers.d`、systemd unit 与 Omarchy 集成；注意其第 7 条曾显式指出修改 CLI `--http-addr` 全局默认须由独立计划/ADR 承接，现由本文 `FS-02` 承接 |
| （待建）控制面环回、`Mst2Client` 传输安全与 `secure_fs`/FUSE 加固计划 | `FS-02`（`GM-FS-02` Top-2） | 未建 | 收敛默认绑定 `127.0.0.1:2725`、强校验 HTTPS/loopback、统一逐级 `O_NOFOLLOW`、`nodev`/`nosuid` 与 `FD_CLOEXEC` |
| （待建）FUSE 异常恢复退避与断路器计划 | `FS-01`（`GM-FS-01`） | 未建 | 异步指数退避、有限次断路终态与内核 entry invalidation |
| （待建）缓存磁盘下限、单飞隔离与并发鲁棒性计划 | `FS-03` | 未建 | 剩余磁盘下限+滞回、单飞隔离、停机 flush 顺序与防 ABA / 元页错误测试 |

## 竞品审计历史

| 日期 | 范围与基线 | 结果摘要 |
|---|---|---|
| 2026-12-21 | 首次中央全栈竞品审计（五服务对齐；`scorpiofs` @ `c0d6389`，`0.4.1`；42 Git 仓 + 4 网页；22 ff / 17 up-to-date / 3 blocked-diverged） | 核对 `FS-01/02/03` 缺口仍成立；增补恢复退避/断路器、环回/HTTPS/逐级 `O_NOFOLLOW`/`nodev`/`nosuid`、磁盘下限/单飞命名空间/停机 flush/ABA 判据；中央报告登记 `GM-FS-01..03`。 |
| 2026-12-09 | 第二轮全栈竞品审计（五服务对齐；`scorpiofs` @ `326e48b5`，`0.4.1`；对照 `lore`、`sapling`、`dolt`、`go-git`、`lakeFS`） | **首次建立 `scorpiofs/docs/plan/plan-long.md`**。正式确立 `FS-01..04` 与五服务非目标边界；写入 `GM-FS-02`（Top-2 A2：`0.0.0.0:2725` 默认绑定、`Mst2Client` 明文带密、`secure_fs` 逐级 `O_NOFOLLOW`、`nodev`/`nosuid` + `CLOEXEC`）、`FS-01`（`GM-FS-01` 恢复退避上限）与 `FS-03`（缓存磁盘下限、单飞隔离、停机 flush、防 ABA 与损坏元页边界），并衔接既定打包计划 `plan-20260831.md`（`FS-04`）。 |
| 2026-11-02 | 首轮全栈竞品审计（旧基线 `790f2362`） | 提出 `GM-FS-01`（挂载恢复/断路）与与 Libra FUSE 职责隔离结论；当时 `scorpiofs` 尚未建立 `plan-long.md`。 |
