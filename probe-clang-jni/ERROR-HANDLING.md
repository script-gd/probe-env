# LLVM/Clang/LLD 的 JVM 进程内错误处理

本文讨论固定版本 **LLVM/Clang/LLD 20.1.8**，针对 GDCC 的纯 C、x86-64/AArch64、Linux/Windows/macOS 编译器嵌入场景。目标是避免**可预期的编译/链接失败**导致 JVM 退出，同时明确区分内部致命错误与真正的内存破坏。独立进程不是正常编译路径的必要条件，但仍是需要强隔离时的备选方案。

## 1. 结论

1. 正常的语法错误、类型错误、头文件缺失、目标参数错误、未定义符号等应该通过编译器诊断和链接器返回值处理；无需也不应走 crash recovery。
2. LLVM 的 `Error`、`Expected<T>`、`std::error_code` 是普通错误值；必须逐一消费、传递或转换为诊断，不能将未检查的 `Error` 留到析构。
3. `report_fatal_error`、LLVM 的 `sys::Process::Exit`、LLD 的 `fatal` 等属于另一层控制流，不能简单理解为 Java 异常。
4. LLVM 的 `CrashRecoveryContext`（以下简称 CRC）提供尽力恢复的控制流边界，不是内存隔离边界。若出现无法确认其清理状态的内部错误，应永久禁用当前 JVM 内的编译服务，不能承诺重新初始化 LLVM 后继续工作。
5. **不要在生产 JVM 中原样启用 LLVM 的全进程信号/异常处理器。** 真正用于 JVM 嵌入的自编译 LLVM 需要处理这部分宿主集成问题。

## 2. 错误分类与结果契约

| 类型 | 推荐检测/传播方式 | 编译服务可复用？ |
|---|---|---|
| 源码语法/语义错误、缺失头文件 | Clang `DiagnosticConsumer`、`ExecuteAction` 返回值与诊断计数 | 是 |
| 链接参数不合法、找不到库/符号 | LLD 独立输出流、`lldMain().retCode` 与 `canRunAgain` | 仅当完成正常清理且 `canRunAgain=true` |
| JNI 参数非法、路径错误、Java 取消尚未开始的任务 | Java 参数校验、JNI 入口校验、阶段间取消检查 | 是 |
| `llvm::Error`、普通 I/O 错误 | 检查并消费 `Error` / `Expected<T>` / `error_code`；返回诊断 | 是，若未进入 fatal 路径 |
| `report_fatal_error` / 受控 LLVM exit / LLD fatal | 在已建立的 native 边界中跳转并返回错误信息；禁止继续当前任务 | 默认否 |
| C++ allocation failure | 与普通错误分开分类；预先分配错误记录；不能假定反复分配仍正常 | 默认否 |
| C++ assertion、`llvm_unreachable`、原生段错误、堆损坏、栈溢出 | 不承诺进程内恢复；如能通过受控边界返回，永久禁用引擎，否则由 JVM/OS 崩溃机制接管 | 否 |
| 原始 libc `exit/_exit/abort`、线程池其他线程的 fatal、死锁、OS kill | 普通 JNI 不可全面拦截。强保证需进程隔离 | 否 |

设计返回值例如 `OK`、`DIAGNOSTIC_ERROR`、`CANCELLED`、`INTERNAL_FATAL`、`ENGINE_POISONED`。另附工具退出码、诊断文本、阶段、目标、可复用标志。Java 可按 API 约定将后一类结果转换为 `NativeCompilerException`，但应保留普通诊断失败的结构化数据。

### 2.1 Clang 正常错误

使用 `clang::CompilerInvocation` + 每次创建的 `clang::CompilerInstance` + `EmitObjAction`，为每个编译请求绑定自己的诊断消费者和输出文件。编译失败应正常返回和销毁这些对象，不应用 fatal handler 捕获用户代码的常见错误。

参考：[CompilerInstance.cpp（20.1.8）](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/clang/lib/Frontend/CompilerInstance.cpp)、[ExecuteCompilerInvocation.cpp（20.1.8）](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/clang/lib/Frontend/ExecuteCompilerInvocation.cpp)。

### 2.2 LLVM fatal handler 不是异常处理器

