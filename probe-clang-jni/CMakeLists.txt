cmake_minimum_required(VERSION 3.24)
project(gdcc_jni_probe VERSION 0.1 LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

find_package(LLVM 20.1.8 EXACT REQUIRED CONFIG)
find_package(Clang REQUIRED CONFIG)
find_package(LLD REQUIRED CONFIG)
find_package(JNI REQUIRED)
find_package(Threads REQUIRED)

message(STATUS "LLVM version: ${LLVM_PACKAGE_VERSION} (${LLVM_DIR})")
message(STATUS "Clang CMake directory: ${Clang_DIR}")
message(STATUS "LLD CMake directory: ${LLD_DIR}")
message(STATUS "LLVM targets: ${LLVM_TARGETS_TO_BUILD}")
foreach(component X86 AArch64)
  if(NOT component IN_LIST LLVM_TARGETS_TO_BUILD)
    message(FATAL_ERROR "Missing LLVM target backend: ${component}")
  endif()
endforeach()

# This initial probe uses the apt.llvm.org shared LLVM/Clang packages. In
# particular, avoid creating a second LLVM runtime by linking the static LLVM
# component archives in addition to the monolithic shared LLVM library.
foreach(dependency clang-cpp lldELF lldCOFF lldMinGW lldMachO lldCommon LLVM Threads::Threads)
  if(NOT TARGET ${dependency})
    message(FATAL_ERROR "Missing imported CMake target '${dependency}'")
  endif()
endforeach()

add_library(gdcc_jni_probe SHARED bridge.cpp)
target_include_directories(gdcc_jni_probe SYSTEM PRIVATE
  ${LLVM_INCLUDE_DIRS} ${CLANG_INCLUDE_DIRS} ${LLD_INCLUDE_DIRS}
  ${JNI_INCLUDE_DIRS})
separate_arguments(LLVM_DEFINITIONS_LIST NATIVE_COMMAND "${LLVM_DEFINITIONS}")
target_compile_options(gdcc_jni_probe PRIVATE ${LLVM_DEFINITIONS_LIST})
target_link_libraries(gdcc_jni_probe PRIVATE clang-cpp lldELF lldCOFF
  lldMinGW lldMachO lldCommon LLVM Threads::Threads)

# JNIEXPORT explicitly exposes the bridge entry points. C++ internals are not
# part of the exported API. The JVM itself supplies the JNI function table;
# there is no direct link dependency on libjvm.
set_target_properties(gdcc_jni_probe PROPERTIES
  CXX_VISIBILITY_PRESET hidden
  VISIBILITY_INLINES_HIDDEN YES
  LIBRARY_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/lib"
  RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/lib")
