#!/usr/bin/env python3
"""
Standalone PBR Reflection Quality Upgrader for CubeEvil4 (Vulkan + GLSL).

Directly upgrades port/android-decomp/app/src/main/cpp/gx_vk.cpp and gx_gl_shader.cpp
in-place to eliminate pixelated/blocky reflections across four layers:
  1. Trilinear + Full Mip-Chain Samplers on s8 (_nrm) and s9 (_orm):
     Prevents GameCube GX_NEAR (point-filtered) or maxLod=0 draws from turning
     normal and ORM maps into blocky squares on reflective surfaces.
  2. Linear RGBA16F 1024x512 9-Mip Environment Map (s10):
     4x the texel density of 512x256 with true hardware linear HDR filtering
     (zero 8-bit quantization banding or gamma-space filter halos), plus automatic
     RGBA8 fallback if a GPU does not advertise linear RGBA16F sampling.
  3. Multi-Threaded Spherical GGX Filtered Importance Sampling (Karis / Colbert):
     Replaces the 2D UV box blur with 3D spherical GGX convolution across all 9
     roughness mips (~25-45 ms at startup), fixing polar pinching and blocky
     mid-roughness highlights.
  4. Valve / Filament Geometric + Normal-Map Specular Anti-Aliasing:
     Feeds screen-space normal variance (dFdx(N)/dFdy(N)) into roughness^2 to
     smooth 2x2 quad grain and sharp low-poly silhouette specular aliasing.

Usage (from the CubeEvil4-Android repository root):
  python3 tools/upgrade_pbr_reflections.py
"""

import argparse
from pathlib import Path
import re
import subprocess
import sys

VK_RENDER = Path("port/android-decomp/app/src/main/cpp/gx_vk.cpp")
GL_SHADER = Path("port/android-decomp/app/src/main/cpp/gx_gl_shader.cpp")
BUILD_DIR = Path("port/build/desktop-linux")

