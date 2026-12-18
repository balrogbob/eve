# eve_audio.dll: one C file plus the vendored miniaudio header. No dependencies outside the tree.
cmake_minimum_required(VERSION 3.20)

if(POLICY CMP0091)
    cmake_policy(SET CMP0091 NEW)
endif()

# Static CRT: Python loads the DLL without needing another runtime shipped alongside it.
set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")

project(eve_audio LANGUAGES C)

if(NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)
    set(CMAKE_BUILD_TYPE Release CACHE STRING "Build type" FORCE)
endif()

set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)

add_library(eve_audio SHARED eve_audio.c)

target_include_directories(eve_audio PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})

target_compile_definitions(eve_audio PRIVATE EA_BUILD_DLL MINIAUDIO_IMPLEMENTATION _CRT_SECURE_NO_WARNINGS)

if(MSVC)
    target_compile_options(eve_audio PRIVATE /W3 /utf-8)
    # eve/audio/bin holds the DLL and nothing else: no pdb, no incremental link file.
    set_property(TARGET eve_audio PROPERTY MSVC_DEBUG_INFORMATION_FORMAT "")
    target_link_options(eve_audio PRIVATE /DEBUG:NONE)
else()
    target_compile_options(eve_audio PRIVATE -O2 -Wall -fvisibility=hidden)
endif()

if(WIN32)
    # miniaudio loads most of the audio COM APIs itself; these are the import libraries it needs
    # for WASAPI (WASAPI loopback included) and for the WinMM/DirectSound fallbacks.
    target_link_libraries(eve_audio PRIVATE ole32 runtimeobject uuid oleaut32)
    if(MINGW)
        target_link_libraries(eve_audio PRIVATE windowsapp)
    endif()
else()
    find_package(Threads REQUIRED)
    target_link_libraries(eve_audio PRIVATE Threads::Threads m)
endif()

# Ship the DLL straight into eve/audio/bin so the ctypes loader finds it next to native.py. The
# import library and .exp are build noise, so they stay in the build tree.
set(EVE_OUTPUT_DIR ${CMAKE_CURRENT_SOURCE_DIR}/../eve/audio/bin)
set(EVE_IMPLIB_DIR ${CMAKE_CURRENT_BINARY_DIR}/implib)
set_target_properties(eve_audio PROPERTIES
    OUTPUT_NAME eve_audio
    LIBRARY_OUTPUT_DIRECTORY ${EVE_OUTPUT_DIR}
    RUNTIME_OUTPUT_DIRECTORY ${EVE_OUTPUT_DIR}
    ARCHIVE_OUTPUT_DIRECTORY ${EVE_IMPLIB_DIR})

foreach(cfg Debug Release RelWithDebInfo MinSizeRel)
    string(TOUPPER ${cfg} CFG)
    set_target_properties(eve_audio PROPERTIES
        LIBRARY_OUTPUT_DIRECTORY_${CFG} ${EVE_OUTPUT_DIR}
        RUNTIME_OUTPUT_DIRECTORY_${CFG} ${EVE_OUTPUT_DIR}
        ARCHIVE_OUTPUT_DIRECTORY_${CFG} ${EVE_IMPLIB_DIR})
endforeach()
