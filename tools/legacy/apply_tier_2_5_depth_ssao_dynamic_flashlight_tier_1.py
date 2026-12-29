#!/usr/bin/env python3
"""
Tier 2.5 Modern Lighting Upgrade for CubeEvil4 (Vulkan Linux desktop).

Combines Tier 1 + Tier 2.5 into one clean, reversible patch:
  1. Per-pixel 3D micro-bump + Cook-Torrance GGX specular (gx_gl_shader.cpp + gx_vk_shader.cpp).
  2. Real-time Vulkan Depth-Based SSAO + Dynamic Tactical Flashlight (gx_core.h, gx_core.cpp, gx_vk.cpp):
     - Runs at the exact end of the 3D scene (via FlareScan), BEFORE the 2D HUD, menus, and FMVs.
     - Reconstructs edge-preserving view-space normals from Vulkan's resolved EFB depth buffer.
     - Computes 12-tap Interleaved-Gradient-Noise depth SSAO for grounded contact shadows.
     - Projects a warm tungsten shoulder-mounted flashlight with inverse-square falloff and N·L shading.
  3. Dual-ring optical Bloom + Local Clarity + ACES Filmic Tonemapping + Vignette in swapPresent.

Usage (from the CubeEvil4-Android repository root):
  python3 apply_tier25.py

Runtime tuning environment variables (no rebuild required):
  RE4_SSAO=0          Disable depth SSAO (or set a float like RE4_SSAO=1.3 for stronger crevices)
  RE4_FLASHLIGHT=0    Disable dynamic flashlight (or set a float like RE4_FLASHLIGHT=1.5 for brighter beam)
  RE4_TIER1=0         Disable Tier 1 micro-bump / GGX / ACES post-process
"""

import os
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
    """Replace an exact single occurrence or fail loudly with context."""
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"Expected 1 occurrence of [{label}], found {count}")
    return text.replace(old, new, 1)


def patch_vk_shader() -> None:
    """Register Vulkan varying locations for vBsdfPos and vBsdfNrm."""
    src = VK_SHADER.read_text(encoding="utf-8")
    src = replace_once(
        src,
        '  if (name == "vPsxClip")\n'
        '    return 11;\n'
        '  return -1;',
        '  if (name == "vPsxClip")\n'
        '    return 11;\n'
        '  if (name == "vBsdfPos")\n'
        '    return 12;\n'
        '  if (name == "vBsdfNrm")\n'
        '    return 13;\n'
        '  return -1;',
        "gx_vk_shader.cpp VaryingLocation",
    )
    VK_SHADER.write_text(src, encoding="utf-8")


