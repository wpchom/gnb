# Injected into a package's configure with -DCMAKE_PROJECT_INCLUDE=<this file>.
#
# CMake itself evaluates every usage requirement (INTERFACE_* properties and generator
# expressions) and this file writes it as the package's `.cps` document (CPS: Common
# Package Specification, JSON) to ${GNB_CPS_DIR}/${GNB_PACKAGE_NAME}.cps, where gnb
# reads it back (`backends.cps`) and turns it into GN. Nothing here writes GN.
# The usage requirements of a target already include those of the targets it links
# (CMake evaluates INTERFACE_* properties through INTERFACE_LINK_LIBRARIES), so the data
# of one target is complete; `requires` only says which components to link.
# Paths are written as CMake gives them (absolute build-tree paths): gnb's `.cps` files
# must not contain relative ones. Install-only values ($<INSTALL_INTERFACE:...>) and
# values of other configurations ($<$<CONFIG:...>:...>) are dropped: a gnb consumer
# uses the build tree, one configuration at a time.
# A target the project defines itself, builds by default and a consumer can link (a
# static or header-only library) lands in default_components: it is what a package
# exports unless `GNB_EXPORT_LIBS` names the exported targets (the recipe's
# `exports.libs`).
# Needs CMake >= 4.3: `find_package` reads the `.cps` documents gnb writes for packages.

if(NOT DEFINED GNB_CPS_DIR OR NOT DEFINED GNB_PACKAGE_NAME)
  return()  # someone configures the package by hand: nothing to write, no error
endif()
# an empty GNB_EXPORT_LIBS still means "decide here" (the recipe lists no exports.libs)
if(NOT DEFINED GNB_PACKAGE_VERSION)
  set(GNB_PACKAGE_VERSION "")
endif()
if(NOT DEFINED GNB_EXPORT_LIBS)
  set(GNB_EXPORT_LIBS "")
endif()

get_property(_gnb_queued GLOBAL PROPERTY GNB_CPS_QUEUED)
if(NOT _gnb_queued)
  set_property(GLOBAL PROPERTY GNB_CPS_QUEUED TRUE)
  cmake_language(DEFER DIRECTORY "${CMAKE_SOURCE_DIR}" CALL gnb_cps_write)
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

# TRUE when `all` does not build the target: EXCLUDE_FROM_ALL on it or on a directory
# above it.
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
          # another package's target (imported by `find_package`) is not this package's:
          # it has a `.cps` and a registration of its own, which gnb links
          get_target_property(imported "${entry}" IMPORTED)
          if(NOT imported)
            list(APPEND found "${entry}")
          endif()
        else()
          list(APPEND sys "${entry}")
        endif()
      endforeach()
    endforeach()
  endif()
  set(${deps} "${found}" PARENT_SCOPE)
  set(${syslib} "${sys}" PARENT_SCOPE)
endfunction()

# One value of a list-valued usage requirement, ready for JSON: BUILD_INTERFACE is
# unwrapped (a gnb consumer uses the build tree) and INSTALL_INTERFACE is dropped (its
# paths only exist after an install gnb never does). The value of another configuration
# is dropped as well: this file runs at the end of the configure, when CONFIG queries
# answer at once. A generate-time expression would leave its `$<...>` text in the file,
# so one is a warning, not an error (a flag the package spelled this way still reaches
# the compiler through the package's own build).
function(gnb_component_value value result)
  if(value MATCHES "^\\$<BUILD_INTERFACE:(.*)>$")
    set(value "${CMAKE_MATCH_1}")
  elseif(value MATCHES "^\\$<INSTALL_INTERFACE:.*>$")
    set(value "")
  else()
    string(CONFIGURE value "${value}" @ONLY)  # ${VAR} refs answer at once
    if(value MATCHES "\\$<")
      message(WARNING "gnb: usage requirement '${value}' is a generator expression that "
        "cannot be evaluated yet; it is left out of the interface data")
      set(value "")
    endif()
  endif()
  set(${result} "${value}" PARENT_SCOPE)
endfunction()

