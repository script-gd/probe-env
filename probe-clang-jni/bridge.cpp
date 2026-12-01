// Feasibility probe for LLVM 20.1.8 C++ APIs in a JVM. Not a production sandbox.
#include <jni.h>
#include <clang/Basic/Diagnostic.h>
#include <clang/Basic/DiagnosticOptions.h>
#ifdef GDCC_CLANG_C_ONLY
#include <clang/Basic/LangOptions.h>
#include <clang/Basic/TargetOptions.h>
#include <clang/Frontend/FrontendOptions.h>
#include <clang/Lex/PreprocessorOptions.h>
#include <llvm/TargetParser/Triple.h>
#endif
#include <clang/CodeGen/CodeGenAction.h>
#include <clang/Driver/Compilation.h>
#include <clang/Driver/Driver.h>
#include <clang/Driver/Job.h>
#include <clang/Frontend/CompilerInstance.h>
#include <clang/Frontend/CompilerInvocation.h>
#include <clang/Frontend/TextDiagnosticPrinter.h>
#include <lld/Common/Driver.h>
#include <llvm/ADT/ArrayRef.h>
#include <llvm/Support/CrashRecoveryContext.h>
#include <llvm/Support/ErrorHandling.h>
#include <llvm/Support/Process.h>
#include <llvm/Support/TargetSelect.h>
#include <llvm/Support/VirtualFileSystem.h>
#include <llvm/Support/raw_ostream.h>
#include <llvm/TargetParser/Host.h>
#include <algorithm>
#include <atomic>
#include <cstdint>
#include <cstring>
#include <limits>
#include <mutex>
#include <sstream>
#include <string>
#include <thread>
#include <vector>
#ifndef _WIN32
#include <signal.h>
#else
#include <windows.h>
#include <stdlib.h>
#endif

LLD_HAS_DRIVER(elf)
LLD_HAS_DRIVER(coff)
LLD_HAS_DRIVER(mingw)
LLD_HAS_DRIVER(macho)

