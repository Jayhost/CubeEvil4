# CubeEvil4 for the desktop (Windows 10/11 x64 and Linux x86_64): the shell around the game core

# (port/whole) with SDL3 (window, sound, controllers, keyboard and mouse) and the app's Vulkan renderer.

cmake_minimum_required(VERSION 3.20)

project(cubeevil4_desktop C CXX)



set(CMAKE_CXX_STANDARD 17)

set(CMAKE_CXX_STANDARD_REQUIRED ON)

if(NOT WIN32)

    set(CMAKE_POSITION_INDEPENDENT_CODE ON)

endif()

get_filename_component(RE4_PORT "${CMAKE_CURRENT_SOURCE_DIR}/.." ABSOLUTE)

set(RE4_APP_CPP "${RE4_PORT}/android-decomp/app/src/main/cpp")

set(RE4_CORE_RUNTIME "${RE4_PORT}/whole/runtime")



set(RE4_CORE_BUILD "" CACHE PATH "the core's build folder (e.g. port/build/whole-x86_64-O2)")

if(WIN32)

    set(RE4_SDL3 "$ENV{HOME}/win-tools/SDL3-3.4.20/x86_64-w64-mingw32" CACHE PATH "SDL3 for mingw (x86_64-w64-mingw32 folder)")

    set(RE4_VULKAN_HEADERS "$ENV{HOME}/vk-tools/root/usr/include" CACHE PATH "Vulkan headers (vulkan/vulkan.h)")

    set(RE4_KHR_HEADERS "$ENV{HOME}/win-tools/khr-headers" CACHE PATH "Khronos GLES3/KHR headers")

    set(RE4_IMGUI "$ENV{HOME}/win-tools/imgui-1.93.0" CACHE PATH "Dear ImGui's source release")

else()

    set(RE4_SDL3 "" CACHE PATH "Optional custom SDL3 install prefix (leave empty to use system SDL3)")

    set(RE4_VULKAN_HEADERS "/usr/include" CACHE PATH "Vulkan headers (vulkan/vulkan.h)")

    set(RE4_KHR_HEADERS "/usr/include" CACHE PATH "Khronos GLES3/KHR headers (GLES3/, KHR/)")

    set(RE4_IMGUI "$ENV{HOME}/linux-tools/imgui" CACHE PATH "Dear ImGui's source release")

endif()



find_package(Python3 REQUIRED COMPONENTS Interpreter)

if(NOT RE4_GLSLANG_DIR)

    if(EXISTS "$ENV{HOME}/linux-tools/glslang")

        set(RE4_GLSLANG_DIR "$ENV{HOME}/linux-tools/glslang")

    else()

        set(RE4_GLSLANG_DIR "$ENV{HOME}/Android/android-ndk-r28c/sources/third_party/shaderc/third_party/glslang")

    endif()

endif()



foreach(need RE4_CORE_BUILD RE4_VULKAN_HEADERS RE4_KHR_HEADERS RE4_IMGUI)

    if(NOT ${need} OR NOT EXISTS "${${need}}")

        message(FATAL_ERROR "${need} not found (${${need}})")

    endif()

endforeach()



# Locate SDL3

if(WIN32)

    if(NOT RE4_SDL3 OR NOT EXISTS "${RE4_SDL3}")

        message(FATAL_ERROR "RE4_SDL3 not found (${RE4_SDL3})")

    endif()

    add_library(re4_sdl3 INTERFACE)

    target_include_directories(re4_sdl3 SYSTEM INTERFACE "${RE4_SDL3}/include")

    target_link_libraries(re4_sdl3 INTERFACE "${RE4_SDL3}/lib/libSDL3.dll.a")

    set(RE4_SDL3_TARGET re4_sdl3)

else()

    if(RE4_SDL3)

        list(PREPEND CMAKE_PREFIX_PATH "${RE4_SDL3}")

    endif()

    find_package(SDL3 REQUIRED CONFIG)

    set(RE4_SDL3_TARGET SDL3::SDL3)

endif()



# Locate core libraries

if(WIN32)

    set(RE4_MAIN_LIB "${RE4_CORE_BUILD}/libre4_main.dll.a")

    set(RE4_PLATFORM_LIB "${RE4_CORE_BUILD}/libre4_platform.dll.a")

else()

    find_library(RE4_MAIN_LIB NAMES re4_main PATHS "${RE4_CORE_BUILD}" NO_DEFAULT_PATH REQUIRED)

    find_library(RE4_PLATFORM_LIB NAMES re4_platform PATHS "${RE4_CORE_BUILD}" NO_DEFAULT_PATH REQUIRED)

