#!/usr/bin/env python3
"""Reset shaders, apply the high-contrast BSDF patch, clear cache, rebuild, and run CubeEvil4."""

import os
import subprocess
import sys
from pathlib import Path

VK_SHADER = Path("port/android-decomp/app/src/main/cpp/gx_vk_shader.cpp")
GL_SHADER = Path("port/android-decomp/app/src/main/cpp/gx_gl_shader.cpp")
BUILD_DIR = Path("port/build/desktop-linux")


def replace_once(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"Expected 1 occurrence of [{label}], found {count}")
    return text.replace(old, new, 1)


def main() -> None:
    if not VK_SHADER.is_file() or not GL_SHADER.is_file():
        sys.exit("Error: Run this script from the CubeEvil4-Android repository root.")

    print("==> Resetting shader files to a clean state...")
    subprocess.run(["git", "checkout", "--", str(VK_SHADER), str(GL_SHADER)], check=True)

    print("==> Applying high-contrast BSDF patch...")

    # 1. Patch gx_vk_shader.cpp: assign Vulkan varying locations for vBsdfPos and vBsdfNrm
    vk_src = VK_SHADER.read_text(encoding="utf-8")
    vk_src = replace_once(
        vk_src,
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
        "VaryingLocation",
    )
    VK_SHADER.write_text(vk_src, encoding="utf-8")

    # 2. Patch gx_gl_shader.cpp
    gl_src = GL_SHADER.read_text(encoding="utf-8")

    # 2A. Add BsdfEnabled() inside the anonymous namespace right before GxVertexShader
    bsdf_helper = r'''// RE4_BSDF=0 disables the procedural microfacet BSDF pass (enabled by default).
bool BsdfEnabled(const ShaderKey &k) {
  static const bool enabled = [] {
    const char *v = std::getenv("RE4_BSDF");
    return !(v && *v == '0');
  }();
  // Apply to all 3D geometry with normals (characters + environments), never 2D HUD/menus.
  return enabled && !k.orthographic && Has(k, 1u);
}

} // namespace

std::string GxVertexShader(const ShaderKey &k) {'''

    gl_src = replace_once(
        gl_src,
        "} // namespace\n\nstd::string GxVertexShader(const ShaderKey &k) {",
        bsdf_helper,
        "BsdfEnabled helper",
    )

    # 2B. Declare vBsdfPos and vBsdfNrm in GxVertexShader
    gl_src = replace_once(
        gl_src,
        '  if (psx)\n'
        '    out += "out vec3 vPsxPos;\\nout vec3 vPsxClip;\\n";',
        '  if (psx)\n'
        '    out += "out vec3 vPsxPos;\\nout vec3 vPsxClip;\\n";\n'
        '  const bool bsdf = BsdfEnabled(k);\n'
        '  if (bsdf)\n'
        '    out += "out vec3 vBsdfPos;\\nout vec3 vBsdfNrm;\\n";',
        "GxVertexShader varying declarations",
    )

    # 2C. Assign vBsdfPos and vBsdfNrm in GxVertexShader
    gl_src = replace_once(
        gl_src,
        "  // lighting channels\n",
        '  if (bsdf)\n'
        '    out += "  vBsdfPos = pos;\\n  vBsdfNrm = nrm;\\n";\n'
        "  // lighting channels\n",
        "GxVertexShader varying assignments",
    )

    # 2D. Declare XFL block and BSDF varyings in GxFragmentShader
    gl_src = replace_once(
        gl_src,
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
        "GxFragmentShader header",
    )

    # 2E. Inject the cinematic BSDF + moonlight rim + filmic contrast pass right before fog
    bsdf_frag = r'''  // Cinematic Microfacet BSDF + Moonlight Rim + Filmic Contrast
  if (bsdf) {
    out += "  {\n"
           "    vec3 baseSrgb = clamp(vec3(prev.rgb) / 255.0, 0.0, 1.0);\n"
           "    vec3 linBase = pow(baseSrgb, vec3(2.2));\n"
           "    float luma = dot(linBase, vec3(0.2126, 0.7152, 0.0722));\n"
           "    float cavityMask = smoothstep(0.005, 0.06, luma);\n"
           "    vec3 N = dot(vBsdfNrm, vBsdfNrm) > 1e-6 ? normalize(vBsdfNrm) : vec3(0.0, 0.0, 1.0);\n"
           "    if (!gl_FrontFacing) N = -N;\n"
           "    vec3 V = dot(vBsdfPos, vBsdfPos) > 1e-6 ? normalize(-vBsdfPos) : vec3(0.0, 0.0, 1.0);\n"
           "    float NdotV = max(dot(N, V), 1e-4);\n"
           "    float roughness = clamp(0.48 - 0.30 * sqrt(luma), 0.14, 0.55);\n"
           "    float a = roughness * roughness;\n"
           "    float a2 = a * a;\n"
           "    float kG = ((roughness + 1.0) * (roughness + 1.0)) * 0.125;\n"
           "    vec3 F0 = mix(vec3(0.04), linBase, smoothstep(0.30, 0.80, luma) * 0.45);\n"
           "    vec3 specSum = vec3(0.0);\n"
           "    // Overhead moonlight key GGX lobe (gives baked-lit surfaces crisp microfacet sheen)\n"
           "    {\n"
           "      vec3 L = normalize(vec3(0.30, 0.85, 0.43));\n"
           "      float NdotL = max(dot(N, L), 0.0);\n"
           "      if (NdotL > 0.0) {\n"
           "        vec3 H = normalize(V + L);\n"
           "        float NdotH = max(dot(N, H), 0.0);\n"
           "        float VdotH = max(dot(V, H), 0.0);\n"
           "        float dDen = NdotH * NdotH * (a2 - 1.0) + 1.0;\n"
           "        float D = a2 / (3.14159265 * dDen * dDen + 1e-5);\n"
           "        float G = (NdotV / (NdotV * (1.0 - kG) + kG)) * (NdotL / (NdotL * (1.0 - kG) + kG));\n"
           "        vec3 F = F0 + (1.0 - F0) * pow(1.0 - VdotH, 5.0);\n"
           "        specSum += ((D * G * F) / (4.0 * NdotV * NdotL + 1e-4)) * vec3(0.65, 0.78, 1.0) * NdotL * 0.45;\n"
           "      }\n"
           "    }\n";
    const std::uint32_t c0 = k.numChans > 0 ? k.chan[0] : 0u;
    const bool lit = (c0 & 2u) != 0;
    const unsigned mask = lit ? (((c0 >> 2) & 0xFu) | (((c0 >> 11) & 0xFu) << 4)) : 0u;
    const unsigned attn = (c0 >> 9) & 3u;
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
             "        vec3 brdfSpec = (D * G * F) / (4.0 * NdotV * NdotL + 1e-4);\n"
             "        specSum += brdfSpec * lcol * NdotL * att * 0.85;\n"
             "      }\n"
             "    }\n";
    }
    out += "    // Cinematic cool-silver moonlight rim on 3D silhouettes (clearly visible, keeps blacks deep)\n"
           "    float rim = pow(1.0 - NdotV, 3.0) * smoothstep(-0.35, 0.75, N.y);\n"
           "    vec3 rimLight = vec3(0.32, 0.52, 0.88) * rim * (0.18 + 0.55 * cavityMask);\n"
           "    vec3 added = specSum * cavityMask + rimLight;\n"
           "    added = added / (vec3(1.0) + added);\n"
           "    // Subtle warm/cool split-tone + rich contrast on base color\n"
           "    vec3 graded = pow(linBase, vec3(1.08)) * mix(vec3(0.92, 0.96, 1.06), vec3(1.06, 1.01, 0.94), smoothstep(0.05, 0.45, luma));\n"
           "    vec3 linOut = graded + added;\n"
           "    prev.rgb = ivec3(round(clamp(pow(max(linOut, vec3(0.0)), vec3(1.0 / 2.2)), 0.0, 1.0) * 255.0));\n"
           "  }\n";
  }
  // fog
  {'''

    gl_src = replace_once(gl_src, "  // fog\n  {", bsdf_frag, "GxFragmentShader fog anchor")
    GL_SHADER.write_text(gl_src, encoding="utf-8")
    print("Patched gx_vk_shader.cpp and gx_gl_shader.cpp successfully.")

    print("==> Clearing Vulkan shader/pipeline caches...")
    data_dir = BUILD_DIR / "data"
    removed = 0
    if data_dir.is_dir():
        for cache_file in data_dir.rglob("*"):
            name = cache_file.name.lower()
            if cache_file.is_file() and any(tok in name for tok in ("cache", "spirv", "pipeline", ".spv")):
                cache_file.unlink()
                print(f"    removed {cache_file}")
                removed += 1
    print(f"    cleared {removed} cache file(s).")

    print("==> Rebuilding CubeEvil4...")
    subprocess.run(["ninja", "-C", str(BUILD_DIR)], check=True)

    print("==> Launching CubeEvil4...")
    exe = BUILD_DIR / "CubeEvil4"
    os.execv(str(exe), [str(exe), *sys.argv[1:]])


if __name__ == "__main__":
    main()