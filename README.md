# show23-pc

**Play MLB The Show 23 on Windows.** Get [The Show PC Launcher](https://github.com/ChronoRixun/show-pc-launcher/releases/latest) and use your own PS4 copy. It sets up the game and keeps it up to date.

Play Diamond Dynasty solo on **Stable** or **Beta**. Choose **Beta** for [head-to-head games online](#head-to-head-beta). See [Releases](https://github.com/ChronoRixun/show23-pc/releases) for the latest version of each and the changes in each update.

For help or a match, join [The Show PC Community](https://discord.gg/uJ729Q9TYJ) on Discord. Show 23 and Show 24 players share **#find-a-match**.

## What you will need

- Windows 10 or 11, 64-bit, and a graphics card with Vulkan 1.3 and current drivers.
- Your own, legally obtained copy of MLB The Show 23 for PS4 (`CUSA35521`), version 1.00. The optional 1.21 update supplies the Storylines videos and special-card pictures. Beta also uses it for the original Showdown pictures.
- If you're setting up from a package file, your own unpacker (`orbis-unpkg.exe` or `ps4-pkg-tool.exe`) and enough free disk space for the unpacked copy. An unpacked game folder is used in place.

This repository contains **no game files**: no executables, art, audio, rosters, card data, keys or certificates. Everything the game needs is read from the copy you supply, on your machine. The release download contains no game files and no card art either.

## How it fits together

The [engine](engine/README.md) runs the game on Windows. The [local server](server/README.md) keeps your Diamond Dynasty progress on your PC. The [launcher](https://github.com/ChronoRixun/show-pc-launcher) is a separate GPL-3.0 project.

For [contributions](CONTRIBUTING.md), use `stable-0.3` for Stable fixes and `main` for Beta. These branches are for development. For the exact source of a release, use the version tag named in its [release notes](https://github.com/ChronoRixun/show23-pc/releases).

### Folders and licences

| Folder | What it holds | Licence |
|---|---|---|
| [`engine/`](engine/README.md) | The native game engine: the source of the `bb-probe.exe` the launcher ships, its preparation scripts and build script. It is based on [mlb_pc](https://github.com/victorgbd/mlb_pc) and keeps that project's licence and credits. Third-party libraries it uses are git submodules or keep their own licence files. | GPL-2.0-or-later ([`engine/LICENSE`](engine/LICENSE)) |
| [`server/`](server/README.md) | The local server and its authored content | MIT ([`LICENSE`](LICENSE)) |
| [`pvp-service/`](pvp-service/README.md) | The public pairing and relay service for head-to-head matches (it runs on a server, not on your PC) | MIT ([`pvp-service/LICENSE`](pvp-service/LICENSE)) |
| [`tools/`](tools/README.md) | Read-only developer utilities | MIT ([`LICENSE`](LICENSE)) |
| [`builder/`](builder/README.md), [`docs/`](docs/) | Notes on the Set up flow, the design and the rules for this repository | MIT ([`LICENSE`](LICENSE)) |

The top-level [`LICENSE`](LICENSE) covers everything outside `engine/` and `pvp-service/`, which carry their own.

See the [architecture notes](docs/architecture.md) for more detail.

## Set up and play

1. Extract the entire Windows portable ZIP into a new folder and run `show-pc.exe`.
2. On the MLB The Show 23 tile, choose **Set up**, select your game files and pick a fresh install folder. You can reuse your unpacked game files. Already using show23-pc? Use **Settings > Advanced > Import from show23-pc** instead.
3. Press **Play**. The first launch prepares game files and can take a few minutes. Closing the game also stops the local server.

To update, open **Settings > Updates** for MLB The Show 23. Choose **Check for updates**, then **Download** and **Update engine and server**. Updates keep your saves, Diamond Dynasty progress, settings and imported cards.

To add the optional 1.21 update later, open the game's **⋯** menu, choose **Set up again** and select the update folder separately from the base game. Play uses game version 1.00. For display options, press **Insert** or **L3 + R3** in the game and open **Display**.

The older show23-pc launcher no longer gets these updates. If you still use a 0.1.x emulator release, start with a fresh install folder. Your saves and Diamond Dynasty progress start over.

## Diamond Dynasty

- **Sign-in** uses the server's fixed account name. You start with a 26-player squad of Common cards built from the game's own roster and 5,000 Stubs.
- **Modes and features:** Play vs. CPU with results, XP and Stubs kept; ten repeatable Daily Missions and the 40-tier Season 1 XP Reward Path; Mini Seasons; Conquest (Batter Up 1, World Baseball Classic and Pennant Chase maps); Showdown (Starter, World Baseball Classic, Pennant Chase); Moments, which can be replayed; Team Affinity Seasons 1 to 5, with all 30 division programs; 24 Other Programs, from World Baseball Classic, Monthly Awards and Pennant Chase to the later Moonshot, Father's Day, Charisma Series, Postseason: World Series and Roberto Clemente Day; choice packs; the pack shop paid for with Stubs; Exchanges, including Team Affinity's Players I to VII; Captains, with qualifying-player counts and rating boosts; parallel XP and levels; Collections, including Set Collections 1 to 5; inventory and team equipment.
- **Authored content:** missions, programs, Moments, Conquest maps and Showdowns are data files in `server/content/CUSA35521/<revision>/`, checked when the server starts; the server refuses to start with a clear message if a file is invalid.
- **Optional special-card import:** the launcher can fetch the card list and missing pictures from the publisher's public website on request.

The optional 1.21 update lets you watch all eight Negro Leagues stories. The episodes are videos only. The Community Market and buying Stubs are unavailable.

## What Beta adds

- **Saves.** The game writes the new save beside the old one and replaces the old one when the new one is complete. If it can't read or write a save, it shows a message.
- **Road to the Show.** When you pitch, the game now avoids counting a batter twice after **Show Sim Screen** or **Next Appearance**. This fixes the game log and pitch count for new games.
- **March to October.** Reward Gates pay into your team's Season 5 Team Affinity program. We've seen the first gate pay in the game.
- **Diamond Dynasty.** Press **Triangle** on a choice pack you own to see its downloaded cards. After an offline game, the Rewards page shows new XP Reward Path rewards and names the cards and packs you earned from other programs. You can save up to four squads and switch between them.
- **Starting over.** With launcher 1.9.16-beta.8 or later, the game's tile menu offers **Start over in Diamond Dynasty**. This resets cards, Stubs, squads, programs, profile level and online records. It keeps your old progress separately and leaves careers, Franchise saves and settings in place.

## Head-to-head (beta)

Online matches require Beta. Both players need the same game update.

**How to play**

1. Both players choose **Beta** under **Manage updates** for MLB The Show 23. Then choose **Check for updates**, **Download** and **Update engine and server**.
2. Both players turn off **Offline mode** and all mods. On the Show 23 page in the launcher, switch on **Play online**, then press **Play**. If you also play March to October, read the [note about its Bonus XP](#known-issues) first. For MLB teams, choose **Play Now > Online Rated**, pick your team and confirm. For Diamond Dynasty, choose **Diamond Dynasty > Play > Online Modes**, then select **Casual > 1 vs 1**, **Ranked > 1 vs 1 (Solo)**, **Events** or **Battle Royale**. To play someone you know, see [Play vs. Friends](#play-vs-friends).
3. When another player searches in the same mode, the game pairs you, shows the lineups and starts the match.

**How it works.** A [pairing service](pvp-service/README.md) finds an opponent and relays match traffic. For Diamond Dynasty it also exchanges team details. You can play without forwarding ports.

The examples below describe earlier tests. See the release notes for testing on your version.

**Online Rated (1 vs 1, MLB teams) — Tested**

- Online Rated with MLB teams, started from the game's own menus and played through the relay between two PCs on the same home network, including long games into extra innings.
- Pausing and substitutions on either side.
- A forfeit offered by the game after the other side stopped responding, accepted, with both servers recording the same result.
- Two copies on one PC, through the relay: a short game played to its final out, with the same final score on both and the result recorded the same way by both servers; a quit was settled the same way.

**Diamond Dynasty Casual (1 vs 1, your own squads) — Tested**

- Two PCs played one inning in sync, each with its own squad. Both saw the same lineups and score.
- In a separate test, one player quit after a full inning. Both sides recorded the result once and the winner received the match rewards once, including when the result was sent again.
- A finished game pays each player 200 Stubs plus gameplay XP.
- The home player's ballpark selection applies to both players.

**Ranked Seasons (1 vs 1, your own squad)**

- Two PCs on the same network played one scoreless inning with different squads. A quit settled on both. The winner rose to 200 and received two ladder packs and 600 ladder Stubs. The other player fell to 150 and received one ladder pack and 100 ladder Stubs.
- Your rating starts at 175. A win adds 25 and a loss subtracts 25, with a floor of zero. The first local season closes December 31, 2037 at 2 PM Eastern. Seasons close at the same time each December 31 after that.
- The Stubs on the rating reward bars pay out on top of the displayed items.

**Events (1 vs 1, eligible squad)**

- Two PCs on the same network registered their own Moonshot squads in the game. A quit during the first inning settled on both and gave the winner three Events Rewind packs.
- The same event rotates for everyone at midnight UTC each Monday. The order is **Moonshot: Forever**, **April Monthly Awards**, **Kaiju, Part 1**, then **Career Tribute**.
- Each event keeps its own cumulative wins and rewards. At changeover, entries in the previous event forfeit. A match already underway can finish and earn that event's rewards before its entry closes. Earned rewards stay in your inventory.

**Battle Royale (1 vs 1, drafted squad)**

- Two PCs on the same network drafted different squads in the game. A quit during the first inning settled on both and gave the winner one Battle Royale program point. That match left both runs open.
- Draft 26 players in the game. A run ends at two losses or 12 wins, and run rewards pay out when it ends.
- The 12–0 pack uses the 30-card Flawless Rewind pool as its local stand-in.

### Play vs. Friends

Switch on **Play online** for MLB The Show 23 in the launcher.

1. Both players are online in the launcher on the **Beta** channel. Your friend shows up in **Diamond Dynasty > Play > Online Modes > Play vs. Friends**.
2. Send your friend a challenge. They accept it from **My Profile > Game Challenges**.
3. The player who sent the challenge picks the stadium. A quit or a friendly quit settles the result for both players. A friendly quit counts as no contest, with no rewards and no change to records.

- Tested in one session through the pairing service, on two PCs on different networks (one on home Wi-Fi, one on a phone hotspot), with the game's default settings. The challenge, the lobby, the stadium pick, the first pitches and a quit settled the same way on both. A full game was not played.
- The player who accepts sees a blank postgame summary after a quit. The result is saved correctly.
- Diamond Dynasty challenges have no **Decline** button. Back out with **Circle** to leave it.

**Limits.** The Beta supports one-on-one matches. Co-op and chat are unavailable. Distance can affect lag, and maintenance can interrupt play.

Please report how your matches go with the **Head-to-head (beta)** issue form, including when it worked. To find an opponent, post in **#find-a-match** on [Discord](https://discord.gg/uJ729Q9TYJ).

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

## Known issues

- **Saves:** keep a backup and quit from the game menu. If a save is missing, close any program using it and restart the game. Avoid **Start New** while the save is missing. If March to October offers **Delete Files**, close the other program and retry **Save Progress & Exit**.
- **March to October:** if you started campaigns with different **Play online** settings, use each campaign's original setting for Bonus XP. Stable still lacks Reward Gate payouts.
- **Graphics:** the first few minutes can stutter while shaders compile. In Beta, the game draws at 1920 × 1080. Upscaling and frame generation are unavailable.
- Trophies are unsupported. See the [release notes](https://github.com/ChronoRixun/show23-pc/releases) for other issues specific to your update.

## Reporting problems

Use the [issue forms here](https://github.com/ChronoRixun/show23-pc/issues/new/choose). For quick questions, ask on [Discord](https://discord.gg/uJ729Q9TYJ). Each form asks for the details that help:

- **Something broke in the game:** a crash, a freeze, a graphics problem, or a Diamond Dynasty screen that will not load.
- **Head-to-head (beta):** how a match went, good or bad.
- **Wrong reward or content:** a program, mission, pack or reward that differs from the real game.

Report setup, launch and card import problems to the [launcher project](https://github.com/ChronoRixun/show-pc-launcher/issues).

Check the newest `server-*.log` and `engine-*.log` from the install's `data/logs/` folder. Share only relevant lines and remove personal details before posting.

## Credits

- Fastball by samuel (sam110411, MIT) informed the idea of granting Road to the Show equipment packs from client mission IDs. The local receipt and inventory design draws on Show 26.

- [mlb_pc](https://github.com/victorgbd/mlb_pc) by victorgbd and its contributors is the basis of the native game engine in [`engine/`](engine/README.md), which lists the changes for Show 23 and the projects mlb_pc builds on. The earlier home of that source was the `show23` branch and tags of the fork ChronoRixun/show24-pc (formerly `ChronoRixun/mlb_pc`).
- [shadPS4](https://github.com/shadps4-emu/shadPS4) and its contributors: the native engine's renderer and shader recompiler are built on shadPS4 (through mlb_pc), and the 0.1.x releases ran the game on a shadPS4 build.
- The launcher is adapted from Ultimate Legends, which descends from the CB Servers Launcher and the XLabs Launcher.
- showdd.io, a community card database, was a reference during research for which cards past Chase Packs and Diamond Duos featured. The server does not use it.
- The package carries third-party notices, including for its LGPL-2.1-or-later build of FFmpeg. The portable version folder contains `LICENSES/engine/SOURCE.txt` for the corresponding engine source. Python and Pillow carry their notices with the server files.

## Legal

This is an unofficial fan project. It is not affiliated with, endorsed by or connected to Sony Interactive Entertainment, San Diego Studio, Major League Baseball, the MLB Players Association or the shadPS4 project. *MLB The Show* and related names are trademarks of their owners and are used here only to say what the software works with.

You must own the game. Do not ask for, and do not post, game files, keys or accounts in this repository's issues or discussions. See [docs/publishing-rules.md](docs/publishing-rules.md) for what is never accepted into the source tree.

The code in this repository is released under the [MIT licence](LICENSE), except the native game engine in [`engine/`](engine/), which is GPL-2.0-or-later ([`engine/LICENSE`](engine/LICENSE)). The launcher is GPL-3.0.
