# Buck2 的公共 crate 失效传播与跨工作区复用

这轮测试沿用[上轮编译器依赖分析](stage1-compiler-demand.zh-CN.md)的真实提交序列。研究两个不同的问题。一是上游发生变化时，能否停在仍然有效的下游边界。二是另一批工作区在相同输入上重新构建时，能否复用已经完成的公共操作。前者看本轮编译器实际读到的依赖，后者看完整动作身份。

## 实现边界

`script/bench_stage1_private.py` 中的公共生产者默认仍为 `cargo`。开启 `SCORPIO_PUBLIC=buck2` 后，锚点仍由原流程检验。在锚点只有驱动需要重建、私有挂载环境和锁定配置成立时，随后 20 轮改由 Buck2 调度公共 rustc 动作。这里的所有操作局限于受信、独占的离线 Linux 实验环境。没有改变 ScorpioFS 默认挂载选项或 HTTP 接口。

* `stage1_catalog.py` 从同一基底引导过程中本地记录的 rustc 命令、环境、Cargo unit graph 和 `-Zbinary-dep-depinfo` 还原编译计划。绑定目标平台、sysroot、编译器和包目录的 Git 树对象。过滤失效的 Cargo jobserver 描述符。新增或移除包、特殊构建单元、构建脚本、清单等超出该捕获的变化会中止。受信的锁定依赖与未变化工具链由基底所有者保证。这里没有为任意项目自动构造沙箱的能力。
* `scorpio_stage1.bzl` 把普通公共 crate 注册成带真实产物的本地动作。普通下游依赖实际 `.rmeta`。驱动链接和启动器持有 `.rlib` 及需要的元数据。上游的完整 Cargo 传播键不进入普通下游的命令。已提升的单元在本次会话内继续使用 Buck2 产物，防止回滚或再次编辑时误读旧文件。配置与绑定按照依赖拓扑检查。
* `stage1_public.py` 重写已提升单元的显式 `--extern` 和相应搜索路径。执行或恢复之后，对照 rustc 报告的实际依赖文件，要求包括传递项在内的输入集合完全相同。出现额外路径、遗漏文件、错误后缀或混用基底文件时拒绝。链接始终经过独立命令和结果检查。
* `stage1_object.py` 在同一授权域和不可变基底内，以命令、目标、配置、环境、源码包树和实际上游输入摘要寻址。链接键同时包含库及元数据。按键持有目录锁，先写私有临时目录、同步文件和目录，再原子发布。命中时解码到私有文件并复核摘要、依赖及归属。每个工作区保留自己的可写索引、增量目录和 Buck 输出，分叉方不能回写基底。已发布的条目只供同域读取，不向外部远程执行服务发送输入。
* 普通库把与固定基底同长度、同摘要并逐字节相同的原生代码生成成员记录为偏移引用。剩余字节和元数据按有上限的 Zstandard 帧保存。恢复重建原始完整库，保留封装、符号表和当前元数据。每条记录只引用一个固定基底，没有跨版本链式依赖。驱动可选精确缓存，按小帧保存未剥离镜像，恢复到独占的临时挂载。
* `stage1_checkout.py` 可在已验证的独占、分离 HEAD 的临时 Git 工作区中启用分离索引。只通过 Git 对当前工作区操作，不更改仓库配置。索引准备成本计入锚点，再对使用中的私有索引和共享索引分别统计。

### 两种边界的实验

在 `probe_buck_public.py` 的微型图中，alpha 内嵌 C 对象，beta 依赖 alpha。只改 C 对象，alpha 的元数据不变，Buck2 跳过 beta，最终可执行程序由 15 变为 23。改动 Rust 常量后，alpha、beta 同时执行，结果变为 100。单改 beta 时只执行 beta，结果变为 101。重复相同输入时不再编译普通单元。

在真实提交序列的独立诊断中，普通公共动作由 33 次直接改动和 180 次下游传播组成，另有 11 次驱动链接。180 次下游重编之后，没有一次的完整元数据与前一状态相同。逐个核对归档成员，134 次重编的原生代码成员序列完全相同。按长度和内容摘要取多重集合交集，41,373 个成员中有 40,804 个重合，2,664,555,336 字节中有 2,599,732,832 字节重合。参见 `report_stage1_objects.py`。

上述重合只说明存储复用机会。真实 Rust 元数据包含依赖身份，不能凭导出函数名相同就复用旧的元数据，亦不能把相同机器码统计成编译器没有运行。这里保留 rustc 自己的失效语义。在上游元数据真的不变时才使用 Buck2 动作级截止。另一次构建的完整动作命中可以跳过本次编译或链接。

## 并发与隔离验证

两个独立 Buck2 工程分别使用 `probe-a` 和 `probe-b` 作为输出隔离目录。先锁住空的 alpha 缓存键，直到 `/proc/locks` 出现两个不同的阻塞进程，放开后跟踪实际 `rustc` 的成功 `execve`。验证程序检查 Buck2 的稳定路径、真实文件和全部硬链接是否均留在本工程的隔离目录中。缓存只重定位受验证的 dep-info 中的隔离目录，混用多个目录、未知布局或输入不一致会失败。

| 探针 | alpha | beta | 私有程序 | 结果 |
|---|---:|---:|---:|---|
| 两个同时请求方，初始为空 | 1 | 1 | 2 | 都输出 15 |
| 第三个全新工程，同一域 | 0 | 0 | 1 | 输出 15 |
| 新授权域 | 1 | 1 | 1 | 输出 15 |
| 原域只改 beta | 0 | 1 | 1 | 输出 16 |