[ErrorHandling.cpp L65-L126](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/lib/Support/ErrorHandling.cpp#L65-L126) 说明 `install_fatal_error_handler` 是全局单槽，不能在多个并发 JNI 编译请求中各自安装。调用自定义 handler 时会释放内部锁；**handler 返回后仍会执行中断清理，然后调用 `abort()` 或 libc `exit(1)`**，取决于 `GenCrashDiag`。

因此：

- 仅在 native 回调中写日志、返回，或调用 JNI `ThrowNew`，都不会阻止 native 终止进程。JNI 的待抛异常不能替代 native 控制流。
- C++ 异常也不是通用解法；[ErrorHandling.h L28-L40](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/include/llvm/Support/ErrorHandling.h#L28-L40) 明确警告不要从任意 LLVM 内部调用链盲目抛出异常。LLVM 通常禁用 C++ EH；即使重新打开 `LLVM_ENABLE_EH`，也不意味着所有致命错误允许正常析构。
- 若确定处于当前且启用的 CRC，在专用 fatal handler 中把错误写入当前任务预分配的 native 记录，再使用该 CRC 的 `HandleExit` 转移至外层保护点（不返回）。若无 CRC，不尝试跨线程跳转，也不伪装成普通错误。
- 记录缓冲需有明确上限、截断标志，回调尽量不持锁、不分配、不调用 JVM。普通 `report_fatal_error` 在调用 handler 前本身可能分配字符串，所以这不构成 OOM 安全保证。
- `report_bad_alloc_error` 有独立的 handler，要求自身不分配；默认在开启 EH 时抛出 `std::bad_alloc`，否则终止。断言与部分 `llvm_unreachable` 路径绕过一般 fatal handler，不能假定覆盖所有故障。

参考：[ErrorHandling.cpp L129-L220](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/lib/Support/ErrorHandling.cpp#L129-L220)。

不要直接复用 CLI 的 `cc1_main` 来实现长期运行的 LLVM fatal handler：它本身安装/卸载全局 handler，还有特定早返回和 `DisableFree` 路径。CLI 的 [cc1_main.cpp L65-L81](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/clang/tools/driver/cc1_main.cpp#L65-L81)、[L272-L280](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/clang/tools/driver/cc1_main.cpp#L272-L280)、[L322-L331](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/clang/tools/driver/cc1_main.cpp#L322-L331) 面向命令行工具生命周期，而非 JVM 内长期驻留的服务。

## 3. CrashRecoveryContext 的能力和边界

[CrashRecoveryContext.h L17-L117](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/include/llvm/Support/CrashRecoveryContext.h#L17-L117) 的接口可分为三个层次：

- 全局 `Enable/Disable`：控制 crash recovery 的建立。
- 当前线程的 `RunSafely`（或在新线程运行的 `RunSafelyOnThread`）：建立保护点，返回 bool；必须检查这个 bool。
- `GetCurrent()` 和 `HandleExit(code)`：显式的非局部控制转移；退出码由 `RetCode` 提供。

[Process.cpp L110-L118](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/lib/Support/Process.cpp#L110-L118) 中的 `llvm::sys::Process::Exit` 会先查询当前线程 CRC，存在则调用 `HandleExit`；否则使用真正的退出函数。注意 libc 自身的 `exit/_exit` 不经过这个查询。

Unix 的 `RunSafely` 建立 setjmp 保护点，`HandleExit` 可以直接调用内部处理代码并 longjmp 回去，不需要先制造一个 OS 信号；Windows 的 `HandleExit` 通过 `RaiseException` 传递一个用户定义的错误码，在 _MSC_VER（MSVC/clang-cl）构建中使用局部 SEH 捕获。参考：[CrashRecoveryContext.cpp L184-L240、L413-L447](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/lib/Support/CrashRecoveryContext.cpp#L413-L447)。

需要区分两个状态：

- `RunSafely=false` 表示函数没有正常完成，不能继续使用该次请求的对象/输出。
- 这并不意味着进程所有资源已经恢复到调用前。longjmp 不执行一般 C++ RAII 清理，局部对象析构、mutex 释放、线程池回收、TLS pretty-stack 链、输出流、临时文件和 LLVM 全局选项状态都可能处于不一致状态。

CRC 提供 `CrashRecoveryContextCleanupRegistrar`，可为特定对象显式注册清理；其覆盖范围是 opt-in，而非全库完整事务回滚。受控错误后不能盲目执行任意清理函数，也不能通过每次 `llvm_shutdown()` 或 JNI DLL 卸载/重新加载来假定全局状态已重置。

### 3.1 LLD 的专门保护接口

[DriverDispatcher.cpp L177-L202](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/lld/Common/DriverDispatcher.cpp#L177-L202) 提供 `lld::lldMain`，其内部有两段 CRC 保护：

1. 调用对应链接器 flavor，关闭 CLI 的提前退出路径。
2. 清理、重置链接器全局上下文。

注意：`lldMain` 本身不调用 `CrashRecoveryContext::Enable()`；所以库存 LLVM 在未启用 CRC 时，`RunSafely` 只直接执行回调，并不能保护 fatal 退出。本文建议的生产 fork 应先建立仅显式退出的保护模式，再调用这个 LLD 接口。正常测试路径无需、也不代表已经验证了库存 CRC 的进程内安全性。

返回值包含 `retCode` 和 `canRunAgain`，后者与前者的语义不同。正常链接失败可能 `retCode != 0` 且 `canRunAgain=true`；如果被 CRC 接管了非局部退出，或者全局上下文清理失败，则 `canRunAgain=false`。不能只检查退出码。

[ErrorHandler.cpp L85-L110、L335-L338](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/lld/Common/ErrorHandler.cpp#L85-L110) 的 `exitLld` 使用 LLVM `Process::Exit`，但如果未处在当前 CRC，则还可能执行 `llvm_shutdown()` 并直接退出整个进程。`fatal()` 不等价于普通 LLD `error()`。

链接器遇到 fatal 后，即使 JVM 还存活，也不能假定 `CommonLinkerContext::destroy` 和后续链接器初始化安全。推荐整个 JNI 编译服务从 READY 进入不可逆的 POISONED 状态，拒绝一切新的 LLVM/Clang/LLD 任务。

## 4. JVM 与 LLVM 的信号/异常处理冲突

### 4.1 Linux、macOS：库存 CRC 安装的是全进程信号处理器

[CrashRecoveryContext.cpp L140-L155、L334-L409](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/lib/Support/CrashRecoveryContext.cpp#L334-L409) 展示了以下实现细节：

- `Enable` 和 `Disable` 操作全局 bool，不是线程局部开关，也不是引用计数协议。
- POSIX handler 通过 `sigaction` 安装在整个进程，涉及 SIGABRT、SIGBUS、SIGFPE、SIGILL、SIGSEGV、SIGTRAP。
- 如果其他线程收到信号，但其 TLS 中没有 CRC，库存实现会禁用 crash recovery、恢复以前的 handler 并重新 raise 信号。它没有可靠保留原信号的完整 `siginfo/ucontext` 并按原样调用 JVM handler。
- 这一实现认为没有 CRC 的信号通常意味着进程即将终止；该假设与 HotSpot 的正常运行不相容。

HotSpot 会使用部分同步异常信号处理自己的 VM 操作，如隐式空指针检查、安全点等。即使 JNI 只在一个独立 native worker 串行执行，其他 Java/GC/JIT 线程仍然正常运行，因此“调用前 Enable，用完立即 Disable”也不能消除冲突窗口。

HotSpot 提供 `libjsig` 信号链机制，能配合在 JVM 创建前启动/预装的共享库，让后续处理器不替换 JVM 的处理器，而是由 JVM 按其协议进行转发。但库存 CRC 的非上下文线程行为、全局状态、恢复方式并没有为这种场景设计；这不能成为通用 Java 库对调用者透明的安全保证。它还需要 JVM 启动环境配合，超出普通 JNI 库自身的控制范围。

参考：[JDK 25 Signal Chaining](https://docs.oracle.com/en/java/javase/25/vm/signal-chaining.html)、[JDK 25 故障处理指南：Handle Signals and Exceptions](https://docs.oracle.com/en/java/javase/25/troubleshoot/troubleshooting-guide.pdf)。

### 4.2 不调用 CRC.Enable 或 InitLLVM，仍可能安装信号处理器

这是一条特别重要的正常编译路径：

- Clang [CompilerInstance.cpp L887-L930](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/clang/lib/Frontend/CompilerInstance.cpp#L887-L930) 默认输出可能先创建临时文件。
- [Path.cpp L1327-L1350](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/lib/Support/Path.cpp#L1327-L1350) 的 `TempFile::create` 在非 Windows 平台会调用 `RemoveFileOnSignal`（Windows 文件删除属性设置失败时也会采用这一后备路径）。
- [Unix/Signals.inc L445-L467](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/lib/Support/Unix/Signals.inc#L445-L467) 的 `RemoveFileOnSignal` 和 `AddSignalHandler` 会触发全局 `RegisterHandlers`。
- LLVM [ToolOutputFile.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/lib/Support/ToolOutputFile.cpp) 与 [PrettyStackTrace.cpp L271-L284](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/lib/Support/PrettyStackTrace.cpp#L271-L284) 还有其他类似路径。LLD 使用 LLVM 文件输出基础设施，因此也需要检查。

这意味着仅避免 CLI 的初始化逻辑还不够。普通编译、动态库链接、处理输出错误都必须检查是否改变了 JVM 已安装的 signal actions。

作为局部优化，可以让 Clang 使用由宿主创建的 `raw_pwrite_stream`（`CompilerInstance::setOutputStream`，对象也可先写入内存），并在 ELF LLD 使用 `--no-mmap-output-file`。后者让 [FileOutputBuffer.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/lib/Support/FileOutputBuffer.cpp) 选择内存 buffer，commit 时直接打开最终路径而非调用 `TempFile::create`。这有助于减少具体的临时文件信号注册路径，但 COFF/Mach-O writer 并不暴露同样的统一选项，且其他 LLVM 信号注册路径仍存在；不能代替库级嵌入模式。生产输出仍应由请求私有 staging 目录承接，成功后发布。

CLI 使用的 [InitLLVM.cpp L40-L59](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/lib/Support/InitLLVM.cpp#L40-L59) 还会安装 crash stack printer、pipe handler、全局内存分配失败处理等；嵌入 JNI 不使用它，而按需初始化明确的 LLVM target 等功能。

### 4.3 Windows：优先 MSVC/clang-cl 的 scoped SEH

[CrashRecoveryContext.cpp L184-L330](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/lib/Support/CrashRecoveryContext.cpp#L184-L330) 有两条不同实现：

- MSVC/clang-cl（定义 `_MSC_VER`）：`__try/__except` 保护特定栈帧，不安装 CRC 的全进程 VEH。
- MinGW（未定义 `_MSC_VER`）：注册 VEH。这可能先于其他库的结构化异常处理逻辑抢占错误，而且其全局启用状态与线程级保存句柄的组合不适用于任意 JNI 并发。

[JDK 25 troubleshooting guide](https://docs.oracle.com/en/java/javase/25/troubleshoot/troubleshooting-guide.pdf) 说明 HotSpot 使用自己的异常处理机制，JNI 自定义结构化异常处理推荐局部 SEH；如果使用 VEH，应避免阻断 JVM 处理。

还要注意，即使使用 scoped SEH，CRC 的构造函数仍调用 [Windows/Signals.inc L505-L522](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/llvm/lib/Support/Windows/Signals.inc#L505-L522) 的 `DisableSystemDialogsOnCrash`，该函数会修改 CRT 的 SIGABRT 处理、abort/error mode。生产 JNI fork 应移除或隔离这种进程级副作用。

## 5. 推荐可生产化的 LLVM fork 改造

这是针对 GDCC 自编译发行版的设计建议，而非库存库已经提供的 API，也不是已经完成的补丁。首选目标是**在不抢占 JVM 信号的前提下处理 LLVM 显式终止路径，并对真正的内部故障诚实失败**。

| 模块 | 嵌入式模式需要的变更 |
|---|---|
| `llvm/Support/CrashRecoveryContext` | 增加仅显式退出的模式/构建开关（如 `explicit-exit-only`）。在 POSIX 保留 TLS、setjmp、`GetCurrent`、`HandleExit` 的控制流，但不安装 OS 信号处理器；Windows 使用 MSVC scoped SEH，评估仅匹配明确的自定义退出码；不启用 MinGW 全局 VEH。 |
| `Support/Signals` | 禁止 CLI 导向的自动全进程 handler 注册，尤其 `RemoveFileOnSignal`、`AddSignalHandler`、`PrettyStackTrace` 引出的隐式注册；保留正常临时文件登记清理语义，避免触发全进程 crash/core/interrupt 机制。Windows 同样审计 CRT abort handler 和错误模式。 |
| `Support/ErrorHandling` / JNI fatal handler | 在受控且当前的 CRC 中记录 fatal 原因，显式跳出，令调用者可见；无保护点时保持明确的 fail-fast 语义。不要把 native 非局部退出伪装成普通诊断。 |
| `Support/Process` / LLD | 确保所有允许路径使用受控返回或 `Process::Exit`，不遗留原始 process exit；对 `lldMain` 的 `canRunAgain=false` 视为永久故障；根据实际代码审计可能被 worker 线程调用的 exit/fatal 路径。 |
| Clang driver/frontend | 不调用 CLI `main`、`InitLLVM`、可执行程序崩溃重现器；使用 frontend API；禁止 `-disable-free`、插件、外部子命令等不在 GDCC 需求范围中的能力。不要用 driver 的 stock CC1 crash dump 模式。 |
| 全局初始化/清理 | 一次性初始化 target/MC/AsmParser/AsmPrinter 等必需组件；同一进程内不重复 `llvm_shutdown` 或卸载重载。 |

一个简化的控制流是：

```text
Java 提交请求 -> 校验并复制输入 -> native worker（互斥）
    -> 建立每次调用的受控上下文 / 诊断缓冲
    -> Clang Compile 或 LLD Link
    -> 正常返回: 销毁本次对象，按退出状态提交/丢弃输出
    -> 显式 fatal: 退出到 native 保护点，记录不可复用，丢弃输出
    -> 返回原 Java 线程 -> 普通结果或 Java 异常
```

对于输出文件，建议每个请求使用由 Java/native wrapper 拥有的独立 staging 目录，只在成功结束后将完整产物发布至最终路径。失败和普通清理无需依赖全进程信号；内部 fatal 后若未释放文件句柄（Windows 尤其明显），可以记录残留并在应用重启后清理，不在损坏上下文中反复冒险清理。

可考虑 `LLVM_ENABLE_BACKTRACES=OFF` 以减少 CLI 崩溃打印逻辑，`LLVM_ENABLE_THREADS=OFF` 以减少跨线程状态，但这不能替代源码审计及跨平台测试：关闭 backtrace 不等于禁用临时文件路径的信号注册。

## 6. JNI 生命周期及线程约束

- Java 端负责提交请求、管理资源包路径、并行排队和结果呈现。native 端先复制 Java 字符串、数组/选项，及时释放借用的指针，避免在耗时编译中持有 `GetPrimitiveArrayCritical` 等 JVM 关键区。
- 使用一个进程级 mutex/队列来序列化 Clang 与 LLD（不是每个 Java 对象分别一把锁）。调用在独立 native worker 上运行，不回调 Java，不依赖 JVM 线程的栈或 JNI 状态；首版每次请求使用独立 C++ invocation/context。
- `JNIEnv*` 属于当前 Java/native 线程。不能把 JNI 入口的 `JNIEnv*`、local refs 交给 worker，也不能在 signal handler、fatal 回调、longjmp 过程中调用 JNI。执行完成后由原 Java 调用线程检查/返回结果或构造 Java 异常。若以后确实需要 native worker 主动回调 Java，须显式 AttachCurrentThread/DetachCurrentThread 并正确使用 global refs；当前方案无需这样做。
- 建议关闭 LTO，限制内部并行：ELF 传 `--threads=1`，COFF 传 `/threads:1`，Mach-O 传 `--threads=1`。CRC 上下文是当前线程 TLS，不自动覆盖 LLVM 内部线程池；Java 请求的串行化不代表 LLVM 内部永远只有一个线程。参见 20.1.8 的 [ELF Driver.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/lld/ELF/Driver.cpp#L1691-L1709)、[COFF Driver.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/lld/COFF/Driver.cpp#L1535-L1546)、[MachO Driver.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-20.1.8/lld/MachO/Driver.cpp#L1695-L1707)。
- 限制所有 API 为受信任的 GDCC C 选项，不允许随意调用 CLI 全套功能；不改变全局 cwd、环境、stderr/STDOUT 的重定向。诊断使用独立 native buffer，再转换为 Java 字符串/字节结果（诊断可能包含 UTF-8，不宜直接当成 JNI 的 Modified UTF-8）。
- JNI 边界本身的 C++ 异常不能越过 JNI ABI。普通 native 封装错误应在能安全处理的边界捕获；fatal nonlocal exit 的数据传递不要依赖被跳过的自动对象。
- 取消仅在排队、每个 TU/阶段边界协作检查。Java 的 `Thread.interrupt` 不会让 LLVM 原生代码中断并可靠清理，不能以 force-stop/pthread cancellation/写入 JVM 内存来实现超时恢复。
- Java 端读取本地 error buffer 构造异常时须遵守 JNI 待抛异常规则；检查 `ExceptionCheck`，已有异常时不要继续调用不允许的 JNI 函数。

参考：[JDK 25 JNI Design Overview](https://docs.oracle.com/en/java/javase/25/docs/specs/jni/design.html)、[JDK 25 JNI Invocation API](https://docs.oracle.com/en/java/javase/25/docs/specs/jni/invocation.html)。

## 7. 测试策略与本原型的边界

此目录的验证原型用于检查真实 LLVM 20.1.8 / Clang / LLD 与 Java 调用的连通性，不把库存 LLVM 描述为 JVM 安全发行版。以下测试应独立报告，不能将其中一次成功概括为任意错误都可恢复。

| 测试类别 | 建议的通过条件 |
|---|---|
| 正常编译与链接 | 不启动外部 clang/lld；同一 JVM 内反复执行，生成对应动态库并完成目标格式验证 |
| 普通 Clang 错误 | 语法错误、头文件不存在等有正常诊断；随后正常编译仍成功 |
| 普通 LLD 错误 | 不存在的输入、错误链接选项、未定义符号等产生诊断；若 `canRunAgain=true`，下一次正常链接仍成功 |
| 显式 LLVM 退出 | 在单独启动的测试 JVM 中建立 stock CRC，调用 `Process::Exit`，检查退出码由 native 返回而不是 Java 进程退出 |
| 显式 LLVM fatal | 另一个单次测试 JVM 中使用专门 fatal handler + CRC，检查注入消息与返回状态 |
| Java 生命周期 | 错误后 JVM 能正常运行 Java 代码；致命错误后服务拒绝再次执行编译，不能仅以“Java 还活着”作为引擎安全证明 |
| JVM 信号状态 | 正常编译/链接前后检查 OS handler 指针、flags、mask 是否变化；可使用 `-Xcheck:jni`、后台 Java 工作与 GC 测试补充观察 |
| 多次请求/不同 linker flavor | 普通出错与正常请求交替，native workers 串行；记录 flavor、返回值、诊断及 `canRunAgain` |

本原型使用 stock CRC 的故障注入只应在一次性 CI Java 进程运行，每个内部错误试验单独启动测试 JVM。选择显式 fatal/exit 是为了验证该 API 的控制流，不需要真的制造野指针、内存破坏、栈溢出或破坏进程状态的输入。库存 CRC 的全局 POSIX handler 存在第 4 节的问题，因此不能将测试结果推广到任意多线程 Java 应用中的生产安全性。

信号快照观察具有局限：调用结束后处理器恢复，并不能证明调用过程中从未替换；handler 指针和 flags/掩码一致也不足以证明不存在所有其他进程级副作用。若发现快照差异，应作为嵌入发行版改造的证据，而不是测试 fixture 的功能缺陷。生产 patch 完成后，需要加上正常 Java JIT/GC 负载下的连续编译、跨操作系统的处理器完整性检查、请求前后资源计数、长期重复测试，且要审计从不同 LLVM 内部线程调用的终止路径。

## 8. 强隔离备选

如果产品需求是“不论 LLVM 内部任何错误或第三方生成代码如何影响 native 编译器，Java 宿主都不得崩溃或永久挂起”，同一进程不能提供这样的保证。CRC 只能处理部分控制流，并不隔离堆、全局变量或锁。

建议双层模式：

- **默认快速路径**：可信 GDCC 代码的进程内 JNI 编译。正常错误完整诊断并重试；明确的内部 fatal 如果返回边界则停止 native 服务。
- **可选强隔离路径**：在 Java 启动的独立常驻 compiler worker 进程中使用相同的 LLVM 库/目标资源格式及请求/结果协议，事务式产物发布；检测退出、崩溃、超时后销毁 worker，等待结束并重启，再由 Java 报告失效请求。这也可以作为发生 POISONED 后用户明确选择的后备，不是试图在已经损坏的 native 上下文里修复。

后者需要额外 IPC/进程生命周期工作，但能把无法在单一地址空间内解决的内存损坏、任意 raw exit、任务死锁等风险限制在编译器 worker 中。

最终应避免承诺“所有 LLVM 错误都能转换为 Java 异常”；可承诺的目标应是**正常编译/链接错误可靠转换为结果；受控显式终止路径尽力返回内部错误，且引擎不再被复用；真正的进程级故障仍由更外层的隔离和服务重启机制解决**。
