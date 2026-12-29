#!/usr/bin/env python3
"""
Clean Vanilla + Live-Tunable Two-Pass Blurred GTAO patcher for CubeEvil4.

- Resets gx_gl_shader.cpp and gx_vk_shader.cpp to clean vanilla (removes the grey BSDF haze
  and ACES washout so RE4's original colors and contrast stay 100% intact).
- Wires re4gx::GetGtaoLiveConfig() into gx_vk.cpp's Two-Pass Bilaterally-Blurred GTAO so
  sliders in gx_sandbox update Strength, Radius, Depth Range, Bias, Blur Sharpness,
  Multi-Bounce Colored AO, AO-Only debug view, and Split-Screen A/B wipe in real time.
- Rebuilds both gx_sandbox and CubeEvil4.

Usage (from the CubeEvil4-Android repository root):
  python3 enable_live_gtao.py
"""

import subprocess
import sys
from pathlib import Path

VK_SHADER = Path("port/android-decomp/app/src/main/cpp/gx_vk_shader.cpp")
GL_SHADER = Path("port/android-decomp/app/src/main/cpp/gx_gl_shader.cpp")
GX_CORE_H = Path("port/android-decomp/app/src/main/cpp/gx_core.h")
GX_CORE_CPP = Path("port/android-decomp/app/src/main/cpp/gx_core.cpp")
VK_RENDER = Path("port/android-decomp/app/src/main/cpp/gx_vk.cpp")
BUILD_DIR = Path("port/build/desktop-linux")


def replace_once(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"Expected 1 occurrence of [{label}], found {count}")
    return text.replace(old, new, 1)


def patch_gx_core() -> None:
    """Hook GtaoPass() right after the last 3D draw, before 2D HUD / bloom / menus."""
    hdr = GX_CORE_H.read_text(encoding="utf-8")
    hdr = replace_once(
        hdr,
        "  virtual void BloomPass() = 0;\n",
        "  virtual void BloomPass() = 0;\n"
        "  // Two-Pass Bilaterally-Blurred GTAO: right after the last 3D draw, before HUD/bloom\n"
        "  std::uint32_t gtaoAfter = 0;\n"
        "  bool gtaoDone = false;\n"
        "  virtual void GtaoPass() {}\n",
        "gx_core.h BloomPass virtual",
    )
    GX_CORE_H.write_text(hdr, encoding="utf-8")

    cpp = GX_CORE_CPP.read_text(encoding="utf-8")
    cpp = replace_once(
        cpp,
        "  m.bloomDone = false;\n",
        "  m.bloomDone = false;\n"
        "  m.gtaoAfter = !m.skipDraws && !(chunk.flags & RE4_GX_CHUNK_STILL)\n"
        "                    ? (m.flareAfter ? m.flareAfter : (m.bloomAfter ? m.bloomAfter : m.FlareScan(chunk)))\n"
        "                    : 0;\n"
        "  m.gtaoDone = false;\n",
        "gx_core.cpp bloomDone init",
    )
    cpp = replace_once(
        cpp,
        "    if (m.bloomAfter && !m.bloomDone && at >= m.bloomAfter) {\n",
        "    if (m.gtaoAfter && !m.gtaoDone && at >= m.gtaoAfter) {\n"
        "      m.gtaoDone = true;\n"
        "      m.GtaoPass();\n"
        "    }\n"
        "    if (m.bloomAfter && !m.bloomDone && at >= m.bloomAfter) {\n",
        "gx_core.cpp bloomAfter trigger",
    )
    GX_CORE_CPP.write_text(cpp, encoding="utf-8")


