cmake_minimum_required(VERSION 3.24)
project(gdcc_jni_probe VERSION 0.1 LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
option(GDCC_JNI_STATIC_LLVM "Link static Clang/LLD/LLVM component archives" OFF)
set(GDCC_JNI_PATCHED_SUPPORT "" CACHE FILEPATH "Replacement LLVMSupport static archive from the embedded patch")

find_package(LLVM 20.1.8 EXACT REQUIRED CONFIG)
find_package(JNI REQUIRED)
find_package(Threads REQUIRED)

message(STATUS "LLVM version: ${LLVM_PACKAGE_VERSION} (${LLVM_DIR})")
message(STATUS "LLVM targets: ${LLVM_TARGETS_TO_BUILD}")
foreach(component X86 AArch64)
  if(NOT component IN_LIST LLVM_TARGETS_TO_BUILD)
    message(FATAL_ERROR "Missing LLVM target backend: ${component}")
  endif()
endforeach()

add_library(gdcc_jni_probe SHARED bridge.cpp)
target_include_directories(gdcc_jni_probe SYSTEM PRIVATE
  ${LLVM_INCLUDE_DIRS} ${JNI_INCLUDE_DIRS})
separate_arguments(LLVM_DEFINITIONS_LIST NATIVE_COMMAND "${LLVM_DEFINITIONS}")
target_compile_options(gdcc_jni_probe PRIVATE ${LLVM_DEFINITIONS_LIST})
target_link_libraries(gdcc_jni_probe PRIVATE Threads::Threads)

if(GDCC_JNI_STATIC_LLVM AND NOT WIN32)
  # Ubuntu's exported Clang targets may depend on the monolithic shared LLVM.
  # Refer directly to component archives so replacement of LLVMSupport is
  # deterministic and no second stock LLVM runtime can enter the JNI library.
  find_program(GDCC_LLVM_CONFIG NAMES llvm-config HINTS "${LLVM_TOOLS_BINARY_DIR}" NO_DEFAULT_PATH REQUIRED)
  execute_process(COMMAND "${GDCC_LLVM_CONFIG}" --link-static --libfiles all
    OUTPUT_VARIABLE LLVM_ARCHIVE_TEXT OUTPUT_STRIP_TRAILING_WHITESPACE COMMAND_ERROR_IS_FATAL ANY)
  separate_arguments(LLVM_ARCHIVES NATIVE_COMMAND "${LLVM_ARCHIVE_TEXT}")
  execute_process(COMMAND "${GDCC_LLVM_CONFIG}" --link-static --system-libs
    OUTPUT_VARIABLE LLVM_SYSTEM_TEXT OUTPUT_STRIP_TRAILING_WHITESPACE COMMAND_ERROR_IS_FATAL ANY)
  separate_arguments(LLVM_SYSTEM_LIBS NATIVE_COMMAND "${LLVM_SYSTEM_TEXT}")

  set(CLANG_ARCHIVES)
  set(LLD_ARCHIVES)
  foreach(dir IN LISTS LLVM_LIBRARY_DIRS)
    file(GLOB candidates "${dir}/libclang*.a")
    list(APPEND CLANG_ARCHIVES ${candidates})
    foreach(name ELF COFF MinGW MachO Common)
      if(EXISTS "${dir}/liblld${name}.a")
        list(APPEND LLD_ARCHIVES "${dir}/liblld${name}.a")
      endif()
    endforeach()
  endforeach()
  if(NOT CLANG_ARCHIVES)
    message(FATAL_ERROR "No static Clang archives found")
  endif()
  list(REMOVE_DUPLICATES CLANG_ARCHIVES)
  list(REMOVE_DUPLICATES LLD_ARCHIVES)
  list(LENGTH LLD_ARCHIVES lld_count)
  if(NOT lld_count EQUAL 5)
    message(FATAL_ERROR "Required five LLD static archives not found: ${LLD_ARCHIVES}")
  endif()

  if(GDCC_JNI_PATCHED_SUPPORT)
    if(NOT EXISTS "${GDCC_JNI_PATCHED_SUPPORT}")
      message(FATAL_ERROR "Missing patched LLVMSupport archive")
    endif()
    set(replaced 0)
    set(PATCHED_ARCHIVES)
    foreach(archive IN LISTS LLVM_ARCHIVES)
      get_filename_component(name "${archive}" NAME)
      if(name STREQUAL "libLLVMSupport.a")
        list(APPEND PATCHED_ARCHIVES "${GDCC_JNI_PATCHED_SUPPORT}")
        math(EXPR replaced "${replaced} + 1")
      else()
        list(APPEND PATCHED_ARCHIVES "${archive}")
      endif()
    endforeach()
    if(NOT replaced EQUAL 1)
      message(FATAL_ERROR "Expected exactly one LLVMSupport archive to replace, found ${replaced}")
    endif()
    set(LLVM_ARCHIVES ${PATCHED_ARCHIVES})
    message(STATUS "Using patched LLVMSupport archive: ${GDCC_JNI_PATCHED_SUPPORT}")
  endif()

  if(APPLE)
    # Darwin linker automatically re-scans archives. GNU --start-group and
    # --exclude-libs flags have no Darwin equivalents. Export only JNI entry.
    set(SYSTEM_LIBS)
    set(expect_framework FALSE)
    foreach(item IN LISTS LLVM_SYSTEM_LIBS)
      if(expect_framework)
        find_library(framework_${item} NAMES "${item}" REQUIRED)
        list(APPEND SYSTEM_LIBS "${framework_${item}}")
        set(expect_framework FALSE)
      elseif(item STREQUAL "-framework")
        set(expect_framework TRUE)
      else()
        list(APPEND SYSTEM_LIBS "${item}")
      endif()
    endforeach()
    if(expect_framework)
      message(FATAL_ERROR "Incomplete framework flag from llvm-config")
    endif()
    target_link_directories(gdcc_jni_probe PRIVATE ${LLVM_LIBRARY_DIRS})
    target_link_libraries(gdcc_jni_probe PRIVATE
      ${CLANG_ARCHIVES} ${LLD_ARCHIVES} ${LLVM_ARCHIVES} ${SYSTEM_LIBS})
    target_link_options(gdcc_jni_probe PRIVATE
      "-Wl,-map,${CMAKE_BINARY_DIR}/jni-link.map"
      "-Wl,-exported_symbol,_Java_Probe_invoke")
    set_target_properties(gdcc_jni_probe PROPERTIES BUILD_RPATH "${LLVM_LIBRARY_DIRS}")
  else()
    target_link_libraries(gdcc_jni_probe PRIVATE "-Wl,--start-group"
      ${CLANG_ARCHIVES} ${LLD_ARCHIVES} ${LLVM_ARCHIVES} "-Wl,--end-group"
      ${LLVM_SYSTEM_LIBS})
    target_link_options(gdcc_jni_probe PRIVATE -fuse-ld=lld
      "-Wl,-z,defs,--exclude-libs,ALL" "-Wl,-Map,${CMAKE_BINARY_DIR}/jni-link.map")
  endif()
else()
  if(GDCC_JNI_PATCHED_SUPPORT)
    if(NOT WIN32 OR NOT GDCC_JNI_STATIC_LLVM)
      message(FATAL_ERROR "A replacement LLVMSupport requires static component mode")
    endif()
    if(NOT EXISTS "${GDCC_JNI_PATCHED_SUPPORT}" OR NOT TARGET LLVMSupport)
      message(FATAL_ERROR "Missing patched archive or imported LLVMSupport target")
    endif()
    get_target_property(support_type LLVMSupport TYPE)
    if(NOT support_type STREQUAL "STATIC_LIBRARY")
      message(FATAL_ERROR "LLVMSupport must be an imported static library")
    endif()
    # Preserve LLVMSupport's exported transitive system-library interface,
    # replacing only the archive for every imported configuration.
    get_target_property(configs LLVMSupport IMPORTED_CONFIGURATIONS)
    set_target_properties(LLVMSupport PROPERTIES IMPORTED_LOCATION "${GDCC_JNI_PATCHED_SUPPORT}")
    foreach(config IN LISTS configs)
      string(TOUPPER "${config}" config_upper)
      set_target_properties(LLVMSupport PROPERTIES
        "IMPORTED_LOCATION_${config_upper}" "${GDCC_JNI_PATCHED_SUPPORT}")
    endforeach()
    message(STATUS "Using patched LLVMSupport archive: ${GDCC_JNI_PATCHED_SUPPORT}")
  endif()
  find_package(Clang REQUIRED CONFIG)
  find_package(LLD REQUIRED CONFIG)
  target_include_directories(gdcc_jni_probe SYSTEM PRIVATE
    ${CLANG_INCLUDE_DIRS} ${LLD_INCLUDE_DIRS})
  message(STATUS "Clang CMake directory: ${Clang_DIR}")
  message(STATUS "LLD CMake directory: ${LLD_DIR}")
  foreach(dependency lldELF lldCOFF lldMinGW lldMachO lldCommon)
    if(NOT TARGET ${dependency})
      message(FATAL_ERROR "Missing imported CMake target '${dependency}'")
    endif()
  endforeach()
  if(GDCC_JNI_STATIC_LLVM)
    # Official Windows tarballs contain the MSVC static component libraries,
    # not the Linux distribution's clang-cpp and libLLVM shared libraries.
    llvm_map_components_to_libnames(GDCC_TARGET_LIBS
      X86CodeGen X86AsmParser X86Desc X86Info
      AArch64CodeGen AArch64AsmParser AArch64Desc AArch64Info)
    target_link_libraries(gdcc_jni_probe PRIVATE clangDriver clangFrontend clangCodeGen
      lldELF lldCOFF lldMinGW lldMachO lldCommon ${GDCC_TARGET_LIBS})
  else()
    foreach(dependency clang-cpp LLVM)
      if(NOT TARGET ${dependency})
        message(FATAL_ERROR "Need shared target '${dependency}' (or GDCC_JNI_STATIC_LLVM=ON)")
      endif()
    endforeach()
    target_link_libraries(gdcc_jni_probe PRIVATE clang-cpp lldELF lldCOFF
      lldMinGW lldMachO lldCommon LLVM)
  endif()
endif()

if(WIN32)
  target_compile_definitions(gdcc_jni_probe PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN)
endif()

# JNIEXPORT explicitly exposes the bridge entry points. C++ internals are not
# part of the exported API. The JVM supplies the JNI function table.
set_target_properties(gdcc_jni_probe PROPERTIES
  CXX_VISIBILITY_PRESET hidden
  VISIBILITY_INLINES_HIDDEN YES
  LIBRARY_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/lib"
  RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/lib")
