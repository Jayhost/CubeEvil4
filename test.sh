# python3 enable_live_gtao.py
# ./port/build/desktop-linux/gx_sandbox

# grep -n -A 18 'struct PixelBlock' port/android-decomp/app/src/main/cpp/gx_core.h
# grep -n -C 5 'PixelBlock' port/android-decomp/app/src/main/cpp/gx_core.cpp | head -n 30

# python3 enable_live_bsdf_pbr.py
# ./port/build/desktop-linux/gx_sandbox

sed -n '1,120p' port/tools/texpack/c4tex.h
grep -n -C 8 'dataBytes\|dataOffset\|Read(' port/android-decomp/app/src/main/cpp/tex_pack.cpp | head -n 50
grep -rn 'zstd' port/desktop/CMakeLists.txt port/android-decomp/app/src/main/cpp/CMakeLists.txt 2>/dev/null | head -n 20

# grep -n -C 6 'bool GxCore::PutHd(' port/android-decomp/app/src/main/cpp/gx_core.cpp
# grep -n -C 8 'void GxCore::DropTextures(' port/android-decomp/app/src/main/cpp/gx_core.cpp
# sed -n '3750,3786p' port/android-decomp/app/src/main/cpp/gx_vk.cpp
# grep -n -B 8 -A 12 'UploadUniform(kPixelBinding' \
#   port/android-decomp/app/src/main/cpp/gx_core.cpp
# grep -n -B 6 -A 6 'FillPixel(k);' \
#   port/android-decomp/app/src/main/cpp/gx_core.cpp

# for pat in 'lighting channels' '// fog' ; do
#   echo "--- $pat"
#   grep -n -F "$pat" ./port/android-decomp/app/src/main/cpp/gx_gl_shader.cpp 
# done

# echo "--- FillPixel"
# grep -n -F 'FillPixel(k);' ./port/android-decomp/app/src/main/cpp/gx_core.cpp
# grep -n -A 30 'kPixelBlock\|layout.*uniform.*Pixel\|uniform PixelBlock' ./port/android-decomp/app/src/main/cpp/gx_gl_shader.cpp  | head -100