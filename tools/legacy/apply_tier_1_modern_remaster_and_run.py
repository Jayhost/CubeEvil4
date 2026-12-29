#!/usr/bin/env python3
"""
Tier 1 Modern Remaster patcher for CubeEvil4 (Vulkan Linux desktop).

Applies two coordinated upgrades:
  1. Per-pixel 3D surface shading (gx_gl_shader.cpp + gx_vk_shader.cpp):
     - Mikkelsen screen-space derivative bump mapping (gives stone, wood, leather,
       and skin real per-pixel micro-surface relief from the game's own textures).
     - Contrast-preserving Cook-Torrance GGX specular from active GX lights
       (plus a gentle overhead key lobe for baked-lit environment geometry).
  2. Vulkan post-processing in swapPresent (gx_vk.cpp):
     - Dual-ring optical Bloom for torches, fire, lamps, muzzle flashes, and glints.
     - Subtle local contrast (clarity) to crisp up 2005 textures without ringing.
     - Calibrated ACES Filmic tonemapping (deep blacks, smooth highlight roll-off).
     - Gentle horror-film optical vignette.

Usage (from the CubeEvil4-Android repository root):
  python3 apply_tier1.py

To compare side-by-side against vanilla rendering at any time:
  RE4_TIER1=0 ./port/build/desktop-linux/CubeEvil4
"""

import os
import subprocess
import sys
from pathlib import Path

