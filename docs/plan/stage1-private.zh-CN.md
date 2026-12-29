# Buck2 依赖图与私有工作区回放

## 两条构建路径

- `script/scorpio_rust.bzl` 为普通 Rust 库和程序逐个声明 Buck2 action。直接依赖经 `--extern` 传递，传递依赖通过 `-L dependency` 提供。依赖文件、源码、工具、特性、编译参数、环境、权限范围与平台参与 ScorpioFS 本地 Action Cache 的键。私有程序额外按目标隔离。缓存中保存独立副本，命中后验证摘要并复制到当前输出目录。调用者必须固定 sysroot、链接器和环境，并声明所有输入。暂不覆盖构建脚本、过程宏、同名多版本库或任意本地链接参数。
- `script/stage1_units.py` 导入固定的 Cargo unit graph，为每个单元按配置、源码树及有序依赖键计算键。`scorpio_stage1.bzl` 在 Buck2 分析阶段核对边和依赖键。该样本共 344 个单元、1,279 条边，涉及 72 个本地源码目录。公共驱动库由一个 Cargo action 生成，Cargo 仍负责其内部的增量重建。Buck2 将实际的动态库和摘要记录交给各个入口 action。私有计划、入口源码、工具、路径、参数、环境和驱动库身份决定本地缓存键。两条路径均为本地执行，本次未使用远程执行或远程 Action Cache。

这套 stage1 投影仅用于指定的离线、冻结构建环境。固定 vendor、外部 LLVM、工具链、sysroot 和引导配置。导入器保留 host/target 差异，跟踪 compiler 源码树以及跨目录的 library/proc_macro，遇到额外 compiler 输入保守失效。改变依赖配置时须从对应 Cargo 命令重新获取 unit graph 和平台标识。私有修改只支持入口文件，私改公共 crate 需要单独的图和输出。不能把本地受信计划交给不受信任的租户。

## 磁盘写入与校验

使用隔离的 Linux user/mount namespace，给一次性 Cargo 快照中的驱动库暂存区分配上限 1,400 MiB 的 tmpfs。保留 Cargo 对顶层库和内部库的硬链接关系，其他依赖目录绑定到原有磁盘路径。Buck2 的正式库和每个私有输出都在磁盘上。仅在编号 1 的计时轮启用，开销计入首轮。不可用于多人共写的 target 或下一次仍要继续使用的快照。退出后须丢弃整个实验用 Cargo target，不能沿用部分已变更的磁盘目录。

Buck2 在本机把已设为只读的产物重新物化为可写硬链接，因而不能依赖只读权限或单链接假设。对同一库摘要，用权限范围内的文件锁合并正在发生的 SHA-256 校验。读者只接受在自己开始等待之后完成的校验，并在使用前后检查设备号、inode、ctime、mtime、大小、权限、链接数和属主。后到的请求重新读取文件。收据只用于同一台机器上的并发协调，不能当作跨主机完整性证明。所有输入在一次构建期间必须冻结。

## 复测步骤

1. 参照 [连续提交回放](stage1-chain.zh-CN.md) 准备离线 stage1、`stage.json`、`live.json`、`$LAB/buck2` 及预热增量目录。ScorpioFS 本地历史需包含 `d9de427`。本次实验在 `stage.json` 的 PWD 单独保留一份干净的公共 checkout，另建 `$LAB/lab/wt/0` 到 `15` 共 16 个 Git worktree。全部从 `script/fixtures/stage1-chain.json` 中的第一个版本开始。使用相同基线的引导环境执行以下命令。

```bash
cd "$LAB"
python3 - <<'PY'
import json, subprocess
spec = json.load(open("stage.json"))
env = spec["env"]
args = spec["argv"] + ["-p", "rustc-main", "-p", "rustc_driver", "--lib", "-Zunstable-options", "--unit-graph"]
with open("units.json", "w") as f:
    subprocess.run(args, cwd=env["PWD"], env=env, stdout=f, check=True)
PY
```

2. 只在允许非特权用户命名空间、使用 cgroup v2 和 vda、装有 Python 3.12 的一次性测试机执行。每条计时命令使用新的独立 cgroup 以便读取峰值。每次换版本前恢复同一份种子、提交和源码时间戳，使用新标签。每次的 20 轮之间保留增量状态。以下演示旧版与新版各一次。

