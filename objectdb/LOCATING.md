# GDCC 的 ObjectDB 定位方案

[主报告](README.md) · [运行时实现](locate.hpp) · [离线符号解析](tools/symbols.py) · [符号结果](evidence/symbols.csv) · [实测地址](evidence/machines.csv)

## 推荐的分工

针对能确定二进制版本的 GDCC 部署，优先在发布流程中用匹配的调试文件生成每个映像的偏移。运行时以 `get_proc_address("object_get_instance_from_id")` 为锚点，核对构建身份、入口和指令引用。找不到唯一匹配时应使用官方接口。这样可支持 ASLR，用户机器也不需要安装符号文件。

已核对 [Godot 4.8-stable 官方编辑器](https://github.com/godotengine/godot-builds/releases/tag/4.8-stable) 的 6 组调试符号。下表为相对加载映像基址的十六进制 RVA。四列均由符号表和原生 Actions 进程独立得到，24 项全部一致。表中 `object_slots` 对应**保存表指针的静态变量**。扩容后表内存可能迁移，应在每个受保护的批次内重新读取该指针与容量。

| 目标 | getter | slot_max | object_slots | spin_lock | 首次定位中位数 |
| :--- | ---: | ---: | ---: | ---: | ---: |
| linux-x64 | `0x527fca0` | `0x847c640` | `0x847c5f0` | `0x847c600` | 1.72 µs |
| linux-arm64 | `0x49b7210` | `0x7a44448` | `0x7a44550` | `0x7a44450` | 1.65 µs |
| windows-x64 | `0x3bc4700` | `0x9939ff0` | `0x9939fe8` | `0x993a000` | 2.20 µs |
| windows-arm64 | `0x4d26ed0` | `0xa1322d8` | `0xa1322c8` | `0xa1322dc` | 3.20 µs |
| macos-x64 | `0x64cf290` | `0x90df10c` | `0x90df110` | `0x90df0c8` | 20.27 µs |
| macos-arm64 | `0x50bc980` | `0x7bce74c` | `0x7bce750` | `0x7bce648` | 6.75 µs |

首次定位一列仅含扩展 `locate()` 的墙钟时间，每个平台 5 次。下载、文件哈希、实例验证和离线解析均在此时间之外。

## 方案一：离线解析符号

从同一发布页下载相同构建、相同架构的调试包。Linux 和 Windows 文件名是在编辑器名后加 `.debugsymbols.zip`，macOS 为 `Godot_v4.8-stable_macos.{x86_64,arm64}.dSYM.zip`。解压后可在任一有 64 位 Python 的平台运行，无需执行目标架构代码。例如在本目录运行以下命令。

```bash
python3 tools/symbols.py --check evidence/machines.csv \
  /path/to/Godot_v4.8-stable_linux.arm64.debugsymbols \
  /path/to/Godot_v4.8-stable_win64.exe.debugsymbols \
  /path/to/arm64/Godot.app.dSYM
```

不传 `--check` 时可输出候选地址。脚本仅解析 64 位小端 ELF、PE32+ COFF 和单架构 Mach-O dSYM。它按精确的修饰符号名查找，跳过 Windows `.refptr` 间接单元和 Apple 冷路径副本。Linux 入口后缀为 `m`，MinGW 和 Apple 为 `y`。缺失或歧义时退出。更换工具链可能改变名字和符号保留方式。

| 文件 | 地址计算 | 本次核对的配对字段，按 x64、ARM64 排列 |
| :--- | :--- | :--- |
| Linux ELF64 | `st_value - min(PT_LOAD.p_vaddr)` | debuglink CRC32 与调试包条目一致，`b0ce8a30`、`a2f7fe3b` |
| Windows MinGW PE/COFF | `section.VirtualAddress + symbol.Value` | debuglink CRC32 与调试包条目一致，`8920fdcc`、`19256eca` |
| macOS dSYM | `n_value - __TEXT.vmaddr` | LC_UUID 一致，`4c4c44b655553144a1c1b29e468aeb6a`、`4c4c444755553144a17f035ab63fe857` |

此次调试包使用分段读取，提取文件头、符号与字符串表，并把对应区段放在原文件偏移上复测脚本。未校验完整调试 ZIP 的 SHA-256。CI 使用的**可执行程序发行包**均由 [driver.py](driver.py) 完整校验 SHA-256。面向正式发布时应当同时验证调试包与可执行文件，`--check` 自身只比较 RVA。

离线清单宜同时保存映像 SHA-256、架构、入口 RVA、三项相对入口差值、锁类型、槽布局及可复核的代码特征。符号输出的 `*_delta` 是目标 RVA 减去 getter RVA。对已经核对的同一映像，可用 `address = live_getter + delta`。不要将不同 Godot 版本、模板、通用二进制的其他切片或自编译程序混用。签名、LTO 和构建选项也可能改变结果。

## 方案二：核对实际入口的机器码

本次计时的实现由 [locate.hpp](locate.hpp) 在运行时解码。它要求入口 RVA 和已复核长度的代码指纹匹配，再把三个解码结果与预期 RVA 逐个比较。FNV-1a 仅用于检测入口变化。Windows 从主模块获取基址，其他平台使用 `dladdr`。原生入口前 224 字节保存在每个平台的归档 `entry.txt`。这是针对六个已知编辑器构建的实验实现，遇到未知构建会终止测试进程。集成到 GDCC 时应把拒绝匹配改为关闭快路径。

| 平台 | 可复用的定位依据 |
| :--- | :--- |
| Linux x64 | RIP 相对的 32 位容量比较、64 位表指针加法和字节 `lock cmpxchg`。反向核对释放和自旋读地址。 |
| Windows x64 | RIP 相对的 `mov` 先读重定位后的 `.rdata` 引用单元。多解引用一层得到静态变量地址。CAS 的目标来自寄存器。 |
| macOS x64 | RIP 相对的 `lea` 形成静态地址。锁地址装入第一个参数寄存器，交给 `os_unfair_lock_lock/unlock`。代际判断可表现为异或及左移 25 位。 |
| Linux ARM64 | `ADRP` 和 `LDR W/X` 取容量、表指针，`ADRP + ADD` 形成锁地址。比较交换可在辅助函数中选择 LSE 或 LL/SC。 |
| Windows ARM64 | 共享 ARM64 数据引用解码。入口内可见字节独占读写与释放写。 |
| macOS ARM64 | 同一解码器处理生产者与消费者之间的额外指令。锁地址通过 X0 传入系统锁函数。 |

x64 的有效地址为下一条指令地址加有符号 disp32，必须计入指令末尾的立即数。ARM64 先把指令地址按 4 KiB 对齐，再加已符号扩展的 21 位页偏移乘以 4096。这里用的是指令编码规定的粒度。跟踪相同基址寄存器时，`LDR W` 的无符号偏移乘 4，`LDR X` 乘 8，当前构建的无移位 `ADD X` 直接加字节数。六个样本中的三种 ARM64 都可由同一段代码处理。

如果要适配缺少符号的新构建，离线解析器应跟踪短跳板、寄存器定义和内存引用，并验证下列语义。当前 C++ 版本使用固定 x64 位置和较窄的 ARM64 指令窗口，没有实现任意二进制的通用反编译。

1. ID 低 24 位是槽号，对应一个无符号容量比较。不能用已分配对象数 `slot_count` 替代容量。
2. 表指针来自全局单元，槽步长 16 字节。槽首 64 位的低 39 位与 ID 右移 24 位后的低 39 位比较，匹配后才读取偏移 8 的对象指针。也可能被编译成异或和位测试。
3. 追踪锁的获取与所有释放路径，核对指向同一个锁及同一种锁协议。尤其不能把 Apple 的锁当作一字节原子量。
4. 对静态变量检查可写映射、对齐和唯一性，再在受控场景中以真实活对象和已复用槽的旧 ID 对照公开 API。运行中的扩展不能依靠试写一个候选锁来确定其身份。

## 存活语义及并发边界

[ObjectDB 布局和查询](https://github.com/godotengine/godot/blob/4.8-stable/core/object/object.h#L883-L936)、[分配与移除](https://github.com/godotengine/godot/blob/4.8-stable/core/object/object.cpp#L2524-L2600)、[锁类型](https://github.com/godotengine/godot/blob/4.8-stable/core/os/spin_lock.h)、[公开入口](https://github.com/godotengine/godot/blob/4.8-stable/core/extension/gdextension_interface.cpp#L1386-L1388) 均以 4.8-stable 为准。

Godot 发放的非零代际在对象被移除时会清零。对本实验的 Node ID，合法下标、非零目标代际和槽代际相等可判断当时是否有效。跳过代际非零检查会让空槽和代际为零的伪 ID 误匹配。测试没有覆盖任意伪造 ID、RefCounted 持有策略或 GDCC 自定义空值标签。

只在读取前后看两次锁值、容量或计数，仍可能漏掉一次完整的加锁、修改、解锁。一次扩容也可能已经释放旧表，读后再回退来不及。无锁对照和私有 CAS 只允许在外部已排除写入的实验阶段使用。即便拿到同一个引擎锁，也依赖未公开的布局和跨编译器原子 ABI。查询成功只说明查询时刻有效，释放锁后无法保证对象继续存在。不要持锁进入 Node 方法、脚本或用户回调。