def patch_gl_shader() -> None:
    """Inject per-pixel procedural micro-bump + GGX specular into GxVertex/FragmentShader."""
    src = GL_SHADER.read_text(encoding="utf-8")

    helper = r'''// RE4_TIER1=0 disables the Tier 1 per-pixel micro-bump + GGX pass (enabled by default).
bool Tier1Enabled(const ShaderKey &k) {
  static const bool enabled = [] {
    const char *v = std::getenv("RE4_TIER1");
    return !(v && *v == '0');
  }();
  return enabled && !k.orthographic && Has(k, 1u);
}

} // namespace

std::string GxVertexShader(const ShaderKey &k) {'''

    src = replace_once(
        src,
        "} // namespace\n\nstd::string GxVertexShader(const ShaderKey &k) {",
        helper,
        "gx_gl_shader.cpp Tier1Enabled helper",
    )

    src = replace_once(
        src,
        '  if (psx)\n'
        '    out += "out vec3 vPsxPos;\\nout vec3 vPsxClip;\\n";',
        '  if (psx)\n'
        '    out += "out vec3 vPsxPos;\\nout vec3 vPsxClip;\\n";\n'
        '  const bool tier1 = Tier1Enabled(k);\n'
        '  if (tier1)\n'
        '    out += "out vec3 vBsdfPos;\\nout vec3 vBsdfNrm;\\n";',
        "gx_gl_shader.cpp VS varying declarations",
    )

    src = replace_once(
        src,
        "  // lighting channels\n",
        '  if (tier1)\n'
        '    out += "  vBsdfPos = pos;\\n  vBsdfNrm = nrm;\\n";\n'
        "  // lighting channels\n",
        "gx_gl_shader.cpp VS varying assignments",
    )

    src = replace_once(
        src,
        '  const bool psx = (k.centroid & 2) && !k.orthographic;  // as in GxVertexShader\n'
        '  if (psx)\n'
        '    out += RE4_XFL_BLOCK "in vec3 vPsxPos;\\nin vec3 vPsxClip;\\n";',
        '  const bool psx = (k.centroid & 2) && !k.orthographic;  // as in GxVertexShader\n'
        '  const bool tier1 = Tier1Enabled(k);\n'
        '  if (psx || tier1)\n'
        '    out += RE4_XFL_BLOCK;\n'
        '  if (psx)\n'
        '    out += "in vec3 vPsxPos;\\nin vec3 vPsxClip;\\n";\n'
        '  if (tier1)\n'
        '    out += "in vec3 vBsdfPos;\\nin vec3 vBsdfNrm;\\n";',
        "gx_gl_shader.cpp FS header",
    )

    frag_block = r'''  // Tier 1: Per-pixel procedural micro-bump (Mikkelsen derivative) + GGX specular
  if (tier1) {
    out += "  {\n"
           "    vec3 baseSrgb = clamp(vec3(prev.rgb) / 255.0, 0.0, 1.0);\n"
           "    vec3 linBase = pow(baseSrgb, vec3(2.2));\n"
           "    float luma = dot(linBase, vec3(0.2126, 0.7152, 0.0722));\n"
           "    float cavityMask = smoothstep(0.008, 0.07, luma);\n"
           "    vec3 N = dot(vBsdfNrm, vBsdfNrm) > 1e-6 ? normalize(vBsdfNrm) : vec3(0.0, 0.0, 1.0);\n"
           "    if (!gl_FrontFacing) N = -N;\n"
           "    vec3 dPdx = dFdx(vBsdfPos);\n"
           "    vec3 dPdy = dFdy(vBsdfPos);\n"
           "    float h = sqrt(max(luma, 0.0));\n"
           "    float dHdx = dFdx(h);\n"
           "    float dHdy = dFdy(h);\n"
           "    vec3 r1 = cross(dPdy, N);\n"
           "    vec3 r2 = cross(N, dPdx);\n"
           "    float det = dot(dPdx, r1);\n"
           "    if (abs(det) > 1e-6) {\n"
           "      vec3 surfGrad = sign(det) * (dHdx * r1 + dHdy * r2);\n"
           "      N = normalize(abs(det) * N - surfGrad * 0.22);\n"
           "    }\n"
           "    vec3 V = dot(vBsdfPos, vBsdfPos) > 1e-6 ? normalize(-vBsdfPos) : vec3(0.0, 0.0, 1.0);\n"
           "    float NdotV = max(dot(N, V), 1e-4);\n"
           "    float roughness = clamp(0.54 - 0.30 * h, 0.16, 0.62);\n"
           "    float a = roughness * roughness;\n"
           "    float a2 = a * a;\n"
           "    float kG = ((roughness + 1.0) * (roughness + 1.0)) * 0.125;\n"
           "    vec3 F0 = mix(vec3(0.035), linBase, smoothstep(0.32, 0.85, luma) * 0.40);\n"
           "    vec3 specSum = vec3(0.0);\n";
    const std::uint32_t c0 = k.numChans > 0 ? k.chan[0] : 0u;
    const bool lit = (c0 & 2u) != 0;
    const unsigned mask = lit ? (((c0 >> 2) & 0xFu) | (((c0 >> 11) & 0xFu) << 4)) : 0u;
    const unsigned attn = (c0 >> 9) & 3u;
    if (mask != 0) {
      for (int i = 0; i < 8; i++) {
        if (!(mask & (1u << i)))
          continue;
        const int b = i * 5;
        Add(out,
            "    {\n"
            "      vec3 lcol = pow(clamp(lights[%d].rgb, vec3(0.0), vec3(1.0)), vec3(2.2));\n"
            "      vec3 lvec = lights[%d].xyz - vBsdfPos;\n"
            "      float dist2 = dot(lvec, lvec);\n"
            "      float dist = max(sqrt(dist2), 1e-4);\n"
            "      vec3 L = lvec / dist;\n",
            b, b + 3);
        if (attn == 3) {
          Add(out,
              "      float cosA = max(0.0, dot(L, lights[%d].xyz));\n"
              "      float denom = max(dot(lights[%d].xyz, vec3(1.0, dist, dist2)), 1e-4);\n"
              "      float att = clamp(max(0.0, lights[%d].x + lights[%d].y * cosA + lights[%d].z * cosA * cosA) / denom, 0.0, 2.0);\n",
              b + 4, b + 2, b + 1, b + 1, b + 1);
        } else {
          out += "      float att = 1.0;\n";
        }
        out += "      float NdotL = max(dot(N, L), 0.0);\n"
               "      if (NdotL > 0.0 && att > 0.0) {\n"
               "        vec3 H = normalize(V + L);\n"
               "        float NdotH = max(dot(N, H), 0.0);\n"
               "        float VdotH = max(dot(V, H), 0.0);\n"
               "        float dDen = NdotH * NdotH * (a2 - 1.0) + 1.0;\n"
               "        float D = a2 / (3.14159265 * dDen * dDen + 1e-5);\n"
               "        float G = (NdotV / (NdotV * (1.0 - kG) + kG)) * (NdotL / (NdotL * (1.0 - kG) + kG));\n"
               "        vec3 F = F0 + (1.0 - F0) * pow(1.0 - VdotH, 5.0);\n"
               "        specSum += ((D * G * F) / (4.0 * NdotV * NdotL + 1e-4)) * lcol * NdotL * att * 0.65;\n"
               "      }\n"
               "    }\n";
      }
    } else {
      out += "    {\n"
             "      vec3 L = normalize(vec3(0.22, 0.88, 0.42));\n"
             "      float NdotL = max(dot(N, L), 0.0);\n"
             "      if (NdotL > 0.0) {\n"
             "        vec3 H = normalize(V + L);\n"
             "        float NdotH = max(dot(N, H), 0.0);\n"
             "        float VdotH = max(dot(V, H), 0.0);\n"
             "        float dDen = NdotH * NdotH * (a2 - 1.0) + 1.0;\n"
             "        float D = a2 / (3.14159265 * dDen * dDen + 1e-5);\n"
             "        float G = (NdotV / (NdotV * (1.0 - kG) + kG)) * (NdotL / (NdotL * (1.0 - kG) + kG));\n"
             "        vec3 F = F0 + (1.0 - F0) * pow(1.0 - VdotH, 5.0);\n"
             "        specSum += ((D * G * F) / (4.0 * NdotV * NdotL + 1e-4)) * vec3(0.85, 0.90, 1.0) * NdotL * 0.22;\n"
             "      }\n"
             "    }\n";
    }
    out += "    vec3 added = specSum * cavityMask;\n"
           "    added = added / (vec3(1.0) + added);\n"
           "    vec3 linOut = linBase + added;\n"
           "    prev.rgb = ivec3(round(clamp(pow(max(linOut, vec3(0.0)), vec3(1.0 / 2.2)), 0.0, 1.0) * 255.0));\n"
           "  }\n";
  }
  // fog
  {'''

    src = replace_once(src, "  // fog\n  {", frag_block, "gx_gl_shader.cpp FS fog anchor")
    GL_SHADER.write_text(src, encoding="utf-8")


