# Local server

`olserver.py` runs the local server with `progress_file.py`, `roster_decode.py`, `card_import.py`, and `manual_mode.py` beside it. Only the standard library is required. Pillow can convert imported pictures when available. The server makes its own certificate authority and server certificate on first use.

```text
python olserver.py run --install <install folder>         listen on 127.0.0.1:10000 and 10080
python olserver.py selftest --install <install folder>    codec and TLS round trip against itself
python olserver.py gen-certs --install <install folder>   make this install's certificate authority and server certificate
python olserver.py build-roster --install <install folder>  build the card pool and roster data from the game folder
python olserver.py import-cards --install <install folder> --pictures   optional special-card import
```

## Manual mode (no launcher)

Extract the whole native portable ZIP into a new folder on 64-bit Windows. From that folder, use the Windows wrappers to stage the bundled runtime and set up a fresh install from unpacked game folders. See the ZIP's `manual/README.txt` for details.

```text
manual\setup.cmd <install> <unpacked 1.00 folder> [unpacked 1.21 folder]
manual\import-cards.cmd <install>
manual\play.cmd <install> [--fullscreen] [--resolution 720|1080] [--name <player name>]
```

Importing cards is optional. Setup verifies the game files and writes an install record the launcher can use. Play prepares the game files on first launch, starts the server and then the native engine, and shuts down the session when the game exits or you press Ctrl+C. The Linux wrappers are retired for this release.

Play defaults to a 1080p window. Use `--resolution 720` for a 720p window or `--fullscreen` to use the desktop dimensions. `--name "Player One"` sets the local player name, which defaults to `Player`. Diamond Dynasty shows the server's fixed account name.

## Running it for an install

With `--install` the server uses the layout the launcher creates and nothing else:

| What | Where |
|---|---|
| The game folders | read from `data/games/CUSA35521/game.json`, the record the launcher writes at setup |
| Game saves and settings | `data/profiles/default/engine/` |
| Diamond Dynasty progress, certificates and keys, content cache | `data/profiles/default/server/` |
| Optional special-card import | `data/import-cache/` |
| Logs | `data/logs/` |
| Reply files and the message table | `replies/` and `tables/` beside `olserver.py` |

A missing record, a game folder that has moved, or missing reply files or table stop it with a one-line message. `run` creates the certificates on first use. Play passes the engine the path to the install's `ca.pem`.

Without `--install` the file uses the folder layout of the development tree it was written in; that mode is for development only.

## Launcher arguments

