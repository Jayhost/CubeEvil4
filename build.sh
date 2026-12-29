cmake -S port/desktop -B port/build/desktop-linux -G Ninja \
  -DCMAKE_C_COMPILER=clang -DCMAKE_CXX_COMPILER=clang++ \
  -DRE4_CORE_BUILD="$PWD/port/build/whole-x86_64-O2" \
  -DRE4_IMGUI="$HOME/linux-tools/imgui" \
  -DRE4_GLSLANG_DIR="$HOME/linux-tools/glslang"
# (add -DRE4_SDL3="$HOME/linux-tools/sdl3" if you built SDL3 from source)

ninja -C port/build/desktop-linux