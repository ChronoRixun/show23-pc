# show23-pc

MLB The Show 23 on PC, with a local stand-in for the online card mode.

This project runs your own copy of the PlayStation 4 game *MLB The Show 23* (`CUSA35521`) on a Windows PC through a native game engine based on [mlb_pc](https://github.com/victorgbd/mlb_pc), whose source is in [`engine/`](engine/README.md). It also includes a small server that runs on your own machine and answers the game where the publisher's servers used to, so that Diamond Dynasty and its single-player modes keep working now those servers are gone.

**Status: 0.2.10.** The recommended way to play is the [show-pc launcher](https://github.com/ChronoRixun/show-pc-launcher) 1.0.0, one launcher with a tile per game. Download its Windows native portable ZIP from its [Releases page](https://github.com/ChronoRixun/show-pc-launcher/releases) and follow its [player guide](https://github.com/ChronoRixun/show-pc-launcher#for-players). It bundles this repository's server and the native game engine built from [`engine/`](engine/README.md), and takes newer engine and server sets from this repository's `set-v` releases: **Check for updates**, then **Download** and **Update engine and server** under Settings > Updates install 0.2.10. The older [show23-pc launcher](https://github.com/ChronoRixun/show23-pc-launcher/releases) is still updated: 0.2.8 on the Stable channel, and 0.3.0-beta.2 on the Beta channel offers the move to the show-pc launcher. This repository holds the native game engine's source, the server, the developer tools and the design notes. See [docs/status.md](docs/status.md) for what has been seen working in the game and [docs/roadmap.md](docs/roadmap.md) for what comes next.

## What you will need

- Windows 10 or 11, 64-bit, and a graphics card with Vulkan support and current drivers.
- Your own, legally obtained copy of MLB The Show 23 for PS4 (`CUSA35521`), version 1.00. The optional 1.21 update supplies most special-card pictures.
- If you're setting up from a package file, your own unpacker (`orbis-unpkg.exe` or `ps4-pkg-tool.exe`) and about 60 GB of free disk space for the unpacked copy. An unpacked game folder is used in place.

This repository contains **no game files**: no executables, art, audio, rosters, card data, keys or certificates. Everything the game needs is read from the copy you supply, on your machine. The release download contains no game files and no card art either.

## How it fits together

| Part | Where | Licence |
|---|---|---|
| Launcher: checks your game, sets up the install, prepares game files and starts the engine and server | separate repositories: [`show-pc-launcher`](https://github.com/ChronoRixun/show-pc-launcher) (one launcher with a tile per game) and the older [`show23-pc-launcher`](https://github.com/ChronoRixun/show23-pc-launcher) | GPL-3.0 |
| Local server: plays the part of the game's online service on `127.0.0.1` | [`server/`](server/README.md) | MIT |
| Developer tools: read-only utilities for packages and rosters | [`tools/`](tools/README.md) | MIT |
| Native game engine and preparation scripts: runs the game's own code on Windows with a Vulkan renderer | [`engine/`](engine/README.md) | GPL-2.0-or-later |

### Folders and licences

| Folder | What it holds | Licence |
|---|---|---|
| [`engine/`](engine/README.md) | The native game engine: the source of the `bb-probe.exe` the launcher ships, its preparation scripts and build script. It is based on [mlb_pc](https://github.com/victorgbd/mlb_pc) and keeps that project's licence and credits. Third-party libraries it uses are git submodules or keep their own licence files. | GPL-2.0-or-later ([`engine/LICENSE`](engine/LICENSE)) |
| [`server/`](server/README.md) | The local server and its authored content | MIT ([`LICENSE`](LICENSE)) |
| [`tools/`](tools/README.md) | Read-only developer utilities | MIT ([`LICENSE`](LICENSE)) |
| [`builder/`](builder/README.md), [`docs/`](docs/) | Notes on the Set up flow, the design and the rules for this repository | MIT ([`LICENSE`](LICENSE)) |

The top-level [`LICENSE`](LICENSE) covers everything outside `engine/`.

More detail is in [docs/architecture.md](docs/architecture.md). Updates, the Stable and Beta channels and mods are described in [docs/launcher.md](docs/launcher.md).

## Set up and play

1. Extract the entire `*-win64-native-portable.zip` into a new folder. Keep `show23-pc.exe` and the `show23-pc` folder together.
2. Run `show23-pc.exe`, choose **Set up**, select your game files and pick a fresh install folder. You can reuse your unpacked game files.
3. Press **Play**. The first launch prepares game files and can take a few minutes. Later launches are quicker. Closing the game also stops the local server.

These steps are for show23-pc-launcher. With the show-pc launcher, extract its ZIP, run `show-pc.exe` and choose **Set up**, or **Settings > Import from show23-pc** if you already use show23-pc.

From 0.2.0 on, new engine and server files arrive through the launcher's in-app update (**Update engine and server** on Home or in **Settings > Updates**), and saves, Diamond Dynasty progress, settings and imported cards stay where they are.

For players coming from 0.1.x: those launchers cannot update to 0.2.0 or later in place. 0.2.0 and later need a fresh download and a new install folder once; game saves and Diamond Dynasty progress start fresh, and the game shows its first-launch tutorial again. The 0.1.x releases used the [shadPS4 emulator build](https://github.com/ChronoRixun/show23-pc-emulator/tree/release) and remain available from the launcher Releases page.

**Settings** lets you choose a local player name, a 720p or 1080p window (1080p by default), or fullscreen at your desktop size. Play always runs game version 1.00. The optional 1.21 update is used for card pictures.

Games run at a higher frame rate than on the emulator build, and the distorted triangles seen on players in close-ups are fixed.

## Diamond Dynasty

- **Sign-in** uses the server's fixed account name. You start with a 26-player squad of Common cards built from the game's own roster and 5,000 Stubs.
- **Modes and features:** Play vs. CPU with results, XP and Stubs kept; ten repeatable Daily Missions and the 40-tier Season 1 XP Reward Path; Mini Seasons; Conquest (Batter Up 1, World Baseball Classic and Pennant Chase maps); Showdown (Starter, World Baseball Classic, Pennant Chase); Moments, which can be replayed; Team Affinity Seasons 1 to 5, with all 30 division programs; 24 Other Programs, from World Baseball Classic, Monthly Awards and Pennant Chase to the later Moonshot, Father's Day, Charisma Series, Postseason: World Series and Roberto Clemente Day; choice packs; the pack shop paid for with Stubs; Exchanges, including Team Affinity's Players I to VII; Captains, with qualifying-player counts and rating boosts; parallel XP and levels; Collections, including Set Collections 1 to 5; inventory and team equipment.
- **Authored content:** missions, programs, Moments, Conquest maps and Showdowns are data files in `server/content/CUSA35521/<revision>/`, checked when the server starts; the server refuses to start with a clear message if a file is invalid.
- **Optional special-card import:** the launcher can fetch the card list and missing pictures from the publisher's public website on request.

If an existing progress file cannot be read, the server leaves it intact. Storylines is unavailable on the local server and now shows a message instead of crashing. The Community Market and buying Stubs remain switched off. The server runs on your own PC and supports single-player play only.

## Where your files are

| What | Where inside the install |
|---|---|
| Game saves and settings | `data/profiles/default/engine/` |
| Diamond Dynasty progress and this install's certificates | `data/profiles/default/server/` |
| Optional special-card import | `data/import-cache/` |
| Preparation, engine, server and card-import logs | `data/logs/` |

Back up `data/profiles/` and `manifests/` to keep your progress and runtime records.

## Manual mode (no launcher)

From the freshly extracted portable release, follow `manual/README.txt`. Run `manual\setup.cmd <install> <base> [update]` with unpacked game folders, then `manual\play.cmd <install> [--fullscreen]` to start the native engine and local server. You can select the same install in the launcher later. The Linux command-line wrappers are retired for this release.

## Known limits

- Testing so far covers one PC with an NVIDIA graphics card.
- Shaders compile on first use, so the first few minutes of play can stutter.
- A full CPU game has not yet been played from start to finish in the release build.
- Trophies are unsupported in this release.
- In-game videos have yet to be retested on the native engine.
- A first special-card import without the 1.21 update downloads thousands of pictures and can take about an hour.

The card import is optional and uses the publisher's public website from the player's own PC. Players should be aware of that site's terms before using it.

## Reporting problems

Problems with setup, Play or the card import: issues for the [show-pc launcher](https://github.com/ChronoRixun/show-pc-launcher/issues) or [show23-pc-launcher](https://github.com/ChronoRixun/show23-pc-launcher/issues), whichever you use. Problems inside Diamond Dynasty (a screen that will not load, a reward that is wrong): [issues here](https://github.com/ChronoRixun/show23-pc/issues), with the newest `server-*.log` from the install's `data/logs/` folder.

## Credits

- [mlb_pc](https://github.com/victorgbd/mlb_pc) by victorgbd and its contributors is the basis of the native game engine in [`engine/`](engine/README.md), which lists the changes for Show 23 and the projects mlb_pc builds on. Releases up to 0.2.8 name the earlier home of that source, the `show23` branch and tags of the fork [ChronoRixun/show24-pc](https://github.com/ChronoRixun/show24-pc) (formerly `ChronoRixun/mlb_pc`).
- [shadPS4](https://github.com/shadps4-emu/shadPS4) and its contributors: the native engine's renderer and shader recompiler are built on shadPS4 (through mlb_pc), and the 0.1.x releases ran the game on a shadPS4 build.
- The launcher is adapted from [Ultimate Legends](https://github.com/ChronoRixun/ultimate-legends), which descends from the [CB Servers Launcher](https://github.com/CBServers/cb-launcher) and the [XLabs Launcher](https://github.com/XLabsProject/launcher).
- [showdd.io](https://www.showdd.io/), a community card database, was a reference during research for which cards past Chase Packs and Diamond Duos featured. The server does not use it.
- The package carries third-party notices, including for its LGPL-2.1-or-later build of FFmpeg. The portable version folder contains `LICENSES/engine/SOURCE.txt` for the corresponding engine source. Python and Pillow carry their notices with the server files. See the [bundled software list](https://github.com/ChronoRixun/show23-pc-launcher#bundled-software).

## Legal

This is an unofficial fan project. It is not affiliated with, endorsed by or connected to Sony Interactive Entertainment, San Diego Studio, Major League Baseball, the MLB Players Association or the shadPS4 project. *MLB The Show* and related names are trademarks of their owners and are used here only to say what the software works with.

You must own the game. Do not ask for, and do not post, game files, keys or accounts in this repository's issues or discussions. See [docs/publishing-rules.md](docs/publishing-rules.md) for what is never accepted into the source tree.

The code in this repository is released under the [MIT licence](LICENSE), except the native game engine in [`engine/`](engine/), which is GPL-2.0-or-later ([`engine/LICENSE`](engine/LICENSE)). The launcher is GPL-3.0.
