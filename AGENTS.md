# Agent guidance for MLB The Show 23 PC

These instructions apply to work in this repository and to pull-request review.

## Sources of truth

Start with [README.md](README.md), [engine/README.md](engine/README.md), [server/README.md](server/README.md), [architecture](docs/architecture.md), [protocol](docs/protocol.md) and [publishing rules](docs/publishing-rules.md). On `main`, also read `pvp-service/README.md` before changing pairing, relay or results. Follow the paths on the branch you are changing.

Use `stable-0.2` for Stable and `main` for Beta. Open a PR against each branch for a fix that applies to both. Link the two PRs and test each branch separately. For a Beta-only change, target `main` and explain which Beta feature it affects. Preserve source credits, third-party notices and licence boundaries.

## Content and privacy

Use the [contribution rules](CONTRIBUTING.md#what-belongs-in-git) for every file, test, log and attachment. Keep all game and firmware content, keys, disassembly/decompiler output, shader dumps, captures, game text beyond a few words, and personal data outside the tree. Use synthetic fixtures and document observable formats and behaviour in your own words. Keep original and modified game files, including mod packs built from them, out of this repository's pull requests, issues and attachments. See the [mod contribution rules](CONTRIBUTING.md#mods) and the launcher's [mod format documentation](https://github.com/ChronoRixun/show-pc-launcher/blob/main/docs/mods.md).

Run `python tools/check_no_game_content.py --staged` before every commit and review the staged content and its provenance yourself. Review exact-path allowlist entries against the Git blob and its provenance.

## Implementation and review

- Review guest instruction and shader translation semantics, synchronization, resource lifetime, Vulkan feature gates and VRAM use. Check Pascal and Turing fallback paths as well as newer GPUs.
- Preserve server save and progression compatibility, content revision pinning, message order and protocol encodings. Use synthetic fixtures for old profiles and repeated or interrupted writes.
- On Beta, review pairing, match handoff and result settlement across both clients and across reconnects. Use isolated local fixtures for protocol checks.

Review the code along its normal call paths. For a finding, give the file and line, trigger and consequence. Keep test data synthetic and report the tests, skips and remaining uncertainty. Get the maintainer's approval for publishing, releases, deployment, desktop testing or game launches.

## Validation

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

~~~bash
python tools/check_no_game_content.py --self-test
python tools/check_no_game_content.py --staged
python tools/check_no_game_content.py --all
~~~
