cmake_minimum_required(VERSION 3.16)
project(worldline_engine LANGUAGES CXX)

find_path(RAPIDJSON_INCLUDE_DIR rapidjson/document.h)
if(NOT RAPIDJSON_INCLUDE_DIR)
    message(FATAL_ERROR "Install rapidjson-dev or set RAPIDJSON_INCLUDE_DIR")
endif()

add_library(worldline_core engine.cpp tools.cpp)
target_compile_features(worldline_core PUBLIC cxx_std_17)
target_compile_options(worldline_core PRIVATE -Wall -Wextra -Wpedantic)
target_include_directories(worldline_core PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})
target_include_directories(worldline_core SYSTEM PRIVATE ${RAPIDJSON_INCLUDE_DIR})

add_executable(worldline-engine main.cpp)
target_link_libraries(worldline-engine PRIVATE worldline_core)

include(CTest)
if(BUILD_TESTING)
    add_executable(engine-lifecycle tests/lifecycle.cpp)
    target_link_libraries(engine-lifecycle PRIVATE worldline_core)
    add_test(NAME engine-lifecycle COMMAND engine-lifecycle)
endif()
