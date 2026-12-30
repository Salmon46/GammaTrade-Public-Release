cmake_minimum_required(VERSION 3.18)
project(gammatrade_router LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()

set(GAMMATRADE_BUILD_TESTS OFF CACHE BOOL "" FORCE)
add_subdirectory(${CMAKE_CURRENT_SOURCE_DIR}/../../cpp core)

find_package(PkgConfig REQUIRED)
find_package(Protobuf REQUIRED)
find_package(prometheus-cpp CONFIG REQUIRED)
find_package(spdlog REQUIRED)
pkg_check_modules(HIREDIS REQUIRED IMPORTED_TARGET hiredis)

set(PROTO_DIR ${CMAKE_CURRENT_SOURCE_DIR}/../../proto)
protobuf_generate_cpp(PROTO_SOURCES PROTO_HEADERS ${PROTO_DIR}/gammatrade.proto)

add_library(router_lib STATIC router.cpp ${PROTO_SOURCES})
target_include_directories(router_lib PUBLIC ${CMAKE_CURRENT_SOURCE_DIR} ${CMAKE_CURRENT_BINARY_DIR})
target_link_libraries(router_lib PUBLIC gammatrade_engine protobuf::libprotobuf)

add_executable(router main.cpp redis.cpp)
target_compile_options(router PRIVATE -Wall -Wextra)
target_link_libraries(router PRIVATE router_lib prometheus-cpp::pull spdlog::spdlog PkgConfig::HIREDIS)

enable_testing()
add_executable(router_tests test_router.cpp)
target_link_libraries(router_tests PRIVATE router_lib)
add_test(NAME router COMMAND router_tests)