def patch_gx_core() -> None:
    """Hook Tier25Pass() at the exact end of the 3D scene (before 2D HUD, bloom, and flares)."""
    hdr = GX_CORE_H.read_text(encoding="utf-8")
    hdr = replace_once(
        hdr,
        "  virtual void BloomPass() = 0;\n",
        "  virtual void BloomPass() = 0;\n"
        "  // Tier 2.5 (Depth SSAO + Dynamic Flashlight): right after the last 3D draw, before HUD/bloom\n"
        "  std::uint32_t tier25After = 0;\n"
        "  bool tier25Done = false;\n"
        "  virtual void Tier25Pass() {}\n",
        "gx_core.h BloomPass virtual",
    )
    GX_CORE_H.write_text(hdr, encoding="utf-8")

    cpp = GX_CORE_CPP.read_text(encoding="utf-8")
    cpp = replace_once(
        cpp,
        "  m.bloomDone = false;\n",
        "  m.bloomDone = false;\n"
        "  // Tier 2.5: locate the end of the 3D scene (reusing FlareScan when already computed)\n"
        "  m.tier25After = !m.skipDraws && !(chunk.flags & RE4_GX_CHUNK_STILL)\n"
        "                      ? (m.flareAfter ? m.flareAfter : (m.bloomAfter ? m.bloomAfter : m.FlareScan(chunk)))\n"
        "                      : 0;\n"
        "  m.tier25Done = false;\n",
        "gx_core.cpp bloomDone init",
    )
    cpp = replace_once(
        cpp,
        "    if (m.bloomAfter && !m.bloomDone && at >= m.bloomAfter) {\n",
        "    if (m.tier25After && !m.tier25Done && at >= m.tier25After) {\n"
        "      m.tier25Done = true;\n"
        "      m.Tier25Pass();\n"
        "    }\n"
        "    if (m.bloomAfter && !m.bloomDone && at >= m.bloomAfter) {\n",
        "gx_core.cpp bloomAfter trigger",
    )
    GX_CORE_CPP.write_text(cpp, encoding="utf-8")