# ---------------------------------------------------------------------------
# New BuildPbrEnvMap() + LoadRadianceHdr() + FloatToHalf() for gx_vk.cpp
# ---------------------------------------------------------------------------
NEW_ENV_HELPER = r'''  // Decodes a standard Radiance RGBE (.hdr) equirectangular environment map (e.g. Poly Haven 1K/2K .hdr).
  static bool LoadRadianceHdr(const char *path, std::vector<float> &outRgb, int &outW, int &outH) {
    if (!path || !*path)
      return false;
    std::FILE *fp = std::fopen(path, "rb");
    if (!fp)
      return false;
    char line[512];
    if (!std::fgets(line, sizeof(line), fp) ||
        (std::strncmp(line, "#?RADIANCE", 10) != 0 && std::strncmp(line, "#?RGBE", 6) != 0)) {
      std::fclose(fp);
      return false;
    }
    while (std::fgets(line, sizeof(line), fp)) {
      if (line[0] == '\n' || (line[0] == '\r' && line[1] == '\n'))
        break;
    }
    if (!std::fgets(line, sizeof(line), fp)) {
      std::fclose(fp);
      return false;
    }
    int w = 0, h = 0;
    bool flipY = false;
    if (std::sscanf(line, "-Y %d +X %d", &h, &w) == 2) {
      flipY = false;
    } else if (std::sscanf(line, "+Y %d +X %d", &h, &w) == 2) {
      flipY = true;
    } else {
      std::fclose(fp);
      return false;
    }
    if (w <= 0 || h <= 0 || w > 16384 || h > 8192) {
      std::fclose(fp);
      return false;
    }
    outRgb.assign(static_cast<std::size_t>(w) * h * 3u, 0.0f);
    std::vector<std::uint8_t> scan(static_cast<std::size_t>(w) * 4u, 0);
    for (int y = 0; y < h; ++y) {
      std::uint8_t hdr4[4];
      if (std::fread(hdr4, 1, 4, fp) != 4) {
        std::fclose(fp);
        return false;
      }
      const int dstY = flipY ? (h - 1 - y) : y;
      const bool newRle = (w >= 8 && w <= 0x7FFF && hdr4[0] == 2 && hdr4[1] == 2 &&
                           ((static_cast<int>(hdr4[2]) << 8) | hdr4[3]) == w);
      if (newRle) {
        for (int c = 0; c < 4; ++c) {
          int x = 0;
          while (x < w) {
            const int cnt = std::fgetc(fp);
            if (cnt == EOF) {
              std::fclose(fp);
              return false;
            }
            if (cnt > 128) {
              const int run = cnt - 128;
              const int val = std::fgetc(fp);
              if (val == EOF || x + run > w) {
                std::fclose(fp);
                return false;
              }
              for (int k = 0; k < run; ++k)
                scan[static_cast<std::size_t>(x + k) * 4u + c] = static_cast<std::uint8_t>(val);
              x += run;
            } else {
              if (cnt == 0 || x + cnt > w) {
                std::fclose(fp);
                return false;
              }
              for (int k = 0; k < cnt; ++k) {
                const int val = std::fgetc(fp);
                if (val == EOF) {
                  std::fclose(fp);
                  return false;
                }
                scan[static_cast<std::size_t>(x + k) * 4u + c] = static_cast<std::uint8_t>(val);
              }
              x += cnt;
            }
          }
        }
      } else {
        scan[0] = hdr4[0]; scan[1] = hdr4[1]; scan[2] = hdr4[2]; scan[3] = hdr4[3];
        if (w > 1 && std::fread(scan.data() + 4, 4, static_cast<std::size_t>(w - 1), fp) !=
                         static_cast<std::size_t>(w - 1)) {
          std::fclose(fp);
          return false;
        }
      }
      for (int x = 0; x < w; ++x) {
        const std::uint8_t r8 = scan[static_cast<std::size_t>(x) * 4u + 0];
        const std::uint8_t g8 = scan[static_cast<std::size_t>(x) * 4u + 1];
        const std::uint8_t b8 = scan[static_cast<std::size_t>(x) * 4u + 2];
        const std::uint8_t e8 = scan[static_cast<std::size_t>(x) * 4u + 3];
        const std::size_t dstIdx = (static_cast<std::size_t>(dstY) * w + x) * 3u;
        if (e8 == 0) {
          outRgb[dstIdx + 0] = outRgb[dstIdx + 1] = outRgb[dstIdx + 2] = 0.0f;
        } else {
          const float f = std::pow(2.0f, static_cast<float>(static_cast<int>(e8) - 136));
          outRgb[dstIdx + 0] = (static_cast<float>(r8) + 0.5f) * f;
          outRgb[dstIdx + 1] = (static_cast<float>(g8) + 0.5f) * f;
          outRgb[dstIdx + 2] = (static_cast<float>(b8) + 0.5f) * f;
        }
      }
    }
    std::fclose(fp);
    outW = w;
    outH = h;
    return true;
  }

  // Non-negative IEEE-754 float32 -> float16 converter for linear RGBA16F HDRI upload.
  static std::uint16_t FloatToHalf(float f) {
    if (!(f > 0.0f))
      return 0u;
    if (f > 65504.0f)
      f = 65504.0f;
    std::uint32_t x = 0;
    std::memcpy(&x, &f, sizeof(x));
    const std::uint32_t exp = (x >> 23) & 0xFFu;
    const std::uint32_t mant = x & 0x7FFFFFu;
    if (exp < 113u) {
      if (exp < 103u)
        return 0u;
      return static_cast<std::uint16_t>((0x800000u | mant) >> (126u - exp));
    }
    const std::uint32_t he = exp - 112u;
    if (he >= 31u)
      return 0x7BFFu;
    const std::uint32_t res = (he << 10) + ((mant + 0x1000u) >> 13);
    return static_cast<std::uint16_t>(res >= 0x7C00u ? 0x7BFFu : res);
  }

  // Loads a Radiance .hdr (if found) or synthesizes a 1024x512 9-mip linear RGBA16F HDRI reflection map (s10)
  // prefiltered on the 3D sphere via Karis/Colbert GGX Filtered Importance Sampling (falls back to RGBA8 if needed).
  void BuildPbrEnvMap() {
    constexpr int kW = 1024, kH = 512, kLevels = 9;
    constexpr float kPi = 3.14159265358979323846f;
    std::vector<std::vector<float>> srcMips(kLevels);
    std::vector<int> mipW(kLevels), mipH(kLevels);
    for (int m = 0; m < kLevels; ++m) {
      mipW[m] = std::max(1, kW >> m);
      mipH[m] = std::max(1, kH >> m);
    }
    srcMips[0].assign(static_cast<std::size_t>(kW) * kH * 3u, 0.0f);

    bool loadedFromDisk = false;
    const char *envPath = std::getenv("RE4_ENV_HDR");
    const char *candidates[] = {
        envPath ? envPath : "",
        "data/textures/env.hdr",
        "port/build/desktop-linux/data/textures/env.hdr",
        "env.hdr",
    };
    for (const char *cand : candidates) {
      if (!cand || !*cand)
        continue;
      std::vector<float> srcRgb;
      int sw = 0, sh = 0;
      if (LoadRadianceHdr(cand, srcRgb, sw, sh)) {
        double lumaSum = 0.0;
        double weightSum = 0.0;
        const int rx = std::max(1, (sw + kW - 1) / kW);
        const int ry = std::max(1, (sh + kH - 1) / kH);
        for (int y = 0; y < kH; ++y) {
          const float sinT =
              std::max(0.01f, std::sin(((static_cast<float>(y) + 0.5f) / static_cast<float>(kH)) * kPi));
          for (int x = 0; x < kW; ++x) {
            float rgb[3] = {0.0f, 0.0f, 0.0f};
            if (rx > 1 || ry > 1) {
              const float fx0 = (static_cast<float>(x) / static_cast<float>(kW)) * static_cast<float>(sw);
              const float fx1 = (static_cast<float>(x + 1) / static_cast<float>(kW)) * static_cast<float>(sw);
              const float fy0 = (static_cast<float>(y) / static_cast<float>(kH)) * static_cast<float>(sh);
              const float fy1 = (static_cast<float>(y + 1) / static_cast<float>(kH)) * static_cast<float>(sh);
              const int ix0 = std::clamp(static_cast<int>(std::floor(fx0)), 0, sw - 1);
              const int ix1 = std::clamp(static_cast<int>(std::ceil(fx1)), ix0 + 1, sw);
              const int iy0 = std::clamp(static_cast<int>(std::floor(fy0)), 0, sh - 1);
              const int iy1 = std::clamp(static_cast<int>(std::ceil(fy1)), iy0 + 1, sh);
              const float invCnt = 1.0f / static_cast<float>((ix1 - ix0) * (iy1 - iy0));
              for (int sy = iy0; sy < iy1; ++sy) {
                for (int sx = ix0; sx < ix1; ++sx) {
                  const std::size_t si = (static_cast<std::size_t>(sy) * sw + sx) * 3u;
                  rgb[0] += std::max(0.0f, srcRgb[si + 0]);
                  rgb[1] += std::max(0.0f, srcRgb[si + 1]);
                  rgb[2] += std::max(0.0f, srcRgb[si + 2]);
                }
              }
              rgb[0] *= invCnt; rgb[1] *= invCnt; rgb[2] *= invCnt;
            } else {
              const float fy = ((static_cast<float>(y) + 0.5f) / static_cast<float>(kH)) * static_cast<float>(sh) - 0.5f;
              const int y0 = std::clamp(static_cast<int>(std::floor(fy)), 0, sh - 1);
              const int y1 = std::clamp(y0 + 1, 0, sh - 1);
              const float ty = std::clamp(fy - static_cast<float>(y0), 0.0f, 1.0f);
              const float fx = ((static_cast<float>(x) + 0.5f) / static_cast<float>(kW)) * static_cast<float>(sw) - 0.5f;
              const int x0 = ((static_cast<int>(std::floor(fx)) % sw) + sw) % sw;
              const int x1 = (x0 + 1) % sw;
              const float tx = fx - std::floor(fx);
              for (int c = 0; c < 3; ++c) {
                const float v00 = srcRgb[(static_cast<std::size_t>(y0) * sw + x0) * 3u + c];
                const float v10 = srcRgb[(static_cast<std::size_t>(y0) * sw + x1) * 3u + c];
                const float v01 = srcRgb[(static_cast<std::size_t>(y1) * sw + x0) * 3u + c];
                const float v11 = srcRgb[(static_cast<std::size_t>(y1) * sw + x1) * 3u + c];
                const float v0 = v00 + (v10 - v00) * tx;
                const float v1 = v01 + (v11 - v01) * tx;
                rgb[c] = std::max(0.0f, v0 + (v1 - v0) * ty);
              }
            }
            const std::size_t dst = (static_cast<std::size_t>(y) * kW + x) * 3u;
            srcMips[0][dst + 0] = rgb[0];
            srcMips[0][dst + 1] = rgb[1];
            srcMips[0][dst + 2] = rgb[2];
            lumaSum += std::min(4.0, 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]) * sinT;
            weightSum += sinT;
          }
        }
        const float meanLuma = static_cast<float>(lumaSum / std::max(weightSum, 1.0));
        const float expGain = std::clamp(0.48f / std::max(meanLuma, 0.05f), 0.15f, 3.5f);
        for (float &v : srcMips[0]) {
          v *= expGain;
          // Soft-compress extreme sun spikes (> 6.0) so GGX reflections stay clean without fireflies
          if (v > 6.0f)
            v = 6.0f + 2.0f * (v - 6.0f) / (2.0f + (v - 6.0f));
        }
        loadedFromDisk = true;
        std::fprintf(stderr, "[PBR] Loaded HDRI environment map: %s (%dx%d -> %dx%d, %d GGX mips, gain=%.2f)\n",
                     cand, sw, sh, kW, kH, kLevels, expGain);
        break;
      }
    }

    if (!loadedFromDisk) {
      std::fprintf(stderr,
                   "[PBR] Using built-in procedural HDRI (%dx%d, %d GGX mips). Drop any .hdr at data/textures/env.hdr "
                   "(or set RE4_ENV_HDR) to override.\n",
                   kW, kH, kLevels);
      auto Smooth = [](float e0, float e1, float x) -> float {
        const float t = std::clamp((x - e0) / (e1 - e0), 0.0f, 1.0f);
        return t * t * (3.0f - 2.0f * t);
      };
      auto Norm = [](float x, float y, float z, float &ox, float &oy, float &oz) {
        const float inv = 1.0f / std::sqrt(x * x + y * y + z * z + 1e-8f);
        ox = x * inv; oy = y * inv; oz = z * inv;
      };
      struct Panel { float dx, dy, dz, r, g, b, lo, hi; };
      Panel panels[5] = {
          { 0.42f,  0.58f,  0.70f, 4.20f, 3.85f, 3.35f, 0.85f, 0.96f},
          {-0.65f,  0.55f,  0.52f, 2.85f, 3.15f, 3.55f, 0.84f, 0.96f},
          { 0.55f,  0.36f, -0.75f, 3.70f, 3.40f, 3.00f, 0.85f, 0.96f},
          {-0.58f,  0.42f, -0.70f, 2.75f, 3.00f, 3.35f, 0.85f, 0.96f},
          { 0.06f,  0.96f, -0.26f, 2.40f, 2.55f, 2.75f, 0.87f, 0.97f},
      };
      for (auto &p : panels)
        Norm(p.dx, p.dy, p.dz, p.dx, p.dy, p.dz);

      for (int y = 0; y < kH; ++y) {
        const float v = (static_cast<float>(y) + 0.5f) / static_cast<float>(kH);
        const float theta = v * kPi;
        const float sinT = std::sin(theta);
        const float dy = std::cos(theta);
        for (int x = 0; x < kW; ++x) {
          const float u = (static_cast<float>(x) + 0.5f) / static_cast<float>(kW);
          const float phi = (u - 0.5f) * 2.0f * kPi;
          const float dx = sinT * std::cos(phi);
          const float dz = sinT * std::sin(phi);

          float r = 0.0f, g = 0.0f, b = 0.0f;
          const float silH = 0.05f
                           + 0.08f * (0.5f + 0.5f * std::sin(phi * 3.0f + 0.4f))
                           + 0.05f * (0.5f + 0.5f * std::cos(phi * 7.0f - 1.1f))
                           + 0.025f * std::sin(phi * 13.0f + 0.7f);
          if (dy < -0.02f) {
            const float gt = Smooth(-0.55f, -0.02f, dy);
            r = 0.016f + 0.042f * gt;
            g = 0.015f + 0.036f * gt;
            b = 0.014f + 0.030f * gt;
          } else {
            const float skyT = Smooth(0.02f, 0.78f, dy);
            const float cloud = 0.5f + 0.5f * std::sin(phi * 4.0f + dy * 7.5f) * std::cos(phi * 2.0f - dy * 5.0f);
            const float sr = (0.54f + 0.16f * cloud) * (1.0f - skyT) + 0.17f * skyT;
            const float sg = (0.55f + 0.16f * cloud) * (1.0f - skyT) + 0.21f * skyT;
            const float sb = (0.58f + 0.17f * cloud) * (1.0f - skyT) + 0.28f * skyT;
            const float aboveSil = Smooth(silH - 0.025f, silH + 0.035f, dy);
            const float pillar = 0.68f + 0.32f * std::sin(phi * 9.0f);
            const float silR = 0.036f * pillar;
            const float silG = 0.034f * pillar;
            const float silB = 0.038f * pillar;
            r = silR + (sr - silR) * aboveSil;
            g = silG + (sg - silG) * aboveSil;
            b = silB + (sb - silB) * aboveSil;
            const float winBand = Smooth(0.00f, 0.03f, dy) * (1.0f - Smooth(0.05f, 0.09f, dy));
            const float winAz = Smooth(0.94f, 0.995f, std::cos(phi * 5.0f - 0.8f));
            const float win = winBand * winAz * (1.0f - aboveSil * 0.6f);
            r += 2.60f * win;
            g += 1.65f * win;
            b += 0.85f * win;
          }
          for (const auto &p : panels) {
            const float d = dx * p.dx + dy * p.dy + dz * p.dz;
            const float w = Smooth(p.lo, p.hi, d);
            r += p.r * w;
            g += p.g * w;
            b += p.b * w;
          }
          const std::size_t idx = (static_cast<std::size_t>(y) * kW + x) * 3u;
          srcMips[0][idx + 0] = r;
          srcMips[0][idx + 1] = g;
          srcMips[0][idx + 2] = b;
        }
      }
    }

    // Build solid-angle-weighted linear source pyramid for alias-free Filtered Importance Sampling
    for (int m = 1; m < kLevels; ++m) {
      const int pw = mipW[m - 1], ph = mipH[m - 1];
      const int cw = mipW[m], ch = mipH[m];
      srcMips[m].assign(static_cast<std::size_t>(cw) * ch * 3u, 0.0f);
      for (int y = 0; y < ch; ++y) {
        const int sy0 = y * 2, sy1 = std::min(ph - 1, sy0 + 1);
        const float w0 = std::max(0.01f, std::sin(((static_cast<float>(sy0) + 0.5f) / static_cast<float>(ph)) * kPi));
        const float w1 = std::max(0.01f, std::sin(((static_cast<float>(sy1) + 0.5f) / static_cast<float>(ph)) * kPi));
        const float invW = 0.5f / (w0 + w1);
        for (int x = 0; x < cw; ++x) {
          const int sx0 = x * 2, sx1 = std::min(pw - 1, sx0 + 1);
          const std::size_t i00 = (static_cast<std::size_t>(sy0) * pw + sx0) * 3u;
          const std::size_t i10 = (static_cast<std::size_t>(sy0) * pw + sx1) * 3u;
          const std::size_t i01 = (static_cast<std::size_t>(sy1) * pw + sx0) * 3u;
          const std::size_t i11 = (static_cast<std::size_t>(sy1) * pw + sx1) * 3u;
          const std::size_t dst = (static_cast<std::size_t>(y) * cw + x) * 3u;
          for (int c = 0; c < 3; ++c) {
            srcMips[m][dst + c] =
                ((srcMips[m - 1][i00 + c] + srcMips[m - 1][i10 + c]) * w0 +
                 (srcMips[m - 1][i01 + c] + srcMips[m - 1][i11 + c]) * w1) * invW;
          }
        }
      }
    }

    auto SampleEquirectMip = [&](int m, float u, float v, float &or_, float &og, float &ob) {
      const int mw = mipW[m], mh = mipH[m];
      const float fx = u * static_cast<float>(mw) - 0.5f;
      const float fy = v * static_cast<float>(mh) - 0.5f;
      const int ix0 = ((static_cast<int>(std::floor(fx)) % mw) + mw) % mw;
      const int ix1 = (ix0 + 1) % mw;
      const int iy0 = std::clamp(static_cast<int>(std::floor(fy)), 0, mh - 1);
      const int iy1 = std::clamp(iy0 + 1, 0, mh - 1);
      const float tx = fx - std::floor(fx);
      const float ty = std::clamp(fy - static_cast<float>(iy0), 0.0f, 1.0f);
      const std::size_t i00 = (static_cast<std::size_t>(iy0) * mw + ix0) * 3u;
      const std::size_t i10 = (static_cast<std::size_t>(iy0) * mw + ix1) * 3u;
      const std::size_t i01 = (static_cast<std::size_t>(iy1) * mw + ix0) * 3u;
      const std::size_t i11 = (static_cast<std::size_t>(iy1) * mw + ix1) * 3u;
      const auto &buf = srcMips[m];
      const float w00 = (1.0f - tx) * (1.0f - ty);
      const float w10 = tx * (1.0f - ty);
      const float w01 = (1.0f - tx) * ty;
      const float w11 = tx * ty;
      or_ = buf[i00 + 0] * w00 + buf[i10 + 0] * w10 + buf[i01 + 0] * w01 + buf[i11 + 0] * w11;
      og  = buf[i00 + 1] * w00 + buf[i10 + 1] * w10 + buf[i01 + 1] * w01 + buf[i11 + 1] * w11;
      ob  = buf[i00 + 2] * w00 + buf[i10 + 2] * w10 + buf[i01 + 2] * w01 + buf[i11 + 2] * w11;
    };

    auto SampleEquirectTrilinear = [&](float dx, float dy, float dz, float lod, float &or_, float &og, float &ob) {
      const float phi = (std::fabs(dx) + std::fabs(dz) > 1e-6f) ? std::atan2(dz, dx) : 0.0f;
      const float u = phi * (0.5f / kPi) + 0.5f;
      const float v = std::acos(std::clamp(dy, -1.0f, 1.0f)) * (1.0f / kPi);
      const float clod = std::clamp(lod, 0.0f, static_cast<float>(kLevels - 1));
      const int m0 = static_cast<int>(clod);
      const int m1 = std::min(kLevels - 1, m0 + 1);
      const float t = clod - static_cast<float>(m0);
      float r0, g0, b0;
      SampleEquirectMip(m0, u, v, r0, g0, b0);
      if (m1 == m0 || t <= 1e-4f) {
        or_ = r0; og = g0; ob = b0;
        return;
      }
      float r1, g1, b1;
      SampleEquirectMip(m1, u, v, r1, g1, b1);
      or_ = r0 + (r1 - r0) * t;
      og  = g0 + (g1 - g0) * t;
      ob  = b0 + (b1 - b0) * t;
    };

    auto RadicalInverseVdC = [](std::uint32_t bits) -> float {
      bits = (bits << 16u) | (bits >> 16u);
      bits = ((bits & 0x55555555u) << 1u) | ((bits & 0xAAAAAAAAu) >> 1u);
      bits = ((bits & 0x33333333u) << 2u) | ((bits & 0xCCCCCCCCu) >> 2u);
      bits = ((bits & 0x0F0F0F0Fu) << 4u) | ((bits & 0xF0F0F0F0u) >> 4u);
      bits = ((bits & 0x00FF00FFu) << 8u) | ((bits & 0xFF00FF00u) >> 8u);
      return static_cast<float>(bits) * 2.3283064365386963e-10f;
    };

    // Prefilter levels 1..kLevels-1 via Spherical GGX Filtered Importance Sampling
    std::vector<std::vector<float>> ggxMips(kLevels);
    ggxMips[0] = srcMips[0];
    const unsigned nThreads = std::min<unsigned>(8u, std::max<unsigned>(1u, std::thread::hardware_concurrency()));
    const float saTexel = (4.0f * kPi) / static_cast<float>(kW * kH);

    for (int lvl = 1; lvl < kLevels; ++lvl) {
      const int cw = mipW[lvl], ch = mipH[lvl];
      ggxMips[lvl].assign(static_cast<std::size_t>(cw) * ch * 3u, 0.0f);
      const float rough = static_cast<float>(lvl) / static_cast<float>(kLevels - 1);
      const float a = std::max(rough * rough, 0.0025f);
      const float a2 = a * a;
      const std::uint32_t nSamples = (lvl == 1) ? 32u : (lvl == 2) ? 64u : (lvl == 3) ? 96u : 128u;

      struct GgxSample { float hx, hy, hz, mip; };
      std::vector<GgxSample> samps(nSamples);
      for (std::uint32_t s = 0; s < nSamples; ++s) {
        const float xi0 = (static_cast<float>(s) + 0.5f) / static_cast<float>(nSamples);
        const float xi1 = RadicalInverseVdC(s);
        const float hPhi = 2.0f * kPi * xi0;
        const float cosT = std::sqrt(std::max(0.0f, (1.0f - xi1) / (1.0f + (a2 - 1.0f) * xi1)));
        const float sinT = std::sqrt(std::max(0.0f, 1.0f - cosT * cosT));
        const float denom = cosT * cosT * (a2 - 1.0f) + 1.0f;
        const float D = a2 / (kPi * denom * denom + 1e-7f);
        const float pdf = (D * cosT) / (4.0f * std::max(cosT, 1e-4f)) + 1e-5f;
        const float saSample = 1.0f / (static_cast<float>(nSamples) * pdf + 1e-6f);
        const float mip = std::clamp(0.5f * std::log2(saSample / saTexel) + 0.5f, 0.0f, static_cast<float>(kLevels - 1));
        samps[s] = {std::cos(hPhi) * sinT, std::sin(hPhi) * sinT, cosT, mip};
      }

      auto Worker = [&](int y0, int y1) {
        auto &out = ggxMips[lvl];
        for (int y = y0; y < y1; ++y) {
          const float v = (static_cast<float>(y) + 0.5f) / static_cast<float>(ch);
          const float theta = v * kPi;
          const float sinT = std::sin(theta);
          const float ny = std::cos(theta);
          for (int x = 0; x < cw; ++x) {
            const float u = (static_cast<float>(x) + 0.5f) / static_cast<float>(cw);
            const float phi = (u - 0.5f) * 2.0f * kPi;
            const float nx = sinT * std::cos(phi);
            const float nz = sinT * std::sin(phi);

            const float upX = (std::fabs(ny) < 0.999f) ? 0.0f : 1.0f;
            const float upY = (std::fabs(ny) < 0.999f) ? 1.0f : 0.0f;
            float tx = upY * nz;
            float ty = -upX * nz;
            float tz = upX * ny - upY * nx;
            const float invT = 1.0f / std::sqrt(tx * tx + ty * ty + tz * tz + 1e-12f);
            tx *= invT; ty *= invT; tz *= invT;
            const float bx = ny * tz - nz * ty;
            const float by = nz * tx - nx * tz;
            const float bz = nx * ty - ny * tx;

            float accR = 0.0f, accG = 0.0f, accB = 0.0f, wSum = 0.0f;
            for (const auto &sp : samps) {
              const float Hx = tx * sp.hx + bx * sp.hy + nx * sp.hz;
              const float Hy = ty * sp.hx + by * sp.hy + ny * sp.hz;
              const float Hz = tz * sp.hx + bz * sp.hy + nz * sp.hz;
              const float Lx = 2.0f * sp.hz * Hx - nx;
              const float Ly = 2.0f * sp.hz * Hy - ny;
              const float Lz = 2.0f * sp.hz * Hz - nz;
              const float NdotL = Lx * nx + Ly * ny + Lz * nz;
              if (NdotL > 0.0f) {
                float sr, sg, sb;
                SampleEquirectTrilinear(Lx, Ly, Lz, sp.mip, sr, sg, sb);
                accR += sr * NdotL;
                accG += sg * NdotL;
                accB += sb * NdotL;
                wSum += NdotL;
              }
            }
            const float invW = (wSum > 1e-5f) ? (1.0f / wSum) : 0.0f;
            const std::size_t idx = (static_cast<std::size_t>(y) * cw + x) * 3u;
            out[idx + 0] = accR * invW;
            out[idx + 1] = accG * invW;
            out[idx + 2] = accB * invW;
          }
        }
      };

      const unsigned runThreads = (ch >= 16) ? std::min<unsigned>(nThreads, static_cast<unsigned>(ch)) : 1u;
      if (runThreads <= 1u) {
        Worker(0, ch);
      } else {
        std::vector<std::thread> threads;
        threads.reserve(runThreads);
        for (unsigned t = 0; t < runThreads; ++t) {
          const int y0 = static_cast<int>((static_cast<std::size_t>(t) * ch) / runThreads);
          const int y1 = static_cast<int>((static_cast<std::size_t>(t + 1) * ch) / runThreads);
          threads.emplace_back(Worker, y0, y1);
        }
        for (auto &th : threads)
          th.join();
      }
    }

    // Prefer linear RGBA16F (true hardware HDR filtering, zero 8-bit banding); fall back to RGBA8 if unsupported
    VkFormatProperties fp{};
    vkGetPhysicalDeviceFormatProperties(vk.physical, VK_FORMAT_R16G16B16A16_SFLOAT, &fp);
    bool useFloat16 = (fp.optimalTilingFeatures & VK_FORMAT_FEATURE_SAMPLED_IMAGE_FILTER_LINEAR_BIT) != 0 &&
                      (fp.optimalTilingFeatures & VK_FORMAT_FEATURE_TRANSFER_DST_BIT) != 0;
    pbrEnvTex = 0;
    if (useFloat16) {
      Begin();
      auto img = std::make_unique<Image>();
      if (MakeImage(*img, kW, kH, kLevels, VK_FORMAT_R16G16B16A16_SFLOAT,
                    VK_IMAGE_USAGE_SAMPLED_BIT | VK_IMAGE_USAGE_TRANSFER_DST_BIT, VK_IMAGE_ASPECT_COLOR_BIT)) {
        vkDestroyImageView(dev, img->view, nullptr);
        img->view = VK_NULL_HANDLE;
        Transition(F().upload, *img, VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL);
        F().uploads = true;
        pbrEnvTex = NewId(std::move(img));
      } else {
        Destroy(*img);
        useFloat16 = false;
      }
    }

    if (useFloat16 && pbrEnvTex) {
      for (int lvl = 0; lvl < kLevels; ++lvl) {
        const unsigned lw = static_cast<unsigned>(mipW[lvl]);
        const unsigned lh = static_cast<unsigned>(mipH[lvl]);
        Image *im = ImageOf(pbrEnvTex);
        if (!im || static_cast<unsigned>(lvl) >= im->levels)
          break;
        Frame &f = F();
        const std::size_t n = static_cast<std::size_t>(lw) * lh;
        const VkDeviceSize bytes = static_cast<VkDeviceSize>(n) * 8u;
        std::size_t b = 0;
        VkDeviceSize at = 0;
        if (!Alloc(f.staging, bytes, 16, VK_BUFFER_USAGE_TRANSFER_SRC_BIT, &b, &at))
          break;
        auto *dst = reinterpret_cast<std::uint16_t *>(f.staging[b].map + at);
        const auto &src = ggxMips[lvl];
        for (std::size_t i = 0; i < n; ++i) {
          dst[i * 4 + 0] = FloatToHalf(src[i * 3 + 0]);
          dst[i * 4 + 1] = FloatToHalf(src[i * 3 + 1]);
          dst[i * 4 + 2] = FloatToHalf(src[i * 3 + 2]);
          dst[i * 4 + 3] = 0x3C00u; // 1.0 -> shader treats RGB as linear HDR directly
        }
        VkBufferImageCopy region{};
        region.bufferOffset = at;
        region.imageSubresource = {VK_IMAGE_ASPECT_COLOR_BIT, static_cast<std::uint32_t>(lvl), 0, 1};
        region.imageExtent = {lw, lh, 1};
        vkCmdCopyBufferToImage(f.upload, f.staging[b].buffer, im->image, VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL, 1,
                               &region);
      }
      EndTexture(pbrEnvTex, kLevels);
      std::fprintf(stderr, "[PBR] Uploaded %dx%d %d-mip linear RGBA16F GGX environment map.\n", kW, kH, kLevels);
    } else {
      pbrEnvTex = BeginTexture(kW, kH, kLevels);
      std::vector<std::uint8_t> rgba;
      for (int lvl = 0; lvl < kLevels; ++lvl) {
        const int lw = mipW[lvl], lh = mipH[lvl];
        const std::size_t n = static_cast<std::size_t>(lw) * lh;
        rgba.resize(n * 4u);
        const auto &src = ggxMips[lvl];
        for (std::size_t i = 0; i < n; ++i) {
          for (int c = 0; c < 3; ++c) {
            const float norm = std::clamp(src[i * 3 + c] * 0.125f, 0.0f, 1.0f);
            rgba[i * 4 + c] = static_cast<std::uint8_t>(std::lround(std::pow(norm, 1.0f / 2.2f) * 255.0f));
          }
          rgba[i * 4 + 3] = 0u; // 0.0 -> shader decodes gamma-encoded 8.0x HDR fallback
        }
        TextureLevel(pbrEnvTex, static_cast<unsigned>(lvl), static_cast<unsigned>(lw), static_cast<unsigned>(lh),
                     rgba.data());
      }
      EndTexture(pbrEnvTex, kLevels);
    }

    auto sci = Make<VkSamplerCreateInfo>(VK_STRUCTURE_TYPE_SAMPLER_CREATE_INFO);
    sci.magFilter = VK_FILTER_LINEAR;
    sci.minFilter = VK_FILTER_LINEAR;
    sci.mipmapMode = VK_SAMPLER_MIPMAP_MODE_LINEAR;
    sci.addressModeU = VK_SAMPLER_ADDRESS_MODE_REPEAT;
    sci.addressModeV = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE;
    sci.addressModeW = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE;
    sci.minLod = 0.0f;
    sci.maxLod = static_cast<float>(kLevels - 1);
    Check(vkCreateSampler(dev, &sci, nullptr, &pbrEnvSamp), "vkCreateSampler (pbrEnv)");
  }
'''