namespace {
struct Result { int code = 1; bool canRunAgain = true; std::string diagnostics; };
std::mutex gate;
std::once_flag initTargets;
std::atomic<bool> poisoned{false};
const lld::DriverDef drivers[] = {
    {lld::Gnu, &lld::elf::link}, {lld::WinLink, &lld::coff::link},
    {lld::MinGW, &lld::mingw::link}, {lld::Darwin, &lld::macho::link},
};

// The handler is process-global. It is installed only while the serialized
// test operation is active. Never call Java or throw a C++ exception from it.
struct FatalState { char message[1024] = {}; };
void fatalHandler(void *opaque, const char *reason, bool) {
    auto *state = static_cast<FatalState *>(opaque);
    if (auto *context = llvm::CrashRecoveryContext::GetCurrent()) {
        const auto n = std::min(std::strlen(reason), sizeof(state->message) - 1);
        std::memcpy(state->message, reason, n);
        state->message[n] = '\0';
        context->HandleExit(71);
    }
    // Fatal on another LLVM thread cannot be caught by this TLS context.
    // Returning deliberately leaves LLVM's normal abort/exit behavior intact.
}

std::vector<const char *> ptrs(const std::vector<std::string> &args) {
    std::vector<const char *> out;
    out.reserve(args.size());
    for (const auto &s : args) out.push_back(s.c_str());
    return out;
}

#ifdef GDCC_CLANG_C_ONLY
// The C-only ablation changes compiler implementation assumptions. Fail
// explicitly before entering the reduced frontend; these are contract checks,
// not the size-reduction patch itself. This probe is not a sandbox.
bool cOnlyTriple(llvm::StringRef text) {
    llvm::Triple triple(llvm::Triple::normalize(text));
    return (triple.getArch() == llvm::Triple::x86_64 ||
            triple.getArch() == llvm::Triple::aarch64) &&
           (triple.isOSLinux() || triple.isOSWindows() || triple.isMacOSX());
}

bool cOnlyArgs(llvm::ArrayRef<const char *> args, llvm::raw_ostream &log) {
    auto reject = [&](llvm::StringRef arg) {
        log << "GDCC C-only: unsupported compiler argument: " << arg << '\n';
        return false;
    };
    for (size_t i = 0; i < args.size(); ++i) {
        llvm::StringRef s(args[i]);
        if (s == "-x") {
            if (++i >= args.size()) return reject(s);
            llvm::StringRef lang(args[i]);
            if (lang != "c" && lang != "cpp-output") return reject(lang);
        } else if (s == "-xc++" || s == "-xobjective-c" || s == "-xobjective-c++" ||
                   s == "-xcuda" || s == "-xhip" || s == "-xhlsl" || s == "-xassembler") {
            return reject(s);
        } else if (s == "-target" || s == "--target" || s == "-triple") {
            if (++i >= args.size() || !cOnlyTriple(args[i])) return reject(s);
        } else if (s.starts_with("--target=") || s.starts_with("-target=")) {
            if (!cOnlyTriple(s.split('=').second)) return reject(s);
        } else if ((s.starts_with("-std=") || s.starts_with("--std=")) &&
                   s.contains("++")) {
            return reject(s);
        } else if (s.starts_with("@") ||
                   s.starts_with("-fopenmp") || s.starts_with("-fopenacc") ||
                   s == "-fexperimental-new-constant-interpreter" ||
                   s.starts_with("-fobjc") || s.starts_with("-fcuda") ||
                   s.starts_with("--cuda") || s.starts_with("-fhip") ||
                   s.starts_with("--hip") || s.starts_with("-fsycl") ||
                   s.starts_with("-fhlsl") || s.starts_with("--offload") ||
                   s.starts_with("-foffload") ||
                   s == "-include-pch" || s == "-include-pth" ||
                   s == "-fmodules" || s == "-fcxx-modules" ||
                   s.starts_with("-fmodule-file") || s.starts_with("-fmodule-map-file") ||
                   s.starts_with("-fprebuilt-module-path") || s == "-ast-merge") {
            return reject(s);
        }
    }
    return true;
}
#endif

int clangCompile(llvm::ArrayRef<const char *> argv, llvm::raw_ostream &log) {
    if (argv.size() < 2) { log << "Missing Clang driver argv\n"; return 2; }
#ifdef GDCC_CLANG_C_ONLY
    if (!cOnlyArgs(argv.drop_front(), log)) return 2;
#endif
    // The only supported operation is a trusted one-TU C object compilation.
    // Do not call Driver::ExecuteCompilation(), driver main, or cc1_main.
    llvm::IntrusiveRefCntPtr<clang::DiagnosticOptions> driverOptions(new clang::DiagnosticOptions());
    llvm::IntrusiveRefCntPtr<clang::DiagnosticIDs> ids(new clang::DiagnosticIDs());
    clang::TextDiagnosticPrinter driverPrinter(log, driverOptions.get());
    clang::DiagnosticsEngine driverDiags(ids, driverOptions.get(), &driverPrinter, false);
    clang::driver::Driver driver(argv[0], llvm::sys::getDefaultTargetTriple(), driverDiags);
    std::unique_ptr<clang::driver::Compilation> plan(driver.BuildCompilation(argv));
    if (!plan || plan->containsError() || driverDiags.hasErrorOccurred()) return 1;
    if (plan->getJobs().size() != 1) {
        log << "Expected exactly one compiler job, never an external job\n"; return 2;
    }
    const auto &job = *plan->getJobs().begin();
    llvm::ArrayRef<const char *> cc1(job.getArguments());
    if (cc1.empty() || llvm::StringRef(cc1.front()) != "-cc1") {
        log << "Expected integrated Clang frontend job\n"; return 2;
    }
    // User-facing production API must construct an allowlisted set of options;
    // this internal probe only replays commands produced by the trusted fixture.
    for (const char *arg : cc1) {
        llvm::StringRef s(arg);
        if (s == "-mllvm" || s == "-load" || s == "-plugin" || s == "-add-plugin" ||
            s.starts_with("-fpass-plugin=") || s.starts_with("-flto")) {
            log << "Unsupported global/plugin/LTO option: " << s << '\n'; return 2;
        }
    }
#ifdef GDCC_CLANG_C_ONLY
    if (!cOnlyArgs(cc1.drop_front(), log)) return 2;
#endif
    auto invocation = std::make_shared<clang::CompilerInvocation>();
    if (!clang::CompilerInvocation::CreateFromArgs(*invocation, cc1.drop_front(), driverDiags, argv[0]))
        return 1;
#ifdef GDCC_CLANG_C_ONLY
    const auto &lang = invocation->getLangOpts();
    const auto &inputs = invocation->getFrontendOpts().Inputs;
    if (inputs.size() != 1 ||
        inputs.front().getKind().getLanguage() != clang::Language::C ||
        inputs.front().getKind().getFormat() != clang::InputKind::Source ||
        lang.Modules || !invocation->getPreprocessorOpts().ImplicitPCHInclude.empty() ||
        !invocation->getFrontendOpts().ModuleFiles.empty() ||
        !invocation->getFrontendOpts().ASTMergeFiles.empty() ||
        lang.CPlusPlus || lang.ObjC || lang.OpenMP || lang.OpenACC ||
        lang.CUDA || lang.HIP || lang.SYCLIsDevice || lang.SYCLIsHost ||
        lang.HLSL || !cOnlyTriple(invocation->getTargetOpts().Triple)) {
        log << "GDCC C-only: compiler invocation must be one C input for the six supported targets\n";
        return 2;
    }
#endif
    if (invocation->getFrontendOpts().ProgramAction != clang::frontend::EmitObj) {
        log << "Only EmitObj is supported\n"; return 2;
    }
    // The CLI defaults to intentionally leaking compiler state at process exit.
    invocation->getFrontendOpts().DisableFree = false;
    invocation->getCodeGenOpts().DisableFree = false;
    clang::CompilerInstance compiler;
    compiler.setInvocation(invocation);
    compiler.setVerboseOutputStream(log);
    auto fs = llvm::vfs::getRealFileSystem();
    compiler.createDiagnostics(*fs, new clang::TextDiagnosticPrinter(log, &compiler.getDiagnosticOpts()));
    if (!compiler.hasDiagnostics()) return 1;
    clang::EmitObjAction action;
    const bool ok = compiler.ExecuteAction(action);
    return ok && !compiler.getDiagnostics().hasErrorOccurred() ? 0 : 1;
}

std::string signalSnapshot() {
    std::ostringstream out;
#ifndef _WIN32
    // Query every available signal disposition without changing it.
    for (int sig = 1; sig < NSIG; ++sig) {
        struct sigaction sa{};
        if (sigaction(sig, nullptr, &sa) == 0) {
            out << sig << ":handler=" << static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(sa.sa_sigaction))
                << ",flags=" << static_cast<unsigned>(sa.sa_flags) << ",mask=";
            for (int n = 1; n < NSIG; ++n) if (sigismember(&sa.sa_mask, n) == 1) out << n << ',';
            out << '\n';
        }
    }
#else
    // Windows has no public enumeration/query API for arbitrary VEH/SEH
    // handlers. These limited process/CRT settings are observables, not proof
    // that the JVM's exception handlers have not changed.
    out << "process_error_mode=" << GetErrorMode() << '\n';
    out << "thread_error_mode=" << GetThreadErrorMode() << '\n';
#ifdef _MSC_VER
    out << "bridge_crt_abort_behavior=" << _set_abort_behavior(0, 0) << '\n';
    out << "bridge_crt_error_mode=" << _set_error_mode(_REPORT_ERRMODE) << '\n';
#endif
#endif
    return out.str();
}