def patch_vk_renderer() -> None:
    """Add Tier 2.5 Depth SSAO + Dynamic Flashlight pass and Tier 1 swapPresent shader to gx_vk.cpp."""
    src = VK_RENDER.read_text(encoding="utf-8")

    # 1. Add kSwapTier1Fs and kTier25Fs shader sources right after kSwapFs
    old_swap_fs = (
        '[[maybe_unused]] const char kSwapFs[] = "#version 450\\n"\n'
        '                       "layout(push_constant) uniform P { vec4 rect; vec4 rot; vec2 rows; };\\n"\n'
        '                       "layout(set = 0, binding = 0) uniform sampler2D src;\\n"\n'
        '                       "layout(location = 0) in vec2 vUv;\\n"\n'
        '                       "layout(location = 0) out vec4 o;\\n"\n'
        '                       "void main() { o = vec4(texture(src, vec2(vUv.x, rows.x + vUv.y * rows.y)).rgb, 1.0); }\\n";'
    )

    new_shaders = (
        old_swap_fs
        + '\n\n'
        + '// Tier 1 present shader: dual-ring optical Bloom + Clarity + ACES Filmic + Vignette.\n'
        + '[[maybe_unused]] const char kSwapTier1Fs[] = "#version 450\\n"\n'
        + '  "layout(push_constant) uniform P { vec4 rect; vec4 rot; vec2 rows; };\\n"\n'
        + '  "layout(set = 0, binding = 0) uniform sampler2D src;\\n"\n'
        + '  "layout(location = 0) in vec2 vUv;\\n"\n'
        + '  "layout(location = 0) out vec4 o;\\n"\n'
        + '  "vec3 ToLin(vec3 c) { return pow(max(c, vec3(0.0)), vec3(2.2)); }\\n"\n'
        + '  "vec3 BloomExtract(vec3 c) {\\n"\n'
        + '  "  float l = max(c.r, max(c.g, c.b));\\n"\n'
        + '  "  float soft = clamp((l - 0.42) / 0.35, 0.0, 1.0);\\n"\n'
        + '  "  return c * (soft * soft * smoothstep(0.32, 0.95, l));\\n"\n'
        + '  "}\\n"\n'
        + '  "vec3 AcesFilm(vec3 x) {\\n"\n'
        + '  "  const float a = 2.51, b = 0.03, c = 2.43, d = 0.59, e = 0.14;\\n"\n'
        + '  "  return clamp((x * (a * x + b)) / (x * (c * x + d) + e), 0.0, 1.0);\\n"\n'
        + '  "}\\n"\n'
        + '  "vec2 ClampUv(vec2 u) { return vec2(clamp(u.x, 0.001, 0.999), clamp(u.y, rows.x + 0.001, rows.x + rows.y - 0.001)); }\\n"\n'
        + '  "void main() {\\n"\n'
        + '  "  vec2 uv = vec2(vUv.x, rows.x + vUv.y * rows.y);\\n"\n'
        + '  "  vec2 tx = 1.0 / vec2(textureSize(src, 0));\\n"\n'
        + '  "  vec3 base = ToLin(texture(src, uv).rgb);\\n"\n'
        + '  "  vec3 blur1 = 0.25 * (\\n"\n'
        + '  "    ToLin(texture(src, ClampUv(uv + vec2( tx.x,  0.0))).rgb) +\\n"\n'
        + '  "    ToLin(texture(src, ClampUv(uv + vec2(-tx.x,  0.0))).rgb) +\\n"\n'
        + '  "    ToLin(texture(src, ClampUv(uv + vec2( 0.0,  tx.y))).rgb) +\\n"\n'
        + '  "    ToLin(texture(src, ClampUv(uv + vec2( 0.0, -tx.y))).rgb));\\n"\n'
        + '  "  vec3 detail = base - blur1;\\n"\n'
        + '  "  float baseLuma = dot(base, vec3(0.2126, 0.7152, 0.0722));\\n"\n'
        + '  "  vec3 col = max(base + detail * 0.26 * smoothstep(0.01, 0.12, baseLuma), vec3(0.0));\\n"\n'
        + '  "  vec3 bloom = vec3(0.0);\\n"\n'
        + '  "  const vec2 dirs[8] = vec2[8](\\n"\n'
        + '  "    vec2(1.0, 0.0), vec2(-1.0, 0.0), vec2(0.0, 1.0), vec2(0.0, -1.0),\\n"\n'
        + '  "    vec2(0.707, 0.707), vec2(-0.707, 0.707), vec2(0.707, -0.707), vec2(-0.707, -0.707));\\n"\n'
        + '  "  for (int i = 0; i < 8; ++i) {\\n"\n'
        + '  "    vec3 s1 = ToLin(texture(src, ClampUv(uv + dirs[i] * tx * 3.5)).rgb);\\n"\n'
        + '  "    vec3 s2 = ToLin(texture(src, ClampUv(uv + dirs[i] * tx * 9.0)).rgb);\\n"\n'
        + '  "    bloom += BloomExtract(s1) * 0.085 + BloomExtract(s2) * 0.055;\\n"\n'
        + '  "  }\\n"\n'
        + '  "  col += bloom * vec3(1.05, 0.98, 0.90) * 0.52;\\n"\n'
        + '  "  col *= mix(vec3(0.95, 0.98, 1.05), vec3(1.04, 1.01, 0.96), smoothstep(0.04, 0.45, baseLuma));\\n"\n'
        + '  "  vec3 filmed = AcesFilm(col * 0.88) / 0.86;\\n"\n'
        + '  "  col = mix(col, filmed, 0.82);\\n"\n'
        + '  "  vec2 vc = vUv * 2.0 - 1.0;\\n"\n'
        + '  "  col *= clamp(1.0 - dot(vc, vc) * 0.14, 0.72, 1.0);\\n"\n'
        + '  "  o = vec4(pow(clamp(col, 0.0, 1.0), vec3(1.0 / 2.2)), 1.0);\\n"\n'
        + '  "}\\n";\n\n'
        + '// Tier 2.5 EFB shader (compiled with kDofHead + kDofDistance): Depth SSAO + Dynamic Flashlight.\n'
        + 'const char kTier25Fs[] =\n'
        + '  "uniform sampler2D frame;\\n"\n'
        + '  "uniform vec4 t25Params;\\n"\n'
        + '  "out vec4 o;\\n"\n'
        + '  "vec3 ViewPos(vec2 px, float d) {\\n"\n'
        + '  "  vec2 ndc = ((px - region.xy) / max(region.zw, vec2(1.0))) * 2.0 - 1.0;\\n"\n'
        + '  "  float aspect = region.z / max(region.w, 1.0);\\n"\n'
        + '  "  const float tanHalfFov = 0.52;\\n"\n'
        + '  "  return vec3(ndc.x * aspect * tanHalfFov * d, -ndc.y * tanHalfFov * d, -d);\\n"\n'
        + '  "}\\n"\n'
        + '  "void main() {\\n"\n'
        + '  "  vec2 px = gl_FragCoord.xy;\\n"\n'
        + '  "  vec2 uv = px / size;\\n"\n'
        + '  "  vec4 srcCol = texture(frame, uv);\\n"\n'
        + '  "  float d = distanceAt(px);\\n"\n'
        + '  "  // Leave skybox, clear depth, and letterbox areas completely untouched\\n"\n'
        + '  "  if (d > 1.0e7 || d <= 0.0) { o = srcCol; return; }\\n"\n'
        + '  "  vec3 P = ViewPos(px, d);\\n"\n'
        + '  "  // Edge-preserving view-space normal reconstruction from the EFB depth buffer\\n"\n'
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
        + '  "  vec3 lin = pow(max(srcCol.rgb, vec3(0.0)), vec3(2.2));\\n"\n'
        + '  "  float luma = dot(lin, vec3(0.2126, 0.7152, 0.0722));\\n"\n'
        + '  "  // 1. Real-time Depth SSAO (12 golden-angle taps with Interleaved Gradient Noise)\\n"\n'
        + '  "  float aoFactor = 1.0;\\n"\n'
        + '  "  if (t25Params.x > 0.001) {\\n"\n'
        + '  "    float resScale = max(region.w / 480.0, 0.75);\\n"\n'
        + '  "    float maxRadiusPx = 15.0 * resScale;\\n"\n'
        + '  "    float worldR = max(0.095 * d, 1e-3);\\n"\n'
        + '  "    float ign = fract(52.9829189 * fract(dot(px, vec2(0.06711056, 0.00583715))));\\n"\n'
        + '  "    float baseAngle = ign * 6.2831853;\\n"\n'
        + '  "    float occ = 0.0;\\n"\n'
        + '  "    for (int i = 0; i < 12; ++i) {\\n"\n'
        + '  "      float fi = (float(i) + 0.5) / 12.0;\\n"\n'
        + '  "      float ang = baseAngle + float(i) * 2.39996323;\\n"\n'
        + '  "      float rad = mix(2.0 * resScale, maxRadiusPx, fi * fi);\\n"\n'
        + '  "      vec2 spx = clamp(px + vec2(cos(ang), sin(ang)) * rad, rMin, rMax);\\n"\n'
        + '  "      float sd = distanceAt(spx);\\n"\n'
        + '  "      if (sd > 1.0e7 || sd <= 0.0) continue;\\n"\n'
        + '  "      vec3 v = ViewPos(spx, sd) - P;\\n"\n'
        + '  "      float vLen = length(v);\\n"\n'
        + '  "      if (vLen < 1e-4 || vLen > worldR) continue;\\n"\n'
        + '  "      float ndv = dot(N, v / vLen) - 0.14;\\n"\n'
        + '  "      float rangeW = 1.0 - (vLen / worldR);\\n"\n'
        + '  "      occ += max(0.0, ndv) * rangeW * rangeW;\\n"\n'
        + '  "    }\\n"\n'
        + '  "    float rawAo = clamp(1.0 - (occ / 12.0) * 2.4 * t25Params.x, 0.28, 1.0);\\n"\n'
        + '  "    // Preserve bright emissives (flames, torches, lamps) so they do not get dark halos\\n"\n'
        + '  "    aoFactor = mix(rawAo, 1.0, smoothstep(0.55, 1.0, luma));\\n"\n'
        + '  "  }\\n"\n'
        + '  "  lin *= aoFactor;\\n"\n'
        + '  "  // 2. Dynamic Shoulder-Mounted Flashlight (auto-scaled to meters via zmap.y)\\n"\n'
        + '  "  if (t25Params.y > 0.001) {\\n"\n'
        + '  "    float meter = max(abs(zmap.y) * 10.0, 1e-3);\\n"\n'
        + '  "    vec3 lightPos = vec3(0.14 * meter, -0.10 * meter, 0.0);\\n"\n'
        + '  "    vec3 toLight = lightPos - P;\\n"\n'
        + '  "    float dist = max(length(toLight), 1e-4);\\n"\n'
        + '  "    vec3 L = toLight / dist;\\n"\n'
        + '  "    float dM = dist / meter;\\n"\n'
        + '  "    // Aim slightly forward-center with soft hotspot + wide peripheral spill\\n"\n'
        + '  "    vec3 spotDir = normalize(vec3(-0.02, -0.02, -1.0));\\n"\n'
        + '  "    float cosCone = dot(-L, spotDir);\\n"\n'
        + '  "    float hotspot = smoothstep(0.90, 0.985, cosCone);\\n"\n'
        + '  "    float spill = smoothstep(0.68, 0.94, cosCone);\\n"\n'
        + '  "    float cone = hotspot * 0.65 + spill * 0.35;\\n"\n'
        + '  "    // Smooth inverse-square falloff (fades out cleanly by ~15 meters)\\n"\n'
        + '  "    float att = (1.0 / (1.0 + 0.22 * dM + 0.055 * dM * dM)) * smoothstep(16.0, 8.0, dM);\\n"\n'
        + '  "    // Soft-wrapped diffuse + crisp specular glint from the flashlight\\n"\n'
        + '  "    float ndl = max(dot(N, L), 0.0);\\n"\n'
        + '  "    vec3 V = normalize(-P);\\n"\n'
        + '  "    vec3 H = normalize(V + L);\\n"\n'
        + '  "    float spec = pow(max(dot(N, H), 0.0), 28.0) * ndl * 0.16;\\n"\n'
        + '  "    vec3 beamColor = vec3(1.0, 0.93, 0.80);\\n"\n'
        + '  "    // Illuminate darker areas more strongly while gently enriching midtones\\n"\n'
        + '  "    float darkBoost = mix(1.25, 0.45, smoothstep(0.05, 0.50, luma));\\n"\n'
        + '  "    vec3 flash = beamColor * (lin * (0.28 + 0.95 * ndl) * darkBoost + vec3(spec)) * cone * att * t25Params.y * aoFactor;\\n"\n'
        + '  "    lin += flash;\\n"\n'
        + '  "  }\\n"\n'
        + '  "  o = vec4(pow(clamp(lin, 0.0, 1.0), vec3(1.0 / 2.2)), srcCol.a);\\n"\n'
        + '  "}\\n";'
    )

    src = replace_once(src, old_swap_fs, new_shaders, "gx_vk.cpp kSwapFs + kTier25Fs")

    # 2. Add Tier 2.5 state members to VkRenderer
    src = replace_once(
        src,
        "  Fixed focusFx, blurFx, halfFx, mixFx, dofBackFx;\n",
        "  Fixed focusFx, blurFx, halfFx, mixFx, dofBackFx;\n"
        "  Image tier25Img;\n"
        "  Fixed tier25Fx, tier25BackFx;\n"
        "  bool tier25Failed = false;\n",
        "gx_vk.cpp VkRenderer members",
    )

    # 3. Add MakeTier25() and Tier25Pass() right before Autofocus()
    tier25_methods = r'''  bool MakeTier25() {
    std::string error;
    const VkColorComponentFlags rgb = VK_COLOR_COMPONENT_R_BIT | VK_COLOR_COMPONENT_G_BIT | VK_COLOR_COMPONENT_B_BIT;
    const VkColorComponentFlags all = rgb | VK_COLOR_COMPONENT_A_BIT;
    const std::string head = std::string(fixed::kDofHead) + fixed::kDofDistance;
    if (!MakeFixed(tier25Fx, fixed::kDofQuadVs, head + kTier25Fs, copyPass, all, false, &error) ||
        !MakeFixed(tier25BackFx, fixed::kQuadVs, fixed::kCopyFs, efbPass, rgb, false, &error)) {
      GXLOG("Tier 2.5 shader (Vulkan): %s", error.c_str());
      return false;
    }
    return true;
  }
  void Tier25Pass() override {
    static const float ssaoAmt = [] {
      const char *v = std::getenv("RE4_SSAO");
      if (!v) return 1.0f;
      return std::max(0.0f, std::strtof(v, nullptr));
    }();
    static const float flashAmt = [] {
      const char *v = std::getenv("RE4_FLASHLIGHT");
      if (!v) return 0.90f;
      return std::max(0.0f, std::strtof(v, nullptr));
    }();
    if ((ssaoAmt <= 0.001f && flashAmt <= 0.001f) || tier25Failed || !havePerspective)
      return;
    FlushClear();
    const int fw = Lo(kEfbWidth), fh = Lo(kEfbHeight);
    if (!tier25Fx.pipeline && !MakeTier25()) {
      tier25Failed = true;
      return;
    }
    if (!DofImage(tier25Img, fw, fh))
      return;
    // Active 3D viewport region in EFB pixels (same convention as Autofocus)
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
    const float params[4] = {ssaoAmt, flashAmt, 0.0f, 0.0f};
    ResolveDepth();
    Begin();
    EndPass();
    VkCommandBuffer cb = F().draw;
    Transition(cb, efbDepth, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL);
    Transition(cb, efbColor, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL);
    std::vector<std::uint8_t> pc;
    DofConstants(pc, tier25Fx, region, size, zmap);
    Put(pc, tier25Fx, "t25Params", params);
    DofPass(tier25Fx, tier25Img, Lo(x0), Lo(y0), static_cast<int>(rw), static_cast<int>(rh),
            {{"frame", efbColor.view, linearClamp}, {"depths", efbDepth.view, nearestClamp}}, pc);
    // Write the SSAO + Flashlight result back into the EFB color attachment (leaving depth intact)
    const VkViewport efbVp{0.0f, 0.0f, float(efbColor.width), float(efbColor.height), 0.0f, 1.0f};
    const VkViewport regionVp{rx, ry, rw, rh, 0.0f, 1.0f};
    const VkRect2D regionSc{{Lo(x0), Lo(y0)}, {static_cast<std::uint32_t>(rw), static_cast<std::uint32_t>(rh)}};
    BeginEfbPass();
    vkCmdSetViewport(cb, 0, 1, &regionVp);
    vkCmdSetScissor(cb, 0, 1, &regionSc);
    pc.assign(tier25BackFx.constants.bytes, 0);
    const std::int32_t mode = 0, half = 0;
    const float gain = 1.0f, limit[2] = {-1e9f, 1e9f}, taps[3] = {0.0f, -1.0f, 0.0f}, step = 0.0f;
    Put(pc, tier25BackFx, "mode", mode);
    Put(pc, tier25BackFx, "rect", region);
    Put(pc, tier25BackFx, "size", size);
    Put(pc, tier25BackFx, "halfScale", half);
    Put(pc, tier25BackFx, "gain", gain);
    Put(pc, tier25BackFx, "limitY", limit);
    Put(pc, tier25BackFx, "taps", taps);
    Put(pc, tier25BackFx, "lineStep", step);
    const VkImageView view = tier25Img.view;
    BindFixed(tier25BackFx, &view, &nearestClamp, 1, pc);
    vkCmdDraw(cb, 4, 1, 0, 0);
    vkCmdSetViewport(cb, 0, 1, &efbVp);
    scissorValid = false;
  }
  void Autofocus(std::uint32_t player) override {'''

    src = replace_once(
        src,
        "  void Autofocus(std::uint32_t player) override {",
        tier25_methods,
        "gx_vk.cpp Autofocus anchor",
    )

    # 4. Select kSwapTier1Fs unless RE4_TIER1=0
    src = replace_once(
        src,
        '      if (!swapPass || !MakeFixed(swapPresent, kSwapVs, kSwapFs, swapPass, all, false, &error, true, &l)) {',
        '      const char *tier1Env = std::getenv("RE4_TIER1");\n'
        '      const char *swapFs = (tier1Env && *tier1Env == \'0\') ? kSwapFs : kSwapTier1Fs;\n'
        '      if (!swapPass || !MakeFixed(swapPresent, kSwapVs, swapFs, swapPass, all, false, &error, true, &l)) {',
        "gx_vk.cpp swapPresent MakeFixed",
    )

    VK_RENDER.write_text(src, encoding="utf-8")


