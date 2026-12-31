# tvdb-provider

A Plex metadata provider for TheTVDB, for shows in every TheTVDB episode order and, from 1.4.0, movies.

[![Build](https://img.shields.io/github/actions/workflow/status/o51r15/TheTVDB-Provider/build.yml?label=build)](https://github.com/o51r15/TheTVDB-Provider/actions)
[![GHCR](https://img.shields.io/badge/ghcr.io-tvdb--provider-blue?logo=docker&logoColor=white)](https://github.com/o51r15/TheTVDB-Provider/pkgs/container/tvdb-provider)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

## Development

The `:dev` image is the next release being tested, built on every push. Right now it holds nothing that isn't in 1.4.9. What's in it at any time is on [Development](https://github.com/o51r15/TheTVDB-Provider/wiki/Development). `:latest` stays on the last release.

## Why

Since 3 December 2026 Plex no longer uses TheTVDB, and shows on its built-in TheTVDB agent stopped getting new episodes. Aired order is also on TMDB, but DVD and absolute order only ever came from TheTVDB in Plex, so anime and DVD-order libraries lost out. TheTVDB's API is still there. With your own key, this provider serves it to Plex as a custom metadata provider (PMS 1.43.0 and later).

## What it does

For shows, it matches each one on TheTVDB and sends Plex the show, seasons and episodes with titles, summaries, air dates, cast and crew, ratings and artwork. Each show also tells Plex which TheTVDB episode orders it has, and Plex lists them under the show's Edit, Advanced, Episode ordering, the same place the built-in agent put them.

Firefly is a good test, because its orders differ:

| Episode ordering | Season 1 starts with | What you get |
|---|---|---|
| TheTVDB (Aired Order) | The Train Job | 14 episodes, 6 specials in season 0 |
| TheTVDB (DVD Order) | Serenity | 14 episodes, 3 specials in season 0 |
| TheTVDB (Absolute Order) | Serenity | One run of 15. TheTVDB counts the 2005 film as number 15 |

For movies, a second provider at `/tvdb/movies` does the same from TheTVDB's movie records.

Each library gets its own language and rating country from its Plex settings. fanart.tv artwork can be added with a free key. Shows and movies carry their IMDb, TMDB and TheTVDB ids for Seerr, Kometa and the like. The full list is on the [wiki](https://github.com/o51r15/TheTVDB-Provider/wiki).

TheTVDB has no ratings, taglines, theme songs or reviews, and Plex's own agents show all four. From 1.4.9 the provider gets them from Plex's metadata service with `PLEX_TOKEN` (IMDb, Rotten Tomatoes and TMDB ratings, theme songs) and from TMDB with `TMDB_API_KEY` (taglines, movie reviews, episode ratings, missing cast photos). See [Extras](https://github.com/o51r15/TheTVDB-Provider/wiki/Extras).

When TheTVDB is down or slow, Plex gets a 503 and asks again later. It never gets an empty or half-filled answer, which it would keep.

## Quick start

The short version, with a single file to copy and the settings worth having from the start, is on the wiki's [Quick Start](https://github.com/o51r15/TheTVDB-Provider/wiki/Quick-Start). For the Windows exe there's [Quick Start on Windows](https://github.com/o51r15/TheTVDB-Provider/wiki/Quick-Start-Windows).

```bash
mkdir -p ~/tvdb-provider && cd ~/tvdb-provider
curl -o docker-compose.yml \
  https://raw.githubusercontent.com/o51r15/TheTVDB-Provider/main/docker-compose.yml
echo 'TVDB_API_KEY=your-key-here' > .env
echo 'TVDB_PIN=' >> .env            # your subscriber PIN, if your key needs one
# set TZ in docker-compose.yml, then:
docker compose up -d
```

`http://your-server:8081/tvdb` should return a `MediaProvider` document, and `http://your-server:8081/orders` only answers if TheTVDB accepted your key. `/tvdb/names?page=0` lists the names of every show TheTVDB has, 500 a page, for apps that keep a list of them. To update: `docker compose pull && docker compose up -d`.

On Unraid it's in Community Applications as tvdb-provider. On Windows, each release has a single-file exe, see [windows/README.md](windows/README.md). Running from source, image tags and ARM are on [Installation](https://github.com/o51r15/TheTVDB-Provider/wiki/Installation).

Keep it on your LAN. Plex sends custom providers unauthenticated requests, and Plex itself advises against a public provider for now.

## Plex setup

For TV:

1. Settings, Metadata Agents, Add Provider: `http://your-server:8081/tvdb`
2. Add Agent, name it, and set that provider as Primary
3. Pick the agent in a TV library's Advanced settings
4. To change a show's order: Edit, Advanced, Episode ordering, then Refresh Metadata
5. For season names like "Murder House", tick Use season titles in the library's Advanced settings. Without it Plex shows "Season 1" whatever the provider sends

For movies, add `http://your-server:8081/tvdb/movies` as a second provider and make a movie agent with it as Primary. It is a separate provider because Plex only accepts a secondary whose types fit the primary's. See [Movies](https://github.com/o51r15/TheTVDB-Provider/wiki/Movies).

Your files still need numbering for the order you pick: Plex binds files by the `S01E03` in their names, and no provider can change that. A refresh doesn't re-match, so an item that failed to match needs a new scan or Fix Match. New artwork and changes to the Episode ordering menu show up after a Refresh Metadata.

## When TheTVDB doesn't have a title

Plex matches a library through its primary provider only, and in our testing a secondary provider can't rescue a title the primary lacks. Out of frustration with that, Fix Match can also list results from TMDB or from Plex's own metadata, but only when TheTVDB has nothing sure, and automatic matches never use them. You choose the sources and their order with `TVDB_FALLBACK`.

We may be wrong that Plex has no better way. If you know a supported one, please open an issue and we'll happily retire this. The reasons, the sources we found and how it works are on [Fix Match fallback](https://github.com/o51r15/TheTVDB-Provider/wiki/Fix-Match-Fallback).

## Settings

Everything is an environment variable. The ones most people set:

| Variable | Default | What it does |
|---|---|---|
| `TVDB_API_KEY` | | Required. A v4 key from [TheTVDB](https://www.thetvdb.com/api-information) |
| `TVDB_PIN` | | Your subscriber PIN, needed with a user-supported key |
| `FANART_API_KEY` | | Adds fanart.tv's posters, backgrounds, logos and season art. Free at [fanart.tv](https://fanart.tv/) |
| `TMDB_API_KEY` | | TMDB as a Fix Match source, and for taglines, reviews and episode ratings. Free at [TMDB](https://www.themoviedb.org/settings/api) |
| `PLEX_TOKEN` | | Plex's own metadata as a Fix Match source, and for ratings and theme songs. Your account's token, so keep the port on your LAN |
| `TVDB_FALLBACK` | `tmdb,plex` | Fix Match sources in order: `plex,tmdb`, `tmdb`, `plex` or `off` |
| `TVDB_MOVIES` | `true` | Serve movies at `/tvdb/movies` |
| `TVDB_CACHE_FILE` | | Keep the cache in a file, such as `/data/cache.db`, so a restart doesn't start cold |

The rest are on [Configuration](https://github.com/o51r15/TheTVDB-Provider/wiki/Configuration).

## Upgrading to 1.4.9

1.4.9a fixes a library that lost its episode names after being moved here from Plex's own agent: update and run Refresh Metadata on it.

Nothing has to change in your settings. Run Refresh Metadata on a library to get ratings, taglines, theme songs and reviews, if you have `PLEX_TOKEN` or `TMDB_API_KEY` set. A timeout at TheTVDB now gets Plex a 503 where it used to get an empty or partial answer, so you may see more 503s in the log during an outage and fewer items left unmatched after one. If you keep a cache file, it's cut down to `TVDB_CACHE_FILE_MAX_MB` the first time: the cap now means the size of the file.

Coming from before 1.4.5: seasons get their names and summaries from TheTVDB, and Plex only shows the names with Use season titles ticked in the library's Advanced settings.

Coming from before 1.4.0: add `/tvdb/movies` as a provider if you want movies. Shows now match automatically only when the result is sure, so a few that matched before may come up unmatched; Fix Match them. Age ratings come from the library's certification country only, so a show with no rating for that country now has none. Episodes get guest stars, directors and writers by default, which is one more call to TheTVDB per episode the first time; `TVDB_EPISODE_PEOPLE=false` saves those. Earlier releases are on [Upgrading](https://github.com/o51r15/TheTVDB-Provider/wiki/Upgrading).

## Documentation

- [Installation](https://github.com/o51r15/TheTVDB-Provider/wiki/Installation): Docker, Unraid, Windows, source, image tags
- [Configuration](https://github.com/o51r15/TheTVDB-Provider/wiki/Configuration): every setting
- [Episode Ordering](https://github.com/o51r15/TheTVDB-Provider/wiki/Episode-Ordering): how TheTVDB's orders reach Plex's menu
- [Movies](https://github.com/o51r15/TheTVDB-Provider/wiki/Movies): the second provider
- [Matching](https://github.com/o51r15/TheTVDB-Provider/wiki/Matching): scores, id hints, and why a show matched what it did
- [Fix Match fallback](https://github.com/o51r15/TheTVDB-Provider/wiki/Fix-Match-Fallback): TMDB and Plex for titles TheTVDB lacks
- [Troubleshooting](https://github.com/o51r15/TheTVDB-Provider/wiki/Troubleshooting): start here when nothing matches
- [Endpoints](https://github.com/o51r15/TheTVDB-Provider/wiki/Endpoints) and [Plex Provider API Notes](https://github.com/o51r15/TheTVDB-Provider/wiki/Plex-Provider-API-Notes): the HTTP side, and what Plex does that isn't documented

## Requirements

Plex Media Server 1.43.0 or later, a TheTVDB v4 API key, and Docker (x86-64 or ARM64), Windows 10 or 11, or Python 3.9+. Plex has to reach the provider over the network.

## Related projects

[TVmaze-Provider](https://github.com/o51r15/TVmaze-Provider) does the same for TVmaze, with no API key needed. [Fanart.tv-Provider](https://github.com/o51r15/Fanart.tv-Provider) is retired; fanart.tv is built into this one. On Unraid, install it from the Apps tab through [unraid-templates](https://github.com/o51r15/unraid-templates).

More tools for Plex, Sonarr, Radarr and home servers are on [projects.sickbot.org](https://projects.sickbot.org/).

## Contributing

Bug reports help most, and so do corrections to the API notes. [CONTRIBUTING.md](CONTRIBUTING.md) covers issues and running the tests, and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) applies.

## License and credits

[MIT](LICENSE). This is an independent project, not affiliated with Plex, TheTVDB, TMDB or fanart.tv. You supply your own keys, and each source's data is under its own terms.

<a href="https://www.themoviedb.org/"><img src="https://www.themoviedb.org/assets/v4/logos/v2/blue_long_2-9665a76b1ae401a510ec1e0ca40ddcb3b0cfe45f1d51b77a308fea0845885648.svg" alt="TMDB" width="180"></a>

This product uses the TMDB API but is not endorsed or certified by TMDB.

Artwork from [fanart.tv](https://fanart.tv/) and its contributors. Plex's own metadata is used only with your own Plex token.