Result runNative(int op, const std::vector<std::string> &args) {
    // A snapshot uses OS queries only, not the LLVM compiler/linker; allow
    // it after an explicit fatal only in this disposable test harness.
    if (op == 4) return {0, true, signalSnapshot()};
    if (poisoned) return {-100, false, "Native toolchain poisoned: restart the engine process"};
    if (op < 0 || op > 3) return {2, true, "Unknown probe operation"};
    Result result;
    auto argv = ptrs(args);
    // All native library calls are on a native thread (no JNIEnv on it). This
    // does NOT isolate native memory or process-global signal dispositions.
    std::thread worker([&] {
        FatalState fatal;
        llvm::raw_string_ostream diagnostics(result.diagnostics);
        // Stock CRC changes process signal handlers (test JVM only).
        // With GDCC's patched LLVMSupport archive this same interface uses
        // explicit exits only, no process-global signal hooks.
        llvm::CrashRecoveryContext::Enable();
        llvm::install_fatal_error_handler(fatalHandler, &fatal);
        {
            llvm::CrashRecoveryContext crc;
            crc.DumpStackAndCleanupOnFailure = false;
#if defined(_WIN32) && (defined(_M_ARM64) || defined(__aarch64__))
            // Windows ARM64 CRT longjmp unwinds native frames. Keep the
            // C++ exception handlers outside the explicit recovery point:
            // the observed clang-cl + ThinLTO failure is consistent with
            // unwinding across the former catch scope inside the callback;
            // the nested LLD CRC (no bridge catch in between) passed.
            // All explicit exits still use the real LLVM fatal/Process::Exit
            // paths; the strict return/poison/signal tests are unchanged.
            bool returned = true;
            try {
                if (op == 2 || op == 3) {
                    returned = crc.RunSafely([op] {
                        if (op == 2)
                            llvm::report_fatal_error("JNI probe: explicit LLVM fatal error", false);
                        else
                            llvm::sys::Process::Exit(72);
                    });
                } else {
                    returned = crc.RunSafely([&] {
#else
            const bool returned = crc.RunSafely([&] {
                try {
#endif
                    if (op == 0) {
                        std::call_once(initTargets, [] {
                            LLVMInitializeX86TargetInfo();
                            LLVMInitializeX86Target();
                            LLVMInitializeX86TargetMC();
                            LLVMInitializeX86AsmPrinter();
                            LLVMInitializeX86AsmParser();
                            LLVMInitializeAArch64TargetInfo();
                            LLVMInitializeAArch64Target();
                            LLVMInitializeAArch64TargetMC();
                            LLVMInitializeAArch64AsmPrinter();
                            LLVMInitializeAArch64AsmParser();
                        });
                        result.code = clangCompile(argv, diagnostics);
                    } else if (op == 1) {
                        if (argv.empty()) { result.code = 2; diagnostics << "Missing LLD argv\n"; return; }
                        // Both LLD output streams are captured. lldMain handles
                        // its own nested CRC and global CommonLinkerContext.
                        auto linkArgs = argv;
                        const llvm::StringRef program = argv.front();
                        // Limit the linker worker pool in this controlled probe.
                        linkArgs.push_back(program.ends_with("lld-link") ? "/threads:1" : "--threads=1");
                        auto linked = lld::lldMain(linkArgs, diagnostics, diagnostics, drivers);
                        result.code = linked.retCode;
                        result.canRunAgain = linked.canRunAgain;
                    } else if (op == 2) {
                        llvm::report_fatal_error("JNI probe: explicit LLVM fatal error", false);
                    } else {
                        llvm::sys::Process::Exit(72);
                    }
#if defined(_WIN32) && (defined(_M_ARM64) || defined(__aarch64__))
                    });
                }
            } catch (const std::exception &e) {
                result.code = 73; result.canRunAgain = false;
                diagnostics << "C++ exception at bridge boundary: " << e.what() << '\n';
            } catch (...) {
                result.code = 73; result.canRunAgain = false;
                diagnostics << "Unknown C++ exception at bridge boundary\n";
            }
#else
                } catch (const std::exception &e) {
                    result.code = 73; result.canRunAgain = false;
                    diagnostics << "C++ exception at bridge boundary: " << e.what() << '\n';
                } catch (...) {
                    result.code = 73; result.canRunAgain = false;
                    diagnostics << "Unknown C++ exception at bridge boundary\n";
                }
            });
#endif
            if (!returned) {
                result.code = crc.RetCode;
                result.canRunAgain = false;
                diagnostics << "CRC stopped native operation; code=" << crc.RetCode << '\n';
            }
        }
        llvm::remove_fatal_error_handler();
        llvm::CrashRecoveryContext::Disable();
        if (fatal.message[0]) diagnostics << "LLVM fatal: " << fatal.message << '\n';
        if (!result.canRunAgain) diagnostics << "Native engine marked poisoned\n";
    });
    worker.join();
    if (!result.canRunAgain) poisoned = true;
    return result;
}