def clear_caches() -> None:
    """Clear SPIR-V and pipeline caches in both build/data and ~/.local/share/CubeEvil4."""
    search_dirs = [
        BUILD_DIR / "data",
        Path.home() / ".local" / "share" / "CubeEvil4",
    ]
    removed = 0
    for root in search_dirs:
        if not root.is_dir():
            continue
        for f in root.rglob("*"):
            name = f.name.lower()
            if f.is_file() and any(tok in name for tok in ("spirv", "cache", "pipeline", ".spv")):
                try:
                    f.unlink()
                    print(f"    removed {f}")
                    removed += 1
                except OSError as exc:
                    print(f"    warning: could not remove {f}: {exc}")
    print(f"    cleared {removed} cache file(s).")


def main() -> None:
    files = (VK_SHADER, GL_SHADER, GX_CORE_H, GX_CORE_CPP, VK_RENDER)
    for p in files:
        if not p.is_file():
            sys.exit(f"Error: missing {p}. Run this script from the CubeEvil4-Android repository root.")

    print("==> Resetting renderer/shader files to a clean state...")
    subprocess.run(["git", "checkout", "--", *[str(p) for p in files]], check=True)

    print("==> Applying Tier 2.5 (Depth SSAO + Dynamic Flashlight + Tier 1) patches...")
    patch_vk_shader()
    patch_gl_shader()
    patch_gx_core()
    patch_vk_renderer()
    print("    patched gx_vk_shader.cpp, gx_gl_shader.cpp, gx_core.h, gx_core.cpp, and gx_vk.cpp.")

    print("==> Clearing Vulkan SPIR-V / pipeline caches...")
    clear_caches()

    print("==> Rebuilding CubeEvil4...")
    subprocess.run(["ninja", "-C", str(BUILD_DIR)], check=True)

    print("==> Launching CubeEvil4...")
    exe = BUILD_DIR / "CubeEvil4"
    os.execv(str(exe), [str(exe), *sys.argv[1:]])


if __name__ == "__main__":
    main()