def patch_vk_renderer() -> None:
    """Add live-tunable Two-Pass GTAO with AO-only debug view and Split-Screen A/B mode."""
    src = VK_RENDER.read_text(encoding="utf-8")

    # 1. Export re4gx::GetGtaoLiveConfig() right after namespace re4gx {
    live_cfg_def = (
        "namespace re4gx {\n\n"
        "struct GtaoLiveConfig {\n"
        "  float strength = 1.66f;\n"
        "  float radiusPx = 19.5f;\n"
        "  float worldRadius = 0.109f;\n"
        "  float bias = 0.092f;\n"
        "  float blurSharpness = 56.0f;\n"
        "  int multiBounce = 1;\n"
        "  int debugMode = 0;\n"
        "  float splitPos = 0.5f;\n"
        "};\n\n"
        "GtaoLiveConfig &GetGtaoLiveConfig() {\n"
        "  static GtaoLiveConfig cfg = [] {\n"
        "    GtaoLiveConfig c;\n"
        "    if (const char *v = std::getenv(\"RE4_GTAO\"))\n"
        "      c.strength = std::max(0.0f, std::strtof(v, nullptr));\n"
        "    return c;\n"
        "  }();\n"
        "  return cfg;\n"
        "}\n"
    )
    src = replace_once(src, "namespace re4gx {\n", live_cfg_def, "gx_vk.cpp namespace re4gx")

    # 2. Add kGtaoRawFs and kGtaoApplyFs right after kSwapFs (keeping kSwapFs completely vanilla)
    old_swap_fs = (
        '[[maybe_unused]] const char kSwapFs[] = "#version 450\\n"\n'
        '                       "layout(push_constant) uniform P { vec4 rect; vec4 rot; vec2 rows; };\\n"\n'
        '                       "layout(set = 0, binding = 0) uniform sampler2D src;\\n"\n'
        '                       "layout(location = 0) in vec2 vUv;\\n"\n'
        '                       "layout(location = 0) out vec4 o;\\n"\n'
        '                       "void main() { o = vec4(texture(src, vec2(vUv.x, rows.x + vUv.y * rows.y)).rgb, 1.0); }\\n";'
    )

    gtao_shaders = (
        old_swap_fs
        + '\n\n'
        + '// GTAO Pass 1: live-tunable 16-tap horizon-based occlusion.\n'
        + 'const char kGtaoRawFs[] =\n'
        + '  "uniform vec4 gtaoParams;\\n"   // (strength, radiusPx, worldRadius, bias)\n'
        + '  "out vec4 o;\\n"\n'
        + '  "vec3 ViewPos(vec2 px, float d) {\\n"\n'
        + '  "  vec2 ndc = ((px - region.xy) / max(region.zw, vec2(1.0))) * 2.0 - 1.0;\\n"\n'
        + '  "  float aspect = region.z / max(region.w, 1.0);\\n"\n'
        + '  "  const float tanHalfFov = 0.52;\\n"\n'
        + '  "  return vec3(ndc.x * aspect * tanHalfFov * d, -ndc.y * tanHalfFov * d, -d);\\n"\n'
        + '  "}\\n"\n'
        + '  "void main() {\\n"\n'
        + '  "  vec2 px = gl_FragCoord.xy;\\n"\n'
        + '  "  float d = distanceAt(px);\\n"\n'
        + '  "  if (d > 1.0e7 || d <= 0.0) { o = vec4(1.0); return; }\\n"\n'
        + '  "  vec3 P = ViewPos(px, d);\\n"\n'
        + '  "  vec2 rMin = region.xy + vec2(0.5);\\n"\n'
        + '  "  vec2 rMax = region.xy + region.zw - vec2(0.5);\\n"\n'
        + '  "  float dL = distanceAt(clamp(px + vec2(-1.0, 0.0), rMin, rMax));\\n"\n'
        + '  "  float dR = distanceAt(clamp(px + vec2( 1.0, 0.0), rMin, rMax));\\n"\n'
        + '  "  float dU = distanceAt(clamp(px + vec2( 0.0,-1.0), rMin, rMax));\\n"\n'
        + '  "  float dD = distanceAt(clamp(px + vec2( 0.0, 1.0), rMin, rMax));\\n"\n'
        + '  "  vec3 dPx = (abs(dR - d) < abs(dL - d)) ? (ViewPos(px + vec2(1.0, 0.0), dR) - P) : (P - ViewPos(px + vec2(-1.0, 0.0), dL));\\n"\n'
        + '  "  vec3 dPy = (abs(dD - d) < abs(dU - d)) ? (ViewPos(px + vec2(0.0, 1.0), dD) - P) : (P - ViewPos(px + vec2(0.0, -1.0), dU));\\n"\n'
        + '  "  vec3 N = cross(dPx, dPy);\\n"\n'
        + '  "  float nLen = length(N);\\n"\n'
        + '  "  N = (nLen > 1e-6) ? (N / nLen) : vec3(0.0, 0.0, 1.0);\\n"\n'
        + '  "  if (N.z < 0.0) N = -N;\\n"\n'
        + '  "  float resScale = max(region.w / 480.0, 0.75);\\n"\n'
        + '  "  float maxRadiusPx = max(4.0, gtaoParams.y) * resScale;\\n"\n'
        + '  "  float worldR = max(gtaoParams.z * d, 1e-3);\\n"\n'
        + '  "  float ign = fract(52.9829189 * fract(dot(px, vec2(0.06711056, 0.00583715))));\\n"\n'
        + '  "  float baseAng = ign * 3.14159265;\\n"\n'
        + '  "  float occ = 0.0;\\n"\n'
        + '  "  for (int i = 0; i < 4; ++i) {\\n"\n'
        + '  "    float ang = baseAng + float(i) * 0.78539816;\\n"\n'
        + '  "    vec2 dir = vec2(cos(ang), sin(ang));\\n"\n'
        + '  "    for (int s = -1; s <= 1; s += 2) {\\n"\n'
        + '  "      float maxH = 0.0;\\n"\n'
        + '  "      for (int st = 1; st <= 2; ++st) {\\n"\n'
        + '  "        float frac = (float(st) - 0.35 + 0.35 * ign) * 0.5;\\n"\n'
        + '  "        vec2 spx = clamp(px + dir * float(s) * maxRadiusPx * frac * frac, rMin, rMax);\\n"\n'
        + '  "        float sd = distanceAt(spx);\\n"\n'
        + '  "        if (sd > 1.0e7 || sd <= 0.0) continue;\\n"\n'
        + '  "        vec3 v = ViewPos(spx, sd) - P;\\n"\n'
        + '  "        float vLen = length(v);\\n"\n'
        + '  "        if (vLen < 1e-4 || vLen > worldR) continue;\\n"\n'
        + '  "        float ndv = dot(N, v / vLen) - gtaoParams.w;\\n"\n'
        + '  "        float falloff = 1.0 - (vLen / worldR);\\n"\n'
        + '  "        maxH = max(maxH, max(0.0, ndv) * falloff);\\n"\n'
        + '  "      }\\n"\n'
        + '  "      occ += maxH;\\n"\n'
        + '  "    }\\n"\n'
        + '  "  }\\n"\n'
        + '  "  float ao = clamp(1.0 - (occ / 8.0) * 1.45 * gtaoParams.x, 0.08, 1.0);\\n"\n'
        + '  "  o = vec4(ao, ao, ao, 1.0);\\n"\n'
        + '  "}\\n";\n\n'
        + '// GTAO Pass 2: 9-tap depth-aware bilateral blur + Multi-Bounce AO + Debug/Split view.\n'
        + 'const char kGtaoApplyFs[] =\n'
        + '  "uniform sampler2D frame;\\n"\n'
        + '  "uniform sampler2D aoTex;\\n"\n'
        + '  "uniform vec4 gtaoParams;\\n"   // (blurSharpness, multiBounce, debugMode, splitPos)\n'
        + '  "out vec4 o;\\n"\n'
        + '  "vec3 MultiBounceAO(float ao, vec3 albedo) {\\n"\n'
        + '  "  vec3 a =  2.0404 * albedo - 0.3324;\\n"\n'
        + '  "  vec3 b = -4.7951 * albedo + 0.6417;\\n"\n'
        + '  "  vec3 c =  2.7552 * albedo + 0.6903;\\n"\n'
        + '  "  return max(vec3(ao), ((ao * a + b) * ao + c) * ao);\\n"\n'
        + '  "}\\n"\n'
        + '  "void main() {\\n"\n'
        + '  "  vec2 px = gl_FragCoord.xy;\\n"\n'
        + '  "  vec2 uv = px / size;\\n"\n'
        + '  "  vec4 srcCol = texture(frame, uv);\\n"\n'
        + '  "  float d = distanceAt(px);\\n"\n'
        + '  "  if (d > 1.0e7 || d <= 0.0) { o = (gtaoParams.z > 0.5 && gtaoParams.z < 1.5) ? vec4(1.0) : srcCol; return; }\\n"\n'
        + '  "  vec2 rMin = region.xy + vec2(0.5);\\n"\n'
        + '  "  vec2 rMax = region.xy + region.zw - vec2(0.5);\\n"\n'
        + '  "  float stride = max(region.w / 480.0, 1.0) * 2.0;\\n"\n'
        + '  "  float aoSum = 0.0;\\n"\n'
        + '  "  float wSum = 0.0;\\n"\n'
        + '  "  for (int y = -1; y <= 1; ++y) {\\n"\n'
        + '  "    for (int x = -1; x <= 1; ++x) {\\n"\n'
        + '  "      vec2 spx = clamp(px + vec2(float(x), float(y)) * stride, rMin, rMax);\\n"\n'
        + '  "      float sd = distanceAt(spx);\\n"\n'
        + '  "      float depthDiff = abs(sd - d) / max(d, 1e-3);\\n"\n'
        + '  "      float w = exp(-depthDiff * gtaoParams.x) * ((x == 0 && y == 0) ? 1.5 : 1.0);\\n"\n'
        + '  "      aoSum += texture(aoTex, spx / size).r * w;\\n"\n'
        + '  "      wSum += w;\\n"\n'
        + '  "    }\\n"\n'
        + '  "  }\\n"\n'
        + '  "  float ao = aoSum / max(wSum, 1e-4);\\n"\n'
        + '  "  // Debug Mode 1: pure blurred AO mask\\n"\n'
        + '  "  if (gtaoParams.z > 0.5 && gtaoParams.z < 1.5) { o = vec4(vec3(ao), 1.0); return; }\\n"\n'
        + '  "  // Debug Mode 2: Split-Screen Before (left) | After (right)\\n"\n'
        + '  "  if (gtaoParams.z >= 1.5) {\\n"\n'
        + '  "    float rxNorm = (px.x - region.x) / max(region.z, 1.0);\\n"\n'
        + '  "    if (abs(rxNorm - gtaoParams.w) < 0.0018) { o = vec4(1.0, 0.85, 0.25, 1.0); return; }\\n"\n'
        + '  "    if (rxNorm < gtaoParams.w) { o = srcCol; return; }\\n"\n'
        + '  "  }\\n"\n'
        + '  "  vec3 lin = pow(max(srcCol.rgb, vec3(0.0)), vec3(2.2));\\n"\n'
        + '  "  float luma = dot(lin, vec3(0.2126, 0.7152, 0.0722));\\n"\n'
        + '  "  ao = mix(ao, 1.0, smoothstep(0.55, 1.0, luma));\\n"\n'
        + '  "  vec3 aoTint = (gtaoParams.y > 0.5) ? MultiBounceAO(ao, clamp(lin, 0.0, 1.0)) : vec3(ao);\\n"\n'
        + '  "  lin *= aoTint;\\n"\n'
        + '  "  o = vec4(pow(clamp(lin, 0.0, 1.0), vec3(1.0 / 2.2)), srcCol.a);\\n"\n'
        + '  "}\\n";'
    )
    src = replace_once(src, old_swap_fs, gtao_shaders, "gx_vk.cpp kSwapFs + GTAO shaders")

    # 3. Add GTAO members to VkRenderer
    src = replace_once(
        src,
        "  Fixed focusFx, blurFx, halfFx, mixFx, dofBackFx;\n",
        "  Fixed focusFx, blurFx, halfFx, mixFx, dofBackFx;\n"
        "  Image gtaoRawImg, gtaoOutImg;\n"
        "  Fixed gtaoRawFx, gtaoApplyFx, gtaoBackFx;\n"
        "  bool gtaoFailed = false;\n",
        "gx_vk.cpp VkRenderer members",
    )

    # 4. Add MakeGtao() and GtaoPass() right before Autofocus()
    gtao_methods = r'''  bool MakeGtao() {
    std::string error;
    const VkColorComponentFlags rgb = VK_COLOR_COMPONENT_R_BIT | VK_COLOR_COMPONENT_G_BIT | VK_COLOR_COMPONENT_B_BIT;
    const VkColorComponentFlags all = rgb | VK_COLOR_COMPONENT_A_BIT;
    const std::string head = std::string(fixed::kDofHead) + fixed::kDofDistance;
    if (!MakeFixed(gtaoRawFx, fixed::kDofQuadVs, head + kGtaoRawFs, copyPass, all, false, &error) ||
        !MakeFixed(gtaoApplyFx, fixed::kDofQuadVs, head + kGtaoApplyFs, copyPass, all, false, &error) ||
        !MakeFixed(gtaoBackFx, fixed::kQuadVs, fixed::kCopyFs, efbPass, rgb, false, &error)) {
      GXLOG("GTAO shader (Vulkan): %s", error.c_str());
      return false;
    }
    return true;
  }
  void GtaoPass() override {
    const GtaoLiveConfig &cfg = GetGtaoLiveConfig();
    if ((cfg.strength <= 0.001f && cfg.debugMode == 0) || gtaoFailed || !havePerspective)
      return;
    FlushClear();
    const int fw = Lo(kEfbWidth), fh = Lo(kEfbHeight);
    if (!gtaoRawFx.pipeline && !MakeGtao()) {
      gtaoFailed = true;
      return;
    }
    if (!DofImage(gtaoRawImg, fw, fh) || !DofImage(gtaoOutImg, fw, fh))
      return;
    const float halfW = AsFloat(xfReg[0x1A]), halfH = -AsFloat(xfReg[0x1B]);
    const float cx = AsFloat(xfReg[0x1D]) - 342.0f, cy = AsFloat(xfReg[0x1E]) - 342.0f;
    int x0 = static_cast<int>(std::lround(cx - halfW)), y0 = static_cast<int>(std::lround(cy - halfH));
    int x1 = static_cast<int>(std::lround(cx + halfW)), y1 = static_cast<int>(std::lround(cy + halfH));
    x0 = std::max(0, x0);
    y0 = std::max(0, y0);
    x1 = std::min(kEfbWidth, x1);
    y1 = std::min(kEfbHeight, y1);
    if (!(halfW > 0.0f && halfH > 0.0f) || x1 - x0 < 16 || y1 - y0 < 16) {
      x0 = y0 = 0;
      x1 = kEfbWidth;
      y1 = kEfbHeight;
    }
    const float rx = static_cast<float>(Lo(x0)), ry = static_cast<float>(Lo(y0));
    const float rw = static_cast<float>(Lo(x1) - Lo(x0)), rh = static_cast<float>(Lo(y1) - Lo(y0));
    float zRange = AsFloat(xfReg[0x1C]);
    if (!(std::fabs(zRange) > 1.0f))
      zRange = 16777215.0f;
    const float zFar = AsFloat(xfReg[0x1F]);
    const float region[4] = {rx, ry, rw, rh}, size[2] = {static_cast<float>(fw), static_cast<float>(fh)};
    const float zmap[4] = {perspA, perspB, zRange, zFar};
    const float rawParams[4] = {cfg.strength, cfg.radiusPx, cfg.worldRadius, cfg.bias};
    const float applyParams[4] = {cfg.blurSharpness, cfg.multiBounce ? 1.0f : 0.0f,
                                  static_cast<float>(cfg.debugMode), cfg.splitPos};
    ResolveDepth();
    Begin();
    EndPass();
    VkCommandBuffer cb = F().draw;
    Transition(cb, efbDepth, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL);
    Transition(cb, efbColor, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL);
    std::vector<std::uint8_t> pc;
    DofConstants(pc, gtaoRawFx, region, size, zmap);
    Put(pc, gtaoRawFx, "gtaoParams", rawParams);
    DofPass(gtaoRawFx, gtaoRawImg, Lo(x0), Lo(y0), static_cast<int>(rw), static_cast<int>(rh),
            {{"depths", efbDepth.view, nearestClamp}}, pc);
    DofConstants(pc, gtaoApplyFx, region, size, zmap);
    Put(pc, gtaoApplyFx, "gtaoParams", applyParams);
    DofPass(gtaoApplyFx, gtaoOutImg, Lo(x0), Lo(y0), static_cast<int>(rw), static_cast<int>(rh),
            {{"frame", efbColor.view, linearClamp},
             {"aoTex", gtaoRawImg.view, linearClamp},
             {"depths", efbDepth.view, nearestClamp}},
            pc);
    const VkViewport efbVp{0.0f, 0.0f, float(efbColor.width), float(efbColor.height), 0.0f, 1.0f};
    const VkViewport regionVp{rx, ry, rw, rh, 0.0f, 1.0f};
    const VkRect2D regionSc{{Lo(x0), Lo(y0)}, {static_cast<std::uint32_t>(rw), static_cast<std::uint32_t>(rh)}};
    BeginEfbPass();
    vkCmdSetViewport(cb, 0, 1, &regionVp);
    vkCmdSetScissor(cb, 0, 1, &regionSc);
    pc.assign(gtaoBackFx.constants.bytes, 0);
    const std::int32_t mode = 0, half = 0;
    const float gain = 1.0f, limit[2] = {-1e9f, 1e9f}, taps[3] = {0.0f, -1.0f, 0.0f}, step = 0.0f;
    Put(pc, gtaoBackFx, "mode", mode);
    Put(pc, gtaoBackFx, "rect", region);
    Put(pc, gtaoBackFx, "size", size);
    Put(pc, gtaoBackFx, "halfScale", half);
    Put(pc, gtaoBackFx, "gain", gain);
    Put(pc, gtaoBackFx, "limitY", limit);
    Put(pc, gtaoBackFx, "taps", taps);
    Put(pc, gtaoBackFx, "lineStep", step);
    const VkImageView view = gtaoOutImg.view;
    BindFixed(gtaoBackFx, &view, &nearestClamp, 1, pc);
    vkCmdDraw(cb, 4, 1, 0, 0);
    vkCmdSetViewport(cb, 0, 1, &efbVp);
    scissorValid = false;
  }
  void Autofocus(std::uint32_t player) override {'''

    src = replace_once(
        src,
        "  void Autofocus(std::uint32_t player) override {",
        gtao_methods,
        "gx_vk.cpp Autofocus anchor",
    )
    VK_RENDER.write_text(src, encoding="utf-8")


def main() -> None:
    files = (VK_SHADER, GL_SHADER, GX_CORE_H, GX_CORE_CPP, VK_RENDER)
    for p in files:
        if not p.is_file():
            sys.exit(f"Error: missing {p}. Run this script from the CubeEvil4-Android repository root.")

    print("==> Resetting renderer/shader files to clean vanilla...")
    subprocess.run(["git", "checkout", "--", *[str(p) for p in files]], check=True)

    print("==> Applying live-tunable Two-Pass GTAO (vanilla colors preserved)...")
    patch_gx_core()
    patch_vk_renderer()

    print("==> Rebuilding gx_sandbox and CubeEvil4...")
    subprocess.run(["ninja", "-C", str(BUILD_DIR), "gx_sandbox", "CubeEvil4"], check=True)
    print("==> Done! Run: ./port/build/desktop-linux/gx_sandbox")


if __name__ == "__main__":
    main()