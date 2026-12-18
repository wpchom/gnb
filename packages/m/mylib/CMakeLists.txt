cmake_minimum_required(VERSION 4.2)
project(mylib C)
add_custom_command(
  OUTPUT ${CMAKE_CURRENT_BINARY_DIR}/gen/mylib_version.h
  COMMAND ${CMAKE_COMMAND} -E copy ${CMAKE_CURRENT_SOURCE_DIR}/mylib_version.h.in ${CMAKE_CURRENT_BINARY_DIR}/gen/mylib_version.h
  DEPENDS mylib_version.h.in
  VERBATIM)
add_library(mylib STATIC ${CMAKE_CURRENT_BINARY_DIR}/gen/mylib_version.h a.c b.c)
target_include_directories(mylib PUBLIC
  ${CMAKE_CURRENT_SOURCE_DIR}/include
  ${CMAKE_CURRENT_BINARY_DIR}/gen)
