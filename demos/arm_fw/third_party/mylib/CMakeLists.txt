cmake_minimum_required(VERSION 4.2)
project(mylib C)
add_library(mylib STATIC a.c)
target_include_directories(mylib PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/include)
