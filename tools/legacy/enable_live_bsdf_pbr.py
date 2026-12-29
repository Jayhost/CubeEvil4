#!/usr/bin/env python3
"""
Live-Tunable Principled BSDF + Tangent-Space Normal/ORM Mapping patcher for CubeEvil4.

Includes:
  - Your tuned envSpec dielectric attenuation (mix(0.12, 1.0, metallic)) so matte
    surfaces stay crisp with zero grey haze while metals keep reflections.
  - Your base-tinted 4x subtler cloth/leather sheen.
  - Real Tangent-Space Normal Mapping (cotangent-frame TBN via dFdx/dFdy) + ORM
    (R=AO, G=Roughness, B=Metallic) sampling from s1/s2 when enabled in gx_sandbox
    (or future TexPack sidecar loading), with automatic fallback to Mikkelsen
    screen-space bump + heuristic PBR for standard GameCube draws.
  - Live Normals Debug View (visualizes perturbed view-space normals in RGB).

Usage (from the CubeEvil4-Android repository root):
  python3 enable_live_bsdf_pbr.py
"""
import re
import subprocess
import sys
from pathlib import Path

VK_SHADER = Path("port/android-decomp/app/src/main/cpp/gx_vk_shader.cpp")
GL_SHADER = Path("port/android-decomp/app/src/main/cpp/gx_gl_shader.cpp")
GX_CORE_H = Path("port/android-decomp/app/src/main/cpp/gx_core.h")
GX_CORE_CPP = Path("port/android-decomp/app/src/main/cpp/gx_core.cpp")
BUILD_DIR = Path("port/build/desktop-linux")


def replace_once(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"Expected 1 occurrence of [{label}], found {count}")
    return text.replace(old, new, 1)


