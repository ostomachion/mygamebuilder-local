# mygamebuilder-local

A local backend for the original MyGameBuilder Flash client. It serves
the SWF through [Ruffle](https://ruffle.rs/) in your browser and emulates
the original Rails + S3 endpoints on your machine, so the game runs
fully offline.

Compatible with the amazing work done by dotcomboom!

https://github.com/dotcomboom/mgb

---

## Quick start

You'll need **Python 3.10 or newer** installed. Follow the steps for
your operating system below, then come back here for the one-time setup
of the download URLs.

### 1. Tell the launcher where to download the client (required)

This repository does **not** include the Flash client files. The first
time you run the launcher it will download them, but you have to tell
it where from.

Open the file **`client-download.url`** in the project root with any
text editor (Notepad works fine on Windows). You'll see something like
this:

```
# MyGameBuilder client download URL  (REQUIRED)
# ...
# Example:
# https://example.com/path/to/mygamebuilder-client.zip
```

Add a new line at the bottom of the file containing **just the URL to
the client bundle** (no comment marker, no quotes). The bundle can be
a `.zip` or a `.7z`. For example:

```
https://example.com/path/to/mygamebuilder-client.zip
```

Save and close the file. That's it for the required setup.

### 2. (Optional) Tell the launcher where to download the archive

The archive is a snapshot of real users and games from the original
site. You only need it if you want to browse or play those. The
program will start fine without it.

If you do want it, open **`archive-download.url`** the same way and
paste your archive bundle URL (`.zip` or `.7z`) on its own line at the
bottom of the file.

You can do this later — just delete the `archive/` folder (if it
exists) and restart the launcher to pick up the URL.

### 3. Start it

#### Windows

Install Python from <https://www.python.org/downloads/windows/> if you
don't already have it. Make sure to tick **Add Python to PATH** during
install.

1. Double-click **`start.bat`**.
2. The launcher creates a private virtual environment, installs Flask,
   downloads the client (and archive, if configured) on first run, and
   opens your browser at the game page.

If Windows shows "Windows protected your PC", click **More info →
Run anyway**.

#### macOS

Install Python with `brew install python` or from
<https://www.python.org/downloads/> if needed.

1. Double-click **`start.command`** in Finder.
   *(First time only: if macOS refuses to open it, right-click →
   **Open** → **Open** to whitelist the script.)*
2. Terminal will open, the server will start, and your browser will pop
   up at the game page.

#### Linux

Install Python and `python3-venv` if needed, e.g. on Debian/Ubuntu:
`sudo apt install python3 python3-venv`.

1. Open a terminal in the project folder and run:

   ```bash
   ./start.sh
   ```

2. Your default browser opens at the game page (on desktop systems with
   `xdg-open`). On a headless box, point any browser at
   `http://127.0.0.1:3000/play`.

---

## What the launcher does

On first run the launcher will:

1. Check that Python 3.10+ is installed and tell you where to get it if
   not.
2. Create a private virtual environment in `.venv/` so it doesn't touch
   your global Python.
3. Install Flask (the only dependency) into that virtual environment.
4. Download and extract the **client** bundle from
   `client-download.url` into `client/`.
5. If `archive-download.url` is set, do the same for `archive/`.
6. Check whether port `3000` is free. If something else is using it,
   the launcher tells you what's holding it and asks before stopping
   it.
7. Start the backend and open `http://127.0.0.1:3000/play` in your
   browser.

Subsequent runs reuse everything from disk and start in seconds. On
each start, the launcher makes a cheap `HEAD` request against the
download URLs and compares against a small cached header file. If the
remote bundle has changed, the launcher automatically re-downloads
and re-extracts it before starting the server. If you're offline, the
check is skipped and your existing files are used as-is.

To stop the server, close the console window (Windows) or press
**Ctrl+C** in the terminal (macOS / Linux).

---

## Logging in

The local database is seeded with three accounts:

| Login     | Password | Notes                                |
|-----------|----------|--------------------------------------|
| `foo`     | `bar`    | Recommended for local editing        |
| `guest`   | `guest`  | Read-only in the Flash client        |
| `!system` | `system` | Used for system tutorials and badges |

If you installed the archive bundle, you can also sign in as any user
that exists in it with any password.

---

## Where your data lives

Everything the program writes is stored inside the project folder:

```
mygamebuilder-local/
├── .venv/            ← private Python environment (safe to delete)
├── client-download.url  ← URL of the client bundle (you fill this in)
├── archive-download.url ← URL of the archive bundle (optional)
├── client/           ← downloaded Flash SWF and assets
├── archive/          ← downloaded read-only archive snapshot (if used)
├── server/
│   └── mgb_local.db  ← accounts and game stats
└── data/             ← all your saves (writable overlay)
```

The `client/` and `archive/` folders come from your configured download
URLs and are never modified after extraction. Your work goes into
`data/` and `server/mgb_local.db`. Backing up those two is enough to
back up your account.

---

## Troubleshooting

**"client files are missing and client-download.url has no URL set"**
— you skipped step 1 above. Open `client-download.url` and paste the
URL on a non-comment line, then re-run the launcher.

**"Failed to download client" / "is not a recognized archive"** — the
URL in `client-download.url` is wrong, the server is offline, or the
file it points to isn't a `.zip` or `.7z`. Double-check the URL by
pasting it into a browser; it should start a download of a `.zip` or
`.7z` file.

**"A newer client/archive bundle is available"** — the remote bundle has
changed since you downloaded it. The launcher will automatically
re-download and re-extract it on startup. If you want to force this,
delete the matching `client/` or `archive/` folder and restart.

**"A newer version of mygamebuilder-local is available"** — the
launcher detected a newer commit on GitHub and is asking whether to
update. Answer `y` to download and apply it (the launcher will
restart automatically), or `N` to keep running the current version.
Replaced files are copied to `.backup/` so you can roll back by hand
if needed. Your `client/`, `archive/`, `data/`, `*-download.url`
files, database, and virtual environment are never touched by the
updater.

**"Python was not found"** — install Python 3.10 or newer:

- Windows: <https://www.python.org/downloads/windows/> (be sure to tick
  *Add Python to PATH* during install).
- macOS: `brew install python` or the installer at
  <https://www.python.org/downloads/>.
- Linux: install `python3` and `python3-venv` from your package
  manager, e.g. `sudo apt install python3 python3-venv`.

**"Port 3000 is already in use"** — another program is listening on
that port. The launcher will tell you which one and offer to stop it.
Choose No if you'd rather stop that program yourself; then re-run the
launcher.

**Reset everything** — close the server, then delete `.venv/`,
`client/`, `archive/`, `server/mgb_local.db`, and `data/`. The next
launch will redownload and start from a clean state.

---

## For developers

Run from source without the launcher.

Windows (PowerShell or `cmd`):

```bat
python -m venv .venv
.venv\Scripts\activate
pip install -r server\requirements.txt
python server\mgb_local_server.py
```

macOS / Linux:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r server/requirements.txt
python server/mgb_local_server.py
```
