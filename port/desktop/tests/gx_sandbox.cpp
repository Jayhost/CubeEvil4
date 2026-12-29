// Standalone 3D sandbox for CubeEvil4's Vulkan GX renderer (re4_desktop_gx).
// Boots in <1s without the game core or ISO, feeding procedural 3D test geometry
// (room corner, floor, smooth/low-poly spheres, crates, pillars, torus, and
// dynamic GX lights) straight through GxRenderer so GTAO, BSDF, and post-process
// shaders can be inspected and tuned interactively.
//
// Controls:
//   Left-drag / Arrow keys : Orbit camera
//   Mouse wheel / W, S     : Zoom in / out
//   Space                  : Pause / resume orbiting lights
//   1 - 4                  : Switch internal EFB resolution (1x - 4x)
//   Esc                    : Quit

#include <SDL3/SDL.h>
#include <SDL3/SDL_main.h>

#include <vulkan/vulkan.h>
#include "imgui.h"
#include "imgui_impl_sdl3.h"
#include "imgui_impl_vulkan.h"

#include "gx_chunk_builder.h"
#include "gx_gl.h"

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#else
#include <dlfcn.h>
#endif

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <string>
#include <vector>

// Logging hook required by port/desktop/src/gx_desktop.cpp
extern "C" void re4_desktop_log(const char *tag, const char *text) {
  std::fprintf(stderr, "[%s] %s\n", tag ? tag : "gx", text ? text : "");
}

// Live GTAO tuning struct shared with gx_vk.cpp (applied every frame via push constants)
namespace re4gx {
struct GtaoLiveConfig {
  float strength = 1.66f;      // 0.0 = off, 1.0..2.0 = stronger contact shadows
  float radiusPx = 19.5f;      // screen-space search radius in 480p-normalized pixels
  float worldRadius = 0.109f;  // view-space occlusion cutoff fraction of depth
  float bias = 0.092f;         // normal horizon bias (reduces self-shadowing)
  float blurSharpness = 56.0f; // depth-aware bilateral blur edge preservation
  int multiBounce = 1;         // 1 = Activision colored multi-bounce AO, 0 = grayscale
  int debugMode = 0;           // 0 = Final Lit, 1 = AO Only, 2 = Split-Screen Before/After
  float splitPos = 0.5f;       // 0..1 horizontal divider for Split-Screen mode
};
GtaoLiveConfig &GetGtaoLiveConfig();

struct BsdfLiveConfig {
  float strength = 1.0f;
  float bumpStrength = 1.0f;
  float roughnessBias = 0.0f;
  float specScale = 1.0f;
  int useTexPbr = 1;
  int debugNormals = 0;
};
BsdfLiveConfig &GetBsdfLiveConfig();
} // namespace re4gx

namespace {

constexpr float kPi = 3.14159265358979323846f;

// Minimal Dear ImGui Vulkan overlay host for the sandbox
struct SandboxUi {
  bool ready = false;
  VkInstance instance = VK_NULL_HANDLE;
  VkDevice device = VK_NULL_HANDLE;
  VkDescriptorPool pool = VK_NULL_HANDLE;
  std::uint64_t renderPass = 0;
  PFN_vkGetInstanceProcAddr getInstProc = nullptr;
  PFN_vkGetDeviceProcAddr getDevProc = nullptr;
  PFN_vkCreateDescriptorPool createPool = nullptr;
  PFN_vkDestroyDescriptorPool destroyPool = nullptr;
  PFN_vkDeviceWaitIdle waitIdle = nullptr;

  bool LoadVulkanEntry() {
    if (getInstProc)
      return true;
#ifdef _WIN32
    if (HMODULE vk = LoadLibraryW(L"vulkan-1.dll"))
      getInstProc = reinterpret_cast<PFN_vkGetInstanceProcAddr>(
          reinterpret_cast<void *>(GetProcAddress(vk, "vkGetInstanceProcAddr")));
#else
    void *vk = dlopen("libvulkan.so.1", RTLD_NOW | RTLD_LOCAL);
    if (!vk)
      vk = dlopen("libvulkan.so", RTLD_NOW | RTLD_LOCAL);
    if (vk)
      getInstProc = reinterpret_cast<PFN_vkGetInstanceProcAddr>(dlsym(vk, "vkGetInstanceProcAddr"));
#endif
    return getInstProc != nullptr;
  }

  bool EnsureInit(SDL_Window *window, const re4gx::GxVkHandles &h) {
    if (!h.instance || !h.device || !h.renderPass)
      return false;
    if (ready && renderPass == h.renderPass)
      return true;
    if (ready)
      Shutdown();
    if (!LoadVulkanEntry())
      return false;

    instance = static_cast<VkInstance>(h.instance);
    device = static_cast<VkDevice>(h.device);
    renderPass = h.renderPass;

    getDevProc = reinterpret_cast<PFN_vkGetDeviceProcAddr>(getInstProc(instance, "vkGetDeviceProcAddr"));
    if (!getDevProc)
      return false;
    createPool = reinterpret_cast<PFN_vkCreateDescriptorPool>(getDevProc(device, "vkCreateDescriptorPool"));
    destroyPool = reinterpret_cast<PFN_vkDestroyDescriptorPool>(getDevProc(device, "vkDestroyDescriptorPool"));
    waitIdle = reinterpret_cast<PFN_vkDeviceWaitIdle>(getDevProc(device, "vkDeviceWaitIdle"));
    if (!createPool || !destroyPool || !waitIdle)
      return false;

    VkDescriptorPoolSize poolSizes[] = {
        {VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 16},
    };
    VkDescriptorPoolCreateInfo pci{};
    pci.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO;
    pci.flags = VK_DESCRIPTOR_POOL_CREATE_FREE_DESCRIPTOR_SET_BIT;
    pci.maxSets = 16;
    pci.poolSizeCount = 1;
    pci.pPoolSizes = poolSizes;
    if (createPool(device, &pci, nullptr, &pool) != VK_SUCCESS)
      return false;

    IMGUI_CHECKVERSION();
    ImGui::CreateContext();
    ImGui::StyleColorsDark();
    ImGuiStyle &st = ImGui::GetStyle();
    st.WindowRounding = 6.0f;
    st.FrameRounding = 4.0f;
    st.GrabRounding = 4.0f;
    st.Colors[ImGuiCol_WindowBg] = ImVec4(0.08f, 0.09f, 0.11f, 0.88f);

    ImGui_ImplSDL3_InitForVulkan(window);
    ImGui_ImplVulkan_LoadFunctions(
        h.apiVersion ? h.apiVersion : VK_API_VERSION_1_1,
        [](const char *fn, void *ud) -> PFN_vkVoidFunction {
          auto *self = static_cast<SandboxUi *>(ud);
          return self->getInstProc(self->instance, fn);
        },
        this);

    ImGui_ImplVulkan_InitInfo init{};
    init.ApiVersion = h.apiVersion ? h.apiVersion : VK_API_VERSION_1_1;
    init.Instance = instance;
    init.PhysicalDevice = static_cast<VkPhysicalDevice>(h.physicalDevice);
    init.Device = device;
    init.QueueFamily = h.queueFamily;
    init.Queue = static_cast<VkQueue>(h.queue);
    init.DescriptorPool = pool;
    init.PipelineInfoMain.RenderPass = reinterpret_cast<VkRenderPass>(h.renderPass);
    init.MinImageCount = std::max(2u, h.minImages);
    init.ImageCount = std::max(init.MinImageCount, h.images);
    init.PipelineInfoMain.MSAASamples = VK_SAMPLE_COUNT_1_BIT;
    if (!ImGui_ImplVulkan_Init(&init)) {
      Shutdown();
      return false;
    }

    ready = true;
    return true;
  }

