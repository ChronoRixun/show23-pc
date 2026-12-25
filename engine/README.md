# Native game engine for MLB The Show 23

This folder is the native game engine of show23-pc. It runs the PS4 game *MLB The Show 23*
(`CUSA35521`, version 1.00) from the player's own copy directly on Windows, 64-bit, with a Vulkan
renderer for the PS4 GPU. The launcher ships a build of it (`bb-probe.exe` and the preparation
scripts from `scripts/`). It contains no game files.

The engine is distributed under the GNU General Public License, version 2 or (at your option) any
later version: see [LICENSE](LICENSE). The rest of this repository has its own licences (see the
[top-level README](../README.md)).

## Where it comes from

This engine is [mlb_pc](https://github.com/victorgbd/mlb_pc) by victorgbd and its contributors,
a native port of MLB The Show 24, at its release 0.4.5 (commit
[`a8d456f`](https://github.com/victorgbd/mlb_pc/commit/a8d456f9c872026471929161cbb7afde11e4ceac)),
with the changes for MLB The Show 23 listed below. mlb_pc in turn builds on
[bloodborne_pc](https://github.com/deadinside28/bloodborne_pc) and
[shadPS4](https://github.com/shadps4-emu/shadPS4); the full list is under [Credits](#credits).

The upstream project's README, which documents the engine's settings, tools and the Show 24 port,
is kept as [README-mlb_pc.md](README-mlb_pc.md). Its own launcher (`launcher/`) and packaging
(`packaging/windows/package_mlb.sh`) are the Show 24 port's; show23-pc releases bundle the engine
with their own launcher instead.

Until it moved here, this source lived on branch `show23` of the fork
[ChronoRixun/show24-pc](https://github.com/ChronoRixun/show24-pc) (formerly `ChronoRixun/mlb_pc`).
The tags `show23-0.2.0` and `show23-0.2.7` there remain the source of the engine in releases 0.2.0
to 0.2.8. This folder was imported without that history. It holds that branch's changes up to
tag `show23-0.2.7` plus the last two items below (the names in the executables and
repository-relative source paths), which were made afterwards and are only published here; the
differences made by the import are noted at the end of the next section.

## What this project changed

All changes are for MLB The Show 23 and are off for other games unless stated.

- **Local mode.** With `--show23-local-ca <ca.pem>` the engine checks that the game is version 1.00
  (title metadata, main executable size and SHA-256, the boot image's preparation record) and
  otherwise stops. It then replaces the game's embedded certificate trust record in memory with
  the install's local certificate authority, resolves the game's service names to loopback,
  confines its sockets to loopback and has the NP layer report a local account, so the
  game talks to the show23-pc server on the same PC. Nothing is written to disk.
  For friend games, set `BB_LOCAL_ACCOUNT_ID` before launch to the player's decimal account ID
  from the server's `friend-runtime-env` output. Each player needs a different positive 31-bit ID.
  The engine also accepts older launcher values with the shared high word and uses the same low
  31 bits. The default is the shared account.
  (`gpu/bbnet/show23_local.cpp`, `gpu/shim/core/show23.h`, the network and NP libraries under
  `gpu/shadps4/core/libraries/`, `src/probe.c`, `src/runtime_mlb.c`, `src/runtime_services.c`.)
- **Graphics compatibility.** Shader recompiler and Vulkan renderer fixes for Show 23: texture
  arrays deeper than the device allows, 1088-entry texture tables, and the position output of
  vertex shaders. Each has a `BB_SHOW23_*` switch, all on for Show 23 only
  (`gpu/shim/core/show23_gfx.h` and files under `gpu/shadps4/shader_recompiler/` and
  `gpu/shadps4/video_core/`).
- **Surface slot reservations.** Shader atomics and rasterizer handling for the surface slots the
  game reserves (`emit_spirv_atomic.cpp`, `vk_rasterizer.cpp`, `show23_gfx.h`).
- **Buffered log output.** Runtime logs redirected to a file are buffered, so logging costs the
  game far less time (`src/probe.c`).
- **Save requests at the start.** The game can free a save data request while it still uses it, if
  its file worker is faster than the thread that asked; it then hangs at the loading picture. The
  engine counts the caller before the worker starts (`src/runtime_save_requests.c`, version 1.00
  only, in memory, off with `BB_SAVE_REQUESTS=0`; test `tests/test_save_requests.c`).
- **Program pack previews.** For game version 1.00 the engine corrects one data query in a
  private, in-memory copy of the game's front-end file after checking its size and SHA-256, so the
  choice previews of program reward packs show the right items. The file on disk is not changed
  (`src/runtime_file.c`, `src/runtime_show23_preview.c`, test `tests/test_show23_preview.c`).
- **Names in the executables.** `BB_GAME` (default `show23` in `build.sh`) sets the product,
  company and file descriptions in the version resource of `bb-probe.exe` and `bb-play.exe`;
  `BB_GAME=show24` keeps the upstream names (`packaging/windows/*.rc`, `gpu/CMakeLists.txt`).
- **Repository-relative source paths.** `BB_PREFIX_MAP` (on by default) records source file
  names relative to this folder, so a release build carries no folders of the build machine.

Added for the head-to-head beta (0.3.0-beta.1):

- **Head-to-head from the game's own menus.** With `--show23-pvp` (only together with
  `--show23-local-ca`) the engine lets the game's own Online Rated and Diamond Dynasty online menus
  start a match that the local server pairs. The game's match traffic goes through a tunnel to the
  pairing service's relay (protocol 3: hello, challenge, proof, tagged sessions); the game is given
  a made-up peer address and its match socket is locked to that tunnel. A match ends for the
  engine when the game closes its own game-control stream
  (`gpu/bbnet/show23_pvp.cpp`, `show23_relay.cpp`, `show23_versus.cpp` and their `*_rule.h`
  files, `gpu/bbnet/show23_local.cpp`, `src/probe.c`).
- **Player name.** The engine publishes the launcher's player name next to `bbport.ini` so the
  local server can show it to the opponent (`gpu/bbnet/show23_player_name.cpp`).
- **Sockets.** Datagram send and receive on Windows handle one packet per call with the
  destination and sender kept, and socket registration and event delivery in `epoll` are
  synchronized (`gpu/shadps4/core/libraries/network/`).
- **Second copy on one PC (testing).** `BB_SHOW23_BIND` gives a copy its own loopback address
  inside 127.0.0.0/8 (anything else falls back to 127.0.0.1).
- **shadNet packet size.** The size of a server information packet is checked before its buffer
  is allocated (`gpu/shadps4/shadnet/client.cpp`).
- **Scripted text dialog.** Scripted test runs can confirm the game's text dialog with Cross or
  Enter (`src/runtime_pad.c`, `src/runtime_services.c`, `gpu/shim/window.cpp`).
- **Player models on some RTX 50-series drivers.** One skinning shader reads data that another
  binding of the same shader overwrites; that read is now marked coherent, which fixes stretched
  triangles and missing uniforms seen on an RTX 5060 Ti
  (`gpu/shadps4/shader_recompiler/backend/spirv/spirv_emit_context.cpp`, gated to Show 23 in
  `gpu/shim/core/show23_gfx.h`).

Differences from the source branch's tree, made when it was imported here:

- the submodules are declared in the repository's top-level `.gitmodules` (same URLs, same pinned
  commits) instead of `engine/.gitmodules`;
- the ten Uncharted screenshots in `docs/screenshots/` are not copied (this repository carries no
  pictures from a game); `docs/keyboard-prompts.md` links to them in mlb_pc;
- a tool attribution line is dropped from the description in the header of
  `gpu/patches/fsr-vulkan/0001-*.patch` (`git apply` does not read that part);
- the upstream README is renamed `README-mlb_pc.md` and this file is new.

None of these change what is built.

## Build

Windows, in the **MSYS2 CLANG64** shell ([MSYS2](https://www.msys2.org), `winget install MSYS2.MSYS2`).
Install the toolchain and libraries:

```bash
pacman -S --needed git patch \
  mingw-w64-clang-x86_64-{toolchain,cmake,ninja,pkgconf,python} \
  mingw-w64-clang-x86_64-{vulkan-headers,vulkan-loader,vulkan-memory-allocator,glslang} \
  mingw-w64-clang-x86_64-{sdl3,fmt,boost,robin-map,xxhash,ffmpeg,zydis} \
  mingw-w64-clang-x86_64-{spirv-tools,spirv-headers,spirv-cross} \
  mingw-w64-clang-x86_64-{protobuf,openssl,zlib,miniupnpc,nlohmann-json}
```

Then clone this repository with MSYS2's `git` (a Git for Windows clone converts the line endings
of the shell scripts to CRLF unless `core.autocrlf` is `false`), fetch the submodules and build:

```bash
git clone https://github.com/ChronoRixun/show23-pc.git
cd show23-pc
git submodule update --init --recursive
bash engine/build.sh        # engine/out/bb-probe.exe, bb-gpu-capabilities.exe, bb-play.exe
```

`build.sh` applies this project's patches to FSR-Vulkan (`gpu/patches/fsr-vulkan/`) once and builds
a RelWithDebInfo binary with link-time optimisation off. `BB_PREFIX_MAP=OFF bash engine/build.sh`
keeps absolute source paths for local debugging. If the build runs out of memory, limit how many files it
compiles at once, for example `BB_JOBS=4 bash engine/build.sh`. The version in the executables comes from
[VERSION](VERSION) (the upstream release number, 0.4.5).

## Credits

This port stands on the work of these projects:

- [bloodborne_pc](https://github.com/deadinside28/bloodborne_pc) (bbport) by deadinside28: the
  loader, the HLE runtime and the approach of running the PS4 executable directly; its Windows
  port and launcher are by [Supermedo](https://github.com/Supermedo). MLB came to it through the
  Uncharted collection port built on the same base.
- [shadPS4](https://github.com/shadps4-emu/shadPS4): the Vulkan renderer for the PS4 GPU (video
  core, shader recompiler, Gnm/VideoOut drivers) and the PKG/PFS code.
- [ps4-pkg-tools](https://github.com/xXJSONDeruloXx/ps4-pkg-tools): installing the game from its
  PKG files.
- [FSR-Vulkan](https://github.com/FireBurn/FSR-Vulkan) (AMD FidelityFX): FSR 1 upscaling and
  sharpening.
- [LibAtrac9](https://github.com/Thealexbarney/LibAtrac9): the game's audio.
- [SDL](https://github.com/libsdl-org/SDL): window, input and audio output.
- [Dear ImGui](https://github.com/ocornut/imgui), [sirit](https://github.com/shadps4-emu/sirit),
  [xbyak](https://github.com/herumi/xbyak), [Zydis](https://github.com/zyantific/zydis),
  [magic_enum](https://github.com/Neargye/magic_enum), [miniz](https://github.com/richgel999/miniz),
  [Vulkan Memory Allocator](https://github.com/GPUOpen-LibrariesAndSDKs/VulkanMemoryAllocator),
  [Vulkan-Headers](https://github.com/KhronosGroup/Vulkan-Headers),
  [SPIRV-Tools](https://github.com/KhronosGroup/SPIRV-Tools), [glslang](https://github.com/KhronosGroup/glslang),
  [fmt](https://github.com/fmtlib/fmt), [Boost](https://www.boost.org),
  [robin-map](https://github.com/Tessil/robin-map), [xxHash](https://github.com/Cyan4973/xxHash),
  [FFmpeg](https://ffmpeg.org), [protobuf](https://github.com/protocolbuffers/protobuf),
  [OpenSSL](https://www.openssl.org), [zlib](https://zlib.net), [miniupnpc](https://github.com/miniupnp/miniupnp),
  [cpp-httplib](https://github.com/yhirose/cpp-httplib), [wepoll](https://github.com/piscisaureus/wepoll),
  [half](https://half.sourceforge.net), [nlohmann/json](https://github.com/nlohmann/json),
  [stb](https://github.com/nothings/stb), [DejaVu fonts](https://dejavu-fonts.github.io) and
  [Kenney input prompts](https://kenney.nl/assets/input-prompts).
- Launcher: Python, [Pillow](https://python-pillow.org), [tkinterdnd2](https://github.com/Eliav2/tkinterdnd2)
  and [PyInstaller](https://pyinstaller.org).


## Licence

GPL-2.0-or-later ([LICENSE](LICENSE)). The renderer is built on shadPS4 (GPL-2.0-or-later). The
licences of the libraries the engine uses are in `packaging/windows/licenses/` and ship with the
release package, which also names this source.
