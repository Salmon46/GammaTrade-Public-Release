cmake_minimum_required(VERSION 3.16)
project(gammatrade_core VERSION 1.0.0 LANGUAGES CXX)

option(GAMMATRADE_BUILD_TESTS "Build the C++ tests" ON)
option(GAMMATRADE_INSTALL "Install headers, libraries, and CMake package config" ON)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
if(NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)
  set(CMAKE_BUILD_TYPE Release)
endif()

if(SKBUILD AND MSVC)
  # Bundle the MSVC C++ runtime into the wheel DLL so Windows machines without
  # the VC++ Redistributable can load it; c_api.h and plugin.h are pure C ABI.
  set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")
endif()

find_package(Threads REQUIRED)

# Linked into the shared library, the tests, the order router, and the standalone C++ runner
add_library(gammatrade_engine STATIC src/engine.cpp src/risk_manager.cpp src/plugins.cpp src/fix44.cpp)
target_include_directories(gammatrade_engine PUBLIC
  $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/include>
  $<INSTALL_INTERFACE:include>)
set_target_properties(gammatrade_engine PROPERTIES POSITION_INDEPENDENT_CODE ON)
target_link_libraries(gammatrade_engine PUBLIC ${CMAKE_DL_LIBS} Threads::Threads)
if(UNIX AND NOT APPLE)
  target_link_libraries(gammatrade_engine PUBLIC rt)
endif()
if(MSVC)
  target_compile_options(gammatrade_engine PRIVATE /W4)
else()
  target_compile_options(gammatrade_engine PRIVATE -Wall -Wextra)
endif()

# Loaded from Python via ctypes and linked by standalone C++ binaries
add_library(gammatrade_core SHARED src/c_api.cpp src/batch.cpp)
target_link_libraries(gammatrade_core PRIVATE gammatrade_engine Threads::Threads)
target_include_directories(gammatrade_core INTERFACE
  $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/include>
  $<INSTALL_INTERFACE:include>)
target_compile_definitions(gammatrade_core PRIVATE GAMMATRADE_CORE_EXPORTS)
set_target_properties(gammatrade_core PROPERTIES CXX_VISIBILITY_PRESET hidden)
if(MSVC)
  target_compile_options(gammatrade_core PRIVATE /W4)
else()
  target_compile_options(gammatrade_core PRIVATE -Wall -Wextra)
endif()

if(SKBUILD)
  # Wheel: place the native library inside the Python package
  install(TARGETS gammatrade_core
          LIBRARY DESTINATION gammatrade/core
          RUNTIME DESTINATION gammatrade/core)
  # Install C++ SDK & protocol headers for `gammatrade build`
  install(FILES include/gammatrade/plugin.h include/gammatrade/sdk.hpp
                include/gammatrade/types.hpp include/gammatrade/order_book.hpp
          DESTINATION gammatrade/include/gammatrade)
  install(FILES include/gammatrade/ipc/spsc_ring.hpp include/gammatrade/ipc/latency.hpp
                include/gammatrade/ipc/messages.hpp
          DESTINATION gammatrade/include/gammatrade/ipc)
  install(FILES include/gammatrade/fix/fix44.hpp
          DESTINATION gammatrade/include/gammatrade/fix)
else()
  if(GAMMATRADE_BUILD_TESTS)
    enable_testing()
    add_executable(gammatrade_tests tests/test_engine.cpp)
    target_link_libraries(gammatrade_tests PRIVATE gammatrade_engine)
    add_test(NAME engine COMMAND gammatrade_tests)
  endif()

  if(GAMMATRADE_INSTALL)
    include(GNUInstallDirs)
    include(CMakePackageConfigHelpers)

    install(TARGETS gammatrade_engine gammatrade_core
            EXPORT GammaTradeTargets
            ARCHIVE DESTINATION ${CMAKE_INSTALL_LIBDIR}
            LIBRARY DESTINATION ${CMAKE_INSTALL_LIBDIR}
            RUNTIME DESTINATION ${CMAKE_INSTALL_BINDIR})
    install(DIRECTORY include/gammatrade DESTINATION ${CMAKE_INSTALL_INCLUDEDIR})
    install(EXPORT GammaTradeTargets
            FILE GammaTradeTargets.cmake
            NAMESPACE GammaTrade::
            DESTINATION ${CMAKE_INSTALL_LIBDIR}/cmake/GammaTrade)

    configure_package_config_file(
      ${CMAKE_CURRENT_SOURCE_DIR}/cmake/GammaTradeConfig.cmake.in
      ${CMAKE_CURRENT_BINARY_DIR}/GammaTradeConfig.cmake
      INSTALL_DESTINATION ${CMAKE_INSTALL_LIBDIR}/cmake/GammaTrade)
    write_basic_package_version_file(
      ${CMAKE_CURRENT_BINARY_DIR}/GammaTradeConfigVersion.cmake
      VERSION ${PROJECT_VERSION}
      COMPATIBILITY SameMajorVersion)
    install(FILES
      ${CMAKE_CURRENT_BINARY_DIR}/GammaTradeConfig.cmake
      ${CMAKE_CURRENT_BINARY_DIR}/GammaTradeConfigVersion.cmake
      DESTINATION ${CMAKE_INSTALL_LIBDIR}/cmake/GammaTrade)
  endif()
endif()