# The values of one usage requirement, as a flat list (empty ones dropped).
function(gnb_component_values target property result)
  set(values "")
  get_target_property(items ${target} ${property})
  if(NOT items OR items MATCHES "-NOTFOUND$")
    set(${result} "" PARENT_SCOPE)
    return()
  endif()
  # `;` is CMake's list separator and cannot be appended quoted; the separator below
  # (0x01, written as a literal byte) is one no flag or path contains
  set(sep "")
  set(joined "")
  foreach(item IN LISTS items)
    gnb_component_value("${item}" value)
    if(NOT value)
      continue()
    endif()
    set(joined "${joined}${sep}${value}")
  endforeach()
  if(NOT joined)
    set(${result} "" PARENT_SCOPE)
    return()
  endif()
  string(REPLACE "${sep}" ";" values "${joined}")
  string(REGEX REPLACE "^;" "" values "${values}")
  string(REPLACE "${sep}" "" values "${values}")
  set(${result} "${values}" PARENT_SCOPE)
endfunction()

# `text` escaped for the inside of one JSON string (no surrounding quotes):
# backslash, quote, tab, newline and carriage return become their JSON escapes.
# shortcut: other control characters (0x01 and the like) pass through and would make
# invalid JSON; they cannot occur in a path or flag in practice, and CMake regex has
# no \x escape to strip them.
function(gnb_json_string result text)
  string(REPLACE "\\" "\\\\" text "${text}")
  string(REPLACE "\"" "\\\"" text "${text}")
  string(REPLACE "\t" "\\t" text "${text}")
  string(REPLACE "\n" "\\n" text "${text}")
  string(REPLACE "\r" "\\r" text "${text}")
  set(${result} "${text}" PARENT_SCOPE)
endfunction()

# `values` as the inside of a JSON array of strings (`"a", "b"`). `gnb_json_string` is
# the one escape (quotes, backslashes, control characters); its limits are documented
# there.
function(gnb_json_array result values)
  set(items "")
  foreach(value IN LISTS values)
    gnb_json_string(escaped "${value}")
    list(APPEND items "\"${escaped}\"")
  endforeach()
  list(JOIN items ", " joined)
  set(${result} "${joined}" PARENT_SCOPE)
endfunction()

