# Contributing to MLB The Show 23 PC

This repository holds the native engine, local Diamond Dynasty server and, on Beta, the head-to-head pairing and relay service. Launcher UI and setup changes belong in the [launcher repository](https://github.com/ChronoRixun/show-pc-launcher). You can contribute code, documentation, a reproducible bug report or test results. Reports in any language are welcome.

Use `stable-0.2` for Stable and `main` for Beta. Open a PR against each branch for a fix that applies to both. Link the two PRs and test each branch separately. For a Beta-only change, target `main` and explain which Beta feature it affects.

## Send a pull request

1. Fork the repository on GitHub, clone your fork, and make a branch from the matching project branch.
2. Make one focused change. Use synthetic fixtures, record the game and build versions when relevant, and run the applicable tests below.
3. Stage the files, run the content guard, and read your staged diff before committing. Push your own branch to your fork, then open a PR into the branch named above. Describe the change, the tests you ran, and any validation you could not do.
4. Keep your name on your commits. PRs are merged with your name and the changelog credits contributors. Maintainer-authored commits use ChronoRixun and carry no attribution trailers.

## Build and test

On Windows, install the MSYS2 CLANG64 packages from the [engine build instructions](engine/README.md#build). From the root in that shell:

~~~bash
git submodule update --init --recursive
bash engine/build.sh
cmake --build engine/out/gpu --target show23-uniform-test
test_dir=$(mktemp -d)
./engine/out/gpu/show23-uniform-test.exe "$(cygpath -w "$test_dir")"
~~~

The example runs the standalone uniform test with a disposable directory. Choose other targets from [the engine CMake file](engine/gpu/CMakeLists.txt) for the code you changed. The POSIX build path in `engine/build.sh` also accepts `--test` with its Linux dependencies.

Run the Python suites from the root with Python 3.10 or newer. The last command applies to Beta (the `pvp-service/` directory).

~~~bash
python -m unittest discover -s engine/tests
python -m unittest discover -s server
python -m unittest discover -s pvp-service/tests
~~~

Report skips if a test needs built binaries or your own game copy. Use generated fixtures for sharing results.

## What belongs in Git

The repository holds our code and our words, never anything from the games. These rules apply to every new contribution.

| OK to commit | Keep out of Git and PR attachments |
| --- | --- |
| Code you wrote, original documentation, and third-party code with its licence and attribution | Game executables such as `EBOOT` or `eboot.bin`, PKG/PFS pieces, extracted `param.sfo` or `param.json`, `sce_sys` contents, and game or console firmware `.sprx`, `.prx` and other libraries |
| Format and interoperability facts in your own words, including addresses, offsets, and short guard signatures | Console, game or local install keys and certificates, decompiled or disassembled listings, shader dumps and RenderDoc captures |
| Synthetic fixtures and hashes of known-good inputs | Extracted textures, models, audio, video, card art or catalogues, rosters and content dumps, saves, game text beyond a few words, game screenshots, and links to dumps or ROM sites |
| Version numbers, GPU and driver details, elapsed time, and redacted reproduction steps | User-profile paths, IP addresses, email addresses, account names or PSN IDs, passwords, tokens and other personal data |

Public bug and performance issues may include a small screenshot cropped to the problem. Mask names, IDs, IPs, full paths and tokens. Paste only the relevant, redacted log lines. Keep full albums, screenshots for decoration, raw logs, captures, saves and game files off GitHub.

## Mods

This GitHub repository does not host mod packs. Keep original and modified game files, including mod packs built from them, out of pull requests, issues and their attachments. Use your own copy of the game to test mods.

The launcher's [`docs/mods.md`](https://github.com/ChronoRixun/show-pc-launcher/blob/main/docs/mods.md) documents the mod format, including the `BBMODS1` manifest, the `mod-overlay-v1` capability, how directory redirects merge with the base tree, and why broken packs are skipped.

## Run the content guard

Use Git and Python 3.10 or newer from the repository root.

~~~bash
python tools/check_no_game_content.py --staged
python tools/check_no_game_content.py --all
python tools/check_no_game_content.py --self-test
~~~

`--all` checks the tracked Git index. Stage additions and updates first. To check a specific file on disk, pass its path in place of a flag. To run the staged check automatically, install [pre-commit](https://pre-commit.com/) and run `pre-commit install`. GitHub Actions runs the full check and the self-test.

Run the staged check before every commit. The guard looks for common signals. Review the staged content and its provenance yourself. An allowlist change needs maintainer review and names the rule, exact path, SHA-256 of the reviewed Git blob and a reason.

## Questions

For setup help, mod questions and discussion, join [The Show PC Community on Discord](https://discord.gg/uJ729Q9TYJ). Use the GitHub issue forms for reproducible problems or performance reports. Open [LEGAL.md](LEGAL.md) for rights-holder concerns.

## Resumen en español

Puedes informar de errores y hacer preguntas en español. Para un arreglo que sirve en ambas versiones, abre un PR hacia `stable-0.2` (Stable) y otro hacia `main` (Beta). Enlaza los dos.
Crea un fork y una rama para tu cambio. Ejecuta las pruebas aplicables y el control de contenido (`--staged` y `--all`) antes de abrir el PR. Tu contribución conserva tu nombre y aparece en el registro de cambios.

Este repositorio acepta código y documentación. Mantén los archivos del juego, originales o modificados, fuera de los PR, las incidencias y sus archivos adjuntos. Esto incluye los paquetes de mods creados a partir de archivos del juego. Tampoco adjuntes volcados, claves ni datos personales. En un reporte público puedes adjuntar una captura recortada que muestre el fallo y unas líneas del registro, con los datos personales ocultos. Para pedir ayuda, entra en [el Discord de la comunidad](https://discord.gg/uJ729Q9TYJ).
