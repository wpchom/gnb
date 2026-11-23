# Injected into a package's configure with -DCMAKE_PROJECT_INCLUDE=<this file>.
#
# CMake itself evaluates every usage requirement (INTERFACE_* properties and generator
# expressions) and writes it as plain data, one "key<TAB>value" per line, to
#   <build dir>/gnb/<target>.txt      one file per library target
#   <build dir>/gnb/targets.txt       the names of those targets
# gnb turns that data into GN. Nothing here writes GN, so nothing here escapes anything.
# The usage requirements of a target already include those of the targets it links
# (CMake evaluates INTERFACE_* properties through INTERFACE_LINK_LIBRARIES), so the data
# of one target is complete; `link` only says which libraries to link.
# A target the project defines itself, builds by default and a consumer can link (a static
# or header-only library) is marked `default`: it is what a package exports unless its
# recipe lists `exports.libs`.
# Needs CMake >= 3.19 (cmake_language(DEFER)).

get_property(_gnb_queued GLOBAL PROPERTY GNB_EXPORT_QUEUED)
if(NOT _gnb_queued)
  set_property(GLOBAL PROPERTY GNB_EXPORT_QUEUED TRUE)
  cmake_language(DEFER DIRECTORY "${CMAKE_SOURCE_DIR}" CALL gnb_export_targets)
endif()

function(gnb_collect_targets directory result)
  get_property(found DIRECTORY "${directory}" PROPERTY BUILDSYSTEM_TARGETS)
  get_property(subdirectories DIRECTORY "${directory}" PROPERTY SUBDIRECTORIES)
  foreach(sub IN LISTS subdirectories)
    gnb_collect_targets("${sub}" more)
    list(APPEND found ${more})
  endforeach()
  set(${result} "${found}" PARENT_SCOPE)
endfunction()

# TRUE when `all` does not build the target: EXCLUDE_FROM_ALL on it or on a directory above it.
function(gnb_excluded target result)
  get_target_property(excluded ${target} EXCLUDE_FROM_ALL)
  if(NOT excluded)
    get_target_property(directory ${target} SOURCE_DIR)
    while(directory AND NOT excluded)
      get_property(excluded DIRECTORY "${directory}" PROPERTY EXCLUDE_FROM_ALL)
      get_property(directory DIRECTORY "${directory}" PROPERTY PARENT_DIRECTORY)
    endwhile()
  endif()
  if(excluded)
    set(${result} TRUE PARENT_SCOPE)
  else()
    set(${result} FALSE PARENT_SCOPE)
  endif()
endfunction()

# One record line per list value, or nothing when the (generator expression) list is empty.
function(gnb_records result key list_expression)
  set(${result}
      "$<$<BOOL:${list_expression}>:${key}\t$<JOIN:${list_expression},\n${key}\t>\n>"
      PARENT_SCOPE)
endfunction()

# Splits INTERFACE_LINK_LIBRARIES into the target names to link (deps) and the plain
# linker inputs (syslib).
function(gnb_classify_links target deps syslib)
  get_target_property(items ${target} INTERFACE_LINK_LIBRARIES)
  set(found "")
  set(sys "")
  if(items AND NOT items MATCHES "-NOTFOUND$")
    foreach(item IN LISTS items)
      if(item MATCHES "^\\$<LINK_ONLY:(.*)>$")
        set(item "${CMAKE_MATCH_1}")
      endif()
      if(item MATCHES "^\\$<(BUILD_INTERFACE|TARGET_NAME_IF_EXISTS):(.*)>$")
        set(item "${CMAKE_MATCH_2}")
      endif()
      if(item MATCHES "^\\$<")
        message(WARNING "gnb: ${target}: link item '${item}' is not understood, dropped")
        continue()
      endif()
      foreach(entry IN LISTS item)
        if(TARGET "${entry}")
          list(APPEND found "${entry}")
        else()
          list(APPEND sys "${entry}")
        endif()
      endforeach()
    endforeach()
  endif()
  set(${deps} "${found}" PARENT_SCOPE)
  set(${syslib} "${sys}" PARENT_SCOPE)
endfunction()

function(gnb_export_targets)
  gnb_collect_targets("${CMAKE_SOURCE_DIR}" candidates)
  set(pending ${candidates})
  set(exported "")
  set(directory "${CMAKE_BINARY_DIR}/gnb")
  while(pending)
    list(POP_FRONT pending target)
    if(target IN_LIST exported)
      continue()
    endif()
    get_target_property(type ${target} TYPE)
    if(NOT type MATCHES "^(STATIC_LIBRARY|SHARED_LIBRARY|OBJECT_LIBRARY|INTERFACE_LIBRARY|UNKNOWN_LIBRARY)$")
      continue()
    endif()
    list(APPEND exported "${target}")
    gnb_classify_links(${target} deps syslib)
    list(APPEND pending ${deps})  # imported targets are reached through links

    set(text "type\t${type}\n")
    if(type MATCHES "^(STATIC_LIBRARY|SHARED_LIBRARY|UNKNOWN_LIBRARY)$")
      string(APPEND text "artifact\t$<TARGET_LINKER_FILE:${target}>\n")
    endif()
    gnb_excluded(${target} excluded)
    if(target IN_LIST candidates AND type MATCHES "^(STATIC_LIBRARY|INTERFACE_LIBRARY)$"
       AND NOT excluded)
      string(APPEND text "default\t1\n")
    endif()
    foreach(dep IN LISTS deps)
      string(APPEND text "link\t${dep}\n")
    endforeach()
    foreach(item IN LISTS syslib)
      string(APPEND text "syslib\t${item}\n")
    endforeach()
    foreach(spec
        "include|INTERFACE_INCLUDE_DIRECTORIES"
        "system_include|INTERFACE_SYSTEM_INCLUDE_DIRECTORIES"
        "define|INTERFACE_COMPILE_DEFINITIONS"
        "option|INTERFACE_COMPILE_OPTIONS"
        "link_option|INTERFACE_LINK_OPTIONS"
        "link_dir|INTERFACE_LINK_DIRECTORIES")
      string(REPLACE "|" ";" spec "${spec}")
      list(GET spec 0 key)
      list(GET spec 1 property)
      gnb_records(records ${key} "$<TARGET_PROPERTY:${target},${property}>")
      string(APPEND text "${records}")
    endforeach()
    file(GENERATE OUTPUT "${directory}/${target}.txt" CONTENT "${text}")
  endwhile()
  list(JOIN exported "\n" names)
  file(GENERATE OUTPUT "${directory}/targets.txt" CONTENT "${names}\n")
endfunction()
