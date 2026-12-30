cmake_minimum_required(VERSION 3.16)
project(gammatrade_runner VERSION 1.0.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

if(NOT TARGET gammatrade_engine)
  add_subdirectory(${CMAKE_CURRENT_SOURCE_DIR}/../../cpp ${CMAKE_CURRENT_BINARY_DIR}/cpp_core EXCLUDE_FROM_ALL)
endif()

add_executable(gammatrade_runner main.cpp)
target_link_libraries(gammatrade_runner PRIVATE gammatrade_core gammatrade_engine)
target_include_directories(gammatrade_runner PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/../../cpp/include)
if(MSVC)
  target_compile_options(gammatrade_runner PRIVATE /W4)
else()
  target_compile_options(gammatrade_runner PRIVATE -Wall -Wextra)
endif()

if(WIN32)
  add_custom_command(TARGET gammatrade_runner POST_BUILD
    COMMAND ${CMAKE_COMMAND} -E copy_if_different
      $<TARGET_FILE:gammatrade_core>
      $<TARGET_FILE_DIR:gammatrade_runner>)
endif()
