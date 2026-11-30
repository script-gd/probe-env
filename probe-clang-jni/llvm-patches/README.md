# LLVM 20.1.8 专用嵌入模式（GDCC/JNI）

补丁固定针对 [llvmorg-20.1.8](https://github.com/llvm/llvm-project/tree/llvmorg-20.1.8)。
目标是在 **不替换 JVM 的进程级信号/异常处理器** 的前提下，保留 LLVM
与 LLD 的显式退出控制流，避免普通诊断与已知内部 fatal 直接终止 JVM。
它不是任意原生崩溃的隔离方案。

## 最小改造范围

| 补丁 | 上游源码 | 要点 |
|---|---|---|
| `0001-explicit-exit-only.patch` | `llvm/lib/Support/CrashRecoveryContext.cpp` | 保留 CRC TLS、RunSafely、HandleExit 和嵌套上下文；不安装 POSIX signal/Win VEH。Windows MSVC 也改为纯 setjmp/longjmp，避免 HotSpot ARM64 提前捕获合成 SEH |
| `0002-no-process-signal-hooks.patch` | `llvm/lib/Support/{Unix,Windows}/Signals.inc` | 关闭自动安装 signal、sigaltstack、Mach exception port、Windows UEF/console/CRT 错误处理器的入口，保留正常文件清理登记及 Windows 原锁协议 |
| 同一补丁 | `llvm/lib/Support/{Unix,Windows}/Process.inc` | `PreventCoreFiles` 不再更改宿主的全局 crash/error mode |

三个需要重新编译的 translation units：

- `CrashRecoveryContext.cpp`
- `Signals.cpp`
- `Process.cpp`

最终两个补丁共 73 行新增、9 行删除（5 个上游源码文件）。
所有改动由 **`LLVM_GDCC_EMBEDDED=1`** 控制。不定义宏或者定义为零，
上游 CLI 行为不变。不修改 LLVM 的公开 CRC ABI、Clang frontend、LLD
driver API、JNI 协议、目标资源包格式。

源码依据：

- [CrashRecoveryContext.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/lib/Support/CrashRecoveryContext.cpp)：
  Unix Enable 注册进程级 signal handlers；HandleExit 可直接跳转，不需要 OS signal。
- [Unix/Signals.inc](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/lib/Support/Unix/Signals.inc#L291-L339)：
  RegisterHandlers 可被普通 TempFile 路径调用；仅禁用 CRC 不足。
- [Windows/Signals.inc](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/lib/Support/Windows/Signals.inc#L443-L536)：
  RegisterHandler 安装 UEF / console handler，DisableSystemDialogsOnCrash
  改变 CRT SIGABRT、abort 行为及进程 error mode。
- [Process.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/lib/Support/Process.cpp#L110-L118)：
  Process::Exit 优先使用当前 CRC，因此无需改变它的公开接口。
- [LLD DriverDispatcher.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/lld/Common/DriverDispatcher.cpp#L178-L202)：
  LLD 通过两个 CRC 捕获链接器 fatal 与清理错误，并给出 canRunAgain。
- [LLVM shared library CMake](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/tools/llvm-shlib/CMakeLists.txt#L62-L70)：
  ELF 的单体共享 LLVM 使用 -Bsymbolic-functions，不能用 LD_PRELOAD 或 JNI
  同名符号可靠替换内部函数调用。

## 显式退出是不同于崩溃的控制流

所有平台（包括 MSVC Windows）：启用模式后保留 setjmp 保护点和
CRC TLS，HandleExit 调用现有 HandleCrash，然后 longjmp；不安装
signal / VEH，不主动调用 RaiseException，也不使用局部 SEH 捕获
异常。Windows ARM64 的实际 JVM 崩溃证据说明，即使改为自定义
SEH code 也不能保证先于 HotSpot 的 vectored exception handler
接收到它。因此最终源码设计避免任何合成 OS 异常。普通 C++ 异常、
访问冲突和栈溢出仍不被解释为 LLVM 显式退出。Windows CRT 的
setjmp/longjmp 行为需要在实际 patched native Windows 构建中验证。

两种模式都保留 `lldMain` 的 canRunAgain 契约。JNI 错误处理仍须
在 native worker 启动 CRC，并用专门的 LLVM fatal handler 在当前
CRC 中转移控制流；LLVM 的 report_fatal_error 默认行为并没有变成
Java 异常。若没有当前有效 CRC，或发生 raw exit、OOM、信号、其他
线程的 fatal、实际内存破坏，仍不能保证 JVM 存活。

不使用上游 CLI 的 InitLLVM / cc1_main / lld main；其安装 handler、
new_handler、llvm_shutdown、退出等进程所有者语义不适用于 JNI。

## 生产构建与快速验证构建

生产建议从固定版本源码构建，应用两个补丁，然后仅为 LLVMSupport
定义 LLVM_GDCC_EMBEDDED=1（也可在该发行版的 C++ flags 定义，只有
上述文件使用此宏）。例如：

```sh
git apply /path/to/0001-explicit-exit-only.patch
git apply /path/to/0002-no-process-signal-hooks.patch
cmake -S llvm -B build -G Ninja \
  -DCMAKE_BUILD_TYPE=Release \
  -DLLVM_ENABLE_PROJECTS='clang;lld' \
  -DLLVM_TARGETS_TO_BUILD='X86;AArch64' \
  -DCMAKE_CXX_FLAGS='-DLLVM_GDCC_EMBEDDED=1' \
  -DLLVM_BUILD_LLVM_DYLIB=OFF -DLLVM_LINK_LLVM_DYLIB=OFF \
  -DCLANG_LINK_CLANG_DYLIB=OFF \
  -DLLVM_INCLUDE_TESTS=OFF -DLLVM_INCLUDE_EXAMPLES=OFF \
  -DLLVM_INCLUDE_BENCHMARKS=OFF
```

Windows 应使用 MSVC ABI 编译器并匹配 CRT（例如 clang-cl）；实际发行
应由同一套构建产出所有静态组件并将内部符号隐藏。

为避免每次实验重编整个 Clang/LLVM，Linux CI 使用一个专门的
[快速验证脚本](../build_patched_support.py)：

1. 获取固定 SHA-256 的 LLVM 20.1.8 源码，应用、检查两个补丁。
2. 使用 apt.llvm.org 同版 LLVM 的 public ABI headers / flags，必要时
   只运行上游 CMake configure 生成 private config.h。
3. 重编三个受影响的 Support 对象，复制原 libLLVMSupport.a 并替换
   这三个 archive 成员，逐个检查对象哈希和完整成员集合。
4. 将 Clang、LLD、LLVM 静态组件与替换 archive 链接为 JNI DSO；
   检查 linker map、readelf 和 ldd，拒绝第二份共享 LLVM。
5. 用正常 HotSpot JIT + Java 后台分配、NPE、GC 线程进行实际 JNI
   编译及链接、普通错误、显式 LLVM fatal、Process::Exit、真实
   LLD fatal 和 20 次额外小 C 编译/链接。
6. 检查所有能查询的 POSIX signal dispositions 的调用前后快照，
   并要求 HotSpot 不报告 signal handler modification。

这是快速验证策略，生产版本应使用同一源码树从头构建，特别要避免
不同 ABI 构建配置或同时加载另一份 stock LLVM。快照不等于任何
时间点的绝对证明；它主要结合 HotSpot 的检测结果及源码审计。
对于 Windows 无公开可靠的 UEF/VEH 枚举 API，GetErrorMode、
GetThreadErrorMode 和本地 CRT 设置只能提供部分观测证据。

## 未解决的边界

- Fatal 后会跳过部分 C++ 析构，不能在同一引擎中重试；应永久 poison。
- LLVM/LLD worker 线程没有自动继承 CRC；初版 JNI 全局串行化，
  关闭 LTO，限制 LLD 线程数。其他线程的致命退出没有硬隔离。
- 暂不宣称长期内存泄漏、所有宿主上的所有 signal/CRT 路径或
  正常启用 JIT 时的任意工作负载已穷尽验证。
- 不能通过 Java try/catch 或这些补丁隔离损坏的 native 内存。
- 不禁用 JVM 信号处理器、不制造 native 真正的堆损坏作为测试。

## 第一轮实际补丁验证（Linux x64，成功）

CI [46442902422](https://github.com/script-gd/probe-env/actions/runs/46442902422)，
[完整 job 141932436794](https://github.com/script-gd/probe-env/actions/runs/46442902422/job/141932436794)。

| 指标 | 实际结果 |
|---|---|
| 重编且替换 Support 成员 | 3/3，archive member/hash 验证通过 |
| JNI DSO 静态 LLVM | 通过，ldd/readelf/map 验证无另一共享 LLVM、Clang 或 LLD |
| 六目标编译、链接与静态检查 | 6/6 通过 |
| CLI reference SHA-256 | 31/31 objects、6/6 libraries 完全一致 |
| 本机 Godot 4.5.2 | GDCC_PROJECT_PASS |
| 普通 JVM（JIT 启用） | 83/83 项通过，含 20 个额外编译/链接循环 |
| Java 后台工作 | 91,554,123 次循环 / NPE 检查，188 次 GC 请求 |
| 普通信号快照 / HotSpot 告警 | 完全一致 / 0 |
| LLVM fatal / Process::Exit / 真实 LLD fatal | 分别返回 71、72、1，均不可重入；3 个测试 JVM 各 5/5，通过前后 signal snapshots，0 告警 |
| JNI 合约警告 | 0 |
| 原型 JNI DSO（未 strip、静态开发包） | 196,961,944 B，不是裁剪发行大小 |

对照上一次 stock LLVM 测试：[RESULTS.md](../RESULTS.md)。
Stock 版在 `-Xint` 下仍存在持久的 signal handler 差异与 HotSpot
告警；补丁版在正常启用 JIT 且有并发 Java 工作的环境下通过严格
对比。这证明该补丁覆盖了此前实际观察到的冲突；不是对所有潜在
第三方库、所有 JVM/OS 版本和不可预期原生崩溃的保证。

重复验证 [46444640328](https://github.com/script-gd/probe-env/actions/runs/46444640328/job/141938960257)
同样通过：83/83 普通断言、三种 fatal、6/6 目标、无 signal modifications，
后台 Java 110,220,381 次循环及 287 次 GC 请求。

本实验用从同版源码 configure-only 生成的 private config.h 编译
三个对象，公共 ABI headers 和 cxxflags 仍来自 apt 安装。生产需要
全量同配置源码构建。

## Windows 原生 JNI 构建路径（库存 LLVM 对照）

Windows 原型首先使用未修改的官方同版本 MSVC 开发包，单独验证
C++ ABI、JNI DLL 及六目标编译。两个平台完整 SDK：

| 目标宿主 | GitHub release asset | 压缩包字节 |
|---|---|---:|
| Windows x64 | clang+llvm-20.1.8-x86_64-pc-windows-msvc.tar.xz | 939,541,912 |
| Windows ARM64 | clang+llvm-20.1.8-aarch64-pc-windows-msvc.tar.xz | 900,685,980 |

安装程序 LLVM-*.exe 面向工具链使用，不包含这里所需的完整库级
开发组件。下载并验证 SHA 后须检查 clangFrontend.lib、clangCodeGen.lib、
LLVMX86/LLVMAArch64 和五个 LLD 驱动/公共静态库，以及 CMake exports。
[官方 release](https://github.com/llvm/llvm-project/releases/tag/llvmorg-20.1.8)；
[上游发布构建脚本](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/utils/release/build_llvm_release.bat)。

实际 Windows hosted runner 遇到的 packaging/toolchain 问题：

1. 官方 SDK 缺少静态 libxml2s.lib（[上游 issue #172890](https://github.com/llvm/llvm-project/issues/172890)）。
   从发布构建脚本对应的 libxml2 2.9.12 版本重建 /MT 静态库。
2. 两种 SDK 的 LLVMExports.cmake 都保留了发布机的 DIA SDK
   绝对路径（x64 VS2019、ARM64 VS2022）；定位 runner 当前 VSINSTALLDIR
   下的对应架构 diaguids.lib，经 COFF machine 检查后仅重定位该依赖。
   VS2026 的 ARM64 SDK archive 同时包含 ARM64 和 ARM64EC 成员，
   必须包含原生 ARM64；允许 ARM64EC 但拒绝无关机器类型。
3. 当前 hosted VS2026 STL 对旧 clang-cl 20 报 STL1000，要求 Clang 22+。
   JNI 桥可直接由当前原生 MSVC cl/link 编译并保持 /MT，嵌入的
   Clang/LLD 库及参考编译器仍固定 20.1.8，不需要升级 LLVM API。
   [Microsoft C++ binary compatibility](https://learn.microsoft.com/en-us/cpp/porting/binary-compat-2015-2017?view=msvc-180)。
4. 独立 JNI CMake 不自动继承 LLVM 自身的 MSVC build flags，需要
   `/Zc:preprocessor /Zc:__cplusplus`，否则生成的 Clang Options.inc
   在传统 MSVC 预处理器下会出现 OPT_ 枚举重复定义；保留 /EHsc，
   加入 /Zc:inline /bigobj。
   [LLVM HandleLLVMOptions.cmake](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/cmake/modules/HandleLLVMOptions.cmake#L592-L604)。

正式发行建议同配置源码构建，GDCC 不依赖 DIA PDB COM 读取时可评估
关闭 `LLVM_ENABLE_DIA_SDK`；不需要 Windows manifest XML 合并时
可另验证关闭 `LLVM_ENABLE_LIBXML2`。这两个属于依赖裁剪，非本次
信号补丁本身。Windows 补丁的实际成功必须另外在原生 patched
构建中确认，库存 Windows 原型的结果不能证明改造后的直接跳转分支。

最新 Windows 实际验证 [46445367951](https://github.com/script-gd/probe-env/actions/runs/46445367951)。
x64 [job 141941286805](https://github.com/script-gd/probe-env/actions/runs/46445367951/job/141941286805)
已完成，6/6 目标、31/31 对象文件、6/6 动态库与 CLI reference
一致；普通 JVM 43/43，三个独立 fatal JVM 各 5/5，本机 Godot 通过。
x64 JNI DLL（库存静态 LLVM）101,153,792 B。

在 x64 stock LLVM 运行中，Windows 快照实际观测到 JNI 桥自身
静态 CRT `abort behavior` 2→0、`error mode` 0→1；进程 error
mode 已为 32771，运行前后未改变。该证据不等同于 JVM 自身 CRT
或 UEF/VEH 的完整状态，但与库存 LLVM 调用
`DisableSystemDialogsOnCrash` 的源码相符。Windows patched 路径
仍需另行原生构建和严格验证。


ARM64 [job 141941286098](https://github.com/script-gd/probe-env/actions/runs/46445367951/job/141941286098)
同样成功构建、加载原生 JNI DLL（81,847,296 B），六目标编译/链接全部
通过，31/31 对象及 6/6 动态库与 CLI reference 一致，普通 JVM 43/43
及 Windows ARM64 Godot 均通过。但三个独立 fatal JVM 崩溃，故整个
ARM64 job 标记失败。其 [原始证据 artifact](https://github.com/script-gd/probe-env/actions/runs/46445367951/artifacts/15392421074)
包含三份 hs_err_pid 日志：

| 受控错误 | LLVM stock RaiseException code | 原生 Windows ARM64 Zulu HotSpot 25.0.5.1 |
|---|---|---|
| report_fatal_error (71) | 0xe0000047 | Internal Error，JVM 退出 |
| Process::Exit (72) | 0xe0000048 | Internal Error，JVM 退出 |
| 真实 Mach-O LLD fatal (1) | 0xe0000001 | JVM 将其分类为 Out of Memory Error，JVM 退出 |

日志均显示 KERNELBASE.dll Problematic frame、Current thread is native
thread，Java protocol 未记录 trigger 返回。第三项不表示真实物理
内存耗尽，而是 HotSpot 将同一数值的软件异常码归类为 OOM。

[OpenJDK 25u os_windows.cpp](https://github.com/openjdk/jdk25u/blob/master/src/hotspot/os/windows/os_windows.cpp)
的 ARM64 topLevelExceptionFilter 对某些 native thread 的 FAILED
exception_code 调用 report_error，在进程层使用
AddVectoredExceptionHandler(1, topLevelExceptionFilter)。这能解释
为何局部 SEH 在 Windows x64 测试有效却不能保护本次 ARM64 HotSpot。

**修订 0001**：第一轮成功测试的 Linux 代码使用直接 TLS / setjmp /
longjmp。Windows 源码原建议使用局部 SEH 保留私有异常码；本次
ARM64 证据表明该设计不够稳健。因此后续修订将所有 embedded
平台统一为直接跳转，彻底移除主动 RaiseException。Linux 已测试
路径语义不变；修订的 Windows MSVC/ARM64 路径尚待真实构建和
验证，不能借 stock 正常编译成功冒充 fatal 恢复已经通过。

## Final cross-host validation

See [FINAL-VALIDATION.md](FINAL-VALIDATION.md) for the actual final direct-jump patch tests on Linux x64, Windows x64/ARM64 and macOS x64/ARM64, including the resolved Windows ARM64 fatal issue and additional macOS 26 Zig limitation.