这些数值来自 `probe_stage1_race.py` 的独立验收。Buck2 负责图调度，工作区间的冷请求合并和结果物化由 ScorpioFS 本地执行适配器负责。Buck2 自身的远程命中计数不应与这里的命中合并。这项验收未计入源码工作区的耗时对照。

## 复测方法

起点使用[原 stage1 私有工作区实验](stage1-private.zh-CN.md)的离线 fixture，`script/fixtures/stage1-chain.json` 固定锚点和 20 个连续第一父提交。生成基底时使用 `strace -qq -f -v -s 262144 -e trace=execve -P "$RUSTC_REAL"` 记录目标编译器引导命令到仅所有者可读的 `public.trace`。必须在干净、无外部凭据的环境里捕获。命令和环境只在本机受信目录使用，不能接收其他用户上传的执行描述。记录原始的 `stage.json`、`live.json`、`units.json` 和可重置的公共目标快照。用这些文件固定基底清单，更新其中任一项后重新建域。

在独立的本地分支上运行测试和生成预声明顺序的入口如下。计划输出要求路径不存在。

```sh
cd script
python3 -B -m unittest discover -p 'test_stage1_*.py'
python3 -B -m unittest test_rustc_boundary
python3 -B bench_stage1_plan.py /tmp/scorpio-stage1-protocol.json
```

工作区重放从准备好的虚拟机实验目录启动。编译器、Buck2、裸仓库、只读 vendor 和 17 个独占检出按前一实验固定。使用允许 user namespace 的非特权用户、独立挂载命名空间和独立 cgroup v2。每组从同一检出、完整私有索引和同一基底恢复。重置时间不计入正常工作区操作。专用基底和私有缓存均不复用已被用户修改的工程目录。

| 参数 | 用途 |
|---|---|
| `SCORPIO_PUBLIC=cargo / buck2` | 原公共生产者或本实验中的 crate 级动作 |
| `SCORPIO_PUBLIC_CACHE` | 可选、绝对、仅当前用户可访问的本地条目目录，使用前创建并限制为 0700 |
| `SCORPIO_PUBLIC_SCOPE` | 基底提供方的授权边界，各自独立的信任域不得复用同一作用域 |
| `SCORPIO_PUBLIC_EPOCH` | 不可变基底清单的 SHA-256，小写 64 位十六进制字符串 |
| `SCORPIO_PUBLIC_LINKS=off / exact` | 是否也保存精确驱动链接结果 |
| `SCORPIO_STAGE1_INDEX=full / split` | 记录传统索引，或在临时检出内启用分离索引 |
| `SCORPIO_STAGE1_PHASE_IO=off / drain` | 横向实验在启动 Buck2 前增加一次同步屏障 |
| `SCORPIO_STAGE1_TREES=wt / layout/wt` | 常驻检出，或由布局控制器刚刚挂载的工作区 |

本轮启用 `SCORPIO_BOUNDARY=adaptive` 和 `SCORPIO_PRIVATE_SCHEDULE=every`。同一个新标签先运行 `bench_stage1_waves.py "$SCRIPTS" novel new "$LABEL" 0 0` 检查锚点，再在隔离的临时挂载中执行 `1 20`。后者设置 `SCORPIO_LINK_SCRATCH=yes`，将进入挂载命名空间前记录的父命名空间标识交给 `SCORPIO_PARENT_MNT`。内存临时区方案的 `SCORPIO_LIVE_DRIVER_MIB` 为 2048。原始配置的对照为 0。为公共分叉单独调用 `probe_stage1_fork.py`。创建测试分叉只向实验裸仓库添加本地对象，不在上游发布引用。

### 数据与对照范围

保留早期 `bench_stage1_plan.py` 的试验配方用于校验已有记录。后续目标收窄为 LayerFS，原方案在 73 次中完成 25 次后停止。旧数据只用于核对输入、依赖与操作计数。当前横向结果仅使用[原生 EROFS 与 LayerFS 的独立对照](stage1-nydus-erofs.zh-CN.md)。两个配对设计互相独立。

在新分支验证中，保留每次原始提交的全部变化，在 `rustc_trait_selection` 上额外加入一个可执行符号，在第 1、5、16 轮改变其行为。两次成对复查均得到相同结果。普通公共单元每次 213 个，其中 6 个包的源码改变，89 个恢复，118 个源码没动但真实上游输入发生变化。118 个的输出元数据也全部改变，其中 93 个距离改动一条边，25 个相距两条边。仅看包自身源码会把这 118 个错判成可复用。这个分支实验未用于文件系统速度排名。

```sh
# 在已就绪的专用虚拟机实验目录中运行，路径指向实际的 script 目录。
python3 -B "$SCRIPTS/probe_buck_public.py" probe-current.json
python3 -B "$SCRIPTS/probe_stage1_race.py" race.json
python3 -B "$SCRIPTS/audit_stage1_edges.py" . metadata-proof --blocks 2
python3 -B "$SCRIPTS/audit_stage1_cache.py" p7 "$PWD/shared/fastseed" objects-cache.csv
python3 -B "$SCRIPTS/report_stage1_public.py" . report-legacy --partial
```

保留每次的 `lab/<case>/0.json` 至 `20.json`、计时、挂载、输入和输出证明及完成回执。单独跟踪的验证样本从速度结果中剔除。真实测试使用预备好的 stage1 编译图，没有重复引导 LLVM，没有将工作区数量乘以实际公共编译次数。计时不使用 Google CASFS、远端 Action Cache、Buildbarn 或云端执行。