endif()



# glslang: the app's recipe (GLSL to SPIR-V at run time)

if(WIN32)

    include_directories(BEFORE SYSTEM "${CMAKE_CURRENT_SOURCE_DIR}/win")

endif()

include("${RE4_APP_CPP}/cmake/glslang.cmake")

if(NOT RE4_HAVE_GLSLANG)

    message(FATAL_ERROR "glslang not found (RE4_GLSLANG_DIR=${RE4_GLSLANG_DIR})")

endif()

target_compile_options(re4_glslang PRIVATE -w)



# the upscalers' shader texts (as the app's CMakeLists.txt embeds them)

foreach(embed "ffx_a=third_party/fidelityfx-fsr/ffx_a.h" "ffx_fsr1=third_party/fidelityfx-fsr/ffx_fsr1.h"

        "sgsr1=third_party/snapdragon-gsr/sgsr1_shader_mobile.frag")

    string(FIND "${embed}" "=" at)

    string(SUBSTRING "${embed}" 0 ${at} embed_name)

    math(EXPR at "${at} + 1")

    string(SUBSTRING "${embed}" ${at} -1 embed_file)

    file(READ "${RE4_APP_CPP}/${embed_file}" embed_text)

    file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/embed/${embed_name}.inc" "R\"EMBED(${embed_text})EMBED\"")

endforeach()



# the renderer: Vulkan only (RE4_VK_DESKTOP: the window's surface comes from the shell)

add_library(re4_zstd STATIC "${RE4_APP_CPP}/third_party/zstd/zstddeclib.c")
set_target_properties(re4_zstd PROPERTIES POSITION_INDEPENDENT_CODE ON)
if(MSVC)
  target_compile_options(re4_zstd PRIVATE /O2)
else()
  target_compile_options(re4_zstd PRIVATE -O3)
endif()

add_library(re4_desktop_gx STATIC

    "${RE4_APP_CPP}/vk_api.cpp" "${RE4_APP_CPP}/vk_context.cpp" "${RE4_APP_CPP}/vk_memory.cpp"

    "${RE4_APP_CPP}/vk_shader.cpp" "${RE4_APP_CPP}/gx_vk_shader.cpp" "${RE4_APP_CPP}/gx_vk.cpp"

    "${RE4_APP_CPP}/gx_core.cpp" "${RE4_APP_CPP}/gx_renderer.cpp" "${RE4_APP_CPP}/gx_gl_shader.cpp"

    "${RE4_APP_CPP}/gx_texture.cpp" "${RE4_APP_CPP}/gx_upscale.cpp" "${RE4_APP_CPP}/tex_pack.cpp"

    "${RE4_APP_CPP}/word_sharpen.cpp" "${RE4_PORT}/tools/texpack/etc2.cpp"

    src/gx_desktop.cpp src/vk_surface_win32.cpp src/posix_desktop.cpp)

target_link_libraries(re4_desktop_gx PUBLIC re4_zstd)
set(RE4_BASIS_DIR "${CMAKE_CURRENT_LIST_DIR}/../third_party/basis_universal")
if(EXISTS "${RE4_BASIS_DIR}/transcoder/basisu_transcoder.cpp")
  add_library(re4_basis_transcoder STATIC "${RE4_BASIS_DIR}/transcoder/basisu_transcoder.cpp")
  set_target_properties(re4_basis_transcoder PROPERTIES POSITION_INDEPENDENT_CODE ON)
  if(MSVC)
    target_compile_options(re4_basis_transcoder PRIVATE /O2)
  else()
    target_compile_options(re4_basis_transcoder PRIVATE -O3)
  endif()
  target_include_directories(re4_basis_transcoder PUBLIC "${RE4_BASIS_DIR}/transcoder" PRIVATE "${RE4_BASIS_DIR}/zstd")
  target_compile_definitions(re4_basis_transcoder PUBLIC
    BASISD_SUPPORT_KTX2=1
    BASISD_SUPPORT_KTX2_ZSTD=1
  )
  target_compile_definitions(re4_basis_transcoder PRIVATE
    BASISD_SUPPORT_BC7=1
    BASISD_SUPPORT_ETC2_EAC_A8=1
    BASISD_SUPPORT_ASTC=0
    BASISD_SUPPORT_PVRTC1=0
    BASISD_SUPPORT_PVRTC2=0
    BASISD_SUPPORT_ATC=0
    BASISD_SUPPORT_FXT1=0
  )
  target_link_libraries(re4_basis_transcoder PUBLIC re4_zstd)
  target_link_libraries(re4_desktop_gx PUBLIC re4_basis_transcoder)
  target_compile_definitions(re4_desktop_gx PRIVATE RE4_HAS_BASIS_TRANSCODER=1)