VK_SHADER = Path("port/android-decomp/app/src/main/cpp/gx_vk_shader.cpp")
GL_SHADER = Path("port/android-decomp/app/src/main/cpp/gx_gl_shader.cpp")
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

    # 1. Helper to enable Tier 1 per-pixel shading (disabled when RE4_TIER1=0)
    helper = r'''// RE4_TIER1=0 disables the Tier 1 per-pixel micro-bump + GGX pass (enabled by default).
bool Tier1Enabled(const ShaderKey &k) {
  static const bool enabled = [] {
    const char *v = std::getenv("RE4_TIER1");
    return !(v && *v == '0');
  }();
  // Run on 3D geometry with vertex normals; skip 2D HUD, menus, and orthographic passes.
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

    # 2. Declare vBsdfPos and vBsdfNrm outputs in GxVertexShader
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

    # 3. Assign view-space position and normal in GxVertexShader
    src = replace_once(
        src,
        "  // lighting channels\n",
        '  if (tier1)\n'
        '    out += "  vBsdfPos = pos;\\n  vBsdfNrm = nrm;\\n";\n'
        "  // lighting channels\n",
        "gx_gl_shader.cpp VS varying assignments",
    )

    # 4. Declare XFL uniform block and varyings in GxFragmentShader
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

    # 5. Evaluate Mikkelsen screen-space bump + GGX specular right before fog
    frag_block = r'''  // Tier 1: Per-pixel procedural micro-bump (Mikkelsen derivative) + GGX specular
  if (tier1) {
    out += "  {\n"
           "    vec3 baseSrgb = clamp(vec3(prev.rgb) / 255.0, 0.0, 1.0);\n"
           "    vec3 linBase = pow(baseSrgb, vec3(2.2));\n"
           "    float luma = dot(linBase, vec3(0.2126, 0.7152, 0.0722));\n"
           "    float cavityMask = smoothstep(0.008, 0.07, luma);\n"
           "    vec3 N = dot(vBsdfNrm, vBsdfNrm) > 1e-6 ? normalize(vBsdfNrm) : vec3(0.0, 0.0, 1.0);\n"
           "    if (!gl_FrontFacing) N = -N;\n"
           "    // Screen-space derivative bump mapping from surface luminance (adds tactile relief)\n"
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
      // Dynamic GX lights (characters, enemies, props): true per-pixel GGX specular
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
      // Baked-lit environments: subtle overhead ambient specular so wet stone/wood catches light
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


def patch_vk_renderer() -> None:
    """Add dual-ring optical Bloom, Clarity, ACES Filmic tonemapping, and Vignette to swapPresent."""
    src = VK_RENDER.read_text(encoding="utf-8")

    # 1. Define kSwapTier1Fs right after kSwapFs
    old_swap_fs = (
        '[[maybe_unused]] const char kSwapFs[] = "#version 450\\n"\n'
        '                       "layout(push_constant) uniform P { vec4 rect; vec4 rot; vec2 rows; };\\n"\n'
        '                       "layout(set = 0, binding = 0) uniform sampler2D src;\\n"\n'
        '                       "layout(location = 0) in vec2 vUv;\\n"\n'
        '                       "layout(location = 0) out vec4 o;\\n"\n'
        '                       "void main() { o = vec4(texture(src, vec2(vUv.x, rows.x + vUv.y * rows.y)).rgb, 1.0); }\\n";'
    )

    new_swap_fs = (
        old_swap_fs
        + '\n\n'
        + '// Tier 1 Modern Remaster present shader: dual-ring optical Bloom + Clarity + ACES Filmic + Vignette.\n'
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
        + '  "  // 1. Subtle local contrast (clarity) using a 4-tap diamond\\n"\n'
        + '  "  vec3 blur1 = 0.25 * (\\n"\n'
        + '  "    ToLin(texture(src, ClampUv(uv + vec2( tx.x,  0.0))).rgb) +\\n"\n'
        + '  "    ToLin(texture(src, ClampUv(uv + vec2(-tx.x,  0.0))).rgb) +\\n"\n'
        + '  "    ToLin(texture(src, ClampUv(uv + vec2( 0.0,  tx.y))).rgb) +\\n"\n'
        + '  "    ToLin(texture(src, ClampUv(uv + vec2( 0.0, -tx.y))).rgb));\\n"\n'
        + '  "  vec3 detail = base - blur1;\\n"\n'
        + '  "  float baseLuma = dot(base, vec3(0.2126, 0.7152, 0.0722));\\n"\n'
        + '  "  vec3 col = max(base + detail * 0.28 * smoothstep(0.01, 0.12, baseLuma), vec3(0.0));\\n"\n'
        + '  "  // 2. Dual-ring optical Bloom (inner tight halo + outer soft glow)\\n"\n'
        + '  "  vec3 bloom = vec3(0.0);\\n"\n'
        + '  "  const vec2 dirs[8] = vec2[8](\\n"\n'
        + '  "    vec2(1.0, 0.0), vec2(-1.0, 0.0), vec2(0.0, 1.0), vec2(0.0, -1.0),\\n"\n'
        + '  "    vec2(0.707, 0.707), vec2(-0.707, 0.707), vec2(0.707, -0.707), vec2(-0.707, -0.707));\\n"\n'
        + '  "  for (int i = 0; i < 8; ++i) {\\n"\n'
        + '  "    vec3 s1 = ToLin(texture(src, ClampUv(uv + dirs[i] * tx * 3.5)).rgb);\\n"\n'
        + '  "    vec3 s2 = ToLin(texture(src, ClampUv(uv + dirs[i] * tx * 9.0)).rgb);\\n"\n'
        + '  "    bloom += BloomExtract(s1) * 0.085 + BloomExtract(s2) * 0.055;\\n"\n'
        + '  "  }\\n"\n'
        + '  "  col += bloom * vec3(1.05, 0.98, 0.90) * 0.55;\\n"\n'
        + '  "  // 3. Subtle atmospheric split-tone + calibrated ACES Filmic tonemapping\\n"\n'
        + '  "  col *= mix(vec3(0.95, 0.98, 1.05), vec3(1.04, 1.01, 0.96), smoothstep(0.04, 0.45, baseLuma));\\n"\n'
        + '  "  vec3 filmed = AcesFilm(col * 0.88) / 0.86;\\n"\n'
        + '  "  col = mix(col, filmed, 0.82);\\n"\n'
        + '  "  // 4. Gentle optical vignette\\n"\n'
        + '  "  vec2 vc = vUv * 2.0 - 1.0;\\n"\n'
        + '  "  float vig = 1.0 - dot(vc, vc) * 0.14;\\n"\n'
        + '  "  col *= clamp(vig, 0.72, 1.0);\\n"\n'
        + '  "  o = vec4(pow(clamp(col, 0.0, 1.0), vec3(1.0 / 2.2)), 1.0);\\n"\n'
        + '  "}\\n";'
    )

    src = replace_once(src, old_swap_fs, new_swap_fs, "gx_vk.cpp kSwapFs definition")

    # 2. Select kSwapTier1Fs unless RE4_TIER1=0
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
    for p in (VK_SHADER, GL_SHADER, VK_RENDER):
        if not p.is_file():
            sys.exit(f"Error: missing {p}. Run this script from the CubeEvil4-Android repository root.")

    print("==> Resetting shader and Vulkan renderer files to a clean state...")
    subprocess.run(["git", "checkout", "--", str(VK_SHADER), str(GL_SHADER), str(VK_RENDER)], check=True)

    print("==> Applying Tier 1 Modern Remaster patches...")
    patch_vk_shader()
    patch_gl_shader()
    patch_vk_renderer()
    print("    patched gx_vk_shader.cpp, gx_gl_shader.cpp, and gx_vk.cpp.")

    print("==> Clearing Vulkan SPIR-V / pipeline caches...")
    clear_caches()

    print("==> Rebuilding CubeEvil4...")
    subprocess.run(["ninja", "-C", str(BUILD_DIR)], check=True)

    print("==> Launching CubeEvil4 (set RE4_TIER1=0 to compare with vanilla)...")
    exe = BUILD_DIR / "CubeEvil4"
    os.execv(str(exe), [str(exe), *sys.argv[1:]])


if __name__ == "__main__":
    main()