```bash
runner="$SCORPIO/script/bench_stage1_private.py"
python3 -B "$runner" old a2 0 0
python3 -B "$runner" old a2 1 20
# 在此处恢复相同基线和快照
python3 -B "$runner" new c2 0 0
SCORPIO_PARENT_MNT="$(readlink /proc/self/ns/mnt)" SCORPIO_LINK_SCRATCH=yes \
  unshare --map-current-user --mount --keep-caps --propagation private \
  python3 -B "$runner" new c2 1 20
# 确认 Buck2 已退出后丢弃一次性 Cargo 快照，交换顺序重复配对
python3 -B "$SCORPIO/script/verify_stage1_private.py" lab/{a2,c2,c3,a3}
# 使用相同的 stage.json 和 units.json，在空目录单独验证逐 crate 缓存
python3 -B "$SCORPIO/script/bench_buck2_lexer.py" lexer
```

3. 每轮从切换完整提交开始，到 16 份独立导出全部通过标记与版本校验结束。另计强制刷盘耗时。磁盘读写取虚拟机 vda 统计的扇区差，含其他系统活动。峰值为整个构建 cgroup 的 memory.peak，含页缓存和内存盘，匿名内存每 100 ms 采样。两版均启用常驻 Buck2 和 16 个目标，Cargo 并行度 5、增量、opt-level=0。每轮按版本签出并核对第一父链、Git 树、索引、私有源码和生成程序。计时内不重建标准库、LLVM 和 gitlink 指向的仓库，不跑完整测试集。Mega2、Orion2、内核 CASFS 均未参与计时。

16 份入口都带不同的可执行标记。通常轮换修改 4 份，第 5、11、16 轮全部修改，第 12、13 轮加入修改和撤销。总共 128 次私改，20 个完整上游提交覆盖 23 个编译器目录。旧版沿用 16 份独立计划，公共库早已合并。新版用图中的公共库供 16 个私有目标消费。只统计本轮真的执行过的入口，不把 Buck2 重复使用的历史收据计成新编译。

## 本机结果

本地虚拟机 16 vCPU，10.125 GiB。主对照按 A2、C2、C3、A3 排列，各自恢复相同快照。A 为上版，C2 和 C3 为暂存链接文件并合并并发校验的版本。

| 20 轮合计或本次峰值 | 上版均值 | 新版均值 | 变化 |
| --- | ---: | ---: | ---: |
| 端到端 / 秒 | 461.04 | 453.33 | −1.67% |
| Buck2 命令 / 秒 | 432.54 | 427.02 | −1.28% |
| 包含强制刷盘 / 秒 | 480.84 | 464.99 | −3.30% |
| 内存峰值 / GiB | 7.561 | 7.544 | −0.22% |
| 匿名内存峰值 / GiB | 3.301 | 3.167 | −4.07% |
| 虚拟磁盘读 / GiB | 15.628 | 16.099 | +3.01% |
| 虚拟磁盘写 / GiB | 30.543 | 26.512 | −13.20% |

两对端到端分别为 452.90 → 435.82 秒和 469.18 → 470.83 秒，耗时方向不一致。写入分别为 30.47 → 26.49 GiB 和 30.62 → 26.53 GiB。未涉及公共目标重建的 9 轮合计均值从 32.08 秒降至 27.17 秒。有公共重建的 11 轮从 428.96 秒降至 426.16 秒。

每次 320 个私有目标中，Buck2 跳过 84 个，8 个从本地缓存恢复，228 个实际编译。新旧相同。公共 Cargo 非 fresh 目标都为 224。两次新版的 236 次私有调用均有 216 次合并校验，实际完整读取校验 20 次。与物理设备读取量区分，重复校验可能落在页缓存里。每个提交的驱动库和 16 份程序在完整运行间 SHA-256 一致。

单独使用真实 rustc_lexer、memchr、unicode_ident、unicode_properties 和 16 个独立小程序。每一步切换到空 Buck2 输出根并禁用常驻进程，保留同一权限范围的本地缓存，使用 strace 计数 rustc 执行并运行所有程序。首次 20 次，重启 0 次，改第 8 个程序 1 次，撤销 0 次。给公共库增加一个公开函数后执行 17 次，复用 3 个上游依赖，撤销后为 0 次。这个逐 crate 实验没有计入 stage1 主表。

另做 A1、B1、B2、A2 预载对照。预载 15 个高扇出增量目录的早期图实现耗时增加 12.09%、读增加 16.74%、写减少 2.73%。C1 试跑只有链接暂存生效，耗时 472.62 秒，写入 26.54 GiB。两项探索不并入主结果。一次新版尝试在第 9 轮的公共产物校验失败，未发布，保留错误日志并拆分错误信息。两次从头完整重跑均未复现，直接原因仍未查明。仅建议在一次性测试环境使用。