endif()
target_include_directories(re4_desktop_gx PUBLIC "${RE4_APP_CPP}" "${RE4_CORE_RUNTIME}" "${CMAKE_CURRENT_BINARY_DIR}/embed"

    "${RE4_PORT}/tools/texpack")

target_include_directories(re4_desktop_gx SYSTEM PUBLIC "${RE4_VULKAN_HEADERS}" "${RE4_KHR_HEADERS}")

target_compile_definitions(re4_desktop_gx PUBLIC RE4_VK_DESKTOP=1 RE4_GX_VULKAN=1)

target_compile_options(re4_desktop_gx PRIVATE -O2 -Wno-unused-parameter)

if(WIN32)

    target_include_directories(re4_desktop_gx SYSTEM BEFORE PRIVATE "${RE4_CORE_RUNTIME}/win")

    target_compile_options(re4_desktop_gx PRIVATE "SHELL:-include ${RE4_CORE_RUNTIME}/win/re4_posix_compat.h")

endif()

target_link_libraries(re4_desktop_gx PUBLIC "${RE4_PLATFORM_LIB}" re4_glslang ${RE4_SDL3_TARGET} pthread ${CMAKE_DL_LIBS})



# the disc import (the app's GameCubeDisc / DiscInstaller / RVZ reader)

add_library(re4_desktop_disc STATIC src/disc_import.cpp "${RE4_APP_CPP}/disc_rvz.cpp"

    "${RE4_APP_CPP}/language_pack.cpp" "${RE4_APP_CPP}/language_pack_zip.cpp" "${RE4_APP_CPP}/ports/yz2.cpp"

    "${RE4_PORT}/src/sha256.cpp")

target_include_directories(re4_desktop_disc PUBLIC src "${RE4_APP_CPP}" "${RE4_PORT}/include")

target_compile_options(re4_desktop_disc PRIVATE -O2)

if(NOT WIN32)

    target_compile_definitions(re4_desktop_disc PRIVATE _FILE_OFFSET_BITS=64 _fseeki64=fseeko _ftelli64=ftello)

endif()



# Dear ImGui with its SDL3 and Vulkan backends

add_library(re4_imgui STATIC "${RE4_IMGUI}/imgui.cpp" "${RE4_IMGUI}/imgui_draw.cpp" "${RE4_IMGUI}/imgui_tables.cpp"

    "${RE4_IMGUI}/imgui_widgets.cpp" "${RE4_IMGUI}/backends/imgui_impl_sdl3.cpp"

    "${RE4_IMGUI}/backends/imgui_impl_vulkan.cpp")

target_include_directories(re4_imgui PUBLIC "${RE4_IMGUI}" "${RE4_IMGUI}/backends")

target_include_directories(re4_imgui SYSTEM PUBLIC "${RE4_VULKAN_HEADERS}")

target_compile_definitions(re4_imgui PUBLIC IMGUI_IMPL_VULKAN_NO_PROTOTYPES IMGUI_DISABLE_OBSOLETE_FUNCTIONS)

target_compile_options(re4_imgui PRIVATE -O2 -w)

target_link_libraries(re4_imgui PUBLIC ${RE4_SDL3_TARGET})



# the texts in the app's 11 languages

file(GLOB re4_string_files "${RE4_PORT}/android-decomp/app/src/main/res/values*/strings_ingame.xml"

    "${CMAKE_CURRENT_SOURCE_DIR}/res/strings/values*/strings_desktop.xml")

add_custom_command(OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/strings/strings_gen.h" "${CMAKE_CURRENT_BINARY_DIR}/strings/strings_gen.inc"

    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tools/gen_strings.py"

        "${RE4_PORT}/android-decomp/app/src/main/res" "${CMAKE_CURRENT_SOURCE_DIR}/res/strings"

        "${CMAKE_CURRENT_BINARY_DIR}/strings"

    DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/tools/gen_strings.py" ${re4_string_files}

    COMMENT "the menus' texts (11 languages)")

add_custom_target(re4_strings DEPENDS "${CMAKE_CURRENT_BINARY_DIR}/strings/strings_gen.h")



# the version of the Android app this build goes with (app/build.gradle versionName)

file(STRINGS "${RE4_PORT}/android-decomp/app/build.gradle" re4_version_line REGEX "versionName[ ]+['\"][0-9.]+")

