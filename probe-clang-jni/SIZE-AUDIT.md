# GDCC 嵌入式 Clang + LLD：发行体积拆分与裁剪审计

固定范围：LLVM/Clang/LLD 20.1.8、Zig 0.15.2、最终三 Support 编译单元补丁，支持 C23、目标程序 -O2、不启用目标 LTO，以及 Windows/Linux/macOS × x86-64/AArch64 六个目标。此报告不把开发静态库全集、编译器 JNI 共享库、交叉目标资源、最终生成的 GDExtension 库或进程内存混为同一指标。1 MiB = 1,048,576 B。

## 既有实际基线

前置验证已经证明五个宿主完整构建六目标，普通 JVM 和三个独立 fatal JVM 通过；参见 [FINAL-VALIDATION.md](llvm-patches/FINAL-VALIDATION.md)。

| Native host | JNI 原始文件 (B) | MiB | 库存包 CPU 后端数 |
|---|---:|---:|---:|
| Linux x64 | 196,961,944 | 187.84 | 22 |
| macOS 15 x64 | 182,728,368 | 174.26 | 20 |
| macOS 15 ARM64 | 172,271,168 | 164.29 | 20 |
| Windows x64 | 101,143,040 | 96.46 | 7 |
| Windows ARM64 | 81,838,592 | 78.05 | 3 |

