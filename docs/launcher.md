# Launcher, updates and mods

The Windows launchers set up the game and start the native engine and local server. The recommended one is the [show-pc launcher](https://github.com/ChronoRixun/show-pc-launcher#for-players), one launcher with a tile per game; the older [show23-pc launcher](https://github.com/ChronoRixun/show23-pc-launcher#for-players) is still updated. Their player guides have the portable download and setup instructions. This page describes the show23-pc launcher.

## What the launcher is built from

The launcher is adapted from [Ultimate Legends](https://github.com/ChronoRixun/ultimate-legends), which descends from the [CB Servers Launcher](https://github.com/CBServers/cb-launcher) and the [XLabs Launcher](https://github.com/XLabsProject/launcher).

The launcher lives in `show23-pc-launcher` under GPL-3.0. This repository's code stays MIT, and the [native engine](../engine/README.md) in `engine/` is GPL-2.0-or-later.

## The parts and how each is versioned

A working install has four versioned parts. The native portable bundle supplies the runtime that Setup stages into the install.

| Part | Source | Changes when |
|---|---|---|
| Launcher | `show23-pc-launcher` | The launcher or builder changes |
| Game engine | this repository, [`engine/`](../engine/README.md) | A rendering, performance or compatibility fix lands |
| Local server | this repository | Card-mode features and fixes |
| Game profile | this repository | The checks for the supported game files change |

A **game profile** describes the supported game files, including executable checksums. The game runs as version 1.00. Setup accepts 1.21 as an optional source of card pictures.

The manifests record versions, channels, file checksums and compatibility rules. The engine still uses `emulator` as its manifest key and runtime directory name. See the [release manifest format](https://github.com/ChronoRixun/show23-pc-launcher/blob/main/docs/release-manifest.md).

## Update channels

In **Settings > Updates**, Stable selects final native releases and Beta also includes native pre-releases. The page lists the launcher, game engine, server and profile.

Coming from 0.1.x, 0.2.0 and later need a fresh ZIP extraction and install folder once; 0.1.x launchers cannot update to them in place. From 0.2.0 on, launcher updates arrive in place, and a new game engine and server arrive with them: stop Play and choose **Update engine and server** on Home or in **Settings > Updates**. Saves, Diamond Dynasty progress, settings and imported cards stay where they are. **Restore previous engine and server** goes back while the retained version is compatible with your progress.

## The builder inside the launcher

Choose the 1.00 base game and optionally the 1.21 update. Setup verifies unpacked folders in place or uses a player-supplied unpacker to extract packages into staging. See [`builder/README.md`](../builder/README.md) for the checks and install layout.

**Verify Files** checks the game folders and installed runtime while Play is stopped. **Repair runtime** can restore the active runtime from a matching verified bundle.

## Mods

The Mods screen manages local packs under `data/mods/`. It can import a folder or ZIP with a `pack.json`, record which packs are enabled and save their order. Loading packs into the server or game is future work.

### 1. Content packs for the local server

The plan is to let data-only packs supply Showdown tracks, Conquest maps, Programs and pack definitions. The server still needs a schema, validation and loading support. The proposed format groups data by kind and uses each pack's ID to keep its content and player progress separate.

### 2. Rosters and card sets

Proposed roster and card packs would add cards alongside the ones the server builds from the player's game copy.

### 3. Game file overlays

Layering replacement uniforms, stadium textures or audio over the game's files would require engine support.

## What the launcher contacts

- GitHub release listings for the launcher and this repository, and release assets when an update is approved.
- The publisher's public website when the player chooses **Import special cards**.

Start with `-offline`, or enable **Offline mode** in Settings and restart, to disable release checks and card import. See the [launcher privacy notes](https://github.com/ChronoRixun/show23-pc-launcher#privacy).

## Open points

- Whether releases are signed, and by which key.
- The exact schema of content packs, to be written when the first pack is made from the built-in content.