string(REGEX MATCH "[0-9]+[.][0-9]+[.][0-9]+" RE4_DESKTOP_VERSION "${re4_version_line}")

if(NOT RE4_DESKTOP_VERSION)

    set(RE4_DESKTOP_VERSION "0.0.0")

endif()



set(RE4_SHELL_SOURCES

    src/main.cpp src/hud_sensors.cpp src/input.cpp src/langpacks.cpp src/minimap.cpp

    src/photo.cpp src/settings.cpp src/text.cpp src/text_shape.cpp src/ui.cpp src/vblank.cpp)



if(WIN32)

    enable_language(RC)

    string(REPLACE "." "," re4_version_commas "${RE4_DESKTOP_VERSION},0")

    file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/res/re4_version.h"

        "#define RE4_VERSION ${re4_version_commas}\n#define RE4_VERSION_TEXT \"${RE4_DESKTOP_VERSION}\"\n")

    add_executable(CubeEvil4 WIN32 ${RE4_SHELL_SOURCES} res/cubeevil4.rc)

    set_source_files_properties(res/cubeevil4.rc PROPERTIES INCLUDE_DIRECTORIES "${CMAKE_CURRENT_BINARY_DIR}/res")

    target_link_libraries(CubeEvil4 PRIVATE shell32 ole32 uuid dxgi)

    set(RE4_SHELL_TARGET CubeEvil4)

else()

    add_library(CubeEvil4_shell SHARED ${RE4_SHELL_SOURCES})

    set_target_properties(CubeEvil4_shell PROPERTIES

        BUILD_RPATH "${RE4_CORE_BUILD}:$ORIGIN"

        INSTALL_RPATH "$ORIGIN")

    set(RE4_SHELL_TARGET CubeEvil4_shell)



    add_executable(CubeEvil4 src/linux_loader.c)

    target_include_directories(CubeEvil4 PRIVATE "${RE4_PORT}/whole/host")

    target_link_libraries(CubeEvil4 PRIVATE ${CMAKE_DL_LIBS})

    target_link_options(CubeEvil4 PRIVATE -fuse-ld=lld)

    add_dependencies(CubeEvil4 CubeEvil4_shell)

endif()



add_dependencies(${RE4_SHELL_TARGET} re4_strings)

target_compile_definitions(${RE4_SHELL_TARGET} PRIVATE RE4_DESKTOP_VERSION="${RE4_DESKTOP_VERSION}")

target_include_directories(${RE4_SHELL_TARGET} PRIVATE "${RE4_CORE_RUNTIME}" "${CMAKE_CURRENT_BINARY_DIR}/strings")

target_compile_options(${RE4_SHELL_TARGET} PRIVATE -O2)

target_link_libraries(${RE4_SHELL_TARGET} PRIVATE re4_desktop_gx re4_desktop_disc re4_imgui

    ${RE4_SDL3_TARGET} "${RE4_MAIN_LIB}" "${RE4_PLATFORM_LIB}" ${CMAKE_DL_LIBS})

target_link_options(${RE4_SHELL_TARGET} PRIVATE -fuse-ld=lld)



# the button mapping against the app's rules (tests/input_test.cpp)

add_executable(input_test tests/input_test.cpp src/input.cpp)

target_include_directories(input_test PRIVATE src "${RE4_CORE_RUNTIME}")

target_link_libraries(input_test PRIVATE ${RE4_SDL3_TARGET} "${RE4_MAIN_LIB}" "${RE4_PLATFORM_LIB}")

target_link_options(input_test PRIVATE -fuse-ld=lld)

if(NOT WIN32)

    set_target_properties(input_test PROPERTIES BUILD_RPATH "${RE4_CORE_BUILD}:$ORIGIN")

endif()



# 60 FPS on monitors faster than 60 Hz in a model of the swapchain (tests/pacing_test.cpp)

add_executable(pacing_test tests/pacing_test.cpp)

target_include_directories(pacing_test PRIVATE src)

target_link_options(pacing_test PRIVATE -fuse-ld=lld)

add_executable(gx_sandbox tests/gx_sandbox.cpp)

target_link_libraries(gx_sandbox PRIVATE re4_desktop_gx re4_imgui ${RE4_SDL3_TARGET} ${CMAKE_DL_LIBS})

target_link_options(gx_sandbox PRIVATE -fuse-ld=lld)

if(NOT WIN32)

    set_target_properties(gx_sandbox PROPERTIES BUILD_RPATH "${RE4_CORE_BUILD}:$ORIGIN")

endif()