证据：[Linux](https://github.com/script-gd/probe-env/actions/runs/46453364597/job/141969938821)、[macOS](https://github.com/script-gd/probe-env/actions/runs/46451637119)、[Windows](https://github.com/script-gd/probe-env/actions/runs/46454544056)。这不是各平台同配置 LLVM 源码构建；不能归咎于 PE/ELF/Mach-O 格式本身。Mac/Linux 仍依赖宿主动态系统库，Windows 静态 /MT CRT；三者均不应额外依赖库存 LLVM/Clang/LLD。

## Windows：完整现有 map

PE section 文件数据由实际 MSVC map 与文件头对齐反推，总数与 CI DLL 文件字节一致。BSS 零填充不计磁盘。

| Section | x64 B | ARM64 B |
|---|---:|---:|
| .text | 70,484,992 | 60,201,984 |
| .rdata | 28,425,728 | 19,864,576 |
| .data | 509,440 | 496,640 |
| .pdata | 1,116,672 | 687,104 |
| .reloc | 604,160 | 586,240 |
| .rsrc | 512 | 512 |
| .fptable | 512 | 512 |
| PE headers | 1,024 | 1,024 |
| 总计 | 101,143,040 | 81,838,592 |

下面是 map 中代码和主要数据根据同一 section 内相邻符号地址的区间归属估算，尽量排除 ICF 重复归属；不等于 archive 原始大小、精确函数大小，也不等于可删除量。

| Component | x64 MiB | ARM64 MiB |
|---|---:|---:|
| Clang | 30.47 | 27.65 |
| LLVM 优化/分析 | 13.36 | 12.20 |
| LLVM 通用 CodeGen、DAG、GlobalISel、AsmPrinter | 8.37 | 7.36 |
| LLVM Core/Support 等其他模块 | 6.48 | 6.28 |
| X86 后端 | 7.73 | 6.98 |
| AArch64 后端 | 7.32 | 6.81 |
| **其他 CPU 后端** | **14.88** | **3.12** |
| LLD | 3.52 | 3.22 |
| LLVM debug support | 0.83 | 0.91 |
| Windows/CRT | 0.54 | 0.53 |
| LLVM optional frontend | 0.42 | 0.36 |
| libxml2 | 0.32 | 0.30 |
| JNI bridge | 0.04 | 0.04 |
| 共享/归属不明 | 0.41 | 0.34 |
| 额外 PE 元数据、对齐及文件头（差额） | 1.79 | 1.96 |

Clang x64 最大五个库：Sema 9.71、CodeGen 5.06、AST 4.83、Basic 4.03、Driver 2.34 MiB。LLVM 优化/分析仍须保留以维持 GDCC -O2。其他后端 x64 中 RISCV 8.97、ARM32 3.52、NVPTX 1.27、WebAssembly 0.79、BPF 0.33 MiB。ARM64 只多 ARM32。JNI 不足 50 KiB；Java-JNI 本身不是裁剪重点。

Windows 已经基本没有可剥除的 DWARF/COFF 静态符号；不要以 PDB 的单独占用计算 DLL savings。

## Linux / macOS 既有证据的边界

Linux 实际动态表记录 .rela.dyn 14,328,528 B（13.665 MiB），其中 585,982 个相对重定位共 14,063,568 B；.dynamic 文件偏移之后的文件尾部 26.965 MiB **不是全为调试信息**。旧日志没有完整 native sections/map，只有少量补丁成员示例。RELR 可压缩相对重定位，glibc 2.36 起支持，单独以兼容性变体测量，不作为老系统默认版本。

Mac 实际开发归档读取结果：x64/ARM64 LLVM 全部静态归档 226.98/221.71 MiB；18 个不需要的后端归档 84.82/82.32 MiB 毛体积（AMDGPU 30.59/29.68、RISCV 13.17/13.09、Hexagon 7.65/7.47、ARM 6.80/6.60）。**不是 dylib 中的可裁剪体积**。旧产物使用 conda zlib/zstd/libxml2/libc++，RPATH 不是可直接发布的运行库布局；仍需单独处理这些动态依赖。Mac 无 -dead_strip，且需保留代码签名。

## 新的同条件文件审计

[Size audit workflow](https://github.com/script-gd/probe-env/actions/runs/46467791532)，[workflow definition](../.github/workflows/clang-lld-jni-size.yml)；每一平台 x64 构建同一桥和补丁，用 `audit_native_size.py` 读取实际 PE/ELF/Mach-O section、文件字节和 ZIP Deflate 长度，用 `audit_link_map.py` 解析完整 map。

变体 baseline、strip debug、strip unneeded（Mac strip -S / -S -x + 重新签名）、GC/ICF、两后端注册消融、Linux RELR。两后端消融仅用空注册函数阻止从库存 SDK 提取多余后端 archive；它**不是**真正两后端 release SDK，生成配置头与其他代码仍可能包含被禁目标。要求最终源码构建才可发行。选择最小非 RELR 库做宿主实际 GDCC fixture、JVM JIT/GC、三类 fatal 回归；这次审计的验证范围是每宿主本机目标，不是重新跑完整 6×6 目标矩阵。

### Linux x64（CI 完成并通过）

| 字节组成 | 原始 B | 原始 MiB | 占比 |
|---|---:|---:|---:|
| 代码 | 86,794,640 | 82.77 | 44.07% |
| 只读数据 | 48,440,616 | 46.20 | 24.59% |
| 静态符号/字符串表 | 27,419,983 | 26.15 | 13.92% |
| 重定位 | 14,337,888 | 13.67 | 7.28% |
| 可写数据 | 10,256,484 | 9.78 | 5.21% |
| unwind/exception | 9,149,572 | 8.73 | 4.65% |
| debug | 515,739 | 0.49 | 0.26% |

文件总计 196,961,944 B（187.84 MiB，另有少数 metadata、headers）。完整 map 对实际 input section 归属 195,546,443 B：Clang 33.23 MiB、LLVM common 37.05 MiB、X86 8.23、AArch64 7.62、其他 LLVM 后端 50.93、LLD 3.92、linker synthesized 45.49（含 strtab、symtab、reloc、合并 rodata 等；不能与 section 表重复相加）。多余后端中，只读数据达 32,600,539 B、代码 15,598,862 B；因此去除后端不仅是删除生成机器指令的函数。

| 变体 | 原始字节 | compact B | compact MiB | compact ZIP MiB |
|---|---:|---:|---:|---:|
| baseline | 196,961,944 | 169,025,880 | 161.20 | 50.20 |
| GC/ICF | 187,940,224 | 162,566,344 | 155.04 | 48.26 |
| GC/ICF + 两后端注册消融 | 123,727,776 | 103,195,912 | **98.42** | **35.23** |
| GC/ICF + RELR（仍有其他后端） | 174,460,840 | 149,086,960 | 142.18 | 47.10 |

仅 `--strip-debug` 降 572,160 B；真正节约 26.64 MiB 的是 `--strip-unneeded`。GC/ICF 在 strip 基础再省 6.16 MiB，双后端消融进一步省 56.62 MiB，总降 47.61%。消融 map 其他 LLVM target backend 的贡献为 0。RELR 独立对比 GC 可省 13,479,384 B（12.85 MiB），但未和双后端消融组合，不应直接叠加。Linux compact 103,195,912 B 成功完成本机 GDCC、Godot、HotSpot JIT 与三个独立 fatal 过程的信号快照验证。

证据：[Linux job](https://github.com/script-gd/probe-env/actions/runs/46467791532/job/142021122837)、[artifact](https://github.com/script-gd/probe-env/actions/runs/46467791532/artifacts/15401113456)。

### Windows x64（CI 完成并通过）

实际 PE section 字节与既有 map 反推完全一致。原始/strip-debug/strip-unneeded/REF+ICF 体积全部为 101,143,040 B。此 Release 已有 linker GC/ICF，不存在 Linux 那样的符号表空间。

| 变体 | 原始 B | compact B | compact MiB | compact ZIP MiB |
|---|---:|---:|---:|---:|
| baseline | 101,143,040 | 101,143,040 | 96.46 | 36.89 |
| REF/ICF | 101,143,040 | 101,143,040 | 96.46 | 36.89 |
| REF/ICF + 两后端注册消融 | 85,453,824 | 85,453,824 | **81.50** | **33.12** |

双后端消融减少 15,689,216 B（14.96 MiB，15.51%），与既有 Windows map 14.87 MiB 的额外后端估算接近。代码减少 4,922,880 B，只读数据减少 10,664,960 B；主要收益仍然是生成表。精简 DLL 已通过本机实际 GDCC、Godot、正常 JIT JVM 与三类 fatal 回归。

证据：[Windows job](https://github.com/script-gd/probe-env/actions/runs/46467791532/job/142021123342)、[artifact](https://github.com/script-gd/probe-env/actions/runs/46467791532/artifacts/15401333521)。

### macOS x64（CI 完成并通过）

| 字节组成 | 原始 B | 原始 MiB |
|---|---:|---:|
| 代码 | 96,512,198 | 92.04 |
| 只读数据 | 55,079,520 | 52.53 |
| __LINKEDIT | 30,422,704 | 29.01 |
| unwind/exception | 371,956 | 0.35 |
| 可写数据 | 323,868 | 0.31 |
| 文件头/对齐等 | 18,122 | 0.02 |

__LINKEDIT 的子区域包含符号表 3,857,392 B、字符串表 24,538,632 B 和签名 1,434,656 B（不重复计入总大小）。没有独立的大 DWARF section，单独 strip -S 后尺寸仅因重签名改变 16 B；strip -S -x 才节约 27.27 MiB。保留 JNI 唯一出口及有效代码签名。

| 变体 | 原始 B | compact B | compact MiB | compact ZIP MiB |
|---|---:|---:|---:|---:|
| baseline | 182,728,368 | 154,130,144 | 146.99 | 49.11 |
| dead_strip | 175,312,592 | 149,317,328 | 142.40 | 47.58 |
| dead_strip + 两后端注册消融 | 115,519,392 | 94,918,768 | **90.52** | **34.87** |

总降 87,809,600 B（48.05%）。仅双后端消融在 GC + strip 基础省 51.88 MiB。Apple map 是 live symbol ranges 的归属下界，原版归属 152,258,734 B，Clang 36.95 MiB、LLVM common 35.80、X86 8.29、AArch64 7.98、其他后端 51.63、LLD 4.17、JNI 0.020；未归属的 linkedit、对齐等不能分配给任何 archive。消融 map 中其他 LLVM 后端归属降至 0。精简 dylib 代码签名、原生 GDCC/Godot、普通 JNI 和三类 fatal 通过。

证据：[macOS job](https://github.com/script-gd/probe-env/actions/runs/46467791532/job/142021123294)、[artifact](https://github.com/script-gd/probe-env/actions/runs/46467791532/artifacts/15401034624)。

### 三平台横向比较

| x64 宿主 | 原始 MiB | strip MiB | strip+GC MiB | 双后端消融+strip+GC MiB | ZIP (原始→精简) MiB | 原始文件降幅 |
|---|---:|---:|---:|---:|---:|---:|
| Linux | 187.84 | 161.20 | 155.04 | **98.42** | 54.60→35.23 | 47.61% |
| Windows | 96.46 | 96.46 | 96.46 | **81.50** | 36.89→33.12 | 15.51% |
| macOS | 174.26 | 146.99 | 142.40 | **90.52** | 52.97→34.87 | 48.05% |

三任务均成功，选定变体全部仅保留两种 LLVM 后端的实际 map 贡献，均通过本机目标 fixture；不是完整六目标矩阵。压缩是 ZIP Deflate Level 6 实际测量，不是原生文件可被直接压缩加载。

这给出基于预编译 Release SDK 的双后端原型单宿主体积约 **81–99 MiB**、单库下载约 **33–36 MiB** 的真实参照。未测 MinSizeRel、全量源码 ThinLTO 与进一步前端手术，不承诺更小的数字。ARM64 此轮未重复消融；已有基线及 Windows ARM64 map 仍有效。



## 优先级及实际源码依据

### 1. 两个目标后端

JNI 桥显式注册两后端并不足够：LLD 的 [ELF Driver](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/lld/ELF/Driver.cpp#L352-L355)、[COFF Driver](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/lld/COFF/Driver.cpp#L1475-L1479)、[Mach-O Driver](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/lld/MachO/Driver.cpp#L604-L607) 均调用 InitializeAllTargets 等函数，为 LTO 初始化所有构建的后端。完整的静态依赖图并不等于所有档案被装入，但这些初始化的引用确实将多余后端链接进去。

源级构建限制 `LLVM_TARGETS_TO_BUILD=X86;AArch64` 后保留三种目标文件格式和两种 CPU 架构即可，不牺牲 GDCC 六目标交叉编译。Windows x64 原 map 粗略外推约 81.6 MiB，实测消融为 81.50 MiB；ARM64 仅根据 map 外推约 74.9 MiB，未实际重链。

### 2. 编译器自身最小化配置（与目标代码 -O2 区别）

保持原有三单元补丁，第一阶段建议统一源码构建：

```sh
-DLLVM_ENABLE_PROJECTS='clang;lld'
-DLLVM_TARGETS_TO_BUILD='X86;AArch64'
-DLLVM_EXPERIMENTAL_TARGETS_TO_BUILD=''
-DBUILD_SHARED_LIBS=OFF
-DLLVM_BUILD_LLVM_DYLIB=OFF
-DLLVM_LINK_LLVM_DYLIB=OFF
-DCLANG_LINK_CLANG_DYLIB=OFF
-DLLVM_ENABLE_PIC=ON
-DLLVM_ENABLE_ASSERTIONS=OFF
-DLLVM_ENABLE_RTTI=OFF
-DLLVM_ENABLE_EH=OFF
-DLLVM_ENABLE_PLUGINS=OFF
-DLLVM_INCLUDE_TESTS=OFF
-DLLVM_INCLUDE_BENCHMARKS=OFF
-DLLVM_INCLUDE_EXAMPLES=OFF
-DLLVM_INCLUDE_DOCS=OFF
-DLLVM_ENABLE_BINDINGS=OFF
-DLLVM_ENABLE_DUMP=OFF
-DCMAKE_BUILD_TYPE=MinSizeRel
```

不将工具/测试不构建的节约误计为 JNI 体积：不少从未进入最终链接。当前现有 CMake 需要 llvm-config，暂时保留。Windows /MT 一致；源级试验 -Oz、ThinLTO（宿主编译器）须统一所有目标归档和构建器。宿主 MinSizeRel、ThinLTO 与被编译程序的 -O2/-fno-lto 独立。对比 JNI 编译吞吐、内存和回归。不要删除原生 unwind tables、线程支持、JVM 补丁或 JNI 自身异常支持。

- Linux `-Wl,--gc-sections,--icf=safe`，strip 静态符号并单独保存 debug。
- macOS `-Wl,-dead_strip`，外置 dSYM，strip 保留 JNI 导出并重新签名。
- Windows /OPT:REF /OPT:ICF，Release 通常已默认开启，PDB 独立产出。

上游文档：[CMake](https://llvm.org/docs/CMake.html)、[Build distribution size](https://llvm.org/docs/BuildingADistribution.html)，[glibc 2.36](https://lists.gnu.org/archive/html/info-gnu/2022-08/msg00000.html)。

### 3. 前端裁剪（第二阶段，需维护补丁）

Clang 仍包含不支持的架构的 frontend target ABI/builtin、Sema、派发、语言选项和诊断。Windows ARM64 SDK 本来就没有 RISC-V LLVM 后端，仍可从 map 识别出约 0.49 MiB RISCV 专名 Clang 对象和约 0.51 MiB EmitRISCVBuiltinExpr 区间。Mac x64/ARM64 其他架构 clangBasic Target 归档成员毛体积 2.82/3.34 MiB，CodeGen Target 0.62/0.58 MiB。

可限定 clangBasic Targets.cpp、CodeGenModule.cpp、CGBuiltin.cpp、SemaChecking.cpp 及 Sema 初始化路径。需要继续保留 AArch64 与 ARM 公用辅助及全部三种 OS ABI。LLD ELF Target.cpp 自身其他 e_machine 的重定位实现仍存在。

固定 cc1 接口减少 clangDriver（Windows 归属 2.34/2.18 MiB），但 clangFrontend/CompilerInvocation 有 Driver 路径及参数表依赖，不是仅省去 Bridge::BuildCompilation 即可。

Clang 没有官方 C-only 开关。C++ parser/Sema/AST/CodeGen 与 C/C23/Clang 扩展共享；Windows map 名为 CXX/模板/重载等对象 4.58/3.21 MiB；Linux 已双后端消融后的 map 39 个同类命名成员仍占 4,510,239 B（4.30 MiB），是候选归属而不是削减量。CodeGenModule 对纯 C 也构造 ABI；overloadable 和 ABI helpers 等须保留。另 OpenMP 相关命名对象 1.91/1.84 MiB，ObjC 0.67/0.68 MiB；宏/生成表、混合语义与跨模块引用须独立处理。

更清晰的候选：Clang 20 实验性 ByteCode 常量解释器（归档 28 个对象 4.95/5.08 MiB 毛体积），拒绝开启实验选项并在 ExprConstant/ASTContext 解耦，保留经典 C23 常量求值。静态 analyzer、ARCMT、PCH/modules、CUDA/HIP、HLSL 等按功能契约逐个量化。完全不启用前端模块的 CMake 项主要节约 SDK 构建与安装量。

### 4. 不要优先移除几乎未链接模块

Linux 双后端消融 map 中 Polly/PollyISL 仍占 2,397,699 B（2.29 MiB）；源码构建只启用 clang;lld，可去除 Polly，再检验 O2 输出/性能。Windows map 中 Orc/JIT/Interpreter/RuntimeDyld 无贡献，MCDisassembler 112/88 B，LLVMLTO 0.123/0.114 MiB，三个 LLD LTO.cpp 合计 0.050/0.042 MiB，Native PDB 约 0.25 MiB，DWARF 0.41/0.47 MiB。将 LLVM 优化、IR、BitcodeReader/Writer 一起裁掉会破坏目标 -O2 或共享基础设施，不能按包名相减。

三个 LLD 链接格式必须保留（MinGW driver 适配现有 Zig Windows 参数）；LLD 仅 3.52/3.22 MiB，比 Clang/backend 边际更小。可限制各格式目标，拒绝 LTO 插件/bitcode 输入，作为后续小范围源码补丁，而不是首选。

关闭 XML2（Windows map 0.32/0.30 MiB，并可减少约 678 个意外 XML 导出；manifest 合并不支持，避免外部 helper 回退）、zstd/zlib（压缩目标对象与 DWARF 输入能力受限），必须在真实 SDK/第三方库契约下测试。Linux libxml2 还实际引入 ICU 等动态依赖；不比较 DLL 单体和 Linux/mac 外部依赖分发总量而混淆结果。不要用压缩 native 文件作为加载格式；压缩 JAR 下载、提取加载即可。

## Zig 交叉资源：确定且独立的节省空间

现有六目标 pack summary（不含独立 Clang compiler resource headers）：

| 目标 | 头文件 B | 链接资源 B | 总 B |
|---|---:|---:|---:|
| Linux x64 | 9,306,429 | 554,164 | 9,860,593 |
| Linux ARM64 | 9,171,524 | 539,124 | 9,710,648 |
| Windows x64 | 67,577,044 | 5,864,568 | 73,441,612 |
| Windows ARM64 | 67,577,044 | 5,761,332 | 73,338,376 |
| macOS x64 | 6,443,571 | 545,521 | 6,989,092 |
| macOS ARM64 | 6,443,571 | 544,257 | 6,987,828 |
| 总计 | | | 180,328,149 |

共享相同 Zig 源目录的 Windows any-windows-any、macOS any-macos-any，以及 SHA-256 相同 libSystem.tbd / SDKSettings.json，可节省 74,348,488 B（70.904 MiB，41.23%），资源去重后 <= 101.070 MiB，不改六目标内容。Linux generic-glibc 和 any-linux-any 尚有额外共享空间；旧日志未拆出大小，故未计入。

Zig glibc .so 链接桩和 Mac .tbd 不是真正运行时 libc，不作为运行库发行。Windows 最大 runtime libmingw32.lib 3.43 MB / 3.32 MB，其惰性成员抽取不意味着可按 fixture 随意删减。

建议按统一路径或 SHA manifest 去重、按宿主 classifier 发布 native engine、按目标独立发布/延迟提取交叉 sysroot；资源以 JAR/ZIP 压缩计算实际下载，磁盘解压占用单列。单个精简引擎加六套确定去重后的 target pack 约 182.6–199.5 MiB 未压缩（不含 compiler resource headers 和宿主非系统依赖；未计 Linux 进一步共享）；单一目标的 pack 可按需安装。标准 C 与合法扩展的系统头默认完整；可用 -M/-MD（不是 -MMD）统计 GDCC 所有真实 TU 和配置的系统头传递闭包，定义只保证 GDCC 生成 C 的 minimal profile，完整 Win32 SDK 作为可选模块。若允许任意 C 用户代码，不应仅据单份 fixture 删除 SDK。

生成的 GDExtension 约 0.75–1.1 MiB，与编译器引擎自身体积无关。
