# MyAirBridge Direct Downloader

Download files from **MyAirBridge** (`mab.to` / `myairbridge.com`) directly to an external drive via `curl` — **without passing through your Mac's internal SSD**.

## Why?

Downloading large transfers (e.g. camera footage, multi-GB archives) through a web browser typically writes temporary files, caches, or partial downloads to the internal SSD before moving them, causing unnecessary SSD wear (TBW) and wasting space.

`mab_download.py` talks directly to the MyAirBridge transfer API, resolves direct file URLs, and streams each file straight from RAM into your target directory via `curl`.

## Features

- **Zero internal SSD writes** — streams directly to your chosen external volume via `curl`.
- **No browser or extra Python packages required** — uses only Python 3 standard library + system `curl`.
- **Preserves folder structure** — reconstructs nested directories (e.g. Sony `PRIVATE/M4ROOT/...`).
- **Resume & skip support** — uses `curl -C -` for interrupted downloads and skips already-verified files on re-run.
- **Integrity verification** — verifies both exact file size and `CRC32` checksum for every downloaded file.
- **Disk space check** — verifies free space on the target drive before starting.
- **Password & ZIP support** — supports password-protected transfers (`-p`) and optional single-ZIP mode (`--zip`).

## Requirements

- macOS / Linux with `python3` and `curl` installed (both included by default on macOS).

## Usage

### Interactive Terminal UI (`mab_tui.py`)

Run the zero-dependency `curses` TUI to browse folders, pick specific files/folders to download, check selected size vs. free drive space in real time, and watch live per-file and per-folder percentages:

```bash
python3 mab_tui.py
```

Or pass the URL and destination directly:

```bash
python3 mab_tui.py "https://mab.to/t/AbCdEf12345/eu2" -o "/Volumes/ExternalSSD/downloads"
```

**TUI Controls:**

| Key | Action |
| --- | --- |
| `↑` / `↓` (or `j` / `k`) | Move cursor |
| `Space` | Toggle select file or entire folder (`[x]` / `[-]` / `[ ]`) |
| `Enter` / `→` / `←` | Expand / collapse folder |
| `a` / `n` | Select all / select none |
| `o` | Change destination directory |
| `d` | Start downloading selected files |
| `q` | Cancel active download / quit |

### Direct CLI (`mab_download.py`)

```bash
python3 mab_download.py "https://mab.to/t/<TRANSFER_ID>/<LOCATION>" -o "/Volumes/YourExternalDrive/folder"
```

### Example

```bash
python3 mab_download.py "https://mab.to/t/AbCdEf12345/eu2" -o "/Volumes/ExternalSSD/downloads"
```

### Options

| Flag | Description |
| --- | --- |
| `url` | MyAirBridge share URL (`https://mab.to/t/<id>/<loc>` or `https://www.myairbridge.com/.../transfer/<id>/<loc>`) |
| `-o`, `--output` | Target directory on your external drive (default: current directory `.`) |
| `-p`, `--password` | Password for password-protected transfers |
| `--zip` | Download the entire transfer as a single `.zip` archive instead of individual files |
| `--no-subdir` | Save files directly into `--output` without creating a `<transfer_id>` subfolder |

## How It Works

1. Initializes an anonymous session via `GetSession`.
2. Fetches transfer metadata and file list (with pagination) via `GetTransfer`.
3. Checks available free space on the target volume.
4. Creates a download ticket via `CreateTicket2`.
5. Requests a direct download URL for each file via `createDownload` (or `CreateDownloadStorage` with `--zip`).
6. Streams each file directly to the destination path using `curl -L -C - --fail --retry 3` and verifies its size and `CRC32`.
