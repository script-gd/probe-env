# JNI 进程内编译及错误恢复实测结果

实验分支 `probe-clang-zig-cross`；实现提交
[`98f2fc9`](https://github.com/script-gd/probe-env/commit/98f2fc969bdc9febb260105c666c60e8bc59c5a2)。
第二轮实际 CI：
[46438907104](https://github.com/script-gd/probe-env/actions/runs/46438907104)。

## 环境与数据

- LLVM、Clang、LLD 20.1.8；Zig 0.15.2；Temurin HotSpot JDK 25；Godot 4.5.2。
- 两种原生编译宿主 Linux x64、Linux ARM64；各宿主均在一个 JVM 中编译/链接同一组真实 GDCC fixture 到全部六种目标。
- 预先从 Zig 提取资源、建立独立 CLI 参考并记录哈希；然后删除 CLI 和 Zig 生成的所有目标对象与动态库。JNI 重新生成。
- 五个目标使用原始 fixture；Windows ARM64 使用既有独立兼容性控制（COFF 汇编指令和缺少的 `__clear_cache`）。不代表完整协程或热重载已经验证。
- 测试 JVM 以 `--enable-native-access=ALL-UNNAMED -Xint -Xcheck:jni` 启动；信号冲突和 JNI 合约告警分别记录。
- [Linux x64 JNI 日志](https://github.com/script-gd/probe-env/actions/runs/46438907104/job/141918294500)；
  [Linux ARM64 JNI 日志](https://github.com/script-gd/probe-env/actions/runs/46438907104/job/141918294970)。

## 编译、链接和静态检查

两个 Linux JNI 宿主的所有产物均成功通过目标二进制格式/架构与
`gdextension_entry` 导出检查，并与同次 CLI 参考完全二进制一致。两种
宿主之间，相同目标的 JNI 产物也完全一致。每个宿主 31 个对象文件的
SHA-256 也逐一与独立 CLI reference 完全一致（共 62/62 对象文件）。

| 目标 | JNI x64 宿主 | JNI ARM64 宿主 | 实际字节 |
|---|---|---|---:|
| Linux x64 | 通过 | 通过 | 1,008,344 |
| Linux ARM64 | 通过 | 通过 | 1,000,768 |
| Windows x64 | 通过 | 通过 | 881,664 |
| Windows ARM64（兼容性控制） | 通过 | 通过 | 791,040 |
| macOS x64 | 通过 | 通过 | 1,135,216 |
| macOS ARM64 | 通过 | 通过 | 1,159,968 |

两种原生 JNI 共享库大小分别为 **6,468,152 B**（x64）、
**6,537,296 B**（ARM64），包含 ELF、COFF、MinGW、Mach-O LLD
静态驱动，动态依赖 `libclang-cpp.so.20.1` 和 `libLLVM.so.20.1`。
这不是完整分发大小，也不是裁剪 LLVM 后的实验体积。

## 错误恢复

两台宿主的 normal-jvm 共各 43 项 Java 断言全部通过（31 个 C
translation units、6 次 LLD 链接、4 个普通错误、2 个信号快照）。
下列三种 fatal 使用分别启动的测试 JVM，全部正常结束进程，且在
fatal 返回后成功验证原生引擎拒绝再次编译和链接。

| 测试 | native code | canRunAgain | Linux x64 / ARM64 |
|---|---:|---|---|
| 普通 C 语法错误 | 1 | true | 通过 / 通过 |
| 普通缺失 ELF 对象 | 1 | true | 通过 / 通过 |
| 显式 LLVM `report_fatal_error` | 71（桥约定） | false | 通过 / 通过 |
| 显式 LLVM `Process::Exit(72)` | 72 | false | 通过 / 通过 |
| 真实 Mach-O LLD fatal（链接选项冲突） | 1 | false | 通过 / 通过 |
| fatal 后拒绝 Clang、LLD 调用 | -100（桥约定） | false | 通过 / 通过 |

这证明普通错误后可重用库，以及已知显式终止路径可通过 native
恢复点将控制流返回 Java。它**不证明原生内存破坏、任意 signal、
OOM、栈溢出、其他内部线程 fatal 或死锁可以安全恢复**。

## JVM 信号冲突：实际观察而非推测

两种宿主在正常计划中都记录了 HotSpot 警告：
SIGBUS、SIGFPE、SIGILL、SIGSEGV、SIGUSR2 handler modified。
两种宿主的操作前/后 `sigaction` 快照均不一致；第一轮详细日志
显示 SIGINT、SIGTERM 在调用结束后仍使用不同的 handler。

第一轮 [46437768903](https://github.com/script-gd/probe-env/actions/runs/46437768903)
的 Java 断言全部通过，但 HotSpot 信号警告与标准输出同时写入
导致机器读结果丢失一行。第二轮专用 `protocol.tsv` 与 JVM
日志分离，消除该测试误判，仍保留并报告真实 signal 警告。

因此 stock CRC 仅适用于本次受控验证；生产版不应启用原样的
全局 signal hooks。详见 [ERROR-HANDLING.md](ERROR-HANDLING.md)
对 CrashRecoveryContext、Support/Signals、TempFile、fatal handler、
Windows SEH/VEH、任务清理与隔离的源码分析。

## 六目标原生 Godot 验证

每目标 job 下载来自两种 JNI producer host 的独立 artifact，使用
Godot 4.5.2 对应原生架构分别执行，检查 3 个 case marker 和
`GDCC_PROJECT_PASS`。执行文件 SHA-256 与 JNI 生成记录逐项核对。

| 原生目标 | 两份库的加载测试 | 日志 |
|---|---|---|
| Linux x64 | 2/2 通过 | [141921124063](https://github.com/script-gd/probe-env/actions/runs/46438907104/job/141921124063) |
| Linux ARM64 | 2/2 通过 | [141921123993](https://github.com/script-gd/probe-env/actions/runs/46438907104/job/141921123993) |
| Windows x64 | 2/2 通过 | [141921124207](https://github.com/script-gd/probe-env/actions/runs/46438907104/job/141921124207) |
| Windows ARM64（兼容性控制） | 2/2 通过 | [141921124261](https://github.com/script-gd/probe-env/actions/runs/46438907104/job/141921124261) |
| macOS x64 | 2/2 通过 | [141921124294](https://github.com/script-gd/probe-env/actions/runs/46438907104/job/141921124294) |
| macOS ARM64 | 等待 GitHub runner | [141921124138](https://github.com/script-gd/probe-env/actions/runs/46438907104/job/141921124138) |

原生加载验证的范围与 JNI 宿主验证不同：Windows 和 macOS
上的 Godot 测的是 JNI **生成的动态库**，并非这些宿主上的 JNI
桥自身。当前 JNI 库实际构建、运行和错误控制流只在原生 Linux
x64/ARM64 验证。Windows/macOS 原生 JNI 构建、生产 signal-safe
LLVM fork、正常 HotSpot JIT/GC 下长期压力测试仍待实施。
