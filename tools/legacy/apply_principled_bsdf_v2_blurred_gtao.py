#!/usr/bin/env python3
"""
Principled BSDF v2 + Two-Pass Blurred GTAO Upgrade for CubeEvil4 (Vulkan Linux desktop).

Fixes the three issues from the previous prototype:
  1. Removes the short-range camera-attached spotlight (no more "close to wall only" lighting).
  2. Evaluates a true smooth-normal Multi-Lobe Principled BSDF in the 3D fragment shader:
     - Pure smooth interpolated vertex normals on characters/props (eliminates low-poly faceting).
     - Energy-conserving Diffuse + Cook-Torrance GGX Specular (kD = (1 - F) * (1 - metallic)).
     - Procedural Atmospheric Environment IBL (sky dome + ground bounce + roughness-blurred reflection)
       so both characters and distant 3D environments react naturally to light at any distance.
     - Cloth/Leather grazing sheen (softens silhouettes on Leon's jacket and clothing).
     - Skin Subsurface Wrap Scattering (softens shadow terminators on faces instead of hard polygon edges).
  3. Replaces the weak 1-pass SSAO with a Two-Pass Bilaterally-Blurred GTAO (Ground-Truth Ambient Occlusion):
     - Pass 1: Wide-radius 16-tap horizon-based GTAO using Vulkan's resolved EFB depth buffer.
     - Pass 2: 9-tap depth-aware bilateral blur + Activision Multi-Bounce Colored AO composite
       (thick, smooth, noise-free contact shadows that preserve color saturation).
  4. Calibrated ACES Filmic tonemapping + optical bloom in swapPresent (with gentler sharpening).

Usage (from the CubeEvil4-Android repository root):
  python3 apply_bsdf_v2.py

Runtime comparison / tuning (no rebuild required):
  RE4_BSDF=0     Disable the Principled BSDF shader (vanilla 3D shading)
  RE4_GTAO=0     Disable GTAO contact shadows (or set a float like RE4_GTAO=1.5)
  RE4_POST=0     Disable swapchain ACES Filmic + optical bloom post-processing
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
    """Inject the smooth-normal Multi-Lobe Principled BSDF + Procedural IBL into GxVertex/FragmentShader."""
    src = GL_SHADER.read_text(encoding="utf-8")

    helper = r'''// RE4_BSDF=0 disables the Principled BSDF pass (enabled by default).
bool BsdfEnabled(const ShaderKey &k) {
  static const bool enabled = [] {
    const char *v = std::getenv("RE4_BSDF");
    return !(v && *v == '0');
  }();
  // Apply to all 3D geometry with vertex normals; skip 2D HUD, menus, and orthographic passes.
  return enabled && !k.orthographic && Has(k, 1u);
}

} // namespace

std::string GxVertexShader(const ShaderKey &k) {'''

    src = replace_once(
        src,
        "} // namespace\n\nstd::string GxVertexShader(const ShaderKey &k) {",
        helper,
        "gx_gl_shader.cpp BsdfEnabled helper",
    )

    src = replace_once(
        src,
        '  if (psx)\n'
        '    out += "out vec3 vPsxPos;\\nout vec3 vPsxClip;\\n";',
        '  if (psx)\n'
        '    out += "out vec3 vPsxPos;\\nout vec3 vPsxClip;\\n";\n'
        '  const bool bsdf = BsdfEnabled(k);\n'
        '  if (bsdf)\n'
        '    out += "out vec3 vBsdfPos;\\nout vec3 vBsdfNrm;\\n";',
        "gx_gl_shader.cpp VS varying declarations",
    )

    src = replace_once(
        src,
        "  // lighting channels\n",
        '  if (bsdf)\n'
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
        '  const bool bsdf = BsdfEnabled(k);\n'
        '  if (psx || bsdf)\n'
        '    out += RE4_XFL_BLOCK;\n'
        '  if (psx)\n'
        '    out += "in vec3 vPsxPos;\\nin vec3 vPsxClip;\\n";\n'
        '  if (bsdf)\n'
        '    out += "in vec3 vBsdfPos;\\nin vec3 vBsdfNrm;\\n";',
        "gx_gl_shader.cpp FS header",
    )

    # Multi-lobe Principled BSDF (Smooth normals, Energy conservation, Procedural IBL, Sheen, Skin SSS Wrap)
    frag_block = r'''  // Principled BSDF v2: Smooth Normals + Energy-Conserving GGX + Procedural IBL + Sheen + Skin SSS Wrap
  if (bsdf) {
    const std::uint32_t c0 = k.numChans > 0 ? k.chan[0] : 0u;
    const bool lit = (c0 & 2u) != 0;
    const unsigned mask = lit ? (((c0 >> 2) & 0xFu) | (((c0 >> 11) & 0xFu) << 4)) : 0u;
    const unsigned attn = (c0 >> 9) & 3u;
    out += "  {\n"
           "    vec3 baseSrgb = clamp(vec3(prev.rgb) / 255.0, 0.0, 1.0);\n"
           "    vec3 linBase = pow(baseSrgb, vec3(2.2));\n"
           "    float luma = dot(linBase, vec3(0.2126, 0.7152, 0.0722));\n"
           "    float maxC = max(linBase.r, max(linBase.g, linBase.b));\n"
           "    float minC = min(linBase.r, min(linBase.g, linBase.b));\n"
           "    float sat = (maxC > 1e-4) ? ((maxC - minC) / maxC) : 0.0;\n"
           "    // Cavity mask prevents dark baked shadows/crevices from receiving fake specular\n"
           "    float cavity = smoothstep(0.008, 0.09, luma);\n"
           "    // Pure smooth interpolated vertex normal (avoids low-poly triangle faceting)\n"
           "    vec3 N = dot(vBsdfNrm, vBsdfNrm) > 1e-6 ? normalize(vBsdfNrm) : vec3(0.0, 0.0, 1.0);\n"
           "    if (!gl_FrontFacing) N = -N;\n"
           "    vec3 V = dot(vBsdfPos, vBsdfPos) > 1e-6 ? normalize(-vBsdfPos) : vec3(0.0, 0.0, 1.0);\n"
           "    float NdotV = max(dot(N, V), 1e-4);\n"
           "    // Heuristic material classification (until sidecar _nrm/_orm PBR maps are bound)\n"
           "    float skinWeight = smoothstep(0.04, 0.25, linBase.r - linBase.b) * smoothstep(0.01, 0.14, linBase.r - linBase.g) * smoothstep(0.04, 0.20, luma) * (1.0 - smoothstep(0.55, 0.85, sat));\n"
           "    float metallic = smoothstep(0.28, 0.75, luma) * (1.0 - smoothstep(0.10, 0.35, sat)) * 0.55;\n"
           "    float roughness = clamp(0.62 - 0.26 * sqrt(luma) + 0.16 * skinWeight - 0.14 * metallic, 0.22, 0.78);\n"
           "    float a = roughness * roughness;\n"
           "    float a2 = a * a;\n"
           "    float kG = ((roughness + 1.0) * (roughness + 1.0)) * 0.125;\n"
           "    vec3 F0 = mix(vec3(0.04), linBase, metallic);\n"
           "    // Energy-conserving Fresnel at view angle\n"
           "    vec3 Fv = F0 + (max(vec3(1.0 - roughness), F0) - F0) * pow(1.0 - NdotV, 5.0);\n"
           "    vec3 kD = (vec3(1.0) - Fv) * (1.0 - metallic);\n"
           "    // Procedural Atmospheric Environment IBL (overcast sky dome + damp earth bounce)\n"
           "    vec3 R = reflect(-V, N);\n"
           "    float skyUp = clamp(R.y * 0.5 + 0.5, 0.0, 1.0);\n"
           "    vec3 envGround = vec3(0.055, 0.052, 0.048);\n"
           "    vec3 envHorizon = vec3(0.18, 0.21, 0.24);\n"
           "    vec3 envZenith = vec3(0.24, 0.31, 0.42);\n"
           "    vec3 envSharp = mix(envGround, mix(envHorizon, envZenith, smoothstep(0.45, 1.0, skyUp)), smoothstep(0.0, 0.55, skyUp));\n"
           "    vec3 envBroad = mix(envGround, envZenith * 0.85, clamp(N.y * 0.5 + 0.5, 0.0, 1.0));\n"
           "    vec3 envSpec = mix(envSharp, envBroad, roughness * roughness) * Fv * (0.45 + 0.55 * (1.0 - roughness)) * cavity;\n"
           "    // Soft cloth/leather grazing sheen (rounds out silhouettes instead of exposing polygons)\n"
           "    float sheenAmt = (1.0 - metallic) * (1.0 - skinWeight * 0.7) * pow(1.0 - NdotV, 3.2) * smoothstep(-0.25, 0.75, N.y);\n"
           "    vec3 sheenTint = mix(vec3(0.75, 0.82, 0.92), baseSrgb * 0.5 + 0.5, 0.45);\n"
           "    vec3 sheen = sheenTint * sheenAmt * (0.045 + 0.14 * cavity);\n"
           "    vec3 specSum = vec3(0.0);\n"
           "    vec3 sssSum = vec3(0.0);\n";
    if (mask != 0) {
      // Dynamic GX lights (characters, enemies, interactive props) - pure smooth vertex normals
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
        out += "      float rawNdotL = dot(N, L);\n"
               "      float NdotL = max(rawNdotL, 0.0);\n"
               "      if (NdotL > 0.0 && att > 0.0) {\n"
               "        vec3 H = normalize(V + L);\n"
               "        float NdotH = max(dot(N, H), 0.0);\n"
               "        float VdotH = max(dot(V, H), 0.0);\n"
               "        float dDen = NdotH * NdotH * (a2 - 1.0) + 1.0;\n"
               "        float D = a2 / (3.14159265 * dDen * dDen + 1e-5);\n"
               "        float G = (NdotV / (NdotV * (1.0 - kG) + kG)) * (NdotL / (NdotL * (1.0 - kG) + kG));\n"
               "        vec3 F = F0 + (1.0 - F0) * pow(1.0 - VdotH, 5.0);\n"
               "        specSum += ((D * G * F) / (4.0 * NdotV * NdotL + 1e-4)) * lcol * NdotL * att * 0.55;\n"
               "      }\n"
               "      // Subsurface wrap scattering on skin tones (softens low-poly shadow terminators)\n"
               "      if (skinWeight > 0.02 && att > 0.0) {\n"
               "        float wrap = clamp((rawNdotL + 0.45) / 1.45, 0.0, 1.0);\n"
               "        float scatter = wrap * (1.0 - NdotL) * skinWeight;\n"
               "        sssSum += linBase * vec3(1.15, 0.48, 0.28) * lcol * scatter * att * 0.55;\n"
               "      }\n"
               "    }\n";
      }
    } else {
      // Baked-lit 3D environments (walls, roofs, stone, trees): subtle surface relief + global sky key
      out += "    vec3 dPdx = dFdx(vBsdfPos);\n"
             "    vec3 dPdy = dFdy(vBsdfPos);\n"
             "    float h = sqrt(max(luma, 0.0));\n"
             "    vec3 r1 = cross(dPdy, N);\n"
             "    vec3 r2 = cross(N, dPdx);\n"
             "    float det = dot(dPdx, r1);\n"
             "    if (abs(det) > 1e-6) {\n"
             "      vec3 surfGrad = sign(det) * (dFdx(h) * r1 + dFdy(h) * r2);\n"
             "      N = normalize(abs(det) * N - surfGrad * 0.16);\n"
             "    }\n"
             "    {\n"
             "      vec3 L = normalize(vec3(0.25, 0.86, 0.44));\n"
             "      float NdotL = max(dot(N, L), 0.0);\n"
             "      if (NdotL > 0.0) {\n"
             "        vec3 H = normalize(V + L);\n"
             "        float NdotH = max(dot(N, H), 0.0);\n"
             "        float VdotH = max(dot(V, H), 0.0);\n"
             "        float dDen = NdotH * NdotH * (a2 - 1.0) + 1.0;\n"
             "        float D = a2 / (3.14159265 * dDen * dDen + 1e-5);\n"
             "        float G = (NdotV / (NdotV * (1.0 - kG) + kG)) * (NdotL / (NdotL * (1.0 - kG) + kG));\n"
             "        vec3 F = F0 + (1.0 - F0) * pow(1.0 - VdotH, 5.0);\n"
             "        specSum += ((D * G * F) / (4.0 * NdotV * NdotL + 1e-4)) * vec3(0.85, 0.90, 1.0) * NdotL * 0.30;\n"
             "      }\n"
             "    }\n";
    }
    // Energy-conserving combine: attenuate diffuse slightly at grazing Fresnel angles and add physical lobes
    out += "    vec3 diffusePart = linBase * mix(vec3(1.0), kD, 0.55);\n"
           "    // Subtle atmospheric hemisphere bounce so shadowed sides have cool sky tint instead of flat mud\n"
           "    vec3 hemiLift = linBase * mix(vec3(0.94, 0.96, 1.04), vec3(1.04, 1.02, 0.98), clamp(N.y * 0.5 + 0.5, 0.0, 1.0));\n"
           "    vec3 baseCombined = mix(diffusePart, hemiLift, 0.35);\n"
           "    vec3 added = specSum * cavity + envSpec + sheen + sssSum;\n"
           "    added = added / (vec3(1.0) + added * 0.85);\n"
           "    vec3 linOut = baseCombined + added;\n"
           "    prev.rgb = ivec3(round(clamp(pow(max(linOut, vec3(0.0)), vec3(1.0 / 2.2)), 0.0, 1.0) * 255.0));\n"
           "  }\n";
  }
  // fog
  {'''

    src = replace_once(src, "  // fog\n  {", frag_block, "gx_gl_shader.cpp FS fog anchor")
    GL_SHADER.write_text(src, encoding="utf-8")


def patch_gx_core() -> None:
    """Hook GtaoPass() at the exact end of the 3D scene (before 2D HUD, bloom, and flares)."""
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
    """Add Two-Pass Bilaterally-Blurred GTAO and calibrated ACES Filmic present pass to gx_vk.cpp."""
    src = VK_RENDER.read_text(encoding="utf-8")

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
        + '// Calibrated ACES Filmic + Dual-Ring Optical Bloom + Subtle Vignette present shader.\n'
        + '[[maybe_unused]] const char kSwapPostFs[] = "#version 450\\n"\n'
        + '  "layout(push_constant) uniform P { vec4 rect; vec4 rot; vec2 rows; };\\n"\n'
        + '  "layout(set = 0, binding = 0) uniform sampler2D src;\\n"\n'
        + '  "layout(location = 0) in vec2 vUv;\\n"\n'
        + '  "layout(location = 0) out vec4 o;\\n"\n'
        + '  "vec3 ToLin(vec3 c) { return pow(max(c, vec3(0.0)), vec3(2.2)); }\\n"\n'
        + '  "vec3 BloomExtract(vec3 c) {\\n"\n'
        + '  "  float l = max(c.r, max(c.g, c.b));\\n"\n'
        + '  "  float soft = clamp((l - 0.45) / 0.35, 0.0, 1.0);\\n"\n'
        + '  "  return c * (soft * soft * smoothstep(0.35, 0.95, l));\\n"\n'
        + '  "}\\n"\n'
        + '  "vec3 AcesFilm(vec3 x) {\\n"\n'
        + '  "  const float a = 2.51, b = 0.03, c = 2.43, d = 0.59, e = 0.14;\\n"\n'
        + '  "  return clamp((x * (a * x + b)) / (x * (c * x + d) + e), 0.0, 1.0);\\n"\n'
        + '  "}\\n"\n'
        + '  "vec2 ClampUv(vec2 u) { return vec2(clamp(u.x, 0.001, 0.999), clamp(u.y, rows.x + 0.001, rows.x + rows.y - 0.001)); }\\n"\n'
        + '  "void main() {\\n"\n'
        + '  "  vec2 uv = vec2(vUv.x, rows.x + vUv.y * rows.y);\\n"\n'
        + '  "  vec2 tx = 1.0 / vec2(textureSize(src, 0));\\n"\n'
        + '  "  vec3 col = ToLin(texture(src, uv).rgb);\\n"\n'
        + '  "  vec3 bloom = vec3(0.0);\\n"\n'
        + '  "  const vec2 dirs[8] = vec2[8](\\n"\n'
        + '  "    vec2(1.0, 0.0), vec2(-1.0, 0.0), vec2(0.0, 1.0), vec2(0.0, -1.0),\\n"\n'
        + '  "    vec2(0.707, 0.707), vec2(-0.707, 0.707), vec2(0.707, -0.707), vec2(-0.707, -0.707));\\n"\n'
        + '  "  for (int i = 0; i < 8; ++i) {\\n"\n'
        + '  "    vec3 s1 = ToLin(texture(src, ClampUv(uv + dirs[i] * tx * 3.5)).rgb);\\n"\n'
        + '  "    vec3 s2 = ToLin(texture(src, ClampUv(uv + dirs[i] * tx * 9.5)).rgb);\\n"\n'
        + '  "    bloom += BloomExtract(s1) * 0.08 + BloomExtract(s2) * 0.05;\\n"\n'
        + '  "  }\\n"\n'
        + '  "  col += bloom * vec3(1.05, 0.98, 0.90) * 0.50;\\n"\n'
        + '  "  vec3 filmed = AcesFilm(col * 0.90) / 0.87;\\n"\n'
        + '  "  col = mix(col, filmed, 0.78);\\n"\n'
        + '  "  vec2 vc = vUv * 2.0 - 1.0;\\n"\n'
        + '  "  col *= clamp(1.0 - dot(vc, vc) * 0.13, 0.74, 1.0);\\n"\n'
        + '  "  o = vec4(pow(clamp(col, 0.0, 1.0), vec3(1.0 / 2.2)), 1.0);\\n"\n'
        + '  "}\\n";\n\n'
        + '// GTAO Pass 1 (compiled with kDofHead + kDofDistance): wide-radius 16-tap horizon occlusion.\n'
        + 'const char kGtaoRawFs[] =\n'
        + '  "uniform vec4 gtaoParams;\\n"\n'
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
        + '  "  float maxRadiusPx = 34.0 * resScale;\\n"\n'
        + '  "  float worldR = max(0.18 * d, 1e-3);\\n"\n'
        + '  "  float ign = fract(52.9829189 * fract(dot(px, vec2(0.06711056, 0.00583715))));\\n"\n'
        + '  "  float baseAng = ign * 3.14159265;\\n"\n'
        + '  "  float occ = 0.0;\\n"\n'
        + '  "  // 4 directions x 2 sides x 2 steps = 16 horizon taps\\n"\n'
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
        + '  "        float ndv = dot(N, v / vLen) - 0.08;\\n"\n'
        + '  "        float falloff = 1.0 - (vLen / worldR);\\n"\n'
        + '  "        maxH = max(maxH, max(0.0, ndv) * falloff);\\n"\n'
        + '  "      }\\n"\n'
        + '  "      occ += maxH;\\n"\n'
        + '  "    }\\n"\n'
        + '  "  }\\n"\n'
        + '  "  float ao = clamp(1.0 - (occ / 8.0) * 1.45 * gtaoParams.x, 0.12, 1.0);\\n"\n'
        + '  "  o = vec4(ao, ao, ao, 1.0);\\n"\n'
        + '  "}\\n";\n\n'
        + '// GTAO Pass 2: 9-tap depth-aware bilateral blur + Multi-Bounce Colored AO composite.\n'
        + 'const char kGtaoApplyFs[] =\n'
        + '  "uniform sampler2D frame;\\n"\n'
        + '  "uniform sampler2D aoTex;\\n"\n'
        + '  "uniform vec4 gtaoParams;\\n"\n'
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
        + '  "  if (d > 1.0e7 || d <= 0.0) { o = srcCol; return; }\\n"\n'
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
        + '  "      float w = exp(-depthDiff * 42.0) * ((x == 0 && y == 0) ? 1.5 : 1.0);\\n"\n'
        + '  "      aoSum += texture(aoTex, spx / size).r * w;\\n"\n'
        + '  "      wSum += w;\\n"\n'
        + '  "    }\\n"\n'
        + '  "  }\\n"\n'
        + '  "  float ao = aoSum / max(wSum, 1e-4);\\n"\n'
        + '  "  vec3 lin = pow(max(srcCol.rgb, vec3(0.0)), vec3(2.2));\\n"\n'
        + '  "  float luma = dot(lin, vec3(0.2126, 0.7152, 0.0722));\\n"\n'
        + '  "  // Preserve bright emissives (flames, torches, lamps) from dark AO halos\\n"\n'
        + '  "  ao = mix(ao, 1.0, smoothstep(0.55, 1.0, luma));\\n"\n'
        + '  "  vec3 coloredAo = MultiBounceAO(ao, clamp(lin, 0.0, 1.0));\\n"\n'
        + '  "  lin *= coloredAo;\\n"\n'
        + '  "  o = vec4(pow(clamp(lin, 0.0, 1.0), vec3(1.0 / 2.2)), srcCol.a);\\n"\n'
        + '  "}\\n";'
    )

    src = replace_once(src, old_swap_fs, new_shaders, "gx_vk.cpp kSwapFs + GTAO shaders")

    # Add GTAO resources to VkRenderer
    src = replace_once(
        src,
        "  Fixed focusFx, blurFx, halfFx, mixFx, dofBackFx;\n",
        "  Fixed focusFx, blurFx, halfFx, mixFx, dofBackFx;\n"
        "  Image gtaoRawImg, gtaoOutImg;\n"
        "  Fixed gtaoRawFx, gtaoApplyFx, gtaoBackFx;\n"
        "  bool gtaoFailed = false;\n",
        "gx_vk.cpp VkRenderer members",
    )

    # Add MakeGtao() and GtaoPass() right before Autofocus()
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
    static const float gtaoAmt = [] {
      const char *v = std::getenv("RE4_GTAO");
      if (!v) return 1.15f;
      return std::max(0.0f, std::strtof(v, nullptr));
    }();
    if (gtaoAmt <= 0.001f || gtaoFailed || !havePerspective)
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
    const float params[4] = {gtaoAmt, 0.0f, 0.0f, 0.0f};
    ResolveDepth();
    Begin();
    EndPass();
    VkCommandBuffer cb = F().draw;
    Transition(cb, efbDepth, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL);
    Transition(cb, efbColor, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL);
    std::vector<std::uint8_t> pc;
    // Pass 1: Compute raw horizon-based GTAO
    DofConstants(pc, gtaoRawFx, region, size, zmap);
    Put(pc, gtaoRawFx, "gtaoParams", params);
    DofPass(gtaoRawFx, gtaoRawImg, Lo(x0), Lo(y0), static_cast<int>(rw), static_cast<int>(rh),
            {{"depths", efbDepth.view, nearestClamp}}, pc);
    // Pass 2: Depth-aware bilateral blur + Multi-Bounce Colored AO composite
    DofConstants(pc, gtaoApplyFx, region, size, zmap);
    Put(pc, gtaoApplyFx, "gtaoParams", params);
    DofPass(gtaoApplyFx, gtaoOutImg, Lo(x0), Lo(y0), static_cast<int>(rw), static_cast<int>(rh),
            {{"frame", efbColor.view, linearClamp},
             {"aoTex", gtaoRawImg.view, linearClamp},
             {"depths", efbDepth.view, nearestClamp}},
            pc);
    // Write composited frame back into EFB color attachment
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

    # Select kSwapPostFs unless RE4_POST=0
    src = replace_once(
        src,
        '      if (!swapPass || !MakeFixed(swapPresent, kSwapVs, kSwapFs, swapPass, all, false, &error, true, &l)) {',
        '      const char *postEnv = std::getenv("RE4_POST");\n'
        '      const char *swapFs = (postEnv && *postEnv == \'0\') ? kSwapFs : kSwapPostFs;\n'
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

    print("==> Applying Principled BSDF v2 + Two-Pass Blurred GTAO patches...")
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