  void Shutdown() {
    if (!ready)
      return;
    if (waitIdle && device)
      waitIdle(device);
    ImGui_ImplVulkan_Shutdown();
    ImGui_ImplSDL3_Shutdown();
    ImGui::DestroyContext();
    if (destroyPool && device && pool)
      destroyPool(device, pool, nullptr);
    pool = VK_NULL_HANDLE;
    renderPass = 0;
    ready = false;
  }
};

void DrawSandboxUiCallback(void *user, void *cmdBuf) {
  auto *ui = static_cast<SandboxUi *>(user);
  if (!ui || !ui->ready)
    return;
  if (ImDrawData *dd = ImGui::GetDrawData())
    ImGui_ImplVulkan_RenderDrawData(dd, static_cast<VkCommandBuffer>(cmdBuf));
}

struct Vec3 {
  float x, y, z;
};

Vec3 operator+(Vec3 a, Vec3 b) { return {a.x + b.x, a.y + b.y, a.z + b.z}; }
Vec3 operator-(Vec3 a, Vec3 b) { return {a.x - b.x, a.y - b.y, a.z - b.z}; }
Vec3 operator*(Vec3 a, float s) { return {a.x * s, a.y * s, a.z * s}; }

float Dot(Vec3 a, Vec3 b) { return a.x * b.x + a.y * b.y + a.z * b.z; }

Vec3 Cross(Vec3 a, Vec3 b) {
  return {a.y * b.z - a.z * b.y, a.z * b.x - a.x * b.z, a.x * b.y - a.y * b.x};
}

Vec3 Normalize(Vec3 v) {
  const float len = std::sqrt(Dot(v, v));
  return len > 1e-6f ? v * (1.0f / len) : Vec3{0.0f, 1.0f, 0.0f};
}

// 3x4 row-major view matrix (OpenGL/GX right-handed: camera looks down -Z)
struct Mat34 {
  float m[12];
};

Mat34 LookAt(Vec3 eye, Vec3 target, Vec3 up) {
  const Vec3 f = Normalize(target - eye);
  const Vec3 r = Normalize(Cross(f, up));
  const Vec3 u = Cross(r, f);
  Mat34 out{};
  out.m[0] = r.x;  out.m[1] = r.y;  out.m[2] = r.z;  out.m[3] = -Dot(r, eye);
  out.m[4] = u.x;  out.m[5] = u.y;  out.m[6] = u.z;  out.m[7] = -Dot(u, eye);
  out.m[8] = -f.x; out.m[9] = -f.y; out.m[10] = -f.z; out.m[11] = Dot(f, eye);
  return out;
}

Vec3 TransformPoint(const Mat34 &mv, Vec3 p) {
  return {
      mv.m[0] * p.x + mv.m[1] * p.y + mv.m[2] * p.z + mv.m[3],
      mv.m[4] * p.x + mv.m[5] * p.y + mv.m[6] * p.z + mv.m[7],
      mv.m[8] * p.x + mv.m[9] * p.y + mv.m[10] * p.z + mv.m[11],
  };
}

Vec3 TransformDir(const Mat34 &mv, Vec3 d) {
  return Normalize({
      mv.m[0] * d.x + mv.m[1] * d.y + mv.m[2] * d.z,
      mv.m[4] * d.x + mv.m[5] * d.y + mv.m[6] * d.z,
      mv.m[8] * d.x + mv.m[9] * d.y + mv.m[10] * d.z,
  });
}

// Packs a single vertex: Position (3f) + Normal (3f) + Color0 (4u8) = 28 bytes
struct MeshBuf {
  std::vector<std::uint8_t> bytes;
  unsigned count = 0;

  void PushVert(Vec3 p, Vec3 n, const std::uint8_t c[4]) {
    const float data[6] = {p.x, p.y, p.z, n.x, n.y, n.z};
    const auto *raw = reinterpret_cast<const std::uint8_t *>(data);
    bytes.insert(bytes.end(), raw, raw + sizeof(data));
    bytes.insert(bytes.end(), c, c + 4);
    count++;
  }

  void PushTri(Vec3 a, Vec3 na, Vec3 b, Vec3 nb, Vec3 c, Vec3 nc, const std::uint8_t col[4]) {
    PushVert(a, na, col);
    PushVert(b, nb, col);
    PushVert(c, nc, col);
  }

  void PushQuadFlat(Vec3 a, Vec3 b, Vec3 c, Vec3 d, const std::uint8_t col[4]) {
    const Vec3 n = Normalize(Cross(b - a, c - a));
    PushTri(a, n, b, n, c, n, col);
    PushTri(a, n, c, n, d, n, col);
  }
};

// Textured vertex buffer: Position (3f) + Normal (3f) + Color0 (4u8) + Tex0 (2f) = 36 bytes
struct TexMeshBuf {
  std::vector<std::uint8_t> bytes;
  unsigned count = 0;

  void PushVert(Vec3 p, Vec3 n, const std::uint8_t c[4], float u, float v) {
    const float pn[6] = {p.x, p.y, p.z, n.x, n.y, n.z};
    const auto *rawPn = reinterpret_cast<const std::uint8_t *>(pn);
    bytes.insert(bytes.end(), rawPn, rawPn + sizeof(pn));
    bytes.insert(bytes.end(), c, c + 4);
    const float uv[2] = {u, v};
    const auto *rawUv = reinterpret_cast<const std::uint8_t *>(uv);
    bytes.insert(bytes.end(), rawUv, rawUv + sizeof(uv));
    count++;
  }