For online Play, pass `--stop-file=<absolute path>` as one argument to `run`. Choose a dedicated
file outside the runtime. Long Windows paths with the `\\?\` prefix work. The server deletes a
leftover file before listening. A relative, empty, repeated or split argument, or a failure to
clear the file, exits with code 1. Omit it for Prepare and all other commands.

After the listeners are ready, create the file to request a stop. The server checks once a
second and ignores the contents. It closes both listeners, refuses new matches and searches,
and gives pending reports and settlement polls up to 45 seconds together. It exits with code 0
as soon as shutdown completes, within 65 seconds of the request. Allow the full budget before
terminating the process. Without the argument there is no file watcher.

Online Rated, DD Casual, DD Friend, Ranked, Events and Battle Royale keep their normal result
and reward rules. Each match ID can pay once. Friend requires a final verdict and a local
record. Pending Casual results pay nothing. Exit code 0 confirms shutdown even if a result
remains unresolved. Check the server log for `stop: unsettled` with the match ID, mode and reason.

Pass `--online=off` to `run` to disable online play for that process, even when
`server/pvp.json` has `"enabled": true`. The file stays unchanged. Pairing and friend presence
stay off, searches go unanswered, and Battle Royale returns its usual disabled error. With the
same flag, `friend-runtime-env` prints no account settings and exits 1. Without the flag,
both commands use their usual configuration. An enabled Friend setup prints the two environment
values and exits 0. Only the single argument `--online=off` is valid. Other values, including
`--online=on`, are usage errors (exit 1). The launcher cannot enable a disabled installation.

## Diamond Dynasty Play vs. Friends

Add `"dd_friend"` to the `modes` array in the enabled `pvp.json` beside the installed server.
The pairing service needs presence and notes support and the squad policy for `CUSA35521.dd_friend`.
Both installations use the same pairing hostname and compatible game and runtime files. Each has its
own profile and its own `pvp-friend-key` in the profile's server folder.

In each copy's environment, choose a distinct `BB_USER_NAME` of 3–16 letters, digits, underscores
or hyphens. From that copy's installed server directory, run
`python olserver.py friend-runtime-env --install <install folder>`. It prints the name and decimal
`BB_LOCAL_ACCOUNT_ID` for that copy. Use both values for the local server and the matching engine.
The account ID is stable for that installation and pairing hostname.

The challenger waits in a queue scoped to the invitation UUID and innings. The other player's
invite search accepts it. Friend results settle in their own history, with Season XP and Parallel XP
for a confirmed finish.

## Cards

In an install the cards come from the game folder: on first start (or with `build-roster`) the server reads the roster files of the base game and writes the player records, looks, pitch data and one base card per player (2,790 Live cards) into the install's server data folder, with an index of the player pictures found in the base game and, if set up, the 1.21 update. A new player starts with a full 26-man squad of Common cards and 5,000 Stubs; the rest are earned with packs, exchanges and programs.

`import-cards` is the optional special-card import the launcher's **Import special cards** button runs. It asks the publisher's public website for the card list (165 pages, at least 750 ms apart, generic user agent, retries with backoff) and, with `--pictures`, only the pictures neither game edition has. Pages and pictures go to `data/import-cache/<date>/`; an interrupted import resumes, and the server uses the newest complete one at its next start. Special cards are matched to roster players by name, team, jersey numbers, handedness, birthplace, size and age; about 1,775 are accepted and about 211 left out as unclear. Their designed art comes from the game folders by item id where present, otherwise from the imported picture (PNG and JPEG are converted to WebP when Pillow is available). An import also makes 40 event packs available in the shop (Chase Packs, Diamond Duos and the Lou Gehrig Day pack); an event pack appears only when all its featured cards were matched. Choice packs are not supported. Exit codes: 0 success, 2 network failure after retries, 1 anything else.

The special-card import has yet to be retested on the native engine.

A program or collection reward that needs the import pays Stubs while the import is missing. `profile.owed_rewards` in the progress file lists these, and the first start with the card there pays the card or pack; the Stubs stay with the player. A save from an older version is looked through once (`owed_rewards_checked`). Team Affinity's captain, secondary and boss packs are listed the same way from now on; older saves only count paid tiers, so nothing is looked up there.

## What is here

| Path | Contents |
|---|---|
| `olserver.py` | Transport, message codec, and every request handler |
| `progress_file.py` | Saves the player's progress safely: retries, a backup, and recovery. It is independent of the game |
| `roster_decode.py` | Reads the game's roster files: player records, looks, pitch data, the disc card pool and picture index |
| `card_import.py` | The optional special-card import and the matching of special cards to roster players |
| `replies/` | Fixed answers for a handful of requests, as XML written for this project |
| `tables/ol-messages.csv` | Names and type ids of the game's message kinds |

## How the code is organised

Reading the file top to bottom: the codec; sign-in and session; the state file; then one section per feature (profile and XP, programs and Team Affinity, squad and cards, inventory and equipment, collections, shop and packs, Mini Seasons, Showdown, Conquest, exchanges), and last the request router and the network loop.

Comments in the handlers cite the place in the game executable where a value is read (for example `0xf0b080`). Those addresses are for version 1.00 of the game.

## Rules the handlers follow

- An unknown request gets a valid, empty answer, never an error.
- Storylines is unavailable on the local server. It returns an unavailable message so the game can handle the request without crashing.
- A change to the player's state and the reward that goes with it are saved in one write.
- If an existing progress file cannot be read, the server retries briefly and leaves it intact if the read still fails.
- A change that cannot be saved is kept in memory and in `state.unsaved.json`, and tried again until it is saved.
- `state.backup.json` is a copy of the last good save. It replaces a damaged or missing `state.json`; a damaged file is kept too. `state.previous.json`, the progress of the last start, is the second choice. A file that can be read is never replaced. To start over, run `start-over --json --install <folder>` while no server runs: it renames the progress and its copies to `...before-reset-<time>` and deletes nothing. By hand: close the game and the launcher, then move every file whose name starts with `state.` to another folder.
- A waiting change is never written over a `state.json` that another program changed in the meantime. It is kept beside it with a date.
- Only one server at a time uses a progress file. It holds `state.lock` (an empty file) until it ends; a second one waits ten seconds and then refuses to start. On a drive without file locks this protection is missing, and the log says so.
- A request that arrives twice has its effect once.
- Nothing that is the only way to earn something is one-time or capped.
