# Status

This page covers release 0.2.10, the latest show23-pc release. The show-pc launcher 1.0.0 bundles runtime 0.2.9 (the 0.2.8 server with a rebuilt engine) and installs 0.2.10 from Settings > Updates. The Diamond Dynasty table also records earlier play checks from the emulator build.

## The game itself

| Area | State |
|---|---|
| Version 1.00 | Runs on the native game engine. A full CPU game has yet to be checked from start to finish in the release build. |
| Version 1.21 update | Optional source of card pictures. Play uses version 1.00. |
| Frame rate and player models | Higher in-game frame rate than on the emulator build. Distorted triangles on players in close-ups are fixed. First-use shader compilation can cause stutters. |
| Platforms | 64-bit Windows 10 and 11. Testing so far covers one PC with an NVIDIA graphics card. |
| In-game videos | Awaiting a retest on the native engine. |
| Trophies | Unsupported in this release. |

From 0.2.0 on, releases update in place through the launcher and keep saves, Diamond Dynasty progress, settings and imported cards. Coming from 0.1.x, 0.2.0 and later need a fresh ZIP extraction and install folder once; saves and Diamond Dynasty progress start fresh, and the game shows its first-launch tutorial again. The previous release remains available for players who prefer the [0.1.x emulator build](https://github.com/ChronoRixun/show23-pc-emulator/tree/release).

## Diamond Dynasty with the local server (version 1.00)

Diamond Dynasty shows the server's fixed account name. The server leaves existing progress intact if a read fails and shows an unavailable message for Storylines.

In the table, "Seen in the game" marks play checks, most of them first made on the emulator build. "Works since 0.2.x" marks what a later release added or fixed, as its release notes describe. "Built" means the server answers passed tests.

| Feature | State |
|---|---|
| Sign-in, creating a team, home screen | Seen in the game from a fresh 0.1.0 install, with the 26-card Common starter squad and 5,000 Stubs |
| Squad management, card pictures | Seen in the game |
| Play vs. CPU, with the result, XP and Stubs kept | Seen in the game |
| Mini Seasons: schedule, games, standings, goals | Seen in the game. Playoff games are not built. Since 0.2.3 finished and won games count toward missions and program goals; since 0.2.6 each finished game adds 4,000 Team Affinity points. |
| Conquest, first tutorial map: capturing, reinforcing, attacking by simulation or by playing | Seen in the game |
| Conquest: Steal Fans game, moving fans | Seen in the game |
| Conquest: other maps | Works since 0.2.2: World Baseball Classic and Pennant Chase, next to Batter Up 1. A conquered map can be restarted to earn its rewards again. Since 0.2.7 a matchup left by a quit or crash can be played again. |
| Showdown, starter entry: free entry, ten-round draft, a moment, defeat | Seen in the game |
| Showdown: winning a moment, upgrade picks, rallies that start with a runner on second | Built |
| Showdown: World Baseball Classic (final against Camilo Doval) and Pennant Chase (final against Whitey Ford) | Works since 0.2.2, each with its own draft. A final win counts toward the matching program. |
| Showdown: program and Team Affinity boards | Works since 0.2.10: 23 boards from the real game's Showdown hub, each 500 Stubs to enter, with elimination tiles that bank runs toward a Final, hitter and perk picks after each win, and program or Team Affinity credit for a Final win. Stubs, picks and Finals follow the real game where it was recorded; the tile situations are local. |
| Showdown: moments that can be retried after a loss | Not built. Losing a rally ends the run, as in the Starter Showdown. |
| Pack shop: buying with Stubs, opening, the card reveal | Seen in the game. 138 offers since 0.2.4; since 0.2.6 pack odds and bundles follow the real game. |
| Special cards from the optional import, with their designed art | Seen in the game, on the emulator build and on the native engine |
| Event packs (Chase Packs, Diamond Duos) from the optional import | Built: 40 packs listed; buying the last row of a long shop list is unchecked |
| Choice packs | Works since 0.2.4: open one, see the players on offer and pick one. Programs and Team Affinity reward choice packs of their own cards since 0.2.5. Since 0.2.8 a choice pack offers only the exact players it names. |
| Captain cards | Works since 0.2.4: each tier shows the qualifying players you have against the target and ticks the tiers reached; the rating boosts apply in games. |
| Storylines | Unavailable on the local server |
| XP reward path | Seen in the game. Since 0.2.4: 40 tiers of Stubs, packs and named player cards, then a bonus every 25,000 XP. Since 0.2.7 tiers show the real card and pack pictures. Player cards on the path come from the optional import; without it those tiers pay a substitute. |
| Daily Missions | Works since 0.2.2: ten repeatable missions that pay Stubs, and XP since 0.2.3. They are under Programs > Season 1 XP Reward Path > Daily Missions. |
| Diamond Dynasty Home | Since 0.2.10 Home shows your team name and squad ratings, as the real game does after its first-time tutorial. |
| Team Affinity | Works since 0.2.6: Seasons 1 to 5, all 30 division programs open at once. Since 0.2.8 every season's track matches the real game stop for stop, with its choice packs and its Captain, series and Boss missions. 0.2.10 corrects stops from new recordings (Season 1 and 4 rewards, NL West Season 2, City Connect packs) and moves earlier progress to them. |
| Other Programs | Works since 0.2.2. 24 programs in 0.2.8, from World Baseball Classic, Monthly Awards and Pennant Chase to Moonshot, Father's Day, Charisma Series, Postseason: World Series and Roberto Clemente Day. Every goal works in Play vs. CPU and Mini Seasons, and every program repeats. |
| Moments | Works since 0.2.2, inside programs (for example WBC Walk-Off and Pennant Clincher); they can be replayed |
| Parallels | Works since 0.2.3 for hitters' parallel XP, with levels 0 to 5 since 0.2.5. Since 0.2.6 pitchers earn parallel XP too and each level adds +1 to the card's ratings in games. Since 0.2.10 quality starts and holds earn pitchers parallel XP. |
| Collections | Works since 0.2.7: lock cards into Live Series, Sets 1 to 5 and Core, Team Affinity, Finders Keepers, Uniforms and Equipment collections to earn their reward tiers. Since 0.2.8 Set Collections 1 to 5 hold every card of their set in the real game's order. |
| My Inventory: cards, stadiums, equipment, sponsorships, unlockables, perks | Seen in the game (viewing) |
| Team Equipment: bats and socks | Seen in the game (pictures, equipping a bat); whether the bat shows on the field is unchecked |
| Exchanges: trading player cards for packs | Seen in the game. With cards from the game folder, any card outside a squad can be exchanged. |
| Team Affinity Exchanges: Players I to VII | Works since 0.2.8: cards from a division's five clubs trade for Team Affinity points (5,000 to 300,000 points a tier). Only cards you really own, and never the last copy of a card in your squad. |
| Unlock all cards (optional, show23-pc-launcher Settings > Game) | Works since 0.2.6: build squads from every card in the game. It uses its own lineup, and what you earn or buy while it is on stays yours. |
| Community Market, buying Stubs | Deliberately disabled |
| Custom team logo | Not working |
| Playing against other people | Unavailable |

## The launcher (`show23-pc-launcher`)

| Part | State |
|---|---|
| Set up from unpacked game folders | Verifies the folders and records their locations for use in place |
| Set up from packages | Uses the player's unpacker, then verifies and adopts the extracted folders |
| Runtime | Setup stages the bundled native engine and server. Verify Files checks them. Repair runtime uses a matching bundle. |
| Play | Prepares files on the first launch, then runs the local server and native engine. Later launches are quicker. The Windows command-line wrappers use the same install. |
| Settings | Local player name, 720p or 1080p window, fullscreen at desktop size |
| Import special cards | Works on the native engine. With the 1.21 update it usually takes a few minutes; without it, most pictures must be downloaded, so a first import can take about an hour. |
| Updates | Stable and Beta list native releases. From 0.2.1 new engine and server files arrive through the in-app update (**Update engine and server**), keeping saves, progress, settings and imported cards. A 0.1.x launcher cannot update to 0.2.0 in place. |
| Move to the show-pc launcher | Since 0.3.0-beta.1 (now 0.3.0-beta.2), Beta channel only: Home offers the move; both launchers then use the same install folder, and this launcher stays installed. |

## The show-pc launcher (`show-pc-launcher`)

| Part | State |
|---|---|
| 1.0.0 | One launcher with a tile per game, starting with MLB The Show 23: Setup, Play, Diamond Dynasty against the bundled local server, the optional special-card import, mods and engine and server updates. It bundles this repository's server (tag v0.2.8) and an engine built from [`engine/`](../engine/README.md). |
| Coming from show23-pc | **Settings > Import from show23-pc** brings the settings across and uses the existing install where it is, so saves and Diamond Dynasty progress stay as they are. |
| Engine and server updates | Settings > Updates offers newer engine and server sets of this repository (`set-v` releases); 0.2.10 is the first. **Restore previous engine and server** goes back until the newer server has written progress. |
| Import special cards | Shows the card pages, then the pictures with how many are left and about how long. Since server 0.2.10 the count comes from the importer, and pictures from an earlier import day are reused instead of downloaded again. With the 1.21 update it usually takes a few minutes; without it, a first import can take about an hour. Cancel keeps what is done, and later imports fetch only what is new. |

## Where the cards come from

In an install the server builds the card pool from the game copy alone: 2,790 Live cards from the base game's roster, with player photos from the base game and, if set up, the 1.21 update. The optional special-card import adds about 1,775 special cards from the publisher's public website, fetched by the player's own PC; their designed pictures come mostly from the player's own 1.21 update files. About 211 special cards are left out because they could not be matched to a roster player. Nothing in the release contains game files or card art.
