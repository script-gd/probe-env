# Godot 4.8 RefCounted 跨平台微基准

在真实 GDExtension 内测量一次 `reference()` 紧接一次 `unreference()` 的耗时，覆盖 Windows、Linux、macOS 的 x64 和 ARM64。使用官方 Godot 4.8 stable 编辑器，不修改引擎，不下载调试符号，不硬编码函数地址或对象字段偏移。

- [六平台耗时、定位结果和波动范围](analysis/RESULTS.md)
- [全部汇总 CSV](analysis/summary.csv) 与 [原始产物及 SHA-256](analysis/evidence/source.json)
- [原始 GitHub Actions 运行](https://github.com/script-gd/probe-env/actions/runs/52272539334) 和 [工作流](../.github/workflows/refcount.yml)
- [定位实现](locator.hpp)、[GDExtension 微基准](probe.cpp)、[采样与校验](run.py)

## 核心结果

以下是 [六平台主运行](https://github.com/script-gd/probe-env/actions/runs/52272539334) 的结果。中间四列为 10 万对象随机访问、起始 RC=1 与 2 各占一半时的 ns/对，越低越好。后三列按起始引用计数划分，显示 hybrid 相对 ptrcall 的吞吐量倍数。

| 平台 | ptrcall | 直调原函数 | CAS 回退 ptrcall | 混合 | 混合加速 | 全 RC=1 加速 | 全 RC=2 加速 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Windows x64 | 61.33 | 44.07 | 39.22 | **33.54** | 1.83× | 1.38× | 2.56× |
| Windows ARM64 | 31.61 | 25.91 | 25.48 | **22.11** | 1.43× | 1.17× | 2.18× |
| Linux x64 | 52.11 | 32.95 | 34.43 | **26.33** | 1.98× | 1.23× | 3.00× |
| Linux ARM64 | 74.90 | 45.11 | 43.47 | **41.41** | 1.81× | 0.93× | 7.53× |
| macOS x64 | 151.11 | 109.61 | 112.99 | **88.93** | 1.70× | 1.25× | 2.67× |
| macOS ARM64 | 71.35 | **64.25** | 69.54 | 67.80 | 1.05× | 0.81× | 1.42× |

- 混合负载下，30 个进程里 hybrid 均快于 ptrcall。与 engine 直调比较，hybrid 在 Windows 两个架构、Linux x64 和 macOS x64 各胜出 5 次，Linux ARM64 胜出 4 次，macOS ARM64 胜出 0 次。
- 全 RC=1 时每次都走低计数回调分支，hybrid 还要读取计数。在 Linux ARM64 和 macOS ARM64 随机访问时，各 5 个进程里 hybrid 都慢于 ptrcall。
- 全 RC=2 时每个平台的随机访问都受益。Linux ARM64 的 7.53× 波动尤其明显，同一进程内的配对加速范围为 4.89–9.04×，同一热对象为约 1.94×。这组数字不能直接外推到每帧性能。
- 对 GDCC，优先利用已证明的所有权来消除不可观察的引用计数操作。剩余调用可按目标平台和引用计数分布评估直调或混合方案。当前实验尚未证明任何私有路径适合通用生产部署。

[另行提交的 macOS 15 ARM64 补测](https://github.com/script-gd/probe-env/actions/runs/52274173119) 在 GitHub 分配 runner 之前被取消，没有执行任何测量。上表的两个 macOS 目标均来自成功的 macOS 26 主矩阵。

## 基准如何工作

每个进程先完成定位和行为校验，再用 `classdb_construct_object3` 创建 100,000 个原生 RefCounted 对象并发送 POSTINITIALIZE。该构造接口已交付一份引用。计时对象不挂脚本、实例绑定或扩展子类，计时发生在一个调用线程上，无并发修改。已持有的对象不会在计时期间销毁。

| 模式 | 每次加减引用执行的操作 |
| --- | --- |
| ptrcall | 缓存 MethodBind 和接口函数指针，经官方 object_method_bind_ptrcall 调用。未包含 GDCC 其他包装、类型检查或查表开销。 |
| engine | 从四个绑定对象中定位函数指针，按目标平台的非虚成员函数调用约定直调原始函数，保留引擎计数、回调和销毁判定。 |
| guarded | 已初始化且存活的对象上，增加前 RC ≥ 2 且不溢出、减少前 RC ≥ 3 时，先 acquire 读取，再尝试一次 acq_rel CAS。其他情况或 CAS 失败时走 ptrcall。 |
| hybrid | 与 guarded 使用相同的计数条件，回退时直接调用 engine 的函数。快速减引用成功时返回 false，表示无需销毁。 |
| pinned | 整段操作已有两份独立强引用，直接用 acq_rel fetch_add 和 fetch_sub。仅估算受限情形的操作成本，省去了返回值判断。 |

每个进程使用固定种子打乱对象索引，所有方法共用同一访问序列。不同 C++ 标准库的 std::shuffle 实现可能产生不同排列。hot 重复操作同一对象，random 遍历打乱的全部对象。起始 RC 为 1 或 2，mix 将恰好 50,000 个 RC=1 和 50,000 个 RC=2 的对象混排。每个场景预热一轮，再测 20 轮，轮换方法的起始顺序。每轮执行 400,000 对加减引用。计时包含循环与布尔结果检查所需的累加工作，排除定位、构造、首尾校验和最终销毁。Linux 将进程绑定至一个可用 CPU，Windows 和 macOS 使用系统调度。

各平台启动 5 个独立进程。表内耗时先取同一进程 20 轮中位数，再取 5 个进程中位数的中位数。每秒百万对操作可用 1000 除以 ns/对换算。汇总加速比使用 ptrcall 汇总耗时除以对应方法汇总耗时。另列出每个进程内单独计算的加速比范围和中位数，避免跨进程噪声掩盖结果。单台虚拟机的结果可用于比较同一环境里的方法，不能单独归因于某种 CPU 架构。

## 无符号定位

1. 通过 [classdb_get_method_bind](https://github.com/godotengine/godot/blob/4.8-stable/core/extension/gdextension_interface.cpp#L1633-L1655) 获取 RefCounted 的 reference、unreference、init_ref 和 get_reference_count。前三者是同一类的非虚 bool()，第四个是 int() const。[MethodBindTR 和 MethodBindTRC](https://github.com/godotengine/godot/blob/4.8-stable/core/object/method_bind_common.h#L215-L314) 在相同的基类之后保存成员函数指针。
2. 只对经校验的 4.8 官方编辑器使用 [Memory::alloc_static](https://github.com/godotengine/godot/blob/4.8-stable/core/os/memory.cpp#L81-L112) 的 DEBUG_ENABLED 前缀，从 [内存头](https://github.com/godotengine/godot/blob/4.8-stable/core/os/memory.h#L53-L62) 读取原生分配大小，限定检查范围。检查四个绑定的大小和前三个绑定的虚表指针。找出位于四者相同位置、各不相同、全部指向主程序可执行区域的成员函数指针，要求无需调整 this。只接受唯一匹配。Windows 检查 PE 可执行节，Linux 检查 ELF 可执行 PT_LOAD，macOS 检查 Mach-O 的 __TEXT,__text。
3. 新建两个独立对象 A、B，仅通过官方 ptrcall 令其计数依次经过 (1,1)、(2,1)、(2,2)、(2,3)、(1,3)、(1,2)、(1,1)。每步用公开 getter 确认计数，在各自的分配范围内，求所有符合轨迹的对齐 32 位字段交集。必须恰好剩一个偏移。定位过程不会试写候选字段，也无需解码 x86 或 ARM 指令。
4. 对 A 和 B 分别验证直调 getter 和增减引用的方向、返回值，并与官方读取和识别出的字段逐步比对。在单独绑有回调的对象上，逐个验证 1→2→1 通知各一次，2→3→2 均为零。另验证 hybrid 的最终释放返回 true，再交给 object_destroy。计时过程中按场景检查全部对象的计数。五次启动必须独立完成，原始结果审计还会检查各次相对地址是否相同。

## 适用范围

这是一项私有 ABI 实验。编辑器的内存前缀和调试符号是不同的东西。定位过程无需 PDB、DWARF、dSYM 或符号表，但当前边界判定依赖带 DEBUG_ENABLED 的原生编辑器内存布局。普通 release 导出模板、自定义编译器、其他引擎版本及启用不同指针表示的目标不在验证范围内。不能在未经验证的分配器上直接读前缀，也不能把表中的相对地址当成跨构建常量。

探针在检测到布局不符时终止该次测量。产品实现应先验证构建与布局前提，无法确认时使用官方接口。可在同一构建的所有对象间复用已验证的偏移和函数指针，在每次加载新引擎进程时重新定位。私有成员表示、原子类型的二进制兼容和以普通函数指针传递 this 都超出了 GDExtension 稳定 ABI 的承诺。

[Godot 4.8 的原始实现](https://github.com/godotengine/godot/blob/4.8-stable/core/object/ref_counted.cpp#L74-L135) 在低计数时通知脚本、扩展和实例绑定。引用数为零时不可复活。最后一次释放还需要尊重销毁否决和等待在途释放。快速减引用绕过了 dereference_count 的递增递减，CAS 仅保证单个字段的条件更新。没有验证并发释放、脚本重入、销毁否决、溢出或弱指针升级。这些情形继续使用引擎语义。所有快速路径都要求有独立的强引用保障指针的有效性。仅凭 ObjectID 或一次存活查询无法建立这个条件。

## 复现与审计

在仓库根目录执行下列命令。在线复测需要本机 Python 3.9+、curl、对应原生编译器，以及能够下载 Godot 发行包的网络。Windows 可在 Git Bash 中将 python3 替换为 python。

```bash
# 仅使用已归档的证据重新计算并验证表格，无需 Godot 或联网
python3 refcount/analysis/audit.py

# 可选，在 Linux 或 macOS 上用合成数据测试唯一匹配和四类拒绝条件
python3 refcount/analysis/test_locator.py

# 重新下载校验过的编辑器、生成头文件、构建并在当前原生目标执行
python3 refcount/build.py
python3 refcount/run.py "$(cat refcount/runtime/engine.txt)" linux-x64
```

第二个命令组最后的标签按当前环境替换为 linux-x64、linux-arm64、windows-x64、windows-arm64、macos-x64 或 macos-arm64。原生运行结果写入 refcount/results/，不会覆盖归档证据。不要在普通游戏中加载本实验扩展。