  void PushQuadUv(Vec3 a, Vec3 b, Vec3 c, Vec3 d, float uMax, float vMax) {
    const std::uint8_t white[4] = {255, 255, 255, 255};
    const Vec3 n = Normalize(Cross(b - a, c - a));
    PushVert(a, n, white, 0.0f, vMax);
    PushVert(b, n, white, uMax, vMax);
    PushVert(c, n, white, uMax, 0.0f);
    PushVert(a, n, white, 0.0f, vMax);
    PushVert(c, n, white, uMax, 0.0f);
    PushVert(d, n, white, 0.0f, 0.0f);
  }
};

void AddTexBox(TexMeshBuf &m, Vec3 center, Vec3 half, float uvScale) {
  const float x0 = center.x - half.x, x1 = center.x + half.x;
  const float y0 = center.y - half.y, y1 = center.y + half.y;
  const float z0 = center.z - half.z, z1 = center.z + half.z;
  m.PushQuadUv({x0, y1, z1}, {x1, y1, z1}, {x1, y1, z0}, {x0, y1, z0}, half.x * uvScale, half.z * uvScale);
  m.PushQuadUv({x0, y0, z0}, {x1, y0, z0}, {x1, y0, z1}, {x0, y0, z1}, half.x * uvScale, half.z * uvScale);
  m.PushQuadUv({x0, y0, z1}, {x1, y0, z1}, {x1, y1, z1}, {x0, y1, z1}, half.x * uvScale, half.y * uvScale);
  m.PushQuadUv({x1, y0, z0}, {x0, y0, z0}, {x0, y1, z0}, {x1, y1, z0}, half.x * uvScale, half.y * uvScale);
  m.PushQuadUv({x1, y0, z1}, {x1, y0, z0}, {x1, y1, z0}, {x1, y1, z1}, half.z * uvScale, half.y * uvScale);
  m.PushQuadUv({x0, y0, z0}, {x0, y0, z1}, {x0, y1, z1}, {x0, y1, z0}, half.z * uvScale, half.y * uvScale);
}

void AddTexSphere(TexMeshBuf &m, Vec3 center, float r, int stacks, int slices, float uRep, float vRep) {
  const std::uint8_t white[4] = {255, 255, 255, 255};
  auto pt = [&](int i, int j) {
    const float v = static_cast<float>(i) / static_cast<float>(stacks);
    const float u = static_cast<float>(j) / static_cast<float>(slices);
    const float phi = kPi * v;
    const float theta = 2.0f * kPi * u;
    const Vec3 n{std::sin(phi) * std::cos(theta), std::cos(phi), std::sin(phi) * std::sin(theta)};
    struct Vtx { Vec3 p, n; float u, v; };
    return Vtx{center + n * r, n, u * uRep, v * vRep};
  };
  for (int i = 0; i < stacks; ++i) {
    for (int j = 0; j < slices; ++j) {
      auto a = pt(i, j), b = pt(i + 1, j), c = pt(i + 1, j + 1), d = pt(i, j + 1);
      m.PushVert(a.p, a.n, white, a.u, a.v);
      m.PushVert(b.p, b.n, white, b.u, b.v);
      m.PushVert(c.p, c.n, white, c.u, c.v);
      m.PushVert(a.p, a.n, white, a.u, a.v);
      m.PushVert(c.p, c.n, white, c.u, c.v);
      m.PushVert(d.p, d.n, white, d.u, d.v);
    }
  }
}

// Encodes linear RGBA8 image (w x h, multiples of 4) into GameCube GX RGBA8 (format 6) 4x4 tiles
std::vector<std::uint8_t> EncodeGxRgba8(const std::vector<std::uint8_t> &rgba, unsigned w, unsigned h) {
  std::vector<std::uint8_t> out(static_cast<std::size_t>(w) * h * 4u, 0);
  std::size_t dst = 0;
  for (unsigned ty = 0; ty < h; ty += 4) {
    for (unsigned tx = 0; tx < w; tx += 4) {
      for (unsigned y = 0; y < 4; ++y) {
        for (unsigned x = 0; x < 4; ++x) {
          const std::size_t idx = (static_cast<std::size_t>(ty + y) * w + (tx + x)) * 4u;
          out[dst++] = rgba[idx + 3]; // A
          out[dst++] = rgba[idx + 0]; // R
        }
      }
      for (unsigned y = 0; y < 4; ++y) {
        for (unsigned x = 0; x < 4; ++x) {
          const std::size_t idx = (static_cast<std::size_t>(ty + y) * w + (tx + x)) * 4u;
          out[dst++] = rgba[idx + 1]; // G
          out[dst++] = rgba[idx + 2]; // B
        }
      }
    }
  }
  return out;
}

struct PbrTextureSet {
  unsigned w = 128, h = 128;
  std::vector<std::uint8_t> albedoGx;
  std::vector<std::uint8_t> normalGx;
  std::vector<std::uint8_t> ormGx;
};

struct DiskPbrEntry {
  std::string label;
  std::string diffusePath;
  std::string normalPath;
  std::string ormPath;
};

// Decodes any PNG/JPG/TGA/WEBP via Python+PIL (using env vars so '$' in Dolphin names is safe)
bool LoadImageRgbaViaPython(const std::string &path, unsigned targetSize, std::vector<std::uint8_t> &outRgba) {
#ifdef _WIN32
  (void)path;
  (void)targetSize;
  (void)outRgba;
  return false;
#else
  setenv("RE4_SANDBOX_IMG", path.c_str(), 1);
  char szBuf[32];
  std::snprintf(szBuf, sizeof(szBuf), "%u", targetSize);
  setenv("RE4_SANDBOX_SZ", szBuf, 1);

  const char *cmd =
      "python3 -c \"import os, sys; from PIL import Image; "
      "s = int(os.environ['RE4_SANDBOX_SZ']); "
      "im = Image.open(os.environ['RE4_SANDBOX_IMG']).convert('RGBA').resize((s, s), Image.Resampling.LANCZOS); "
      "sys.stdout.buffer.write(im.tobytes())\"";

  FILE *pipe = popen(cmd, "r");
  if (!pipe)
    return false;
  const std::size_t expected = static_cast<std::size_t>(targetSize) * targetSize * 4u;
  outRgba.resize(expected);
  std::size_t got = 0;
  while (got < expected) {
    const std::size_t n = std::fread(outRgba.data() + got, 1, expected - got, pipe);
    if (n == 0)
      break;
    got += n;
  }
  const int rc = pclose(pipe);
  return rc == 0 && got == expected;
#endif
}

// Loads a real (diffuse, _nrm, _orm) triplet from disk into GX RGBA8 tiled format
bool LoadDiskPbrSet(const DiskPbrEntry &entry, unsigned targetSize, PbrTextureSet &outSet) {
  std::vector<std::uint8_t> diff, nrm, orm;
  if (!LoadImageRgbaViaPython(entry.diffusePath, targetSize, diff))
    return false;
  if (!LoadImageRgbaViaPython(entry.normalPath, targetSize, nrm)) {
    nrm.assign(static_cast<std::size_t>(targetSize) * targetSize * 4u, 255);
    for (std::size_t i = 0; i < nrm.size(); i += 4) {
      nrm[i + 0] = 128;
      nrm[i + 1] = 128;
      nrm[i + 2] = 255;
      nrm[i + 3] = 255;
    }
  }
  if (entry.ormPath.empty() || !LoadImageRgbaViaPython(entry.ormPath, targetSize, orm)) {
    orm.assign(static_cast<std::size_t>(targetSize) * targetSize * 4u, 255);
    for (std::size_t i = 0; i < orm.size(); i += 4) {
      orm[i + 0] = 255; // AO = 1.0
      orm[i + 1] = 166; // Roughness = 0.65
      orm[i + 2] = 0;   // Metallic = 0.0
      orm[i + 3] = 255;
    }
  }
  outSet.w = targetSize;
  outSet.h = targetSize;
  outSet.albedoGx = EncodeGxRgba8(diff, targetSize, targetSize);
  outSet.normalGx = EncodeGxRgba8(nrm, targetSize, targetSize);
  outSet.ormGx = EncodeGxRgba8(orm, targetSize, targetSize);
  return true;
}

// Scans pbrDir for *_nrm.png and pairs them with diffuse textures in diffuseDir (and optional *_orm.png)
std::vector<DiskPbrEntry> ScanDiskPbrSets(const std::string &diffuseDir, const std::string &pbrDir) {
  namespace fs = std::filesystem;
  std::vector<DiskPbrEntry> results;
  if (pbrDir.empty() || !fs::exists(pbrDir))
    return results;

  const fs::path pRoot(pbrDir);
  const fs::path dRoot(diffuseDir.empty() ? pbrDir : diffuseDir);
  static const char *kExts[] = {".png", ".jpg", ".jpeg", ".tga", ".webp", ".bmp"};

  std::error_code ec;
  for (auto it = fs::recursive_directory_iterator(pRoot, ec); !ec && it != fs::recursive_directory_iterator();
       it.increment(ec)) {
    if (!it->is_regular_file(ec))
      continue;
    const fs::path p = it->path();
    const std::string fname = p.filename().string();
    const std::string suffix = "_nrm.png";
    if (fname.size() <= suffix.size() || fname.compare(fname.size() - suffix.size(), suffix.size(), suffix) != 0)
      continue;

    const std::string stem = fname.substr(0, fname.size() - suffix.size());
    const fs::path relParent = fs::relative(p.parent_path(), pRoot, ec);
    const fs::path ormPath = p.parent_path() / (stem + "_orm.png");

    // Look for matching diffuse image in diffuseDir (preserving subfolder or flat)
    fs::path foundDiff;
    for (const char *ext : kExts) {
      fs::path cand1 = dRoot / relParent / (stem + ext);
      if (fs::exists(cand1, ec)) {
        foundDiff = cand1;
        break;
      }
      fs::path cand2 = dRoot / (stem + ext);
      if (fs::exists(cand2, ec)) {
        foundDiff = cand2;
        break;
      }
      // Also match demo naming (<stem>_albedo.png)
      fs::path cand3 = dRoot / relParent / (stem + "_albedo" + ext);
      if (fs::exists(cand3, ec)) {
        foundDiff = cand3;
        break;
      }
    }
    if (foundDiff.empty())
      continue;

    DiskPbrEntry e;
    e.label = (relParent.empty() || relParent == ".") ? stem : (relParent.string() + "/" + stem);
    e.diffusePath = foundDiff.string();
    e.normalPath = p.string();
    if (fs::exists(ormPath, ec))
      e.ormPath = ormPath.string();
    results.push_back(std::move(e));
  }

  std::sort(results.begin(), results.end(),
            [](const DiskPbrEntry &a, const DiskPbrEntry &b) { return a.label < b.label; });
  return results;
}

// Generates a real procedural Albedo + Tangent-Space Normal Map + ORM (R=AO, G=Rough, B=Metal)
PbrTextureSet BuildProceduralPbr(bool isMetal) {
  PbrTextureSet set;
  const unsigned w = set.w, h = set.h;
  std::vector<float> height(w * h, 0.0f);
  std::vector<std::uint8_t> albedo(w * h * 4, 255);
  std::vector<std::uint8_t> nrm(w * h * 4, 255);
  std::vector<std::uint8_t> orm(w * h * 4, 255);

  auto ToU8 = [](float v) -> std::uint8_t {
    return static_cast<std::uint8_t>(std::clamp(v * 255.0f, 0.0f, 255.0f));
  };

  for (unsigned y = 0; y < h; ++y) {
    for (unsigned x = 0; x < w; ++x) {
      const float fx = static_cast<float>(x);
      const float fy = static_cast<float>(y);
      const std::size_t i = static_cast<std::size_t>(y) * w + x;

      if (!isMetal) {
        // Weathered Stone Brick
        const unsigned row = y / 16;
        const unsigned bx = (x + (row & 1u) * 16u) % 32u;
        const unsigned by = y % 16u;
        const float edgeX = std::min(static_cast<float>(bx), static_cast<float>(31u - bx));
        const float edgeY = std::min(static_cast<float>(by), static_cast<float>(15u - by));
        const float bevel = std::clamp(std::min(edgeX, edgeY) / 3.0f, 0.0f, 1.0f);
        const float grain = 0.08f * std::sin(fx * 0.55f + std::cos(fy * 0.43f)) +
                            0.05f * std::sin((fx - fy) * 0.9f);
        const float hv = std::clamp(0.15f + 0.78f * bevel + grain * bevel, 0.0f, 1.0f);
        height[i] = hv;

        const bool mortar = (bevel < 0.35f);
        const float r = mortar ? 0.28f : std::clamp(0.58f + grain * 0.7f, 0.25f, 0.85f);
        const float g = mortar ? 0.26f : std::clamp(0.45f + grain * 0.55f, 0.20f, 0.75f);
        const float b = mortar ? 0.24f : std::clamp(0.36f + grain * 0.45f, 0.16f, 0.65f);
        albedo[i * 4 + 0] = ToU8(r);
        albedo[i * 4 + 1] = ToU8(g);
        albedo[i * 4 + 2] = ToU8(b);

        const float ao = mortar ? 0.42f : (0.85f + 0.15f * bevel);
        const float rough = mortar ? 0.94f : std::clamp(0.68f - grain * 0.8f, 0.45f, 0.88f);
        orm[i * 4 + 0] = ToU8(ao);
        orm[i * 4 + 1] = ToU8(rough);
        orm[i * 4 + 2] = 0; // Dielectric stone
      } else {
        // Brushed Steel Panel with Recessed Seams & Rivets
        const float brush = 0.045f * std::sin(fy * 2.2f + std::sin(fx * 0.15f) * 2.0f) +
                            0.025f * std::sin(fy * 0.7f);
        const bool seam = (x < 2 || y < 2 || x == w / 2 || y == h / 2);
        const float rx = std::fmod(fx + 16.0f, 32.0f) - 16.0f;
        const float ry = std::fmod(fy + 16.0f, 32.0f) - 16.0f;
        const float rDist = std::sqrt(rx * rx + ry * ry);
        const float rivet = (rDist < 3.5f) ? std::cos((rDist / 3.5f) * (kPi * 0.5f)) * 0.45f : 0.0f;
        const float hv = seam ? 0.05f : std::clamp(0.55f + brush + rivet, 0.0f, 1.0f);
        height[i] = hv;

        const float v = seam ? 0.22f : std::clamp(0.72f + brush * 1.4f + rivet * 0.25f, 0.15f, 0.95f);
        albedo[i * 4 + 0] = ToU8(v * 0.95f);
        albedo[i * 4 + 1] = ToU8(v * 0.99f);
        albedo[i * 4 + 2] = ToU8(v * 1.04f);

        const float ao = seam ? 0.35f : 1.0f;
        const float rough = seam ? 0.78f : std::clamp(0.24f - rivet * 0.12f + std::fabs(brush) * 1.8f, 0.14f, 0.45f);
        const float metal = seam ? 0.25f : 0.95f;
        orm[i * 4 + 0] = ToU8(ao);
        orm[i * 4 + 1] = ToU8(rough);
        orm[i * 4 + 2] = ToU8(metal);
      }
    }
  }

  // Compute tangent-space normal map from height using Scharr 3x3 gradients
  auto HAt = [&](int x, int y) -> float {
    const unsigned wx = static_cast<unsigned>((x % static_cast<int>(w) + static_cast<int>(w)) % static_cast<int>(w));
    const unsigned wy = static_cast<unsigned>((y % static_cast<int>(h) + static_cast<int>(h)) % static_cast<int>(h));
    return height[static_cast<std::size_t>(wy) * w + wx];
  };
  const float slopeScale = isMetal ? 3.2f : 4.2f;
  for (int y = 0; y < static_cast<int>(h); ++y) {
    for (int x = 0; x < static_cast<int>(w); ++x) {
      const float gx = (3.0f * HAt(x + 1, y - 1) + 10.0f * HAt(x + 1, y) + 3.0f * HAt(x + 1, y + 1) -
                        3.0f * HAt(x - 1, y - 1) - 10.0f * HAt(x - 1, y) - 3.0f * HAt(x - 1, y + 1)) / 32.0f;
      const float gy = (3.0f * HAt(x - 1, y + 1) + 10.0f * HAt(x, y + 1) + 3.0f * HAt(x + 1, y + 1) -
                        3.0f * HAt(x - 1, y - 1) - 10.0f * HAt(x, y - 1) - 3.0f * HAt(x + 1, y - 1)) / 32.0f;
      const Vec3 nv = Normalize({-gx * slopeScale, -gy * slopeScale, 1.0f});
      const std::size_t i = static_cast<std::size_t>(y) * w + static_cast<std::size_t>(x);
      nrm[i * 4 + 0] = ToU8(nv.x * 0.5f + 0.5f);
      nrm[i * 4 + 1] = ToU8(nv.y * 0.5f + 0.5f);
      nrm[i * 4 + 2] = ToU8(nv.z * 0.5f + 0.5f);
    }
  }

  set.albedoGx = EncodeGxRgba8(albedo, w, h);
  set.normalGx = EncodeGxRgba8(nrm, w, h);
  set.ormGx = EncodeGxRgba8(orm, w, h);
  return set;
}

// Axis-aligned box with flat outward normals
void AddBox(MeshBuf &m, Vec3 center, Vec3 half, const std::uint8_t col[4]) {
  const float x0 = center.x - half.x, x1 = center.x + half.x;
  const float y0 = center.y - half.y, y1 = center.y + half.y;
  const float z0 = center.z - half.z, z1 = center.z + half.z;
  m.PushQuadFlat({x0, y1, z1}, {x1, y1, z1}, {x1, y1, z0}, {x0, y1, z0}, col); // +Y
  m.PushQuadFlat({x0, y0, z0}, {x1, y0, z0}, {x1, y0, z1}, {x0, y0, z1}, col); // -Y
  m.PushQuadFlat({x0, y0, z1}, {x1, y0, z1}, {x1, y1, z1}, {x0, y1, z1}, col); // +Z
  m.PushQuadFlat({x1, y0, z0}, {x0, y0, z0}, {x0, y1, z0}, {x1, y1, z0}, col); // -Z
  m.PushQuadFlat({x1, y0, z1}, {x1, y0, z0}, {x1, y1, z0}, {x1, y1, z1}, col); // +X
  m.PushQuadFlat({x0, y0, z0}, {x0, y0, z1}, {x0, y1, z1}, {x0, y1, z0}, col); // -X
}

// UV sphere with smooth vertex normals (or low-segment to test 2005-style geometry)
void AddSphere(MeshBuf &m, Vec3 center, float r, int stacks, int slices, const std::uint8_t col[4]) {
  auto pt = [&](int i, int j) -> std::pair<Vec3, Vec3> {
    const float phi = kPi * static_cast<float>(i) / static_cast<float>(stacks);
    const float theta = 2.0f * kPi * static_cast<float>(j) / static_cast<float>(slices);
    const Vec3 n{std::sin(phi) * std::cos(theta), std::cos(phi), std::sin(phi) * std::sin(theta)};
    return {center + n * r, n};
  };
  for (int i = 0; i < stacks; ++i) {
    for (int j = 0; j < slices; ++j) {
      auto [p00, n00] = pt(i, j);
      auto [p10, n10] = pt(i + 1, j);
      auto [p11, n11] = pt(i + 1, j + 1);
      auto [p01, n01] = pt(i, j + 1);
      m.PushTri(p00, n00, p10, n10, p11, n11, col);
      m.PushTri(p00, n00, p11, n11, p01, n01, col);
    }
  }
}

// Smooth torus (great for specular highlights + self-occlusion crevices)
void AddTorus(MeshBuf &m, Vec3 center, float R, float r, int majorSegs, int minorSegs, const std::uint8_t col[4]) {
  auto pt = [&](int i, int j) -> std::pair<Vec3, Vec3> {
    const float u = 2.0f * kPi * static_cast<float>(i) / static_cast<float>(majorSegs);
    const float v = 2.0f * kPi * static_cast<float>(j) / static_cast<float>(minorSegs);
    const float cu = std::cos(u), su = std::sin(u);
    const float cv = std::cos(v), sv = std::sin(v);
    const Vec3 n{cu * cv, sv, su * cv};
    const Vec3 p{center.x + (R + r * cv) * cu, center.y + r * sv, center.z + (R + r * cv) * su};
    return {p, Normalize(n)};
  };
  for (int i = 0; i < majorSegs; ++i) {
    for (int j = 0; j < minorSegs; ++j) {
      auto [p00, n00] = pt(i, j);
      auto [p10, n10] = pt(i + 1, j);
      auto [p11, n11] = pt(i + 1, j + 1);
      auto [p01, n01] = pt(i, j + 1);
      m.PushTri(p00, n00, p10, n10, p11, n11, col);
      m.PushTri(p00, n00, p11, n11, p01, n01, col);
    }
  }
}

// Builds a rich test room with floor tiles, corner walls, pillars, crates, and spheres
MeshBuf BuildTestScene() {
  MeshBuf m;

  // 1. Checkered stone floor (y = 0)
  const int tiles = 8;
  const float tileSize = 1.0f;
  const float start = -0.5f * tiles * tileSize;
  const std::uint8_t tileA[4] = {125, 118, 108, 255};
  const std::uint8_t tileB[4] = {92, 86, 78, 255};
  for (int z = 0; z < tiles; ++z) {
    for (int x = 0; x < tiles; ++x) {
      const float x0 = start + x * tileSize, x1 = x0 + tileSize;
      const float z0 = start + z * tileSize, z1 = z0 + tileSize;
      const std::uint8_t *col = ((x + z) & 1) ? tileA : tileB;
      m.PushQuadFlat({x0, 0.0f, z1}, {x1, 0.0f, z1}, {x1, 0.0f, z0}, {x0, 0.0f, z0}, col);
    }
  }

  // 2. L-shaped corner walls + baseboard trim (for sharp GTAO wall/floor creases)
  const std::uint8_t wallCol[4] = {152, 146, 138, 255};
  const std::uint8_t trimCol[4] = {98, 82, 68, 255};
  AddBox(m, {0.0f, 1.8f, -4.15f}, {4.15f, 1.8f, 0.15f}, wallCol);   // Back wall
  AddBox(m, {-4.15f, 1.8f, 0.0f}, {0.15f, 1.8f, 4.15f}, wallCol);   // Left wall
  AddBox(m, {0.0f, 0.12f, -3.94f}, {4.0f, 0.12f, 0.06f}, trimCol);  // Back baseboard
  AddBox(m, {-3.94f, 0.12f, 0.0f}, {0.06f, 0.12f, 4.0f}, trimCol);  // Left baseboard

  // 3. Stone corner pillar & stepped pedestal
  const std::uint8_t stoneCol[4] = {140, 136, 130, 255};
  AddBox(m, {-3.4f, 1.6f, -3.4f}, {0.42f, 1.6f, 0.42f}, stoneCol);
  AddBox(m, {0.0f, 0.25f, 0.0f}, {1.15f, 0.25f, 1.15f}, stoneCol);

  // 4. Centerpiece: High-res smooth metallic-grey sphere (tests BSDF specular + smooth normals)
  const std::uint8_t metalCol[4] = {198, 202, 210, 255};
  AddSphere(m, {0.0f, 1.25f, 0.0f}, 0.75f, 28, 40, metalCol);

  // 5. Warm skin/clay-toned smooth sphere (tests warm shading + contact shadow on floor)
  const std::uint8_t clayCol[4] = {205, 142, 112, 255};
  AddSphere(m, {1.9f, 0.62f, 0.8f}, 0.62f, 24, 32, clayCol);

  // 6. Low-poly faceted sphere (tests how lighting behaves on 2005-era coarse meshes)
  const std::uint8_t leatherCol[4] = {115, 86, 62, 255};
  AddSphere(m, {-1.85f, 0.62f, 1.1f}, 0.62f, 7, 10, leatherCol);

  // 7. Stacked wooden crates near the corner (strong contact shadows + crevices)
  const std::uint8_t woodCol[4] = {138, 102, 68, 255};
  AddBox(m, {-2.1f, 0.55f, -2.6f}, {0.55f, 0.55f, 0.55f}, woodCol);
  AddBox(m, {-1.05f, 0.40f, -2.9f}, {0.40f, 0.40f, 0.40f}, woodCol);
  AddBox(m, {-2.05f, 1.45f, -2.55f}, {0.35f, 0.35f, 0.35f}, woodCol);

  // 8. Sculptural torus resting on a small block
  const std::uint8_t brassCol[4] = {196, 168, 96, 255};
  AddBox(m, {2.1f, 0.20f, -1.9f}, {0.65f, 0.20f, 0.65f}, stoneCol);
  AddTorus(m, {2.1f, 0.68f, -1.9f}, 0.48f, 0.18f, 32, 18, brassCol);

  return m;
}

// Writes one GX hardware light (16 words at XF 0x0600 + index * 16)
void SetGxLight(re4gx::chunk::Builder &b, int index, Vec3 viewPos, Vec3 viewDir,
                std::uint8_t r, std::uint8_t g, std::uint8_t bl,
                float k0, float k1, float k2) {
  const std::uint32_t rgba = (static_cast<std::uint32_t>(r) << 24) |
                             (static_cast<std::uint32_t>(g) << 16) |
                             (static_cast<std::uint32_t>(bl) << 8) | 0xFFu;
  std::vector<std::uint32_t> w(16, 0);
  w[3] = rgba;
  w[4] = re4gx::chunk::Bits(1.0f); // cosAttn a0
  w[5] = re4gx::chunk::Bits(0.0f); // cosAttn a1
  w[6] = re4gx::chunk::Bits(0.0f); // cosAttn a2
  w[7] = re4gx::chunk::Bits(k0);   // distAttn k0
  w[8] = re4gx::chunk::Bits(k1);   // distAttn k1
  w[9] = re4gx::chunk::Bits(k2);   // distAttn k2
  w[10] = re4gx::chunk::Bits(viewPos.x);
  w[11] = re4gx::chunk::Bits(viewPos.y);
  w[12] = re4gx::chunk::Bits(viewPos.z);
  w[13] = re4gx::chunk::Bits(viewDir.x);
  w[14] = re4gx::chunk::Bits(viewDir.y);
  w[15] = re4gx::chunk::Bits(viewDir.z);
  b.Xf(0x0600u + static_cast<std::uint32_t>(index) * 16u, std::move(w));
}

} // namespace