jobject javaResult(JNIEnv *env, const Result &result) {
    jclass type = env->FindClass("Probe$Result");
    if (!type) return nullptr;
    jmethodID ctor = env->GetMethodID(type, "<init>", "(IZ[B)V");
    if (!ctor) return nullptr;
    if (result.diagnostics.size() > static_cast<size_t>(std::numeric_limits<jsize>::max())) {
        env->ThrowNew(env->FindClass("java/lang/IllegalStateException"), "Diagnostics too large");
        return nullptr;
    }
    jbyteArray bytes = env->NewByteArray(static_cast<jsize>(result.diagnostics.size()));
    if (!bytes) return nullptr;
    if (!result.diagnostics.empty()) {
        env->SetByteArrayRegion(bytes, 0, static_cast<jsize>(result.diagnostics.size()),
                               reinterpret_cast<const jbyte *>(result.diagnostics.data()));
        if (env->ExceptionCheck()) return nullptr;
    }
    return env->NewObject(type, ctor, static_cast<jint>(result.code),
                          static_cast<jboolean>(result.canRunAgain), bytes);
}
} // namespace

extern "C" JNIEXPORT jobject JNICALL Java_Probe_invoke(JNIEnv *env, jclass, jint op, jobjectArray inputs) {
    try {
        std::vector<std::string> args;
        if (!inputs) return javaResult(env, {2, true, "Null argument array"});
        const jsize count = env->GetArrayLength(inputs);
        for (jsize i = 0; i < count; ++i) {
            auto item = static_cast<jbyteArray>(env->GetObjectArrayElement(inputs, i));
            if (env->ExceptionCheck()) return nullptr;
            if (!item) return javaResult(env, {2, true, "Null argument"});
            const jsize n = env->GetArrayLength(item);
            std::string arg(static_cast<size_t>(n), '\0');
            if (n) env->GetByteArrayRegion(item, 0, n, reinterpret_cast<jbyte *>(arg.data()));
            env->DeleteLocalRef(item);
            if (env->ExceptionCheck()) return nullptr;
            if (arg.find('\0') != std::string::npos) return javaResult(env, {2, true, "NUL in argv"});
            args.push_back(std::move(arg));
        }
        std::lock_guard<std::mutex> lock(gate);
        return javaResult(env, runNative(op, args));
    } catch (const std::exception &e) {
        // All C++ exceptions are contained by native code; never cross JNI.
        poisoned = true;
        return javaResult(env, {73, false, e.what()});
    } catch (...) {
        poisoned = true;
        return javaResult(env, {73, false, "Unknown JNI bridge exception"});
    }
}