function(gnb_cps_write)
  gnb_collect_targets("${CMAKE_SOURCE_DIR}" candidates)
  set(pending ${candidates})
  set(exported "")
  while(pending)
    list(POP_FRONT pending target)
    if(target IN_LIST exported)
      continue()
    endif()
    get_target_property(type ${target} TYPE)
    if(NOT type MATCHES
        "^(STATIC_LIBRARY|SHARED_LIBRARY|OBJECT_LIBRARY|INTERFACE_LIBRARY|UNKNOWN_LIBRARY)$")
      continue()
    endif()
    list(APPEND exported "${target}")
    gnb_classify_links(${target} deps syslib)
    list(APPEND pending ${deps})  # imported targets are reached through links

    # the component's type by what the target is; an object library has no file a
    # consumer links, so it is an interface component like a header-only one
    if(type STREQUAL "STATIC_LIBRARY")
      set(kind "archive")
    elseif(type MATCHES "^(SHARED_LIBRARY|UNKNOWN_LIBRARY)$")
      set(kind "dylib")
    else()
      set(kind "interface")
    endif()
    set(location "")
    if(NOT kind STREQUAL "interface")
      # deferred to generate time: the file's name only exists then
      set(location "$<TARGET_LINKER_FILE:${target}>")
    endif()

    # the component's includes: both include kinds, read back as plain includes (CPS
    # has no -isystem concept)
    set(includes "")
    foreach(property
        INTERFACE_INCLUDE_DIRECTORIES INTERFACE_SYSTEM_INCLUDE_DIRECTORIES)
      gnb_component_values(${target} ${property} found)
      list(APPEND includes ${found})
    endforeach()
    list(REMOVE_DUPLICATES includes)
    gnb_json_array(json "${includes}")

    set(definitions "")
    gnb_component_values(${target} INTERFACE_COMPILE_DEFINITIONS items)
    foreach(item IN LISTS items)
      if(item MATCHES "^([^=]+)=(.*)$")
        set(name "${CMAKE_MATCH_1}")
        set(value "${CMAKE_MATCH_2}")
        gnb_json_string(name "${name}")
        gnb_json_string(value "${value}")
        list(APPEND definitions "\"${name}\": \"${value}\"")
      else()
        gnb_json_string(name "${item}")
        list(APPEND definitions "\"${name}\": null")
      endif()
    endforeach()
    list(JOIN definitions ", " json_definitions)

    gnb_component_values(${target} INTERFACE_COMPILE_OPTIONS compile_flags)
    gnb_json_array(json_compile_flags "${compile_flags}")

    # link flags: INTERFACE_LINK_OPTIONS plus the link directories as -L entries
    gnb_component_values(${target} INTERFACE_LINK_OPTIONS link_options)
    gnb_component_values(${target} INTERFACE_LINK_DIRECTORIES link_dirs)
    foreach(dir IN LISTS link_dirs)
      list(APPEND link_options "-L${dir}")
    endforeach()
    gnb_json_array(json_link_flags "${link_options}")

    # what to link: the linked components' files (their location, resolved at generate
    # time), then plain names ("m") and file paths as they are
    set(libraries "")
    foreach(dep IN LISTS deps)
      get_target_property(dep_type ${dep} TYPE)
      if(dep_type MATCHES "^(STATIC_LIBRARY|SHARED_LIBRARY|UNKNOWN_LIBRARY)$")
        list(APPEND libraries "$<TARGET_LINKER_FILE:${dep}>")
      endif()
    endforeach()
    list(APPEND libraries ${syslib})
    gnb_json_array(json_link_libraries "${libraries}")

    set(requires "")
    foreach(dep IN LISTS deps)
      list(APPEND requires ":${dep}")
    endforeach()
    gnb_json_array(json_requires "${requires}")

    gnb_json_string(json_name "${target}")
    set(component "{
      \"type\": \"${kind}\",")
    if(location)
      set(component "${component}
      \"location\": \"${location}\",")
    endif()
    set(component "${component}
      \"includes\": [${json}],
      \"definitions\": {\"*\": {${json_definitions}}},
      \"compile_flags\": [${json_compile_flags}],
      \"link_flags\": [${json_link_flags}],
      \"link_libraries\": [${json_link_libraries}],
      \"requires\": [${json_requires}]
    }")
    set(components "${components}
      \"${json_name}\": ${component},")
    list(APPEND names "${target}")
  endwhile()

  # the default components: the recipe's exports.libs, else the project's own static
  # and header-only libraries that `all` builds
  set(defaults "")
  foreach(target IN LISTS GNB_EXPORT_LIBS)
    list(APPEND defaults "${target}")
  endforeach()
  if(NOT defaults)
    foreach(target IN LISTS candidates)
      get_target_property(type ${target} TYPE)
      if(NOT type MATCHES "^(STATIC_LIBRARY|INTERFACE_LIBRARY)$")
        continue()
      endif()
      gnb_excluded(${target} excluded)
      if(NOT excluded)
        list(APPEND defaults "${target}")
      endif()
    endforeach()
  endif()
  foreach(target IN LISTS defaults)
    if(NOT target IN_LIST names)
      message(FATAL_ERROR "gnb: exports libs include '${target}', which is not a library "
        "target of the CMake project")
    endif()
  endforeach()
  gnb_json_array(json_defaults "${defaults}")
  gnb_json_string(json_version "${GNB_PACKAGE_VERSION}")
  string(REGEX REPLACE ",$" "" components "${components}")
  set(document "{
  \"cps_version\": \"0.15.0\",
  \"name\": \"${GNB_PACKAGE_NAME}\",
  \"cps_path\": \"@prefix@/${GNB_PACKAGE_NAME}/cps\",
  \"version\": \"${json_version}\",
  \"components\": {${components}
  },
  \"default_components\": [${json_defaults}]
}
")
  file(GENERATE OUTPUT "${GNB_CPS_DIR}/${GNB_PACKAGE_NAME}.cps" CONTENT "${document}")
endfunction()