int main(int argc, char **argv) {
  std::string diffuseDir;
  std::string pbrDir;
  std::string wallFilter;
  std::string sphereFilter;
  for (int i = 1; i < argc; ++i) {
    const std::string a = argv[i];
    if ((a == "--diffuse" || a == "-d") && i + 1 < argc) {
      diffuseDir = argv[++i];
    } else if ((a == "--pbr" || a == "-p") && i + 1 < argc) {
      pbrDir = argv[++i];
    } else if (a == "--pbr-dir" && i + 1 < argc) {
      diffuseDir = pbrDir = argv[++i];
    } else if (a == "--wall" && i + 1 < argc) {
      wallFilter = argv[++i];
    } else if (a == "--sphere" && i + 1 < argc) {
      sphereFilter = argv[++i];
    }
  }
  // Auto-discover default folders if no CLI flags were passed
  if (pbrDir.empty()) {
    namespace fs = std::filesystem;
    if (fs::is_directory("pbr_out") && fs::is_directory("unpacked")) {
      diffuseDir = "unpacked";
      pbrDir = "pbr_out";
    } else if (fs::is_directory("pbr_demo")) {
      diffuseDir = "pbr_demo";
      pbrDir = "pbr_demo";
    }
  }

  if (!SDL_Init(SDL_INIT_VIDEO)) {
    std::fprintf(stderr, "SDL_Init failed: %s\n", SDL_GetError());
    return 1;
  }

  int winW = 1280, winH = 840;
  SDL_Window *window = SDL_CreateWindow(
      "CubeEvil4 GX Sandbox | Drag: Orbit | Wheel: Zoom | Space: Pause Lights | 1-4: Scale",
      winW, winH, SDL_WINDOW_VULKAN | SDL_WINDOW_RESIZABLE);
  if (!window) {
    std::fprintf(stderr, "SDL_CreateWindow failed: %s\n", SDL_GetError());
    SDL_Quit();
    return 1;
  }

  re4gx::GxRenderer gx(re4gx::GxApi::kVulkan);
  re4gx::GxOptions opts{};
  opts.samples = 1;
  opts.anisotropy = 1.0f;
  gx.SetOptions(opts);

  int scale = 2;
  std::string err;
  if (!gx.Init(scale, &err)) {
    std::fprintf(stderr, "GxRenderer::Init failed: %s\n", err.c_str());
    SDL_DestroyWindow(window);
    SDL_Quit();
    return 1;
  }

  SDL_GetWindowSizeInPixels(window, &winW, &winH);
  gx.SetWindow(window, winW, winH);
  gx.SetShownRows(0, 528);
  gx.SetWiden(1.0f);

  const MeshBuf scene = BuildTestScene();
  PbrTextureSet brickPbr = BuildProceduralPbr(false);
  PbrTextureSet metalPbr = BuildProceduralPbr(true);

  // Enable real tangent-space _nrm + _orm sampling in gx_sandbox (mode 2 = sandbox s1/s2 showcase)
  re4gx::GetBsdfLiveConfig().useTexPbr = 2;
  re4gx::GetBsdfLiveConfig().bumpStrength = 2.5f;

  std::vector<DiskPbrEntry> diskPbr = ScanDiskPbrSets(diffuseDir, pbrDir);
  int wallTexIdx = -1;
  int sphereTexIdx = -1;
  int pbrTexSize = 256;
  std::uint64_t wallTexGen = 1;
  std::uint64_t sphereTexGen = 1;
  char texFilter[128] = "";
  float uvTile = 1.25f;

  auto ApplyWallDiskTex = [&](int idx) {
    if (idx < 0 || idx >= static_cast<int>(diskPbr.size()))
      return;
    PbrTextureSet loaded;
    if (LoadDiskPbrSet(diskPbr[idx], static_cast<unsigned>(pbrTexSize), loaded)) {
      brickPbr = std::move(loaded);
      wallTexIdx = idx;
      wallTexGen++;
      std::fprintf(stderr, "[sandbox] Wall PBR loaded: %s (%dx%d)\n", diskPbr[idx].label.c_str(), pbrTexSize, pbrTexSize);
    }
  };
  auto ApplySphereDiskTex = [&](int idx) {
    if (idx < 0 || idx >= static_cast<int>(diskPbr.size()))
      return;
    PbrTextureSet loaded;
    if (LoadDiskPbrSet(diskPbr[idx], static_cast<unsigned>(pbrTexSize), loaded)) {
      metalPbr = std::move(loaded);
      sphereTexIdx = idx;
      sphereTexGen++;
      std::fprintf(stderr, "[sandbox] Sphere PBR loaded: %s (%dx%d)\n", diskPbr[idx].label.c_str(), pbrTexSize, pbrTexSize);
    }
  };

  if (!diskPbr.empty()) {
    std::fprintf(stderr, "[sandbox] Found %zu unpacked PBR texture set(s) in '%s'\n", diskPbr.size(), pbrDir.c_str());
    auto FindBySubstr = [&](const std::string &sub, int fallback) {
      if (sub.empty())
        return fallback;
      std::string needle = sub;
      std::transform(needle.begin(), needle.end(), needle.begin(), [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
      for (int i = 0; i < static_cast<int>(diskPbr.size()); ++i) {
        std::string hay = diskPbr[i].label;
        std::transform(hay.begin(), hay.end(), hay.begin(), [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
        if (hay.find(needle) != std::string::npos)
          return i;
      }
      return fallback;
    };
    ApplyWallDiskTex(FindBySubstr(wallFilter, 0));
    ApplySphereDiskTex(FindBySubstr(sphereFilter, diskPbr.size() > 1 ? 1 : 0));
  }

  TexMeshBuf brickMesh;
  auto RebuildShowcaseMeshes = [&]() {
    brickMesh.bytes.clear();
    brickMesh.count = 0;
    AddTexBox(brickMesh, {-1.65f, 1.05f, -0.85f}, {0.75f, 1.05f, 0.35f}, uvTile);
  };
  RebuildShowcaseMeshes();
  TexMeshBuf metalMesh;
  AddTexSphere(metalMesh, {1.45f, 1.05f, -0.55f}, 0.65f, 28, 40, 2.0f, 1.0f);

  std::fprintf(stderr, "[sandbox] Built test scene: %u vertices + PBR showcase (%u wall, %u sphere)\n",
               scene.count, brickMesh.count, metalMesh.count);

  SandboxUi ui;
  float yaw = 0.68f;
  float pitch = 0.42f;
  float dist = 7.4f;
  Vec3 camTarget{0.0f, 0.85f, -0.35f};
  bool dragging = false;
  bool pauseLights = false;
  float lightSpeed = 0.75f;
  float lightTime = 0.0f;

  // Live lighting & renderer tuning state
  float keyColor[3] = {1.0f, 0.91f, 0.78f};
  float keyElevation = 3.6f;
  float keyRadius = 3.2f;
  bool fillEnabled = true;
  float fillColor[3] = {0.49f, 0.65f, 0.88f};
  float ambientColor[3] = {0.18f, 0.20f, 0.24f};
  bool fxaaOn = false;
  int sharpenLevel = 0;
  bool showPbrShowcase = true;

  bool firstFrame = true;
  bool running = true;

  Uint64 lastTicks = SDL_GetTicks();

  while (running) {
    SDL_Event ev;
    while (SDL_PollEvent(&ev)) {
      if (ui.ready)
        ImGui_ImplSDL3_ProcessEvent(&ev);
      const bool uiMouse = ui.ready && ImGui::GetIO().WantCaptureMouse;
      const bool uiKey = ui.ready && ImGui::GetIO().WantCaptureKeyboard;

      if (ev.type == SDL_EVENT_QUIT) {
        running = false;
      } else if (ev.type == SDL_EVENT_KEY_DOWN && !uiKey) {
        if (ev.key.key == SDLK_ESCAPE) {
          running = false;
        } else if (ev.key.key == SDLK_SPACE) {
          pauseLights = !pauseLights;
        } else if (ev.key.key >= SDLK_1 && ev.key.key <= SDLK_4) {
          scale = static_cast<int>(ev.key.key - SDLK_0);
          gx.Rescale(scale);
        } else if (ev.key.key == SDLK_LEFT) {
          yaw -= 0.12f;
        } else if (ev.key.key == SDLK_RIGHT) {
          yaw += 0.12f;
        } else if (ev.key.key == SDLK_UP) {
          pitch = std::min(1.35f, pitch + 0.08f);
        } else if (ev.key.key == SDLK_DOWN) {
          pitch = std::max(0.08f, pitch - 0.08f);
        } else if (ev.key.key == SDLK_W) {
          dist = std::max(2.0f, dist - 0.4f);
        } else if (ev.key.key == SDLK_S) {
          dist = std::min(16.0f, dist + 0.4f);
        }
      } else if (ev.type == SDL_EVENT_MOUSE_BUTTON_DOWN && ev.button.button == SDL_BUTTON_LEFT && !uiMouse) {
        dragging = true;
      } else if (ev.type == SDL_EVENT_MOUSE_BUTTON_UP && ev.button.button == SDL_BUTTON_LEFT) {
        dragging = false;
      } else if (ev.type == SDL_EVENT_MOUSE_MOTION && dragging && !uiMouse) {
        yaw += ev.motion.xrel * 0.007f;
        pitch = std::clamp(pitch + ev.motion.yrel * 0.007f, 0.08f, 1.38f);
      } else if (ev.type == SDL_EVENT_MOUSE_WHEEL && !uiMouse) {
        dist = std::clamp(dist - ev.wheel.y * 0.6f, 2.0f, 16.0f);
      } else if (ev.type == SDL_EVENT_WINDOW_PIXEL_SIZE_CHANGED || ev.type == SDL_EVENT_WINDOW_RESIZED) {
        SDL_GetWindowSizeInPixels(window, &winW, &winH);
        if (winW > 0 && winH > 0)
          gx.SetWindow(window, winW, winH);
      }
    }

    const Uint64 now = SDL_GetTicks();
    const float dt = std::min(0.1f, static_cast<float>(now - lastTicks) * 0.001f);
    lastTicks = now;
    if (!pauseLights)
      lightTime += dt * lightSpeed;

    // Initialize / update Dear ImGui once Vulkan swapchain handles are ready
    re4gx::GxVkHandles vkh{};
    if (gx.GetVkHandles(&vkh) && ui.EnsureInit(window, vkh)) {
      gx.SetUiHook(DrawSandboxUiCallback, &ui);
      ImGui_ImplVulkan_NewFrame();
      ImGui_ImplSDL3_NewFrame();
      ImGui::NewFrame();

      ImGui::SetNextWindowPos(ImVec2(14, 14), ImGuiCond_FirstUseEver);
      ImGui::SetNextWindowSize(ImVec2(335, 580), ImGuiCond_FirstUseEver);
      if (ImGui::Begin("CubeEvil4 Renderer Sandbox")) {
        auto &cfg = re4gx::GetGtaoLiveConfig();
        ImGui::Text("FPS: %.1f (%.2f ms)", ImGui::GetIO().Framerate, 1000.0f / std::max(1.0f, ImGui::GetIO().Framerate));
        ImGui::Separator();

        if (ImGui::CollapsingHeader("GTAO Contact Shadows (Live)", ImGuiTreeNodeFlags_DefaultOpen)) {
          const char *modes[] = {"Final Lit", "AO Mask Only", "Split-Screen (Off | On)"};
          ImGui::Combo("View Mode", &cfg.debugMode, modes, 3);
          if (cfg.debugMode == 2)
            ImGui::SliderFloat("Split Divider", &cfg.splitPos, 0.05f, 0.95f);
          ImGui::SliderFloat("Strength", &cfg.strength, 0.0f, 2.5f, "%.2f");
          ImGui::SliderFloat("Screen Radius (px)", &cfg.radiusPx, 8.0f, 72.0f, "%.1f");
          ImGui::SliderFloat("World Depth Radius", &cfg.worldRadius, 0.04f, 0.50f, "%.3f");
          ImGui::SliderFloat("Horizon Bias", &cfg.bias, 0.0f, 0.35f, "%.3f");
          ImGui::SliderFloat("Blur Edge Sharpness", &cfg.blurSharpness, 5.0f, 100.0f, "%.1f");
          bool mb = cfg.multiBounce != 0;
          if (ImGui::Checkbox("Multi-Bounce Colored AO", &mb))
            cfg.multiBounce = mb ? 1 : 0;
          if (ImGui::Button("Reset GTAO")) {
            cfg = re4gx::GtaoLiveConfig{};
          }
          ImGui::SameLine();
          if (ImGui::Button(cfg.strength > 0.01f ? "Quick Off" : "Quick On")) {
            cfg.strength = cfg.strength > 0.01f ? 0.0f : 1.66f;
          }
        }

        if (ImGui::CollapsingHeader("BSDF & Bump / PBR (Live)", ImGuiTreeNodeFlags_DefaultOpen)) {
          auto &bcfg = re4gx::GetBsdfLiveConfig();
          ImGui::SliderFloat("BSDF Strength", &bcfg.strength, 0.0f, 2.0f, "%.2f");
          ImGui::SliderFloat("Spec / GGX Scale", &bcfg.specScale, 0.0f, 3.0f, "%.2f");
          ImGui::SliderFloat("Roughness Bias", &bcfg.roughnessBias, -0.75f, 0.50f, "%.2f");
          ImGui::SliderFloat("Normal / Bump Strength", &bcfg.bumpStrength, 0.0f, 5.0f, "%.2f");
          bool useTex = bcfg.useTexPbr != 0;
          if (ImGui::Checkbox("Use Real _nrm + _orm Maps", &useTex))
            bcfg.useTexPbr = useTex ? 2 : 0;
          const char *pbrDbgModes[] = {
              "Final Lit",
              "Perturbed Normals (RGB)",
              "PBR Active (Green=Yes)",
              "Raw _nrm Map",
              "Raw _orm Map",
              "ORM: AO Only (R)",
              "ORM: Roughness Only (G)",
              "ORM: Metallic Only (B)",
          };
          ImGui::Combo("PBR Debug View", &bcfg.debugNormals, pbrDbgModes, 8);
          ImGui::Checkbox("Show PBR Showcase Objects", &showPbrShowcase);
          if (ImGui::Button("Reset BSDF")) {
            bcfg = re4gx::BsdfLiveConfig{};
          }
          ImGui::SameLine();
          if (ImGui::Button(bcfg.strength > 0.01f ? "BSDF Off" : "BSDF On")) {
            bcfg.strength = bcfg.strength > 0.01f ? 0.0f : 1.0f;
          }
        }

        if (ImGui::CollapsingHeader("Unpacked PBR Textures (Disk)", ImGuiTreeNodeFlags_DefaultOpen)) {
          if (diskPbr.empty()) {
            ImGui::TextWrapped("No disk PBR textures loaded.\nLaunch with:\n  --diffuse <unpacked_dir> --pbr <pbr_out_dir>");
          } else {
            ImGui::Text("Matched %zu texture sets", diskPbr.size());
            ImGui::InputText("Filter", texFilter, sizeof(texFilter));
            const char *resLabels[] = {"128 px", "256 px", "512 px"};
            int resIdx = (pbrTexSize == 128) ? 0 : (pbrTexSize == 512 ? 2 : 1);
            if (ImGui::Combo("Load Resolution", &resIdx, resLabels, 3)) {
              pbrTexSize = (resIdx == 0) ? 128 : (resIdx == 2 ? 512 : 256);
              if (wallTexIdx >= 0) ApplyWallDiskTex(wallTexIdx);
              if (sphereTexIdx >= 0) ApplySphereDiskTex(sphereTexIdx);
            }
            if (ImGui::SliderFloat("Wall UV Tiling", &uvTile, 0.25f, 3.0f, "%.2f")) {
              RebuildShowcaseMeshes();
            }

            // Wall texture picker
            ImGui::Separator();
            ImGui::Text("Wall Block: %s", wallTexIdx >= 0 ? diskPbr[wallTexIdx].label.c_str() : "(procedural)");
            if (ImGui::Button("< Prev Wall")) {
              int next = (wallTexIdx <= 0) ? static_cast<int>(diskPbr.size()) - 1 : wallTexIdx - 1;
              ApplyWallDiskTex(next);
            }
            ImGui::SameLine();
            if (ImGui::Button("Next Wall >")) {
              int next = (wallTexIdx + 1) % static_cast<int>(diskPbr.size());
              ApplyWallDiskTex(next);
            }

            // Sphere texture picker
            ImGui::Text("Sphere: %s", sphereTexIdx >= 0 ? diskPbr[sphereTexIdx].label.c_str() : "(procedural)");
            if (ImGui::Button("< Prev Sphere")) {
              int next = (sphereTexIdx <= 0) ? static_cast<int>(diskPbr.size()) - 1 : sphereTexIdx - 1;
              ApplySphereDiskTex(next);
            }
            ImGui::SameLine();
            if (ImGui::Button("Next Sphere >")) {
              int next = (sphereTexIdx + 1) % static_cast<int>(diskPbr.size());
              ApplySphereDiskTex(next);
            }

            // Scrollable quick-select list (Left-click = Wall, Right-click = Sphere)
            ImGui::TextDisabled("Click = Wall | Right-Click = Sphere");
            if (ImGui::BeginChild("PbrTexList", ImVec2(0, 150), true)) {
              std::string flt(texFilter);
              std::transform(flt.begin(), flt.end(), flt.begin(), [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
              for (int i = 0; i < static_cast<int>(diskPbr.size()); ++i) {
                if (!flt.empty()) {
                  std::string low = diskPbr[i].label;
                  std::transform(low.begin(), low.end(), low.begin(), [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
                  if (low.find(flt) == std::string::npos)
                    continue;
                }
                const bool sel = (i == wallTexIdx || i == sphereTexIdx);
                if (ImGui::Selectable(diskPbr[i].label.c_str(), sel))
                  ApplyWallDiskTex(i);
                if (ImGui::IsItemClicked(ImGuiMouseButton_Right))
                  ApplySphereDiskTex(i);
              }
            }
            ImGui::EndChild();
          }
        }
      }
      ImGui::End();
      ImGui::Render();
    }

    // Camera orbit around target
    const Vec3 eye{
        camTarget.x + dist * std::cos(pitch) * std::sin(yaw),
        camTarget.y + dist * std::sin(pitch),
        camTarget.z + dist * std::cos(pitch) * std::cos(yaw),
    };
    const Mat34 mv = LookAt(eye, camTarget, {0.0f, 1.0f, 0.0f});

    // Build one GX frame chunk
    re4gx::chunk::Builder b;
    if (firstFrame) {
      re4gx::chunk::Baseline(b);
      firstFrame = false;
    }

    // Perspective projection (640x528 EFB, matching GX depth conventions for kDofDistance/GTAO)
    const float fovY = 52.0f * (kPi / 180.0f);
    const float aspect = static_cast<float>(std::max(1, winW)) / static_cast<float>(std::max(1, winH));
    const float nearZ = 0.25f;
    const float farZ = 45.0f;
    const float fy = 1.0f / std::tan(fovY * 0.5f);
    const float fx = fy / aspect;
    const float p4 = -nearZ / (farZ - nearZ);
    const float p5 = -(farZ * nearZ) / (farZ - nearZ);
    b.XfF(0x1020, {fx, 0.0f, fy, 0.0f, p4, p5});
    b.Xf(0x1026, {0}); // 0 = perspective

    // Load Model-View matrix (PNMTX0) and Normal matrix (NRM0)
    b.XfF(0, {mv.m[0], mv.m[1], mv.m[2], mv.m[3],
              mv.m[4], mv.m[5], mv.m[6], mv.m[7],
              mv.m[8], mv.m[9], mv.m[10], mv.m[11]});
    b.XfF(0x400, {mv.m[0], mv.m[1], mv.m[2],
                  mv.m[4], mv.m[5], mv.m[6],
                  mv.m[8], mv.m[9], mv.m[10]});

    // Pack ambient & lights from live sliders
    auto ToByte = [](float v) -> std::uint8_t {
      return static_cast<std::uint8_t>(std::clamp(v * 255.0f, 0.0f, 255.0f));
    };
    const std::uint32_t ambRgba = (static_cast<std::uint32_t>(ToByte(ambientColor[0])) << 24) |
                                  (static_cast<std::uint32_t>(ToByte(ambientColor[1])) << 16) |
                                  (static_cast<std::uint32_t>(ToByte(ambientColor[2])) << 8) | 0xFFu;
    const std::uint32_t lightMask = fillEnabled ? 3u : 1u;

    b.Xf(0x1009, {1});       // 1 color channel
    b.Xf(0x100A, {ambRgba}); // amb0
    b.Xf(0x100C, {0xFFFFFFFF});
    b.Xf(0x100E, {1u | (1u << 1) | (lightMask << 2) | (2u << 7) | (3u << 9)});
    b.Xf(0x1010, {1u});

    // Light 0: Orbiting key light
    const Vec3 l0World{std::cos(lightTime) * keyRadius, keyElevation, std::sin(lightTime) * keyRadius};
    SetGxLight(b, 0, TransformPoint(mv, l0World), TransformDir(mv, Normalize(camTarget - l0World)),
               ToByte(keyColor[0]), ToByte(keyColor[1]), ToByte(keyColor[2]), 1.0f, 0.04f, 0.012f);

    // Light 1: Static rim/fill light
    const Vec3 l1World{4.2f, 2.8f, 3.0f};
    SetGxLight(b, 1, TransformPoint(mv, l1World), TransformDir(mv, Normalize(camTarget - l1World)),
               ToByte(fillColor[0]), ToByte(fillColor[1]), ToByte(fillColor[2]), 1.0f, 0.08f, 0.020f);

    // 1. Draw the untextured vertex-colored test room (1 TEV stage: RASC)
    b.Xf(0x103F, {0});
    b.Bp(0x00, 1u << 4);
    b.Bp(0x28, (0x3F7u << 12) | 0u); // stage 0: no texture, colour channel 0 (COLOR0A0)
    b.Bp(0xC0, 10u | (15u << 4) | (15u << 8) | (15u << 12) | (1u << 19));
    b.Bp(0xC1, (5u << 4) | (7u << 7) | (7u << 10) | (7u << 13) | (1u << 19));
    b.Owner(1, 1, 0);
    b.Draw(RE4_GX_V_NORMAL | RE4_GX_V_COLOR0, 28, scene.bytes, scene.count, 0x90, RE4_GX_TRIANGLES);

    // 2. Draw the textured PBR showcase (s0 = Albedo, s1 = Tangent-Space Normal Map, s2 = ORM Map)
    if (showPbrShowcase) {
      b.Xf(0x1018, {60u << 6});     // pos mtx = 0 (MV), tex0 mtx = 60 (identity)
      b.Xf(0x103F, {1});            // 1 texgen (vTex0)
      b.Xf(0x1040, {5u << 7});      // 5 = GX_TG_TEX0 (regular 2D UV)
      b.Xf(0x1050, {61});           // identity dual-tex post-matrix
      b.Bp(0x00, 1u | (1u << 4) | (2u << 10)); // 1 texgen, 1 chan, 3 TEV stages
      // Stage 0: s0 * RASC (channel 0); Stage 1 & 2: bind s1 & s2 without altering prev
      b.Bp(0x28, (0u | (0u << 3) | (1u << 6) | (0u << 7)) |
                 ((1u | (0u << 3) | (1u << 6) | (7u << 7)) << 12));
      b.Bp(0x29, 2u | (0u << 3) | (1u << 6) | (7u << 7));
      b.Bp(0xC0, 15u | (10u << 4) | (8u << 8) | (15u << 12) | (1u << 19));
      b.Bp(0xC1, (5u << 4) | (7u << 7) | (7u << 10) | (7u << 13) | (1u << 19));
      // Pass CPREV/APREV straight through (d=CPREV, a=ZERO, b=TEXC, c=ZERO -> CPREV + 0*TEXC)
      // referencing TEXC (8) guarantees s1 (_nrm) and s2 (_orm) stay active in ShaderKey::texMaps
      const std::uint32_t passC = 0u | (15u << 4) | (8u << 8) | (15u << 12) | (1u << 19);
      const std::uint32_t passA = (0u << 4) | (7u << 7) | (7u << 10) | (7u << 13) | (1u << 19);
      b.Bp(0xC2, passC); b.Bp(0xC3, passA);
      b.Bp(0xC4, passC); b.Bp(0xC5, passA);

      auto BindPbrSet = [&](const PbrTextureSet &pbr, std::uint64_t keyBase, std::uint32_t addrBase) {
        const std::uint32_t mode0 = 1u | (1u << 2) | (1u << 4) | (4u << 5); // repeat + GX_LINEAR (no mipmaps)
        const std::uint32_t img0 = (pbr.w - 1u) | ((pbr.h - 1u) << 10) | (6u << 20);
        b.Bp(0x30, pbr.w - 1u);
        b.Bp(0x31, pbr.h - 1u);
        for (unsigned m = 0; m < 3; ++m) {
          b.Bp(0x80u + m, mode0);
          b.Bp(0x84u + m, 0);
          b.Bp(0x88u + m, img0);
        }
        // Space TMEM addresses by 2 MB each so 512x512 RGBA8 (1 MB) maps never overlap
        b.Texture(0, keyBase + 0, 0, addrBase + 0x000000u, pbr.w, pbr.h, 6, pbr.albedoGx);
        b.Texture(1, keyBase + 1, 0, addrBase + 0x200000u, pbr.w, pbr.h, 6, pbr.normalGx);
        b.Texture(2, keyBase + 2, 0, addrBase + 0x400000u, pbr.w, pbr.h, 6, pbr.ormGx);
      };

      BindPbrSet(brickPbr, 0xB1C40000ULL + wallTexGen * 16ULL, 0x01000000u);
      b.Owner(2, 1, 0);
      b.Draw(RE4_GX_V_NORMAL | RE4_GX_V_COLOR0 | RE4_GX_V_TEX0, 36, brickMesh.bytes, brickMesh.count, 0x90, RE4_GX_TRIANGLES);

      BindPbrSet(metalPbr, 0xB2C40000ULL + sphereTexGen * 16ULL, 0x01800000u);
      b.Owner(3, 1, 0);
      b.Draw(RE4_GX_V_NORMAL | RE4_GX_V_COLOR0 | RE4_GX_V_TEX0, 36, metalMesh.bytes, metalMesh.count, 0x90, RE4_GX_TRIANGLES);
      b.Xf(0x1018, {0});
    }

    // Copy EFB to XFB and clear for next frame
    const std::uint8_t bg[4] = {26, 30, 36, 255};
    re4gx::chunk::DisplayCopy(b, true, bg);

    gx.Run(b.Chunk());
    gx.Present(0, 0, winW, winH, 0, 528);
  }

  gx.SetUiHook(nullptr, nullptr);
  ui.Shutdown();
  gx.SetWindow(nullptr, 0, 0);
  SDL_DestroyWindow(window);
  SDL_Quit();
  return 0;
}