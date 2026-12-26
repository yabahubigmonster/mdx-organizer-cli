# 内置极简 ffprobe 构建说明

可选自编译 **FFmpeg 8.1.2** 极简静态 `ffprobe`：Windows x64 `ffprobe.exe`（约 **2.16 MB**，2,157,568 字节）与 Linux x86_64 `ffprobe`（约 **3.16 MB**，3,314,152 字节），替代官方约 102 MB 的 essentials 版；对外命令与 JSON 输出保持兼容，`mdx_ops/probe.py` 无需改动。**仓库不提交编译产物**，需要时按本文自行构建并放到 `tools/ffprobe/`；工具按平台选择内置二进制：Windows 用 `tools/ffprobe/ffprobe.exe`，Linux/macOS 用 `tools/ffprobe/ffprobe`。`ffprobe_path` 为 `"auto"` 时**优先系统 PATH 中通过校验的 ffprobe，失败再回退内置**；显式 `ffprobe_path` 优先级最高且不静默回退。

## 保留能力

- 程序：仅 `ffprobe`（无 ffmpeg/ffplay）。
- 协议：`file,http,tcp`。
- 封装（demuxer）：`mov,matroska,avi,flv,mpegts,mpegps,asf,rm,ogg,mxf`。
- 解析器（parser）：`h264,hevc,av1,mpeg4video,mpegvideo,vc1,vp8,vp9,aac,ac3,dca,opus,flac,mpegaudio`。
- **无解码器、编码器、滤镜、复用器**；分辨率与内封字幕语言/标题仅依赖容器与流元数据。
- PE 导入仅 Windows 系统 DLL（KERNEL32、SHELL32、WS2_32、bcrypt 与 UCRT api-ms-win-crt-*），不依赖 libgcc/libwinpthread 等第三方运行库。

## 构建环境

- 构建根目录：`C:\ffprobe_build`（示例路径，可按需更换；路径不能含空格，FFmpeg configure/MSYS 不友好）。
- 源码：FFmpeg 8.1.2 上游 tarball，解压至 `ffprobe_build\ffmpeg-8.1.2`。
- 编译器：zig 0.14.1 的 `zig cc`（target `x86_64-windows-gnu`），通过 `bin\zigcc`、`zigar`、`zigranlib` wrapper 调用。
- make：MSYS GNU make 4.4.1（`msys\usr\bin\make.exe`），配套 MSYS runtime 与 Git 的 `usr\bin` coreutils。

## configure 参数

```sh
./configure --prefix=/c/ffprobe_build/install \
  --disable-everything --enable-ffprobe --disable-ffmpeg --disable-ffplay \
  --disable-doc --disable-debug --disable-asm --enable-small --disable-stripping \
  --disable-autodetect --enable-network --enable-cross-compile \
  --target-os=mingw32 --arch=x86_64 \
  --cc=/c/ffprobe_build/bin/zigcc \
  --host-cc=/c/ffprobe_build/bin/zigcc \
  --ar=/c/ffprobe_build/bin/zigar \
  --ranlib=/c/ffprobe_build/bin/zigranlib \
  --enable-protocol='file,http,tcp' \
  --enable-demuxer='mov,matroska,avi,flv,mpegts,mpegps,asf,rm,ogg,mxf' \
  --enable-parser='h264,hevc,av1,mpeg4video,mpegvideo,vc1,vp8,vp9,aac,ac3,dca,opus,flac,mpegaudio' \
  --extra-cflags=-O2 --extra-ldflags='-static -s'
```

构建：在 `ffprobe_build\build` 执行 `make -j4 ffprobe.exe`，产物 `ffprobe_build\build\ffprobe.exe`。

## 踩坑记录

1. **zig lld 不认 `--pic-executable`**：原始 configure 会加该链接参数导致所有链接测试失败；已将 `ffmpeg-8.1.2/configure` 第 6179/6181 行附近的 `-Wl,--pic-executable` 去掉，保留 `-Wl,-e,...`。
2. **MSYS make 报 `error: AppDataDirUnavailable`**：不能先进入 Git bash 再 `export` 后调用 make（实测变量未传入 make 子进程）。必须直接从 PowerShell 设置环境变量后调用 `msys\usr\bin\make.exe`：
   - `ZIG_GLOBAL_CACHE_DIR=C:/ffprobe_build/zig-cache-global`
   - `ZIG_LOCAL_CACHE_DIR=C:/ffprobe_build/zig-cache-local`
   - `LOCALAPPDATA=C:/Users/<user>/AppData/Local`
   - `USERPROFILE=C:/Users/<user>`
   - `PATH` 前置 `ffprobe_build\bin;ffprobe_build\msys\usr\bin;ffprobe_build\zig\ziglang;Git\usr\bin`
3. **构建目标名**：Makefile 目标为 `ffprobe.exe`（不是 `ffprobe`）；`--disable-stripping` 会输出 `ffprobe_g.exe` 再复制为 `ffprobe.exe`。

## Linux x86_64 构建（2026-12-23 实测）

在 Ubuntu 22.04 x86_64（gcc 11.4、GNU make、glibc 静态运行库 `libc.a`）上可直接用系统 gcc 静态编译，无需 zig：

```sh
tar -xf ffmpeg-8.1.2.tar.xz && cd ffmpeg-8.1.2
./configure --prefix=/home/user/ffprobe_build/install \
  --disable-everything --enable-ffprobe --disable-ffmpeg --disable-ffplay \
  --disable-doc --disable-debug --disable-asm --enable-small --disable-stripping \
  --disable-autodetect --enable-network \
  --enable-protocol='file,http,tcp' \
  --enable-demuxer='mov,matroska,avi,flv,mpegts,mpegps,asf,rm,ogg,mxf' \
  --enable-parser='h264,hevc,av1,mpeg4video,mpegvideo,vc1,vp8,vp9,aac,ac3,dca,opus,flac,mpegaudio' \
  --extra-cflags=-O2 --extra-ldflags='-static -s'
make -j"$(nproc)" ffprobe
```

- 产物 `ffprobe` 为静态 ELF x86_64（`file` 显示 `statically linked`，`ldd` 报 not a dynamic executable），放入 `tools/ffprobe/ffprobe` 并 `chmod +x`。
- 产物校验：`sha256 = 9b4764286a6939fd8e4312c675e729e89a83254170821c9f7694281d5ce21a3d`，`-version` 为 FFmpeg/ffprobe 8.1.2，`-protocols` 包含 `http`；已用本机 HTTP 服务与 1 秒 MP4 样本验证 JSON 解析。
- 说明：glibc 静态构建在调用 DNS 解析时可能提示 NSS 警告；本工具只访问本地 `http://127.0.0.1:<随机端口>`，不依赖 DNS；如后续要访问域名，建议改用 musl 工具链重新构建。

## 验证结论（2026-12-21）

- 经 `LocalRangeProxy` + `run_ffprobe_json` + `parse_ffprobe_json` 与官方 102 MB 版对比：
  - `zh_1080.mp4`：1920×1080 / 1080P / `chi` 字幕 / 1 次请求 / 18,923 字节；
  - `big_moov_end.mp4`（moov 在尾部）：1280×720 / 720P / 3 次请求 / 526,107 字节；
  - `jpn_720.mkv`：1280×720 / 720P / 1 次请求 / 14,088 字节。
  两者结果、Range 请求数与读取字节完全一致。
- 原官方 102 MB 版可备份到 `C:\ffprobe_build\backup\ffprobe_official_102MB_original.exe`，如需回退直接覆盖 `tools\ffprobe\ffprobe.exe` 即可。