# 最终修订的 LLVM 嵌入补丁：跨宿主实测

此次使用上一轮针对 Windows ARM64 HotSpot 的合成 SEH 冲突修订的
[0001](0001-explicit-exit-only.patch) 和 [0002](0002-no-process-signal-hooks.patch)；
最终 patch 源自提交 `5a94ecab5793877dd8c85439c6fab38f923de9ae`。
嵌入模式在所有平台使用直接 setjmp/longjmp，不主动 RaiseException。
库存构建不启用宏时行为不变。

规范 LF patch SHA-256:

- 0001: `ffa0c04d8eada9423aa6c85edc8a31b347fc5b5db7a9b88f69dca83f9e8024e9`
- 0002: `4cdb2412e25baff7ff64e7b06f93165687b14194f30c9f4ca6c8222e5525e09f`

使用 LLVM 20.1.8，JDK 25，Zig 0.15.2，Godot 4.5.2；不全量重编，
仅替换如下三个 Support archive 成员：

- CrashRecoveryContext.cpp
- Signals.cpp
- Process.cpp

Windows 使用官方 MSVC ABI development SDK、/MT 静态 CRT，复制
`LLVMSupport.lib` 后用原生 cl.exe 重编对象，使用 COFF archive
writer，校验对象机器类型和未修改成员哈希。macOS 使用同版本 conda-forge
静态开发包，采用 Xcode SDK/native clang，复制 `libLLVMSupport.a`
后替换并校验 Darwin archive/成员 Mach-O 架构。
两端如缺私有 `llvm/Config/config.h`，使用同版源码 configure-only
生成，保留 SDK 公共 ABI headers。Linux 延续原有静态 archive 实验。
静态链接时替换真实 Support 库路径且用 link map 确认三个对象，
拒绝另载 LLVM/Clang/LLD 共享库。

## 测试契约

每个已测试宿主完整重放 GDCC 的六个目标配置，删除 CLI 参考对象和库
之后 JNI 重新生成；逐目标记录对象和动态库 SHA-256，检查目标架构和
入口导出，并以宿主本机 Godot 实际执行。JIT 正常启用；另添加 20
轮小 C 编译 + ELF link（显式 Linux triple，不依赖宿主格式），背景
Java NPE/分配/GC 请求。正常 JVM 有 83 个测试断言，三个独立 fatal
JVM 各 5 个断言（含前后快照、拒绝污染引擎的新调用）。

`--require-signal-clean` 要求前后快照一致且无 HotSpot signal handler
修改告警，检查 JNI 合约警告。macOS 快照覆盖 POSIX sigaction，
不涵盖 Mach exception port 完整状态；Windows 快照为可查询的进程
error mode/当前线程 error mode/桥静态 CRT error/abort mode，不是
任意 Windows VEH/SEH 枚举。补丁源码明确禁止相应注册路径。
不测试 native 真实内存破坏，也不宣称可重用 fatal 后的引擎。

## 工作流与实际结果

