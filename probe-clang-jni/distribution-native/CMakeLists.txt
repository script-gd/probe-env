# Build JNI inside the version-pinned LLVM source-tree CMake graph.
# Do not link or glob any installed component archives.
if(NOT LLVM_VERSION_MAJOR EQUAL 20 OR NOT LLVM_VERSION_MINOR EQUAL 1 OR NOT LLVM_VERSION_PATCH EQUAL 8)
  message(FATAL_ERROR "Distribution requires the in-tree LLVM 20 build")
endif()
if(NOT LLVM_TARGETS_TO_BUILD STREQUAL "X86;AArch64")
  message(FATAL_ERROR "Distribution must build exactly X86 and AArch64")
endif()
if(LLVM_LINK_LLVM_DYLIB OR CLANG_LINK_CLANG_DYLIB OR BUILD_SHARED_LIBS)
  message(FATAL_ERROR "Distribution must link all LLVM code statically")
endif()
if(NOT LLVM_ENABLE_LTO STREQUAL "Thin")
  message(FATAL_ERROR "Distribution requires ThinLTO")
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
target_compile_features(gdcc_jni_probe PRIVATE cxx_std_17)
if(GDCC_CLANG_C_ONLY)
  target_compile_definitions(gdcc_jni_probe PRIVATE GDCC_CLANG_C_ONLY=1)
endif()
if(WIN32)
  target_compile_options(gdcc_jni_probe PRIVATE /EHsc)
  target_compile_definitions(gdcc_jni_probe PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN)
  set_target_properties(gdcc_jni_probe PROPERTIES WINDOWS_EXPORT_ALL_SYMBOLS OFF)
else()
  target_compile_options(gdcc_jni_probe PRIVATE -fexceptions)
endif()

llvm_map_components_to_libnames(GDCC_TARGET_LIBS
  X86CodeGen X86AsmParser X86Desc X86Info
  AArch64CodeGen AArch64AsmParser AArch64Desc AArch64Info)
target_link_libraries(gdcc_jni_probe PRIVATE
  clangDriver clangFrontend clangCodeGen lldELF lldCOFF lldMinGW lldMachO lldCommon
  ${GDCC_TARGET_LIBS} Threads::Threads)

set(GDCC_MAP "${LLVM_BINARY_DIR}/jni-link.map")
if(WIN32)
  set(GDCC_EXPORT_SCRIPT "${CMAKE_CURRENT_LIST_DIR}/exports.def")
  target_link_options(gdcc_jni_probe PRIVATE "/DEF:${GDCC_EXPORT_SCRIPT}"
    "/OPT:REF" "/OPT:ICF" "/MAP:${GDCC_MAP}")
elseif(APPLE)
  set(GDCC_EXPORT_SCRIPT "${CMAKE_CURRENT_LIST_DIR}/exports.macho")
  target_link_options(gdcc_jni_probe PRIVATE
    "-Wl,-exported_symbols_list,${GDCC_EXPORT_SCRIPT}"
    "-Wl,-dead_strip,-dead_strip_dylibs,--icf=safe"
    "-Wl,-map,${GDCC_MAP}")
else()
  set(GDCC_EXPORT_SCRIPT "${CMAKE_CURRENT_LIST_DIR}/exports.map")
  target_link_options(gdcc_jni_probe PRIVATE
    "-Wl,--version-script=${GDCC_EXPORT_SCRIPT}"
    "-Wl,-z,defs,--exclude-libs,ALL,--gc-sections,--icf=safe"
    "-Wl,-Map,${GDCC_MAP}")
endif()

# JNI bridge is the only intended ABI; all runtime loader/unwind information
# must be retained. Keep the Mach-O install name relative.
set_target_properties(gdcc_jni_probe PROPERTIES
  LINK_DEPENDS "${GDCC_EXPORT_SCRIPT}"
  CXX_VISIBILITY_PRESET hidden VISIBILITY_INLINES_HIDDEN YES
  ARCHIVE_OUTPUT_DIRECTORY "${LLVM_BINARY_DIR}/lib"
  LIBRARY_OUTPUT_DIRECTORY "${LLVM_BINARY_DIR}/lib"
  RUNTIME_OUTPUT_DIRECTORY "${LLVM_BINARY_DIR}/lib")
if(APPLE)
  set_target_properties(gdcc_jni_probe PROPERTIES
    INSTALL_NAME_DIR "@rpath" BUILD_WITH_INSTALL_NAME_DIR TRUE)
endif()
