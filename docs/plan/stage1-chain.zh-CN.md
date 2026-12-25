# 连续提交与 Buck2 构建会话合并

## 工作负载

使用 [Rust #158795](https://github.com/rust-lang/rust/pull/158795) 的 rollup 合并分支。第一父链上的 `b0cbd79a` 用作预热基线，之后顺序签出 20 个完整提交，到 `3755fd95` 结束。保留新增、删除、文档、测试和子模块指针变更。没有合成修改或重复提交。清单位于 `script/fixtures/stage1-chain.json`。

每轮对 16 个真实 Git worktree 并发执行 checkout，验证 HEAD、索引树和受跟踪文件。确认提交和入口内容相同后，并发请求 16 个 Buck2 目标。所有目标使用同一可信规范路径、固定公共构建目录和相同输入。跨轮保留 Cargo 增量目录，没有每轮重置。每份输出从 Buck2 归档解包到独立路径，核对可执行文件摘要、inode 和链接数。等所有写句柄关闭后才并发运行 `rustc --version`。这样可以避免并发 fork 暂时继承文件的写句柄导致 ETXTBSY。

上版从 `cf028f52` 取出构建模块，用独立的 `scorpio_rustc_session` 调用相同计划，ScorpioFS 已在执行时合并重复公共构建。新版用 `scorpio_rustc_group` 让显式共用同一计划路径的目标在 Buck2 图里依赖同一个会话。两组都用一次 `buck2 build --no-buckd -j16`。对比只衡量相同构建需求的合并。不同私有修改要分开声明，不能由本实验推断效果。

测量目标是 stage1 编译器。使用 x.py 最后一步的 Cargo 配置和 rustc 参数，外部 LLVM 22、固定引导工具链、固定 sysroot、离线 vendor、增量模式、release opt-level=0、Cargo -j5。输入键覆盖编译器目录、Cargo.toml、Cargo.lock、src/version、工具与环境。这一选择仅适用于固定的编译器目标。其他项目需要重新确定完整依赖集合。标准库、外部 LLVM、测试集和 gitlink 所指仓库不随每个提交重建。Mega2 拉取、Orion2 远程调度和内核文件系统均未计入。

## 复现

请在独占的、可丢弃的 Linux 虚拟机运行。需要 Python 3.11 以上、Git、Buck2、cgroup v2、实验盘 `/dev/vda` 和对应的本地 stage1 预热环境。驱动会更改检出版本、写入投影文件和增量目录。不要指向开发工作树。以下命令中的 `$LAB` 表示实验目录，`$SCORPIO` 表示含对照提交的 ScorpioFS 仓库。

1. 在 `$LAB` 放置 `buck2`、`stage.json` 和 `live.json`。前者含捕获的 Cargo 参数数组 `argv` 与环境 `env`。驱动会添加 `-p rustc-main -p rustc_driver --lib`。后者是匹配输出路径的 rustc_main 编译参数数组，包含 `--extern rustc_driver=...`。这些文件依赖本机工具链布局，勿上传私有环境配置。
2. 使用 `git fetch --no-tags --depth=21 https://github.com/rust-lang/rust.git 3755fd95ad3146b1565b342c57073d5341ae664c` 获取历史。在同一个本地仓库用 `git worktree add --detach` 建 16 份 worktree，均从 `b0cbd79a148ec61f5484b8f9893250e96ed9297f` 开始。第一个位于 stage.json 的 PWD，平级 out 存放预热产物和引导工具。其余 15 个位于 `$LAB/lab/wt/1` 至 `$LAB/lab/wt/15`。
3. 每次从同一份增量目录快照恢复原路径和时间戳。预热第 0 轮和计时 1 至 20 轮使用独立、开启内存计量的 cgroup。下面演示一组，切换版本前恢复基线和增量快照，换用新的标签。复测时交换先后顺序。

```bash
cd "$LAB"
python3 -B "$SCORPIO/script/bench_stage1_chain.py" old old1 0 0
python3 -B "$SCORPIO/script/bench_stage1_chain.py" old old1 1 20
# 恢复基线和预热快照，再运行
python3 -B "$SCORPIO/script/bench_stage1_chain.py" new new1 0 0
python3 -B "$SCORPIO/script/bench_stage1_chain.py" new new1 1 20
```

在 `lab/<标签>/<轮次>.json` 核对 Git 树、Cargo 非 fresh 目标与输出摘要。端到端耗时包括切换、校验、构建、导出和运行，另计刷盘后的时间。虚拟机系统盘读写扇区差包含系统背景活动，不能等同于宿主机物理读写量。memory.peak 包含文件缓存，另每 100 ms 采样匿名内存。耗时和 I/O 取 20 轮总和，内存取峰值。

## 实测

本机独立 Linux 虚拟机，16 vCPU、10.125 GiB 内存，Buck2 2026-12-17-fa3cbbcc。按上版、新版、新版、上版的顺序各跑两次。第 0 轮预热不计入。正式数据均取自修复并发解包与执行顺序后的脚本。

| 顺序 | 端到端（秒） | 内存峰值（GiB） | 读（GiB） | 写（GiB） |
| --- | ---: | ---: | ---: | ---: |
| 上版 1 | 389.25 | 7.645 | 14.755 | 29.950 |
| 新版 1 | 374.96 | 7.637 | 13.576 | 30.023 |
| 新版 2 | 359.17 | 7.599 | 13.438 | 29.667 |
| 上版 2 | 377.17 | 7.636 | 13.979 | 29.799 |

平均端到端从 383.21 秒降至 367.06 秒，缩短 4.21%。两对分别缩短 3.67% 和 4.77%。只计 Buck2 命令从 366.21 秒降至 352.13 秒，缩短 3.84%。包括强制刷盘时从 398.84 秒降至 383.50 秒。匿名内存采样峰值均值从 3.29 GiB 降至 3.19 GiB。读量下降 5.99%，写量下降 0.10%，内存峰值下降 0.29%，后两项接近持平。

共 147 次路径变化，涉及 23 个编译器目录。第 2、3 轮各涉及 9、15 个编译器目录，合计从 123.25 秒降至 119.23 秒。9 轮未触发 Cargo 重建，从 21.75 秒降至 17.41 秒。其余 11 轮从 361.46 秒降至 349.65 秒。每组的会话数从 320 降至 20，Cargo 非 fresh 目标都为 224，四次运行中各提交的驱动库和入口程序摘要相同。实际节省主要来自减少会话、公共库复核和导出准备。Git 签出和机器波动也会影响总耗时。只有两对数据，未证明对不同私有改动或所有大型仓库的普遍提速。
