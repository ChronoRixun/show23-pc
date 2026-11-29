# Roadmap

## Done in 0.1.0

1. **Cards from the player's own game copy.** The server builds the card pool (2,790 Live cards from game version 1.00), the player records, looks, pitch data and a picture index from the game folder, and gives a new player a 26-man starter squad and 5,000 Stubs.
2. **A curated emulator branch.** The [emulator repository's `release` branch](https://github.com/ChronoRixun/show23-pc-emulator/tree/release) carried the game fixes and the local sign-in support for 0.1.x.
3. **The launcher.** Setup from an unpacked folder or, through an unpacker the player supplies, from a package file; Play starts and stops the server and the emulator together; a player name; update channels and a mods screen ([launcher.md](launcher.md)).
4. **Server paths and data.** Started with `--install`, the server takes the game location from the launcher's record and keeps all per-player state under the install's `data/` folder. Its certificates are made in pure Python, so the release needs no other program.
5. **Packaging.** One Windows download with the launcher, the emulator build, the server, an embedded Python, the licence notices and a checksum list; the matching emulator source is named in it.
6. **Optional special-card import.** A button the player presses to fetch the public card catalogue and missing pictures from the publisher's website into their own install, with 40 event packs (Chase Packs, Diamond Duos).

## Done in 0.2.0

- **Native game engine.** A Show 23 version of [mlb_pc](https://github.com/victorgbd/mlb_pc), now in [`engine/`](../engine/README.md), replaces the emulator. It raises in-game frame rates and fixes the distorted triangles on players in close-ups.
- **Windows portable setup and play.** A fresh install stages the bundled engine and server. Both the launcher and Windows command-line Play prepare and start the engine.
- **Progress protection.** The server retries a failed read and leaves existing progress intact if it still cannot read the file.
- **Storylines message.** Opening the unavailable mode now shows a message instead of crashing.

## Done in 0.2.1 to 0.2.8

- **Updates in place (0.2.1).** New engine and server files arrive through the launcher's in-app update and keep saves, Diamond Dynasty progress, settings and imported cards.
- **Missions and programs (0.2.2 to 0.2.3).** Ten repeatable Daily Missions that pay Stubs and XP; the World Baseball Classic, Monthly Awards and Pennant Chase programs, with the WBC Walk-Off and Pennant Clincher Moments; Mini Seasons games count toward goals.
- **Conquest and Showdown (0.2.2).** World Baseball Classic and Pennant Chase Conquest maps next to Batter Up 1, and World Baseball Classic and Pennant Chase Showdowns with their own drafts and finals. Since 0.2.7 a Conquest matchup left by a quit or crash can be played again.
- **Season 1 XP Reward Path (0.2.4).** 40 tiers of Stubs, packs and named player cards, then a bonus every 25,000 XP.
- **Choice packs, a bigger shop and Captains (0.2.4).** 55 choice packs and 138 shop offers; Captain tiers show qualifying-player counts. Since 0.2.6 pack odds and bundles follow the real game.
- **Other Programs (0.2.5 to 0.2.8).** 24 programs, from Charisma, Topps Now, Kaiju, Future Stars and Career Tribute to Moonshot, Father's Day, Charisma Series, Postseason: World Series and Roberto Clemente Day. Each has its own goals and rewards, every goal can be played in Play vs. CPU or Mini Seasons, and every program repeats.
- **Parallels (0.2.3 to 0.2.6).** Hitters and pitchers earn parallel XP; levels 0 to 5 each add +1 to the card's ratings in games.
- **Team Affinity Seasons 1 to 5 (0.2.6 and 0.2.8).** All 30 division programs, with tracks, choice packs and missions that follow the real game, and the Players I to VII Exchanges.
- **Unlock all cards (0.2.6).** An optional setting to build squads from every card in the game.
- **Collections (0.2.7 and 0.2.8).** Lock-in and reward tiers, with Set Collections 1 to 5 holding every card of their set.
- **Reward pictures and Programs countdown (0.2.7).** Reward tracks show the real card and pack art, and the season rolls over every 30 days instead of showing "EXPIRED".

## Done after 0.2.8

- **The show-pc launcher 1.0.0.** One launcher with a tile per game, starting with MLB The Show 23, in its own repository, [show-pc-launcher](https://github.com/ChronoRixun/show-pc-launcher). It imports show23-pc settings and uses the existing install, and its special-card import shows how many pictures are left.
- **The bridge, show23-pc-launcher 0.3.0-beta.1.** On the Beta channel, Home offers the move to the show-pc launcher. The engine and server are unchanged from 0.2.8.
- **Engine source in this repository.** The native engine's source moved into [`engine/`](../engine/README.md); the show-pc launcher 1.0.0 bundles an engine built from it.

## Done in 0.2.10

- **Showdowns (0.2.10).** 23 program and Team Affinity Showdowns from the real game's hub, with elimination tiles, picks per win and a Final that credits its program.
- **Team Affinity corrections (0.2.10).** Seasons 1 to 4 stops and City Connect packs from new recordings; earlier progress moves to the corrected tracks.
- **Home team summary and pitcher parallel XP (0.2.10).** Diamond Dynasty Home shows the team name and squad ratings; quality starts and holds earn pitchers parallel XP.
- **Card import (0.2.10).** The importer counts the pictures it downloads and reuses pictures from an earlier import day.

## Next

- **Head-to-head play started from the game's own menus.** In development; not in a release yet.
- Test on more PC and graphics card configurations and check stutters during play.
- Play a full CPU game start to finish in the native release build, and retest in-game videos.
- **Version 1.21.** The native release plays 1.00 and reads the optional 1.21 update for card pictures. Playing 1.21 remains open.
- **Content packs.** The launcher handles local pack folders and their enabled state. The server still needs to load the pack format for Showdown, Conquest, program and pack data.

## Still open in the card mode

- The special cards the import cannot yet match to a roster player (about 211).
- Showdown moments that can be retried after a loss, and the real ten-run final.
- The Starter Missions panel on Diamond Dynasty Home, which stays empty.
- Playoff games in Mini Seasons, equipment for the created ballplayer, the custom team logo and uniform.
