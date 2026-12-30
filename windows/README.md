# Windows

`tvdb-provider.exe` is the same provider as the Docker image, in one file,
served by waitress instead of gunicorn. Each release from 1.2.0 on has it
attached as `tvdb-provider-<version>-windows.exe`.

It isn't code-signed yet, so Windows SmartScreen warns on first run
(**More info → Run anyway**), and some antivirus tools are wary of one-file
Python exes.

## Running it

The same steps with more hand-holding are on the wiki's [Quick Start on Windows](https://github.com/o51r15/TheTVDB-Provider/wiki/Quick-Start-Windows).

1. Download the exe from the
   [latest release](https://github.com/o51r15/TheTVDB-Provider/releases/latest)
   and put it in a folder of its own. It can keep its versioned name.
2. Run it once. It writes `tvdb-provider.env` next to itself and stops.
3. Put your `TVDB_API_KEY` (and `TVDB_PIN`, if your key needs one) in that
   file. Every other setting from the Docker `.env` works here too.
4. Run it again. In Plex, add `http://<this-pc>:8081/tvdb` as a provider.

Windows-only settings in `tvdb-provider.env`:

| Setting | Default | |
|---|---|---|
| `TVDB_HOST` | `0.0.0.0` | Address to listen on |
| `PORT` | `8081` | Port to listen on |
| `TVDB_LOG_FILE` | `true` | Also log to `tvdb-provider.log`, rolled at 5 MB, three kept |
| `TVDB_LOG_LEVEL` | `INFO` | Same as Docker |

`TVDB_CACHE_FILE` works here too. A plain name, like
`TVDB_CACHE_FILE=tvdb-cache.db`, puts the file next to the exe, so the cache
survives a restart.

It runs while its window is open. Windows Firewall asks on first run:
allow private networks if Plex is on another machine.

## Next to the Docker provider

Plex allows one provider per identifier, and the exe starts with the same
one as the Docker image. To run both against one Plex server (to try the
exe, say), give the exe its own identity and port in `tvdb-provider.env`:

```
TVDB_IDENTIFIER=tv.plex.agents.custom.tvdbwin
TVDB_TITLE=TheTVDB Windows
PORT=8095
```

Without that, Plex says an agent with that name already exists. The
identifier must start with `tv.plex.agents.custom.`, and shows matched
through one identity have to match again under another.

## Building it

`windows\build.bat`, with Python 3.9+ on PATH, or `set PYTHON=<path to python.exe>`
first to pick one (avoid the Microsoft Store Python). It makes a venv in
`windows\.venv`, runs the tests, and writes `windows\dist\tvdb-provider.exe`.