def find_function_end(src: str, func_sig_idx: int) -> int:
    """Return index immediately after the closing `}\\n` of the function starting at func_sig_idx."""
    brace_start = src.find("{", func_sig_idx)
    if brace_start < 0:
        raise RuntimeError("Could not find opening brace for BuildPbrEnvMap().")
    depth = 0
    in_str = False
    in_chr = False
    in_line_comment = False
    in_block_comment = False
    i = brace_start
    n = len(src)
    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
        elif in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 1
        elif in_str:
            if ch == "\\":
                i += 1
            elif ch == '"':
                in_str = False
        elif in_chr:
            if ch == "\\":
                i += 1
            elif ch == "'":
                in_chr = False
        else:
            if ch == "/" and nxt == "/":
                in_line_comment = True
                i += 1
            elif ch == "/" and nxt == "*":
                in_block_comment = True
                i += 1
            elif ch == '"':
                in_str = True
            elif ch == "'":
                in_chr = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    if end < n and src[end] == "\n":
                        end += 1
                    return end
        i += 1
    raise RuntimeError("Unbalanced braces while scanning BuildPbrEnvMap().")


def patch_gx_vk() -> bool:
    """Upgrade BuildPbrEnvMap() to 1024x512 RGBA16F GGX and force trilinear s8/s9 samplers."""
    src = VK_RENDER.read_text(encoding="utf-8")
    original = src

    # 1. Ensure #include <thread>
    if "#include <thread>" not in src:
        if "#include <vector>\n" not in src:
            raise RuntimeError("Could not find `#include <vector>` in gx_vk.cpp.")
        src = src.replace("#include <vector>\n", "#include <vector>\n#include <thread>\n", 1)
        print("    [ok]   gx_vk.cpp: added #include <thread>.")

    # 2. Replace LoadRadianceHdr()..BuildPbrEnvMap() cleanly using brace tracking
    if "VK_FORMAT_R16G16B16A16_SFLOAT" in src and "SampleEquirectTrilinear" in src:
        print("    [skip] gx_vk.cpp: 1024x512 RGBA16F GGX BuildPbrEnvMap() already present.")
    else:
        build_idx = src.find("  void BuildPbrEnvMap()")
        if build_idx < 0:
            raise RuntimeError("Could not find `void BuildPbrEnvMap()` in gx_vk.cpp.")
        start_idx = build_idx
        hdr_idx = src.rfind("  static bool LoadRadianceHdr(", 0, build_idx)
        if hdr_idx >= 0:
            start_idx = hdr_idx
        # Include any immediate preceding `  // ...` comment lines belonging to the helper
        while start_idx > 0:
            prev_nl = src.rfind("\n", 0, start_idx - 1)
            line_start = 0 if prev_nl < 0 else prev_nl + 1
            prev_line = src[line_start:start_idx]
            if prev_line.startswith("  //"):
                start_idx = line_start
            else:
                break
        end_idx = find_function_end(src, build_idx)
        src = src[:start_idx] + NEW_ENV_HELPER + src[end_idx:]
        print("    [ok]   gx_vk.cpp: upgraded BuildPbrEnvMap() -> 1024x512 9-mip linear RGBA16F Spherical GGX.")

    # 3. Force trilinear + full mip chain on s8 (_nrm) and s9 (_orm) samplers
    old_nrm = (
        "          samp[8] = SamplerOf(mode0, mode1, bound[pbrMap].nrmLevels, "
        "(k.centroid & 2) != 0, bound[pbrMap].nrmLodShift, false);\n"
    )
    new_nrm = (
        "          const std::uint32_t pbrMode0 = (mode0 & 0xFu) | (1u << 4) | (6u << 5);\n"
        "          samp[8] = SamplerOf(pbrMode0, 0xFF00u, bound[pbrMap].nrmLevels, false, 0.0f, false);\n"
    )
    old_orm = (
        "          samp[9] = SamplerOf(mode0, mode1, bound[pbrMap].ormLevels, "
        "(k.centroid & 2) != 0, bound[pbrMap].ormLodShift, false);\n"
    )
    new_orm = (
        "          const std::uint32_t pbrMode0 = (mode0 & 0xFu) | (1u << 4) | (6u << 5);\n"
        "          samp[9] = SamplerOf(pbrMode0, 0xFF00u, bound[pbrMap].ormLevels, false, 0.0f, false);\n"
    )

    if old_nrm in src:
        src = src.replace(old_nrm, new_nrm, 1)
        print("    [ok]   gx_vk.cpp: forced trilinear + full mip chain on s8 (_nrm) sampler.")
    elif "SamplerOf(pbrMode0, 0xFF00u, bound[pbrMap].nrmLevels" in src:
        print("    [skip] gx_vk.cpp: s8 (_nrm) trilinear sampler already active.")
    else:
        raise RuntimeError("Could not find samp[8] = SamplerOf(...) line in gx_vk.cpp.")

    if old_orm in src:
        src = src.replace(old_orm, new_orm, 1)
        print("    [ok]   gx_vk.cpp: forced trilinear + full mip chain on s9 (_orm) sampler.")
    elif "SamplerOf(pbrMode0, 0xFF00u, bound[pbrMap].ormLevels" in src:
        print("    [skip] gx_vk.cpp: s9 (_orm) trilinear sampler already active.")
    else:
        raise RuntimeError("Could not find samp[9] = SamplerOf(...) line in gx_vk.cpp.")

    if src != original:
        VK_RENDER.write_text(src, encoding="utf-8")
        return True
    return False


