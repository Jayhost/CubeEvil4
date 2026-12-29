// The Vulkan surface of the desktop shell's window (vk_api.h CreateDesktopSurface).
#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#define VK_USE_PLATFORM_WIN32_KHR
#else
#include <SDL3/SDL_vulkan.h>
#include <cstring>
#endif

#include "vk_api.h"

namespace re4vk {

const char *DesktopSurfaceExtension() {
#ifdef _WIN32
  return VK_KHR_WIN32_SURFACE_EXTENSION_NAME;
#else
  Uint32 count = 0;
  const char *const *exts = SDL_Vulkan_GetInstanceExtensions(&count);
  for (Uint32 i = 0; i < count; ++i) {
    if (std::strcmp(exts[i], VK_KHR_SURFACE_EXTENSION_NAME) != 0)
      return exts[i];
  }
  return "VK_KHR_xlib_surface";
#endif
}

bool CreateDesktopSurface(VkInstance instance, void *window, VkSurfaceKHR *surface, std::string *error) {
#ifdef _WIN32
  auto create = reinterpret_cast<PFN_vkCreateWin32SurfaceKHR>(InstanceProc(instance, "vkCreateWin32SurfaceKHR"));
  if (!create) {
    *error = "no vkCreateWin32SurfaceKHR";
    return false;
  }
  VkWin32SurfaceCreateInfoKHR ci = Make<VkWin32SurfaceCreateInfoKHR>(VK_STRUCTURE_TYPE_WIN32_SURFACE_CREATE_INFO_KHR);
  ci.hinstance = GetModuleHandleW(nullptr);
  ci.hwnd = static_cast<HWND>(window);
  const VkResult r = create(instance, &ci, nullptr, surface);
  if (r != VK_SUCCESS) {
    *error = std::string("vkCreateWin32SurfaceKHR: ") + ResultName(r);
    return false;
  }
  return true;
#else
  if (!SDL_Vulkan_CreateSurface(static_cast<SDL_Window *>(window), instance, nullptr, surface)) {
    *error = std::string("SDL_Vulkan_CreateSurface: ") + SDL_GetError();
    return false;
  }
  return true;
#endif
}

} // namespace re4vk
