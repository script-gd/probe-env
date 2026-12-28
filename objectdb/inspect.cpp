// Diagnostic mode, no writes to Godot. Observe the real entry on each platform.
#include "gdextension_interface.h"
#include <cstdio>
#include <cstdint>
#ifdef _WIN32
#include <windows.h>
#define EXPORT __declspec(dllexport)
#else
#include <dlfcn.h>
#define EXPORT __attribute__((visibility("default")))
#endif
static void empty(void*,GDExtensionInitializationLevel) {}
extern "C" EXPORT GDExtensionBool bench_init(GDExtensionInterfaceGetProcAddress get,
             GDExtensionClassLibraryPtr,GDExtensionInitialization *init) {
  auto entry=get("object_get_instance_from_id");
  if(!entry) return 0;
  auto pc=reinterpret_cast<std::uintptr_t>(entry);
#ifdef _WIN32
  auto base=reinterpret_cast<std::uintptr_t>(GetModuleHandleW(nullptr));
#else
  Dl_info d{};
  if(!dladdr(reinterpret_cast<void*>(pc),&d)) return 0;
  auto base=reinterpret_cast<std::uintptr_t>(d.dli_fbase);
#endif
  FILE *out=std::fopen("results/entry.txt","w");
  if(!out) return 0;
  std::fprintf(out,"rva=%llx bytes=",(unsigned long long)(pc-base));
  for(int i=0;i<224;++i) std::fprintf(out,"%02x",unsigned(reinterpret_cast<const unsigned char*>(pc)[i]));
  std::fprintf(out,"\n");
  std::fclose(out);
  *init={GDEXTENSION_INITIALIZATION_SCENE,nullptr,empty,empty};
  return 1;
}