def patch_gx_gl_shader() -> bool:
    """Add Valve/Filament Specular AA and 9-mip linear RGBA16F HDRI sampling to gx_gl_shader.cpp."""
    src = GL_SHADER.read_text(encoding="utf-8")
    original = src

    # 0. Repair any split GLSL string literals left by an earlier re.subn() \n expansion
    broken_str_pat = re.compile(r'^([ \t]*"[^"\n]*)\n("\n)', re.MULTILINE)
    src, n_fixed = broken_str_pat.subn(lambda m: m.group(1) + r"\n" + m.group(2), src)
    if n_fixed > 0:
        print(f"    [fix]  gx_gl_shader.cpp: repaired {n_fixed} split GLSL string literal(s).")

    if "float aaRough =" in src and "envRaw.a > 0.5" in src:
        if src != original:
            GL_SHADER.write_text(src, encoding="utf-8")
            print("    [ok]   gx_gl_shader.cpp: saved repaired Specular AA + RGBA16F s10 shader.")
            return True
        print("    [skip] gx_gl_shader.cpp: Specular AA + RGBA16F s10 sampling already present.")
        return False

    # 1. Insert Valve/Filament Specular AA right after NdotV and switch a / kG to aaRough
    aa_pat = re.compile(
        r'([ \t]*"[ \t]*float NdotV = max\(dot\(N, V\), 1e-4\);\\n"\n)'
        r'[ \t]*"[ \t]*float a = max\(roughness \* roughness, 0\.0025\);\\n"\n'
        r'[ \t]*"[ \t]*float a2 = a \* a;\\n"\n'
        r'[ \t]*"[ \t]*float kG = \(\(roughness \+ 1\.0\) \* \(roughness \+ 1\.0\)\) \* 0\.125;\\n"\n'
    )
    aa_body = (
        '           "      // Geometric + Normal-Map Specular Anti-Aliasing (Valve / Filament)\\n"\n'
        '           "      vec3 dNdx = dFdx(N);\\n"\n'
        '           "      vec3 dNdy = dFdy(N);\\n"\n'
        '           "      float nVar = max(dot(dNdx, dNdx), dot(dNdy, dNdy));\\n"\n'
        '           "      float aaRough = sqrt(clamp(roughness * roughness + min(nVar * 0.35, 0.18), 0.0025, 0.96));\\n"\n'
        '           "      float a = max(aaRough * aaRough, 0.0025);\\n"\n'
        '           "      float a2 = a * a;\\n"\n'
        '           "      float kG = ((aaRough + 1.0) * (aaRough + 1.0)) * 0.125;\\n"\n'
    )
    if "float aaRough =" not in src:
        src, n_aa = aa_pat.subn(lambda m: m.group(1) + aa_body, src, count=1)
        if n_aa != 1:
            # Show nearby lines to make debugging trivial if the shader was hand-edited
            lines = src.splitlines()
            for idx, ln in enumerate(lines, 1):
                if "NdotV = max(dot(N, V)" in ln:
                    print("  --- Context around NdotV in gx_gl_shader.cpp ---", file=sys.stderr)
                    for k in range(max(1, idx - 2), min(len(lines), idx + 35) + 1):
                        print(f"  {k:4d}: {lines[k - 1]}", file=sys.stderr)
                    break
            raise RuntimeError("Could not match NdotV/roughness block in gx_gl_shader.cpp.")
        print("    [ok]   gx_gl_shader.cpp: added Valve/Filament geometric + normal-map Specular AA.")

    # 2. Switch Karis BRDF, specular occlusion, and gloss lines inside the BSDF block to aaRough
    for old_ln, new_ln in (
        ("vec4 kr = roughness * kc0 + kc1;", "vec4 kr = aaRough * kc0 + kc1;"),
        ("exp2(-16.0 * roughness - 1.0)", "exp2(-16.0 * aaRough - 1.0)"),
        ("float gloss = clamp(1.0 - roughness, 0.0, 1.0);", "float gloss = clamp(1.0 - aaRough, 0.0, 1.0);"),
    ):
        if old_ln in src:
            src = src.replace(old_ln, new_ln, 1)

    # 3. Upgrade s10 textureLod() lookup to 9-mip linear RGBA16F (a > 0.5) with gamma RGBA8 fallback
    s10_pat = re.compile(
        r'[ \t]*"[ \t]*vec3 envSample = [^\n"]*textureLod\(s10, envUv, [^\n"]+;\\n"\n'
    )
    s10_repl = (
        '           "      vec4 envRaw = textureLod(s10, envUv, clamp(aaRough, 0.0, 1.0) * 8.0);\\n"\n'
        '           "      vec3 envSample = (envRaw.a > 0.5) ? envRaw.rgb : (pow(max(envRaw.rgb, vec3(0.0)), vec3(2.2)) * 8.0);\\n"\n'
    )
    if "envRaw.a > 0.5" not in src:
        src, n_s10 = s10_pat.subn(lambda _: s10_repl, src, count=1)
        if n_s10 != 1:
            lines = src.splitlines()
            for idx, ln in enumerate(lines, 1):
                if "textureLod(s10" in ln:
                    print("  --- Context around textureLod(s10 in gx_gl_shader.cpp ---", file=sys.stderr)
                    for k in range(max(1, idx - 4), min(len(lines), idx + 6) + 1):
                        print(f"  {k:4d}: {lines[k - 1]}", file=sys.stderr)
                    break
            raise RuntimeError("Could not match textureLod(s10, ...) line in gx_gl_shader.cpp.")
        print("    [ok]   gx_gl_shader.cpp: upgraded s10 lookup to 9-mip linear RGBA16F (with RGBA8 fallback).")

    if src != original:
        GL_SHADER.write_text(src, encoding="utf-8")
        return True
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Upgrade CubeEvil4 PBR reflections (RGBA16F GGX HDRI + trilinear s8/s9 + Specular AA).")
    parser.add_argument("--no-build", action="store_true", help="Patch source files without running ninja.")
    args = parser.parse_args()

    for p in (VK_RENDER, GL_SHADER):
        if not p.is_file():
            sys.exit(f"Error: missing {p}. Run this script from the CubeEvil4-Android repository root.")

    print("==> Upgrading PBR reflections in gx_vk.cpp and gx_gl_shader.cpp...")
    patch_gx_vk()
    patch_gx_gl_shader()

    if not args.no_build:
        print(f"==> Rebuilding CubeEvil4 and gx_sandbox in {BUILD_DIR}...")
        subprocess.run(["ninja", "-C", str(BUILD_DIR), "CubeEvil4", "gx_sandbox"], check=True)
        print("==> Done! Launch CubeEvil4 to inspect the upgraded reflections.")


if __name__ == "__main__":
    main()