<div align="center">

# tvdb-provider

**A Plex metadata provider for TheTVDB, including its DVD, absolute and other episode orders.**

From 3 December 2026, Plex no longer uses TheTVDB. This brings it back as a custom metadata provider (PMS 1.43.0 and later), using your own TheTVDB API key.

[![GitHub last commit](https://img.shields.io/github/last-commit/o51r15/TheTVDB-Provider)](https://github.com/o51r15/TheTVDB-Provider)
[![Build](https://img.shields.io/github/actions/workflow/status/o51r15/TheTVDB-Provider/build.yml?label=build)](https://github.com/o51r15/TheTVDB-Provider/actions)
[![GHCR](https://img.shields.io/badge/ghcr.io-tvdb--provider-blue?logo=docker&logoColor=white)](https://github.com/o51r15/TheTVDB-Provider/pkgs/container/tvdb-provider)
[![Plex](https://img.shields.io/badge/plex-1.43%2B-e5a00d.svg)](https://www.plex.tv/)
[![Python](https://img.shields.io/badge/python-3.9%2B-3776ab.svg?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

</div>

---

## Why

From 3 December, Plex's built-in TheTVDB agent no longer works, and shows that use it stop getting new episodes. Most libraries won't notice, since aired order is also available from TMDB. DVD and absolute order are different. In Plex they only ever came from TheTVDB, and Plex hasn't said when its TMDB replacement (episode groups) will ship or whether it will cover the same orders. Anime and DVD-order collections are the libraries that lose out.

TheTVDB's API isn't going away. Plex's licence to it is. With your own key the data is still there, and this provider serves it to Plex.

## What it does

Plex sends a match request with whatever it knows about a show: title, year, filename, sometimes an id. The provider looks the show up on TheTVDB v4 and returns the show, its seasons and episodes, with titles, summaries, air dates, runtimes, cast and crew, genres, posters, season posters, backgrounds, logos and episode stills.

Each show also tells Plex which TheTVDB episode orders it has. Plex lists them under the show's **Edit → Advanced → Episode ordering**, the same place the built-in agent put them, and you pick one per show.

Firefly is a good test, because its orders differ:

| Episode ordering | Season 1 starts with | What you get |
|---|---|---|
| TheTVDB (Aired Order) | The Train Job | 14 episodes, 6 specials in season 0 |
| TheTVDB (DVD Order) | Serenity | 14 episodes, 3 specials in season 0 |
| TheTVDB (Absolute Order) | Serenity | One run of 15. TheTVDB counts the 2005 film as number 15 |

The menu for each show only lists the orders that have episodes. TheTVDB sometimes has an order that stops short of the show, and if you pick one of those, the episodes it's missing come up without metadata. Set `TVDB_FULL_ORDERS_ONLY=true` to only list orders that include every episode released so far.

## Features

- Per-show episode ordering through Plex's own menu: aired, DVD, absolute, alternate, regional, alternate DVD and alternate 2, whichever the show has
- Season types and artwork types read from TheTVDB's live lists, not a hardcoded table
- Each library gets its own language, taken from the library's settings in Plex: show and episode titles, summaries, posters and the Fix Match list. A German library and an English one can share the same provider
- Age ratings for the library's certification country, so a UK library gets the UK rating for a show and a US library the US one
- Posters ranked by the library's language first, then by TheTVDB's community score. Textless art is preferred over the wrong language
- Season posters matched to the order you picked
- Cast thumbnails from TheTVDB's character images, or the actors' own photos with `TVDB_CAST_IMAGE_TYPE=person`, the way Plex's built-in TheTVDB agent showed them
- Directors, writers and producers under their own headings rather than in the cast. Episode guest stars, directors and writers too, with `TVDB_EPISODE_PEOPLE=true`
- The show's logo and square art from TheTVDB
- Theme music from Plex's own theme library, off by default because Plex currently blocks outside access to it (see `TVDB_THEME_MUSIC` below)
- Optional fanart.tv artwork. With a free fanart.tv API key, fanart.tv's posters, backgrounds, logos, square art and season posters are added to TheTVDB's, and Plex lists them under **Edit → Poster / Background / Logo / Square Art**. TheTVDB's own poster stays the default
- Anything TheTVDB hasn't translated falls back to English before the original language, so an untranslated anime in a German library comes through in English rather than romaji. A library set to the show's own language gets the original
- Switching a library over from Plex's built-in TheTVDB agent keeps every show on the same series. Plex passes along the old agent's id and the provider matches on it instead of searching by title. IMDb and TMDB ids from other agents work the same way
- `{tvdb-121361}` in a folder name pins a show that keeps matching wrong. `{imdb-tt…}` and `{tmdb-…}` work too, which helps with Sonarr folders that don't carry a TVDB id
- Caching in tiers: an hour for most things, a day for episode lists, a week for reference data
- When TheTVDB is down or your key fails, Plex gets a 503 rather than an empty answer. Plex trusts an empty answer and quietly switches the library back to its built-in agent
- A self-test endpoint that walks through login, search, episodes and the mapped output, and tells you which step broke
- A repair script for seasons that never matched, see [Recovering unmatched seasons](#recovering-unmatched-seasons)
- Docker images on GHCR, non-root, with a healthcheck, and a single-file Windows exe on each release

## Quick start

### Docker Compose

```bash
# 1. Get the compose file
mkdir -p ~/tvdb-provider
curl -o ~/tvdb-provider/docker-compose.yml \
  https://raw.githubusercontent.com/o51r15/TheTVDB-Provider/main/docker-compose.yml

# 2. Add your TheTVDB key
cd ~/tvdb-provider
echo 'TVDB_API_KEY=your-key-here' > .env
echo 'TVDB_PIN=' >> .env            # your subscriber PIN, if your key needs one

# 3. Set TZ in docker-compose.yml to your time zone, then start it
docker compose up -d
```

Check it: **http://your-server:8081/tvdb** should return a `MediaProvider` document. **http://your-server:8081/orders** makes an authenticated call to TheTVDB, so if it answers, your key and PIN work.

To update: `docker compose pull && docker compose up -d`. If you're coming from an older release, check [Upgrading](#upgrading).

> **Keep it on your LAN.** Plex sends custom providers unauthenticated requests. Plex itself says that's fine for local hosting and advises against a public provider for now.

### Compose file

```yaml
services:
  tvdb-provider:
    image: ghcr.io/o51r15/tvdb-provider:latest   # or pin a version, e.g. :1.3.1
    container_name: tvdb-provider
    restart: unless-stopped
    ports:
      - "8081:8081"        # 8081 so it can sit next to another provider on 8080
    environment:
      - TZ=America/New_York  # your time zone
    env_file:
      - .env
```

### Windows

No Docker? Each release from 1.2.0 on has a single-file `tvdb-provider-<version>-windows.exe` attached. Run it once to create its settings file, put your key in it, and run it again. **[windows/README.md](windows/README.md)** has the details.

### From source

```bash
git clone https://github.com/o51r15/TheTVDB-Provider.git && cd TheTVDB-Provider
pip install -r requirements.txt
cp .env.example .env                        # add your TVDB_API_KEY
TVDB_API_KEY=... python3 wsgi.py            # dev
gunicorn --bind 0.0.0.0:8081 --workers 1 --threads 8 wsgi:app
```

Run one worker. The cache lives in process memory, so a second worker means a second cache, double the calls to TheTVDB, and a `/health` that reports whichever worker answered. Threads handle the concurrency fine.

## Plex setup

1. **Settings → Metadata Agents → Add Provider**, and enter `http://your-server:8081/tvdb`
2. **Add Agent**, give it a name, and set the provider you just added as **Primary**
3. Create a **TV Shows** library, or edit one, and pick that agent under **Advanced**
4. To change a show's order: open the show, **Edit → Advanced → Episode ordering**, pick one, save, then **Refresh Metadata**

A few things worth knowing:

- **Your files still need to be numbered for the order you pick.** Plex matches files by the `S01E03` in the filename, and a provider can't change that. If your files are numbered in aired order and you switch the show to DVD, the DVD titles land on the aired-order files.
- **A refresh doesn't re-match.** Items that failed to match stay unmatched until a new scan or a manual **Fix Match**. Fix Match one show to check things before doing a whole library.
- **Artwork changes need a Refresh Metadata.** Plex keeps the posters it already has.
- **For fanart.tv artwork, set `FANART_API_KEY` here** rather than adding a fanart.tv provider to the agent. Plex builds the Edit → Poster, Background, Logo and Square Art lists from the primary provider only, so art from an additional provider can't be picked there.
- **So do changes to the Episode ordering menu.** Plex stores each show's list of orders, so turning `TVDB_FULL_ORDERS_ONLY` on or off, or TheTVDB adding an order, only shows up after a Refresh Metadata on that show.
- **If the new agent isn't in the dropdown,** hard-refresh Plex Web (`Ctrl+Shift+R`). The list is cached in the browser.
- **Language and ratings come from the library.** The language is the library's **General** setting. The country used for age ratings is **Advanced → Certification country**. Change either, then Refresh Metadata.
- **Coming from Plex's built-in TheTVDB agent?** Switch the library's agent and Refresh Metadata. Shows that agent matched keep the same series here, because Plex sends the old id along. Shows that were on another custom provider get matched again by title.

## Configuration

Everything is an environment variable. The provider API has no settings page in Plex.

| Variable | Default | What it does |
|---|---|---|
| `TVDB_API_KEY` | | **Required.** A v4 key from [your API page](https://www.thetvdb.com/api-information), like `xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx` |
| `TVDB_PIN` | | Your subscriber PIN. Needed with a user-supported key, not with a licensed one |
| `TVDB_LANGUAGE` | | Leave unset to use each library's language from Plex. Set it (`eng`, `deu`, `fra` and so on) to force one language on every library |
| `TVDB_LANGUAGE_FALLBACKS` | `eng` | Tried in order when the library's language has no translation |
| `TVDB_ORDER_FALLBACK` | `true` | If a show has no aired-order episodes, serve its default order instead of nothing |
| `TVDB_FULL_ORDERS_ONLY` | `false` | `true` only lists an order (DVD, absolute and so on) if it has every released episode. With `false`, partial orders are listed too, and episodes they're missing lose their metadata when picked |
| `TVDB_EPISODE_CACHE_TTL` | `86400` | Episode lists are the slowest call and rarely change |
| `TVDB_CAST_IMAGE_TYPE` | `character` | Cast thumbnails: `character` shows TheTVDB's character image, `person` the actor's own photo (falling back to the character image). From 1.2.0 |
| `TVDB_THEME_MUSIC` | `false` | `true` adds each show's theme song from Plex's theme library at `tvthemes.plexapp.com`, when it has one. Off by default from 1.3.1: as of December 2026 that site answers with a Cloudflare block page, from home connections, servers and VPNs alike, so the provider can't find any themes. Turn it on if that changes. From 1.3.0 |
| `TVDB_EPISODE_PEOPLE` | `false` | `true` adds each episode's guest stars, director and writers when Plex loads a season. That's one extra call per episode the first time: about 2 seconds for a 13-episode season, then cached. A single episode's refresh shows them either way. From 1.3.0 |
| `FANART_API_KEY` | | Optional. Adds fanart.tv's posters, backgrounds, logos, square art and season posters. A free key from [fanart.tv](https://fanart.tv/). From 1.3.0 |
| `FANART_CLIENT_KEY` | | Optional, a fanart.tv VIP member's personal key |
| `TVDB_MATCH_BY_ID_HINT` | `true` | Use `{tvdb-…}`, `{imdb-…}` and `{tmdb-…}` from folder and file names, and ids passed on from a library's previous agent |

The rest are on the **[Configuration](https://github.com/o51r15/TheTVDB-Provider/wiki/Configuration)** wiki page.

## Upgrading

`docker compose pull && docker compose up -d` gets the newest release. Most releases need nothing else. These ones do:

### 1.3.1

Fixes shows and seasons matched to the wrong series ([#16](https://github.com/o51r15/TheTVDB-Provider/issues/16)). From 1.2.1, a season whose show still had Plex's own `plex://` id was matched by searching the show's title, and the search ignored the year and fell back to the first result. A remake, an OVA or a reboot with the same name could get the season, so its episodes took that other show's titles and summaries. The repair script then re-matched the whole show to that series. Libraries that came from Plex's own agent, anime especially, are the ones affected.

Now a season is only matched to a series with the show's name, and the year decides between series with the same name. After that, a series whose own name is the title beats one that only has it as a translation, so Firefly isn't held up by a foreign show with the same English title. If that can't be settled, the season is left unmatched rather than guessed. A season whose show Plex knows by an IMDb or TMDB id is now looked up by that id instead of by title. Show matches put exact names first too, so a search for a title no longer takes a more popular show with a similar name. The repair script checks the series against the show's title and year before re-matching a show still on a `plex://` id, and lists it for Fix Match if they don't agree.

Updating doesn't undo a wrong match. For a show that's on the wrong series, use **Fix Match** in Plex and pick the right one. The provider log names every season matched by title (`season match: show … found by searching`), which helps find them.

Season posters now reach Plex. Before, every season showed its show's poster, and TheTVDB's season posters were only listed under **Edit → Poster**. Episode stills are now listed under the episode's **Edit → Poster** as well. Run **Refresh Metadata** on a library to pick up both.

Theme music is now off by default. Plex's theme library at `tvthemes.plexapp.com` blocks outside requests, so the provider was checking every show and finding nothing, and shows lost their theme on the next refresh either way. `TVDB_THEME_MUSIC=true` turns the check back on if Plex opens the library up again.

### 1.3.0

Nothing has to change. To get fanart.tv's artwork, add `FANART_API_KEY=your-key` to your `.env` and recreate the container. If you added the Fanart.tv-Provider to an agent, take it out. Then run **Refresh Metadata** on a library to pick up theme music, logos, square art, fanart.tv art and crew. Directors and writers that used to appear in the cast move to their own headings. Show banners are no longer sent, since Plex never used them.

If a library still has episodes stuck as "Episode 1", "Episode 2" from before 1.2.1, see [Recovering unmatched seasons](#recovering-unmatched-seasons).

### 1.2.1

Fixes seasons that never matched, which left their episodes as "Episode 1", "Episode 2" and so on, typically in a library that used Plex's own agent before. Shows already affected stay that way until they're matched again: see [Recovering unmatched seasons](#recovering-unmatched-seasons).

### 1.2.0

Nothing to change. There's a new setting, `TVDB_CAST_IMAGE_TYPE=person`, for actors' own photos as cast thumbnails in place of TheTVDB's character images. An API key pasted without its dashes now works, and a key TheTVDB refuses gets an error that says what's wrong with it.

### 1.1.1

Nothing to change. Images are now built for ARM as well, and a library set to a show's original language (Japanese for an anime, say) keeps the original episode titles in season lists. If you have a library like that, run Refresh Metadata on it.

### 1.1.0

`TVDB_LANGUAGE` changed meaning. It used to be the language for everything, defaulting to English. Now each library uses the language set in its own Plex settings (**Edit Library → General**), and `TVDB_LANGUAGE` is an override: if it's set, every library gets that language no matter what Plex asks for. If you set it only because there was no other way to get your language, take it out of your `.env` and let Plex decide. If you left it alone, nothing changes for an English library.

Age ratings change too. 1.0.x sent whichever rating TheTVDB listed first, which for some shows was another country's, so a US library could get a UK "18" where it should have had TV-MA. Ratings now follow the library's certification country, so expect some to change on the next Refresh Metadata.

### From 1.0.0

1.0.0 registered one provider per order (`/aired`, `/dvd`, `/absolute`, `/alternate`), and you picked the order by picking the agent. That was a mistake: I believed a provider couldn't add anything to Plex's Episode ordering menu, and Plex's provider docs describe exactly that menu. 1.0.1 replaced them with a single provider at `/tvdb`, and dropped `TVDB_ORDER_PROVIDERS` and `TVDB_ORDER_OVERRIDES`, since the order is now set per show in Plex.

The new provider has a new identifier, so Plex treats it as a different agent and shows need to match again. Try it on a small test library before moving a big one. To keep the 1.0.0 behaviour, pin the image to `ghcr.io/o51r15/tvdb-provider:1.0.0`.

## Recovering unmatched seasons

Before 1.2.1, a season could fail to match ([#16](https://github.com/o51r15/TheTVDB-Provider/issues/16)), and Plex then keeps its episodes as "Episode 1", "Episode 2" with no metadata. Updating the provider doesn't repair them, because a refresh never re-matches. `tools/rematch_unmatched.py` finds every show on the provider's agent with unmatched seasons or episodes and matches it again to the series it already has, which brings its seasons and episodes back.

1. Update to 1.3.1. The script in 1.3.0 could move a show to the wrong series (see [1.3.1](#131)).
2. **Restart Plex Media Server.** A season that failed this way can leave a stuck "Updating Metadata" task, and while it's stuck Plex won't answer a re-match.
3. Run the script without `--apply` to see what it would change, then with `--apply` to change it.

It needs your [Plex token](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/), read from the `PLEX_TOKEN` variable so it stays out of your shell history. The script never prints it.

With Docker, the script is in the image:

```bash
read -rs PLEX_TOKEN && export PLEX_TOKEN
docker exec -e PLEX_TOKEN tvdb-provider python tools/rematch_unmatched.py --plex http://<plex-ip>:32400
docker exec -e PLEX_TOKEN tvdb-provider python tools/rematch_unmatched.py --plex http://<plex-ip>:32400 --apply
```

Anywhere else, download [`tools/rematch_unmatched.py`](tools/rematch_unmatched.py) and run it with Python 3.9 or newer; it uses nothing outside the standard library. On Windows, in the folder you saved it to: in PowerShell `$env:PLEX_TOKEN = "<token>"`, in cmd `set PLEX_TOKEN=<token>`, then `python rematch_unmatched.py --plex http://<plex-ip>:32400`.

It only checks TV libraries on the provider's agent, and prints a `<library>: checking N shows` line for each. If none is on the agent, it lists your libraries and their agents instead. It also lists shows it can't re-match, with nothing matched at all or with seasons from different series; those need Fix Match.

A show still on Plex's own `plex://` id is only re-matched when the series its seasons are on has the show's title and a year within one of the show's. The script asks the provider for that, at `http://127.0.0.1:8081/tvdb` by default, which inside the container is the provider itself. Run it outside the container and pass `--provider http://<provider-ip>:8081/tvdb`, or set `TVDB_PROVIDER_URL`. If the provider can't be reached, or the series doesn't look like the show, the show is listed for Fix Match and left alone.

`--library "TV Shows"` limits it to one library, and `--agent` is for a provider whose `TVDB_IDENTIFIER` you changed.

## Endpoints

The provider lives at `/tvdb`: the `MediaProvider` manifest at the root, `POST /library/metadata/matches`, and `/library/metadata/<ratingKey>` with `/children`, `/grandchildren`, `/images` and `/extras`. There's also `/tvdb/selftest?q=<show>`, plus `/health` (cache counters, nothing secret) and `/orders` (TheTVDB's season types) at the top level.

Plex asks for the show with `episodeOrder=tvdbDvd` (or `tvdbAiring`, `tvdbAbsolute` and so on), then fetches seasons and episodes by key alone. So the order is in the key: `season-78874-dvd-1`, `ep-297999-dvd`.

More on the **[Endpoints](https://github.com/o51r15/TheTVDB-Provider/wiki/Endpoints)** page.

## Notes on Plex's provider API

Some of how Plex talks to providers isn't documented, and I found most of it by having things break: paging that arrives as query parameters, nested containers that have to be objects and not arrays, hint fields that change name depending on library type, and a scanner no provider can influence. Those are written up in **[Plex provider API notes](https://github.com/o51r15/TheTVDB-Provider/wiki/Plex-Provider-API-Notes)**.

## Docker images

| Tag | Built | Changes? |
|---|---|---|
| `ghcr.io/o51r15/tvdb-provider:dev` | On every push to `main` | Yes, follows the latest commit |
| `ghcr.io/o51r15/tvdb-provider:latest` | On tagged releases | Yes, follows the newest release |
| `ghcr.io/o51r15/tvdb-provider:1.3.1` | For that release | No. Pin to this |

Image tags have no `v` in front, even though git tags do: `git tag v1.3.1` builds `:1.3.1`. `:dev` is where changes land first and can break.

Every tag is built for `linux/amd64` and `linux/arm64` (from 1.1.1 on), so the same image name works on an x86 server, a Raspberry Pi 4 or 5, an Apple silicon Mac, or an ARM NAS. Docker picks the right one.

## Tests

```bash
python3 tests/test_provider.py
```

TheTVDB is stubbed, so no key is needed. Most of the tests were written for a bug that actually happened: the config fallbacks, the many names Plex uses for the same hint, id hints and GUIDs from other agents, artwork language ranking, fanart.tv art and what happens when fanart.tv is down, the cache, and how episode orders are listed, requested and carried in keys. The language and country tests check every code in the lookup tables against TheTVDB's own list, so a wrong code fails the build.

## Documentation

- **[Configuration](https://github.com/o51r15/TheTVDB-Provider/wiki/Configuration)**: every environment variable
- **[Endpoints](https://github.com/o51r15/TheTVDB-Provider/wiki/Endpoints)**: the HTTP side
- **[Episode Ordering](https://github.com/o51r15/TheTVDB-Provider/wiki/Episode-Ordering)**: TheTVDB's season types, how they get into Plex's menu, and what 1.0.0 got wrong
- **[Plex Provider API Notes](https://github.com/o51r15/TheTVDB-Provider/wiki/Plex-Provider-API-Notes)**: undocumented behaviour, found the hard way
- **[Troubleshooting](https://github.com/o51r15/TheTVDB-Provider/wiki/Troubleshooting)**: start here when nothing matches

## Requirements

- **Plex Media Server 1.43.0 or later.** Custom metadata providers don't exist before that
- **A TheTVDB v4 API key** from [thetvdb.com/api-information](https://www.thetvdb.com/api-information). Keys are issued per project, not per user. A user-supported key also needs each user's subscriber PIN. A licensed key doesn't. If your key requires payment you'll be invoiced, and it expires after 7 days unpaid
- **Docker** on x86-64 or ARM64 (a Raspberry Pi 4 or 5 works), **Windows 10 or 11** for the exe, or **Python 3.9+** to run from source
- Plex has to be able to reach the service over the network

## Tech stack

Python 3.9+ (`python:3.15-slim` in the image), Flask, gunicorn, `requests`, an in-process cache, and GitHub Actions publishing to GHCR.

## Links

- [Plex metadata providers API](https://developer.plex.tv/pms/), the spec this follows
- [Custom metadata providers announcement](https://forums.plex.tv/t/announcement-custom-metadata-providers/934384)
- [TheTVDB v4 API](https://github.com/thetvdb/v4-api)
- [fanart.tv](https://fanart.tv/), for the optional artwork and an API key
- [Issues](https://github.com/o51r15/TheTVDB-Provider/issues)

## Related projects

- [TVmaze-Provider](https://github.com/o51r15/TVmaze-Provider) is the same kind of provider for TVmaze. It needs no API key, and its DVD release and other alternate episode orders show up in the same Episode ordering menu.
- [Fanart.tv-Provider](https://github.com/o51r15/Fanart.tv-Provider) is retired. It added fanart.tv art as an additional provider under this one, but Plex only offers art from the primary provider in its Edit lists, so fanart.tv is built into this provider (and TVmaze-Provider) instead. If you added it to an agent, remove it and set `FANART_API_KEY` here.

## Contributing

Bug reports are the most useful thing you can send, and so are corrections to the API notes. [CONTRIBUTING.md](CONTRIBUTING.md) covers what to put in an issue and how to run the tests. [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) applies here.

## License

[MIT](LICENSE). This is an independent project, not affiliated with Plex, TheTVDB or fanart.tv. TheTVDB data is under their terms, and you supply your own API key. The optional artwork comes from [fanart.tv](https://fanart.tv/) and its contributors, through fanart.tv's API with your own key.