def patch_vk_shader() -> None:
    """Register Vulkan varying locations for vBsdfPos and vBsdfNrm."""
    src = VK_SHADER.read_text(encoding="utf-8")
    if 'name == "vBsdfPos"' in src:
        return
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
    """Inject live-tunable Principled BSDF + Tangent-Space Normal/ORM + Mikkelsen fallback."""
    src = GL_SHADER.read_text(encoding="utf-8")

    helper = r'''// RE4_BSDF=0 disables the live Principled BSDF + normal/bump pass (enabled by default).
bool BsdfEnabled(const ShaderKey &k) {
  static const bool enabled = [] {
    const char *v = std::getenv("RE4_BSDF");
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

    # Encoding in unused std140 padding (coordSize[0].zw, coordSize[1].zw) so RE4's fog stays intact:
    #   x : bsdfStrength (if < 0.0 -> Normal Map Debug View)
    #   y : bumpStrength (if >= 16.0 -> useTexPbr=true with bumpStrength = y - 32.0)
    #   z : roughnessBias
    #   w : specScale
    frag_block = r'''  // Live-Tunable Principled BSDF + Tangent-Space Normal/ORM Mapping (with Mikkelsen fallback)
  if (bsdf) {
    const std::uint32_t c0 = k.numChans > 0 ? k.chan[0] : 0u;
    const bool lit = (c0 & 2u) != 0;
    const unsigned mask = lit ? (((c0 >> 2) & 0xFu) | (((c0 >> 11) & 0xFu) << 4)) : 0u;
    const unsigned attn = (c0 >> 9) & 3u;
    const bool hasPbrSamplers = ((k.texMaps & 7u) == 7u) && (k.numTexGens >= 1);
    out += "  {\n"
           "    vec4 bsdfCfg = vec4(coordSize[0].zw, coordSize[1].zw);\n"
           "    bool debugNormals = (bsdfCfg.x < -0.5);\n"
           "    float bsdfStr = debugNormals ? 1.0 : clamp(bsdfCfg.x, 0.0, 2.5);\n"
           "    bool useTexPbr = (bsdfCfg.y >= 16.0);\n"
           "    float bumpStr = clamp(useTexPbr ? (bsdfCfg.y - 32.0) : bsdfCfg.y, 0.0, 5.0);\n"
           "    float roughBias = clamp(bsdfCfg.z, -0.80, 0.60);\n"
           "    float specScale = clamp(bsdfCfg.w, 0.0, 3.0);\n"
           "    vec3 baseSrgb = clamp(vec3(prev.rgb) / 255.0, 0.0, 1.0);\n"
           "    vec3 linBase = pow(baseSrgb, vec3(2.2));\n"
           "    float luma = dot(linBase, vec3(0.2126, 0.7152, 0.0722));\n"
           "    float maxC = max(linBase.r, max(linBase.g, linBase.b));\n"
           "    float minC = min(linBase.r, min(linBase.g, linBase.b));\n"
           "    float sat = (maxC > 1e-4) ? ((maxC - minC) / maxC) : 0.0;\n"
           "    float cavity = smoothstep(0.008, 0.09, luma);\n"
           "    vec3 Ngeom = dot(vBsdfNrm, vBsdfNrm) > 1e-6 ? normalize(vBsdfNrm) : vec3(0.0, 0.0, 1.0);\n"
           "    if (!gl_FrontFacing) Ngeom = -Ngeom;\n"
           "    vec3 N = Ngeom;\n"
           "    float h = sqrt(max(luma, 0.0));\n"
           "    float skinWeight = smoothstep(0.04, 0.25, linBase.r - linBase.b) * smoothstep(0.01, 0.14, linBase.r - linBase.g) * smoothstep(0.04, 0.20, luma) * (1.0 - smoothstep(0.55, 0.85, sat));\n"
           "    float metallic = smoothstep(0.28, 0.75, luma) * (1.0 - smoothstep(0.10, 0.35, sat)) * 0.55;\n"
           "    float roughness = clamp(0.60 - 0.26 * h + 0.14 * skinWeight - 0.14 * metallic + roughBias, 0.05, 0.96);\n"
           "    float texAo = 1.0;\n";
    if (hasPbrSamplers) {
      out += "    if (useTexPbr) {\n"
             "      vec2 pbrUv = (abs(vTex0.z) > 1e-6) ? (vTex0.xy / vTex0.z) : vTex0.xy;\n"
             "      // Sample raw unlit Albedo (s0), tangent-space Normal Map (s1), and packed ORM (s2: R=AO, G=Rough, B=Metal)\n"
             "      baseSrgb = clamp(texture(s0, pbrUv).rgb, 0.0, 1.0);\n"
             "      linBase = pow(baseSrgb, vec3(2.2));\n"
             "      luma = dot(linBase, vec3(0.2126, 0.7152, 0.0722));\n"
             "      vec3 mapN = texture(s1, pbrUv).xyz * 2.0 - 1.0;\n"
             "      mapN.xy *= bumpStr;\n"
             "      mapN.z = max(mapN.z, 0.12);\n"
             "      mapN = normalize(mapN);\n"
             "      vec3 dp1 = dFdx(vBsdfPos);\n"
             "      vec3 dp2 = dFdy(vBsdfPos);\n"
             "      vec2 duv1 = dFdx(pbrUv);\n"
             "      vec2 duv2 = dFdy(pbrUv);\n"
             "      vec3 dp2perp = cross(dp2, Ngeom);\n"
             "      vec3 dp1perp = cross(Ngeom, dp1);\n"
             "      vec3 T = dp2perp * duv1.x + dp1perp * duv2.x;\n"
             "      vec3 B = dp2perp * duv1.y + dp1perp * duv2.y;\n"
             "      float maxTB = max(dot(T, T), dot(B, B));\n"
             "      if (maxTB > 1e-10) {\n"
             "        float invmax = inversesqrt(maxTB);\n"
             "        mat3 TBN = mat3(T * invmax, B * invmax, Ngeom);\n"
             "        N = normalize(TBN * mapN);\n"
             "      }\n"
             "      vec3 orm = texture(s2, pbrUv).rgb;\n"
             "      texAo = clamp(orm.r, 0.15, 1.0);\n"
             "      roughness = clamp(orm.g + roughBias, 0.04, 0.96);\n"
             "      metallic = clamp(orm.b, 0.0, 1.0);\n"
             "      skinWeight = 0.0;\n"
             "      cavity = texAo;\n"
             "    } else\n";
    }
    out += "    if (bumpStr > 0.001) {\n"
           "      // Fallback: Mikkelsen screen-space derivative bump mapping\n"
           "      vec3 dPdx = dFdx(vBsdfPos);\n"
           "      vec3 dPdy = dFdy(vBsdfPos);\n"
           "      vec3 r1 = cross(dPdy, Ngeom);\n"
           "      vec3 r2 = cross(Ngeom, dPdx);\n"
           "      float det = dot(dPdx, r1);\n"
           "      if (abs(det) > 1e-6) {\n"
           "        vec3 surfGrad = sign(det) * (dFdx(h) * r1 + dFdy(h) * r2);\n"
           "        N = normalize(abs(det) * Ngeom - surfGrad * (0.42 * bumpStr));\n"
           "      }\n"
           "    }\n"
           "    if (debugNormals) {\n"
           "      prev.rgb = ivec3(round(clamp(N * 0.5 + 0.5, 0.0, 1.0) * 255.0));\n"
           "    } else {\n"
           "      vec3 V = dot(vBsdfPos, vBsdfPos) > 1e-6 ? normalize(-vBsdfPos) : vec3(0.0, 0.0, 1.0);\n"
           "      float NdotV = max(dot(N, V), 1e-4);\n"
           "      float a = max(roughness * roughness, 0.0025);\n"
           "      float a2 = a * a;\n"
           "      float kG = ((roughness + 1.0) * (roughness + 1.0)) * 0.125;\n"
           "      vec3 F0 = mix(vec3(0.04), linBase, metallic);\n"
           "      vec3 Fv = F0 + (max(vec3(1.0 - roughness), F0) - F0) * pow(1.0 - NdotV, 5.0);\n"
           "      vec3 kD = (vec3(1.0) - Fv) * (1.0 - metallic);\n"
           "      // HDR Procedural Environment IBL (bright overhead skylight + softbox rim + dark ground bounce)\n"
           "      vec3 R = reflect(-V, N);\n"
           "      float skyUp = clamp(R.y * 0.5 + 0.5, 0.0, 1.0);\n"
           "      vec3 envGround = vec3(0.03, 0.028, 0.025);\n"
           "      vec3 envHorizon = vec3(0.22, 0.25, 0.30);\n"
           "      vec3 envZenith = vec3(0.45, 0.58, 0.78);\n"
           "      vec3 envBase = mix(envGround, mix(envHorizon, envZenith, smoothstep(0.45, 1.0, skyUp)), smoothstep(0.0, 0.55, skyUp));\n"
           "      float glossExp = mix(2.0, 42.0, pow(1.0 - roughness, 2.0));\n"
           "      float skyLobe = pow(max(dot(R, normalize(vec3(0.35, 0.85, 0.40))), 0.0), glossExp);\n"
           "      float rimLobe = pow(max(dot(R, normalize(vec3(-0.75, 0.35, 0.55))), 0.0), glossExp * 0.7);\n"
           "      vec3 envHdr = envBase + vec3(1.8, 1.65, 1.45) * skyLobe * (1.0 - roughness * 0.7) + vec3(0.75, 0.95, 1.35) * rimLobe * (1.0 - roughness * 0.6);\n"
           "      vec3 envBroad = mix(envGround, envZenith * 0.55, clamp(N.y * 0.5 + 0.5, 0.0, 1.0));\n"
           "      // Lagarde specular occlusion + dielectric attenuation (keeps matte interiors crisp, metals reflective)\n"
           "      float specOcc = clamp(pow(NdotV + cavity, exp2(-16.0 * roughness - 1.0)) - 1.0 + cavity, 0.0, 1.0);\n"
           "      float envSpecScale = mix(0.18 + 0.35 * (1.0 - roughness), 1.15, metallic);\n"
           "      vec3 envSpec = mix(envHdr, envBroad, roughness * roughness) * Fv * specOcc * envSpecScale * specScale;\n"
           "      // Tuned sheen: base-tinted and subtle\n"
           "      float sheenAmt = (1.0 - metallic) * (1.0 - skinWeight * 0.7) * pow(1.0 - NdotV, 3.2) * smoothstep(-0.25, 0.75, N.y);\n"
           "      vec3 sheen = baseSrgb * sheenAmt * (0.02 + 0.05 * cavity);\n"
           "      vec3 diffSum = vec3(0.0);\n"
           "      vec3 specSum = vec3(0.0);\n"
           "      vec3 sssSum = vec3(0.0);\n"
           "      float bumpDiffRatio = 1.0;\n"
           "      float bumpDiffWeight = 0.0;\n";
    if (mask != 0) {
      for (int i = 0; i < 8; i++) {
        if (!(mask & (1u << i)))
          continue;
        const int b = i * 5;
        Add(out,
            "      {\n"
            "        vec3 lcol = pow(clamp(lights[%d].rgb, vec3(0.0), vec3(1.0)), vec3(2.2));\n"
            "        vec3 lvec = lights[%d].xyz - vBsdfPos;\n"
            "        float dist2 = dot(lvec, lvec);\n"
            "        float dist = max(sqrt(dist2), 1e-4);\n"
            "        vec3 L = lvec / dist;\n",
            b, b + 3);
        if (attn == 3) {
          Add(out,
              "        float cosA = max(0.0, dot(L, lights[%d].xyz));\n"
              "        float denom = max(dot(lights[%d].xyz, vec3(1.0, dist, dist2)), 1e-4);\n"
              "        float att = clamp(max(0.0, lights[%d].x + lights[%d].y * cosA + lights[%d].z * cosA * cosA) / denom, 0.0, 2.0);\n",
              b + 4, b + 2, b + 1, b + 1, b + 1);
        } else {
          out += "        float att = 1.0;\n";
        }
        out += "        float rawNdotL = dot(N, L);\n"
               "        float NdotL = max(rawNdotL, 0.0);\n"
               "        float geomNdotL = max(dot(Ngeom, L), 0.0);\n"
               "        if (geomNdotL > 0.02 && att > 0.0) {\n"
               "          bumpDiffRatio += (NdotL / max(geomNdotL, 0.12)) * att;\n"
               "          bumpDiffWeight += att;\n"
               "        }\n"
               "        if (NdotL > 0.0 && att > 0.0) {\n"
               "          vec3 H = normalize(V + L);\n"
               "          float NdotH = max(dot(N, H), 0.0);\n"
               "          float VdotH = max(dot(V, H), 0.0);\n"
               "          float dDen = NdotH * NdotH * (a2 - 1.0) + 1.0;\n"
               "          float D = a2 / (3.14159265 * dDen * dDen + 1e-5);\n"
               "          float G = (NdotV / (NdotV * (1.0 - kG) + kG)) * (NdotL / (NdotL * (1.0 - kG) + kG));\n"
               "          vec3 F = F0 + (1.0 - F0) * pow(1.0 - VdotH, 5.0);\n"
               "          vec3 kD_L = (vec3(1.0) - F) * (1.0 - metallic);\n"
               "          // Physically matched energy: radiance = lcol * PI so diffuse = kD*albedo*lcol and GGX = D*G*F/(4*NV*NL) * PI\n"
               "          diffSum += (kD_L * linBase) * lcol * NdotL * att;\n"
               "          specSum += ((D * G * F) / (4.0 * NdotV * NdotL + 1e-4)) * (lcol * 3.14159265) * NdotL * att * specScale;\n"
               "        }\n"
               "        if (skinWeight > 0.02 && att > 0.0) {\n"
               "          float wrap = clamp((rawNdotL + 0.45) / 1.45, 0.0, 1.0);\n"
               "          float scatter = wrap * (1.0 - NdotL) * skinWeight;\n"
               "          sssSum += linBase * vec3(1.15, 0.48, 0.28) * lcol * scatter * att * 0.55;\n"
               "        }\n"
               "      }\n";
      }
    } else {
      out += "      {\n"
             "        vec3 L = normalize(vec3(0.25, 0.86, 0.44));\n"
             "        float NdotL = max(dot(N, L), 0.0);\n"
             "        float geomNdotL = max(dot(Ngeom, L), 0.0);\n"
             "        if (geomNdotL > 0.02) {\n"
             "          bumpDiffRatio += (NdotL / max(geomNdotL, 0.15));\n"
             "          bumpDiffWeight += 1.0;\n"
             "        }\n"
             "        if (NdotL > 0.0) {\n"
             "          vec3 H = normalize(V + L);\n"
             "          float NdotH = max(dot(N, H), 0.0);\n"
             "          float VdotH = max(dot(V, H), 0.0);\n"
             "          float dDen = NdotH * NdotH * (a2 - 1.0) + 1.0;\n"
             "          float D = a2 / (3.14159265 * dDen * dDen + 1e-5);\n"
             "          float G = (NdotV / (NdotV * (1.0 - kG) + kG)) * (NdotL / (NdotL * (1.0 - kG) + kG));\n"
             "          vec3 F = F0 + (1.0 - F0) * pow(1.0 - VdotH, 5.0);\n"
             "          specSum += ((D * G * F) / (4.0 * NdotV * NdotL + 1e-4)) * vec3(0.85, 0.90, 1.0) * 3.14159265 * NdotL * 0.35 * specScale;\n"
             "        }\n"
             "      }\n";
    }
    out += "      float bumpShade = (bumpDiffWeight > 0.001) ? clamp((bumpDiffRatio - 1.0) / bumpDiffWeight, 0.25, 1.85) : 1.0;\n";
    if (hasPbrSamplers) {
      out += "      vec3 linOut;\n"
             "      if (useTexPbr) {\n"
             "        vec3 ambCol = pow(clamp(matAmb[0].rgb, vec3(0.0), vec3(1.0)), vec3(2.2));\n"
             "        vec3 hemiAmb = mix(ambCol * 0.65, ambCol * 1.25 + vec3(0.015, 0.02, 0.03), clamp(N.y * 0.5 + 0.5, 0.0, 1.0));\n"
             "        vec3 pbrDiff = (hemiAmb * linBase * (1.0 - metallic) + diffSum) * texAo;\n"
             "        vec3 pbrSpec = (specSum + envSpec + sheen) * bsdfStr;\n"
             "        vec3 hdr = pbrDiff + pbrSpec;\n"
             "        // Soft filmic shoulder so bright metallic/wet GGX peaks roll off smoothly instead of clipping\n"
             "        linOut = (hdr * (2.51 * hdr + 0.03)) / (hdr * (2.43 * hdr + 0.59) + 0.14);\n"
             "        linOut = mix(hdr, linOut, 0.65);\n"
             "      } else {\n"
             "        vec3 shadedBase = linBase * mix(1.0, bumpShade, clamp(bumpStr * 0.55, 0.0, 0.85));\n"
             "        vec3 diffusePart = shadedBase * mix(vec3(1.0), kD, 0.55) * mix(1.0, texAo, 0.65);\n"
             "        vec3 hemiLift = shadedBase * mix(vec3(0.94, 0.96, 1.04), vec3(1.04, 1.02, 0.98), clamp(N.y * 0.5 + 0.5, 0.0, 1.0)) * mix(1.0, texAo, 0.5);\n"
             "        vec3 baseCombined = mix(diffusePart, hemiLift, 0.35);\n"
             "        vec3 added = (specSum * 0.55 * cavity + envSpec + sheen + sssSum) * bsdfStr;\n"
             "        vec3 hdr = baseCombined + added;\n"
             "        linOut = hdr / (vec3(1.0) + max(hdr - vec3(0.65), vec3(0.0)) * 0.85);\n"
             "      }\n";
    } else {
      out += "      vec3 shadedBase = linBase * mix(1.0, bumpShade, clamp(bumpStr * 0.55, 0.0, 0.85));\n"
             "      vec3 diffusePart = shadedBase * mix(vec3(1.0), kD, 0.55) * mix(1.0, texAo, 0.65);\n"
             "      vec3 hemiLift = shadedBase * mix(vec3(0.94, 0.96, 1.04), vec3(1.04, 1.02, 0.98), clamp(N.y * 0.5 + 0.5, 0.0, 1.0)) * mix(1.0, texAo, 0.5);\n"
             "      vec3 baseCombined = mix(diffusePart, hemiLift, 0.35);\n"
             "      vec3 added = (specSum * 0.55 * cavity + envSpec + sheen + sssSum) * bsdfStr;\n"
             "      vec3 hdr = baseCombined + added;\n"
             "      vec3 linOut = hdr / (vec3(1.0) + max(hdr - vec3(0.65), vec3(0.0)) * 0.85);\n";
    }
    out += "      prev.rgb = ivec3(round(clamp(pow(max(linOut, vec3(0.0)), vec3(1.0 / 2.2)), 0.0, 1.0) * 255.0));\n"
           "    }\n"
           "  }\n";
  }
  // fog
  {'''

    src = replace_once(src, "  // fog\n  {", frag_block, "gx_gl_shader.cpp FS fog anchor")
    GL_SHADER.write_text(src, encoding="utf-8")


def patch_gx_core() -> None:
    """Export BsdfLiveConfig (with useTexPbr + debugNormals) and upload via unused coordSize padding."""
    bsdf_struct = (
        "struct BsdfLiveConfig {\n"
        "  float strength = 1.0f;\n"
        "  float bumpStrength = 1.0f;\n"
        "  float roughnessBias = 0.0f;\n"
        "  float specScale = 1.0f;\n"
        "  int useTexPbr = 0;\n"
        "  int debugNormals = 0;\n"
        "};\n"
        "BsdfLiveConfig &GetBsdfLiveConfig();\n"
    )
    hdr = GX_CORE_H.read_text(encoding="utf-8")
    if "struct BsdfLiveConfig" in hdr:
        hdr = re.sub(
            r"struct BsdfLiveConfig \{.*?\};\s*BsdfLiveConfig &GetBsdfLiveConfig\(\);\n",
            bsdf_struct,
            hdr,
            count=1,
            flags=re.S,
        )
    else:
        hdr = replace_once(
            hdr,
            "namespace re4gx {\n",
            "namespace re4gx {\n\n" + bsdf_struct,
            "gx_core.h BsdfLiveConfig",
        )
    GX_CORE_H.write_text(hdr, encoding="utf-8")

    cpp = GX_CORE_CPP.read_text(encoding="utf-8")
    if "GetBsdfLiveConfig()" not in cpp:
        cpp = replace_once(
            cpp,
            "namespace re4gx {\n",
            "namespace re4gx {\n\n"
            "BsdfLiveConfig &GetBsdfLiveConfig() {\n"
            "  static BsdfLiveConfig cfg = [] {\n"
            "    BsdfLiveConfig c;\n"
            "    if (const char *v = std::getenv(\"RE4_BSDF\"))\n"
            "      c.strength = (*v == '0') ? 0.0f : std::max(0.0f, std::strtof(v, nullptr));\n"
            "    return c;\n"
            "  }();\n"
            "  return cfg;\n"
            "}\n",
            "gx_core.cpp GetBsdfLiveConfig",
        )

    # Replace the entire PixelBlock upload block (handles clean or previously patched gx_core.cpp)
    px_pattern = (
        r"  UploadXf\(merge != nullptr\);\n"
        r"  if \(pxDirty \|\| !pxValid\) \{.*?pxValid = true;\n    \}\n  \}\n"
    )
    px_replacement = (
        "  UploadXf(merge != nullptr);\n"
        "  if (pxDirty || !pxValid) {\n"
        "    FillPixel(k);\n"
        "    pxDirty = false;\n"
        "  }\n"
        "  {\n"
        "    const BsdfLiveConfig &bc = GetBsdfLiveConfig();\n"
        "    px.coordSize[0][2] = bc.debugNormals ? -1.0f : bc.strength;\n"
        "    px.coordSize[0][3] = bc.useTexPbr ? (32.0f + bc.bumpStrength) : bc.bumpStrength;\n"
        "    px.coordSize[1][2] = bc.roughnessBias;\n"
        "    px.coordSize[1][3] = bc.specScale;\n"
        "    if (!pxValid || std::memcmp(&px, &pxSent, sizeof(px)) != 0) {\n"
        "      UploadUniform(kPixelBinding, &px, 0, sizeof(PixelBlock), sizeof(PixelBlock));\n"
        "      mergePixel = true;\n"
        "      pxSent = px;\n"
        "      pxValid = true;\n"
        "    }\n"
        "  }\n"
    )
    cpp, n_sub = re.subn(px_pattern, px_replacement, cpp, count=1, flags=re.S)
    if n_sub != 1:
        raise RuntimeError(f"Expected 1 occurrence of [gx_core.cpp PixelBlock upload], found {n_sub}")
    GX_CORE_CPP.write_text(cpp, encoding="utf-8")


def main() -> None:
    for p in (VK_SHADER, GL_SHADER, GX_CORE_H, GX_CORE_CPP):
        if not p.is_file():
            sys.exit(f"Error: missing {p}. Run this script from the CubeEvil4-Android repository root.")

    print("==> Resetting gx_vk_shader.cpp and gx_gl_shader.cpp before applying BSDF + Normal/ORM patch...")
    subprocess.run(["git", "checkout", "--", str(VK_SHADER), str(GL_SHADER)], check=True)

    print("==> Patching gx_vk_shader.cpp, gx_gl_shader.cpp, gx_core.h, gx_core.cpp...")
    patch_vk_shader()
    patch_gl_shader()
    patch_gx_core()

    print("==> Rebuilding gx_sandbox and CubeEvil4...")
    subprocess.run(["ninja", "-C", str(BUILD_DIR), "gx_sandbox", "CubeEvil4"], check=True)
    print("==> Done!")


if __name__ == "__main__":
    main()