# Godot 4.8 RefCounted 编辑器与导出模板实测

同一份原生 GDExtension 在 Windows、Linux、macOS 的 x64 和 ARM64 上分别运行于官方编辑器、Debug 导出模板和 Release 导出模板。定位过程不读取内存分配器前缀，也不需要调试符号、指令解码或预存函数地址。只测单线程、无并发修改的对象引用管理。

- [完整结果和每个目标的原始产物链接](analysis/templates/RESULTS.md)
- [计时汇总](analysis/templates/summary.csv)、[同进程配对比较](analysis/templates/paired.csv)、[定位表](analysis/templates/layout.csv)
- [工作流](../.github/workflows/refcount.yml)、[构建](build.py)、[采样](run.py)、[定位](locator.hpp)、[计时](probe.cpp)
- [上一轮编辑器专测](https://github.com/script-gd/probe-env/tree/334833389f6b03fabadb860b12545d6f0f06659e/refcount) 保留供历史对照。新结果使用同一台 runner 重新测量的编辑器基线。

## 实测结论

[六平台 GitHub Actions 主运行](https://github.com/script-gd/probe-env/actions/runs/52291184146) 覆盖 18 个引擎构建。90 个独立计时进程、486 组、48,600 个原始样本均已从日志复算。每份编辑器的二进制 SHA-256、成员指针位置、引用计数偏移与三个函数的相对地址均和[上一轮](analysis/RESULTS.md)相符。旧偏移和地址未作为本轮输入。

以下是 10 万对象随机混合访问时的每对加减引用耗时，单位 ns。起始 RC 为 1 和 2 的对象各半。前三个耗时列均为 counted，最后两个耗时列为同机 Release 的对照。相对官方倍数为 Release 下 ptrcall 耗时除以 counted 耗时。

| 平台 | 编辑器 | Debug | Release | Release ptrcall | Release 直调 | 相对官方 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Windows x64 | 24.08 | 22.42 | 20.56 | 29.13 | 21.92 | 1.42× |
| Windows ARM64 | 56.77 | 46.79 | 41.29 | 43.42 | 34.36 | 1.05× |
| Linux x64 | 30.59 | 30.58 | 24.36 | 36.29 | 27.53 | 1.49× |
| Linux ARM64 | 32.83 | 33.92 | 30.29 | 46.87 | 31.68 | 1.55× |
| macOS x64 | 107.71 | 108.65 | 112.19 | 155.87 | 126.27 | 1.39× |
| macOS ARM64 | 66.82 | 63.89 | 33.77 | 36.80 | 31.71 | 1.09× |

- Release 混合负载下，30 个进程中 counted 全部快于 ptrcall。与直接调用引擎函数相比，三个 x64 平台各胜出 5 次，Linux ARM64 胜出 3 次，macOS ARM64 胜出 1 次，Windows ARM64 胜出 0 次。后两者优先考虑直调，Linux ARM64 的小幅优势还需要具体项目验证。
- 与不维护在途计数的 hybrid 相比，Release 中 counted 在混合负载的耗时增加 4.9%～29.7%。当所有对象均走 2→3→2 快速路径时，随机访问增幅为 20.9%～134.7%，同一热对象为 6.0%～75.3%。这反映整个路径的差异，包括代码生成与访存效应，不能单独归因于指令延迟。
- 全部对象起始 RC=1 时两个版本都会调用原函数，额外两次原子操作不会执行。三个 ARM64 平台在该 Release 随机场景下，counted 均慢于公开接口。GDCC 应根据真实所有权和访问分布选择实现，不能仅按 CPU 指令集选择。

![各场景增加在途计数后的耗时变化](analysis/templates/counter-cost.svg)

## 如何在没有分配前缀时定位

### 找到原函数

用公开的 [classdb_get_method_bind](https://github.com/godotengine/godot/blob/4.8-stable/core/extension/gdextension_interface.cpp#L1633-L1655) 取得 reference、unreference、init_ref 和 get_reference_count 四个绑定。前三者是同一个类上的非虚 bool()，最后一个是 int() const。Godot 4.8 的 [MethodBindTR / MethodBindTRC](https://github.com/godotengine/godot/blob/4.8-stable/core/object/method_bind_common.h#L215-L314) 在基类之后保存成员函数指针。

本实验按照 [MethodBind 的公开源码](https://github.com/godotengine/godot/blob/4.8-stable/core/object/method_bind.h#L38-L56) 定义 64 位公共字段布局。运行时用 [Main.gd](Main.gd) 的引擎特性校验实际构建，编辑器和 Debug 还需计入一个参数名向量。由此计算成员指针的位置，在绑定对象内做正向读取。校验三个相同签名的虚表地址一致、四个函数互异、this 调整为零、入口均位于主程序代码段。Windows 使用 PE 可执行节，Linux 使用 ELF 可执行 PT_LOAD，macOS 使用 Mach-O 的 __TEXT,__text。最后通过直接调用和公开 getter 检查计数方向、返回值与回调行为。

这个方案仍依赖 Godot 4.8 的两种私有 MethodBind 布局。它消除了对内存分配器的依赖，没有消除对 C++ ABI 的依赖。表里的 RVA 是每次启动测得的输出，不能作为其他构建的输入。

### 用两个临时对象识别两个计数器

[Theme](https://github.com/godotengine/godot/blob/4.8-stable/scene/resources/theme.h#L39-L118) 经 Resource 继承自 RefCounted。它有 9 个内嵌 [HashMap](https://github.com/godotengine/godot/blob/4.8-stable/core/templates/hash_map.h#L62-L85)，每个至少包含 4 个指针和两个 32 位整数。仅这些成员在上述 64 位构建中就占至少 360 字节。探针只在两个**原生 Theme** 对象起始的 360 字节内读取对齐候选项。该下界不能用于扫描普通 RefCounted。后者只在定位成功后读取两个已验证字段。

1. 通过 classdb_construct_object3 创建独立对象 A、B，发送 POSTINITIALIZE。各自已有一份强引用。用 object_get_instance_binding 为两者注册引用变更回调。
2. 仅通过官方 ptrcall 将计数对依次变为 (1,1)、(2,1)、(2,2)、(2,3)、(1,3)、(1,2)、(1,1)。每一步先用公开 getter 核验，保留两个对象上均符合全部轨迹的字段。
3. 同时筛选 dereference_count。每步操作完成后两者都应为 0。在 1→2 增加回调中两者都为 0，在 2→1 减少回调中仅操作对象为 1。回调中不调用引擎。整个发现过程对候选字段只读。
4. 两种字段必须各有唯一候选，并且符合 [RefCounted 的字段顺序](https://github.com/godotengine/godot/blob/4.8-stable/core/object/ref_counted.h#L36-L55)。pending 与 rc 相距两个 32 位计数器，中间是 refcount_init。这个关系只用于二次确认。释放 Theme 后再以普通 RefCounted 交叉检查。

### 比较的六种方法

| 方法 | 做法 |
| --- | --- |
| ptrcall | 预缓存 MethodBind 和接口函数指针，作为公开接口基线。 |
| engine | 直接调用已验证的原始成员函数，保留 Godot 内部逻辑。 |
| guarded | 尝试条件 CAS，其他情况或 CAS 失败回退 ptrcall。 |
| hybrid | 与 guarded 相同，回退改为 engine。快速减引用时不维护 dereference_count。 |
| counted | 在 hybrid 的 CAS 减引用尝试前后维护 dereference_count。 |
| pinned | 仅在另有两份强引用完整覆盖整个测量时执行原子加减，省去返回值检查。 |

计数器操作使用与 [SafeNumeric](https://github.com/godotengine/godot/blob/4.8-stable/core/templates/safe_refcount.h#L73-L87) 一致的 acquire 读取和 acq_rel 读改写。只有增加前 RC ≥ 2 且不会溢出、减少前 RC ≥ 3 才尝试相应的快速路径。下列为 counted 的减引用逻辑，调用方必须已经持有强引用。

```cpp
auto n = rc.load(std::memory_order_acquire);
if (n >= 3) {
    pending.fetch_add(1, std::memory_order_acq_rel);
    bool ok = rc.compare_exchange_strong(n, n-1, std::memory_order_acq_rel);
    pending.fetch_sub(1, std::memory_order_acq_rel);
    if (ok) return false;
}
return direct_unref(object);
```

CAS 成功后引用数至少为 2，无需销毁。注销后不再触碰对象。CAS 失败时必须先注销，再回退原函数，避免最后一次释放在引擎中等待自己尚未注销的计数。低引用数由 [引擎原函数](https://github.com/godotengine/godot/blob/4.8-stable/core/object/ref_counted.cpp#L74-L135) 负责回调、销毁判定和等待。`try_counted` 的额外测试强制传入过期预期值以触发失败，随后验证成功路径与最终释放。低计数通知在 1→2→1 时为增加和减少各一次，在 2→3→2 时均为零。所有方法均在计时前验证。

## 如何解读计时

每个目标校验官方发行包 SHA-256，从 4.8 stable 的同一个 TPZ 中提取对应的 Debug 和 Release 桌面模板。macOS 使用其中的通用二进制并校验目标切片。每台 runner 只编译一次动态库，复制到两个模板的同构项目旁，直接启动模板运行松散项目文件，不经过导出打包、资源导入或脚本字节码转换。启动前检查引擎版本、架构、编辑器或模板标志，拒绝把编辑器当成导出模板。测试在 GDExtension 初始化函数内同步执行，排除项目启动和文件加载时间。

每个构建先做一次只校验不计时的启动，再轮换执行 5 个独立计时进程。每次创建 100,000 个普通原生 RefCounted。计时对象上没有脚本和实例绑定。hot 反复访问同一个对象，random 打乱全部对象后顺序遍历。起始 RC 为 1 或 2，mix 恰好各有 50,000 个。所有方法共用同一访问序列，固定随机种子，不同 C++ 标准库生成的排列可不同。每个场景预热一轮，然后轮换起始方法进行 20 轮测量，每轮 400,000 对加减引用。计时包含循环与布尔结果累加，排除方法解析、前后计数校验和最终销毁。Linux 绑定单个可用逻辑 CPU，Windows 和 macOS 使用系统调度。

所有汇总值先取单进程各组 20 轮中位数，再取五个进程中位数的中位数。只在同一平台同一组内比较。混合分布是人工构造的，实际收益取决于引用计数分布、对象局部性、回调及机器负载。同一进程的两个方法也分时运行，差值包含代码布局和测量噪声。

## 适用范围

探针只支持已校验的官方 4.8 桌面构建。定位验证失败时中止测量，以免误报为优化成功。产品应在进入私有路径前验证适用性，未经验证的版本、编译配置和对象统一使用受支持的接口。结果没有验证并发销毁、脚本重入、销毁否决、计数溢出或弱引用升级。维护在途计数可补上快速路径省略的一项引擎操作，单线程性能测试无法证明线程安全。没有强引用保障的裸指针仍然不适用。

## 复现

仓库根目录下使用 Python 3.9+。重新计算归档结果无需 Godot，重新测量需要原生 C++17 编译器、curl 和访问 GitHub 发布包的网络。

```bash
# 校验归档哈希、所有进程日志、CSV 和中位数，重新生成新报告
python3 refcount/analysis/report_templates.py
# Linux 或 macOS 下运行无前缀布局测试
python3 refcount/analysis/test_locator.py
# 当前主机重新测量，将最后的参数替换为对应平台名
python3 refcount/build.py
python3 refcount/run.py --matrix linux-x64
```

平台名为 windows-x64、windows-arm64、linux-x64、linux-arm64、macos-x64 或 macos-arm64。Windows 可用 Git Bash 和 python。新测量写入 refcount/results/，不覆盖已归档数据。