- [Linux 最终修订回归](https://github.com/script-gd/probe-env/actions/runs/46453364597/job/141969938821)
- [macOS 双架构](https://github.com/script-gd/probe-env/actions/runs/46451637119)
- [Windows 双架构](https://github.com/script-gd/probe-env/actions/runs/46454544056)
- [可选 macOS 26 ARM64 独立 runner](https://github.com/script-gd/probe-env/actions/runs/46453021227)

### 已完整通过的 Linux/macOS 15 结果

| 宿主 | GDCC 目标 | 正常 JNI | 三种 fatal | 前后信号快照 | Java 背景迭代 | GC 请求 | JNI 库字节 |
|---|---:|---:|---|---|---:|---:|---:|
| Linux x64 | 6/6 | 83/83 | 3/3 | 一致 | 110,584,253 | 283 | 196,961,944 |
| macOS 15 x64 | 6/6 | 83/83 | 3/3 | 一致 | 131,199,299 | 911 | 182,728,368 |
| macOS 15 ARM64 | 6/6 | 83/83 | 3/3 | 一致 | 71,557,244 | 163 | 172,271,168 |

全部 31/31 对象文件与 6/6 动态库（每宿主）与独立 CLI 参考
SHA-256 一致；所有 JVM 的 signal handler 警告为 0，JNI 合约警告为
0，本机 Godot 正常通过。三个 fatal native 码依次为 71、72、1，
canRunAgain=false，Java 正常存活并拒绝后续编译和链接。
Mac 两个宿主 OS 分别为 15.7.9 (Intel) / 15.8.2 (ARM64)，归档成员数
分别为 162 / 158；两个 dylib 代码签名与架构验证通过，不依赖共享 LLVM；输出大小
是使用完整开发包的测试产物，并非裁剪后的发行大小。

### macOS 26 ARM64 额外验证

由于 macOS 15 ARM64 runner 曾长时间排队，另外启动 macOS 26
标准 ARM64 runner（26.7.2）。三个对象、静态 JNI Mach-O 链接和独立 tiny C/ELF
重复编译全部通过：正常 JVM 46/46（未包含真实 GDCC fixtures），
三种 fatal 3/3，快照一致，零 signal warnings。**整个工作流 failure**
源于 Zig 0.15.2 的 `zig libc -target ... -includes` 在 macOS 26
构建其宿主辅助程序时找不到 Darwin 的 `_bzero`、`_exit`、`_fork`、
`_sigaction` 等符号，导致六套参考资源全部未生成，无法验证 GDCC
fixture 或 Godot。该失败与 JNI 补丁验证相分离，尚未调查 Zig
macOS 26 兼容性修复。本次以 macOS 15 双架构完整实测为主。
[macOS 26 完整日志](https://github.com/script-gd/probe-env/actions/runs/46453021227/job/141968358387)。

### Windows 最终结果（两种原生架构，完整通过）

| 宿主 | GDCC 目标 | 正常 JNI | 三种 fatal | 前后快照 | Java 背景迭代 | GC 请求 | JNI DLL 字节 |
|---|---:|---:|---|---|---:|---:|---:|
| Windows x64 | 6/6 | 83/83 | 3/3 | 一致 | 131,201,100 | 262 | 101,143,040 |
| Windows ARM64 | 6/6 | 83/83 | 3/3 | 一致 | 128,333,291 | 238 | 81,838,592 |

两者各31/31对象和6/6动态库与CLI SHA-256 完全一致；本机 Godot
运行通过。x64 归档 163 members、ARM64 159 members，分别仅替换3个，
160/156 个未改成员的哈希与原始严格一致。补丁规范 LF SHA-256 与
上文一致。实际 JNI PE 架构与 JDK native；Ninja 保留的响应文件确认
仅使用 patched-support/LLVMSupport.lib，map 证明三个成员均在 DLL
中；拒绝额外 LLVM/Clang/LLD DLL imports。

所有普通/三个独立 fatal JVM 均返回正常协议结果，三种 fatal 为
71、72、1 且 canRunAgain=false，后续编译与链接均拒绝。
Windows ARM64 之前库存 LLVM 的三个 RaiseException 导致 HotSpot
exit 及 hs_err_pid；当前最终直接 setjmp/longjmp 路径已实际修复
这一观察到的错误。两种宿主的 process/thread error mode=32771/0，
bridge static CRT abort behavior/error mode=2/0，前后保持一致，
没有 JNI 或 signal handler 修改告警。

[Windows x64 完整日志](https://github.com/script-gd/probe-env/actions/runs/46454544056/job/141974439137) ·
[Windows ARM64 完整日志](https://github.com/script-gd/probe-env/actions/runs/46454544056/job/141974438505)。

迭代过程中 Windows 仅出现构建/验证工具的问题：checkout CRLF
导致 patch 不匹配（规范化 LF），configure-only 静态 libxml2 缺
LIBXML_STATIC 导致 __imp_xmlReadMemory 未解析（补齐官方编译宏），
MSVC/Ninja 的 response file 遮蔽了成功链接命令的 archive 路径
（保留 rsp 并检查 map）。最终均按实际证据修复。没有修改任何最终
LLVM patch 以绕过测试。

### 汇总

五个主验证宿主（Linux x64、Windows x64/ARM64、macOS 15 x64/ARM64）
全部通过，30/30 GDCC host-to-target builds，155/155 对象 hash 与
CLI 相同，30/30 动态库 hash 与 CLI 相同，415/415 正常断言，
15/15 独立 fatal JVM，5/5 native Godot。未在本次执行
Linux ARM64 的 patched JNI 宿主测试；macOS 26 的额外结果见上。
不能据此宣称所有未知原生崩溃均能恢复。
