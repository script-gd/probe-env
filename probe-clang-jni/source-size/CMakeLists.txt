# LLVM's source-tree external project. The top-level LLVM CMake already defines
# all of the LLVM, Clang and LLD targets, including their transitive link graph.
# Do not use installed SDKs here or a configure-time archive glob.
if(NOT CMAKE_SYSTEM_NAME STREQUAL "Linux" OR NOT LLVM_VERSION_MAJOR EQUAL 20)
  message(FATAL_ERROR "This experiment requires an in-tree Linux LLVM 20 build")
endif()

if(NOT LLVM_TARGETS_TO_BUILD STREQUAL "X86;AArch64")
  message(FATAL_ERROR "The size matrix must build exactly X86 and AArch64")
endif()
if(LLVM_LINK_LLVM_DYLIB OR CLANG_LINK_CLANG_DYLIB OR BUILD_SHARED_LIBS)
  message(FATAL_ERROR "The size matrix must statically link all LLVM code")
endif()

find_package(JNI REQUIRED COMPONENTS JVM)
find_package(Threads REQUIRED)

add_library(gdcc_jni_probe SHARED "${CMAKE_CURRENT_LIST_DIR}/../bridge.cpp")
add_dependencies(gdcc_jni_probe clang-tablegen-targets intrinsics_gen)
target_include_directories(gdcc_jni_probe SYSTEM PRIVATE
  "${LLVM_MAIN_SRC_DIR}/include"
  "${LLVM_BINARY_DIR}/include"
  "${LLVM_MAIN_SRC_DIR}/../clang/include"
  "${LLVM_BINARY_DIR}/tools/clang/include"
  "${LLVM_MAIN_SRC_DIR}/../lld/include"
  "${LLVM_BINARY_DIR}/tools/lld/include"
  ${JNI_INCLUDE_DIRS})

# Unlike upstream LLVM's mostly exception-free targets, this plain CMake
# target must catch any exceptions from the host-side JNI/thread wrapper.
target_compile_options(gdcc_jni_probe PRIVATE -fexceptions)
target_compile_features(gdcc_jni_probe PRIVATE cxx_std_17)

llvm_map_components_to_libnames(GDCC_TARGET_LIBS
  X86CodeGen X86AsmParser X86Desc X86Info
  AArch64CodeGen AArch64AsmParser AArch64Desc AArch64Info)
target_link_libraries(gdcc_jni_probe PRIVATE
  clangDriver clangFrontend clangCodeGen
  lldELF lldCOFF lldMinGW lldMachO lldCommon
  ${GDCC_TARGET_LIBS}
  Threads::Threads)

# Give both the normal ELF linker and ThinLTO the same exact public ABI.
# The version script exports only the JNI call; every other definition is
# local. GC and safe ICF are enabled identically in all six variants.
set(GDCC_EXPORT_SCRIPT "${CMAKE_CURRENT_LIST_DIR}/exports.map")
target_link_options(gdcc_jni_probe PRIVATE
  "-Wl,--version-script=${GDCC_EXPORT_SCRIPT}"
  "-Wl,-z,defs,--exclude-libs,ALL,--gc-sections,--icf=safe"
  "-Wl,-Map,${LLVM_BINARY_DIR}/jni-link.map")
set_target_properties(gdcc_jni_probe PROPERTIES
  LINK_DEPENDS "${GDCC_EXPORT_SCRIPT}"
  CXX_VISIBILITY_PRESET hidden
  VISIBILITY_INLINES_HIDDEN YES
  LIBRARY_OUTPUT_DIRECTORY "${LLVM_BINARY_DIR}/lib")
