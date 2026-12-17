## Development Paused

**Development is paused for now.** With [AetherEngine](https://github.com/superuser404notfound/AetherEngine) and players such as [Rivulet](https://github.com/l984-451/Rivulet) adding Dolby Vision Profile 7 FEL playback, I no longer have a personal need to convert my files to Profile 8.1. And that personal need was the driver behind dovi_convert.

Feel free to fork and continue development as you see fit. This repo remains open for anyone who still wants to use the current version as is. But further development, including bug fixes, has ceased for now.

More details in the [announcement](https://github.com/cryptochrome/dovi_convert/discussions/54) in the discussions tab.

Thanks to everyone who has used the tool, reported issues, and contributed.

---

# dovi_convert

[![Documentation](https://img.shields.io/badge/docs-doviconvert.com-blue)](https://docs.doviconvert.com)
[![Homebrew](https://img.shields.io/homebrew/v/dovi_convert)](https://formulae.brew.sh/formula/dovi_convert)

<br>

**Convert Dolby Vision Profile 7 MKV files to Profile 8.1 for universal playback compatibility.**

## Why?

Most streaming devices (Apple TV, Shield, Amazon Fire*, etc.) don't support Profile 7's Enhancement Layer. They either fall back to HDR10 or blindly strip the layer, potentially ruining the picture.

**dovi_convert** analyzes files first, converts only what's safe, and preserves dynamic metadata for correct Dolby Vision playback.

## What's New (v8.2)

Version 8.2 finally introduces the Backup & Restore feature. It allows you to backup the Dolby Vision enhancement layer before or during a conversion. You can then delete the original file and, as long as you keep the converted file, restore the original at any time using the backed up EL. Benefits: Save tons of disk space. Instead of keeping the original file around, you just store the enhancement layer, which is much smaller. 


Make sure to read the [Changelog](CHANGELOG.md) for full details.

## Documentation

> [!IMPORTANT]
> Reading the documentation before you begin is highly recommended.

**Full documentation, guides, and command reference:**

### **[docs.doviconvert.com](https://docs.doviconvert.com)**

## Compatibility

- **macOS** (tested on macOS 26)
- **Linux** (any modern distribution)
- **Windows** (via WSL2 or Docker)

## Requirements

- Python 3.8+
- ffmpeg, mkvtoolnix, mediainfo, [dovi_tool](https://github.com/quietvoid/dovi_tool)

Missing dependencies are detected and can be installed automatically.

## Quick Start

### Terminal

**Homebrew (macOS/Linux):**

```bash
brew install dovi_convert
```

**Manual Installation:**

```bash
curl -sSLO https://github.com/cryptochrome/dovi_convert/releases/latest/download/dovi_convert.py
chmod +x dovi_convert.py && sudo mv dovi_convert.py /usr/local/bin/dovi_convert
```

### Docker

#### docker run

```bash
docker run -d \
  --name=dovi_convert \
  -e PUID=1000 \
  -e PGID=1000 \
  -e TZ=Europe/Berlin \
  -p 7681:7681 \
  -v /path/to/media:/data \
  --restart unless-stopped \
  cryptochrome/dovi_convert:latest
```

#### docker-compose.yml

```yaml
services:
  dovi_convert:
    image: cryptochrome/dovi_convert:latest
    container_name: dovi_convert
    environment:
      - PUID=1000 # Change to required User ID, if needed
      - PGID=1000 # Change to required Group ID, if needed
      - TZ=Europe/Berlin # Change to your timezone
    volumes:
      - /path/to/media:/data # Change to your media directory
    ports:
      - 7681:7681 # Change left port to your desired port (e. g. 8080:7681)
    restart: unless-stopped
```

Access the web terminal at `http://<your-docker-host>:7681`.

## Proxmox LXC: Automatic Setup

Inside a Debian/Ubuntu LXC (as root):

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/PoPcornKRISs/dovi_convert/main/install_lxc.sh)"
```

This installs `dovi_convert` to `/usr/local/bin` and runs `dovi_convert setup`, which:

- shows the system (OS, container type, CPU) and which tools are present,
- installs what is missing: `ffmpeg`, `mkvtoolnix`, `mediainfo` via apt, and `dovi_tool` from its GitHub releases (Debian has no package for it). Works as root without sudo and runs `apt-get update` first,
- searches `/mnt`, `/media`, `/data`, `/srv`, `/storage`, `/share`, `/home` for folders with MKV files and saves the ones you pick, so you don't have to type paths again.

Already have the script? Just run `dovi_convert setup` (or `dovi_convert setup /mnt/media` to save a specific folder). Remember to mount the media share into the container first, e.g. on the Proxmox host: `pct set <CTID> -mp0 /tank/media,mp=/mnt/media`.

**Unprivileged LXC with a NAS mount:** converting needs write access to the media folders (the original is renamed and the new file is written next to it). Root in an unprivileged container is uid 100000 on the host, so NAS files often show up as `nobody` and are read-only. `setup` checks this and explains the fix.

### How much is converted?

```bash
dovi_convert status        # % of Dolby Vision files that are Profile 8.1, per folder
dovi_convert status -v     # also list the files that are still Profile 7
```

`status` only reads the format with MediaInfo (no RPU analysis), so it is fast, and results are cached per file. Percentage = Profile 8.1 files / (Profile 7 + Profile 8.1 files). It also shows the change since the last check.

### Use the saved folders

```bash
dovi_convert scan --library --candidates   # what can be converted
dovi_convert convert --library             # convert all safe files
```

### Convert automatically every night

```bash
dovi_convert schedule on --time 03:00      # systemd timer running `dovi_convert auto`
dovi_convert schedule                      # show the schedule
dovi_convert schedule off
```

`auto` converts every safe Profile 7 file in the saved folders without asking (Complex FEL and Simple FEL files are skipped, unless `--include-simple`), skips files changed in the last 30 minutes, never runs twice at once, and prints the status at the end. Logs: `journalctl -u dovi_convert-auto.service`. Originals are kept as `*.mkv.bak.dovi_convert`; use `schedule on --backup --delete` to keep only the small `.dovi` EL backup instead.

For dashboards or Home Assistant: `dovi_convert status --json`.

### Web interface

```bash
dovi_convert web --install     # systemd service on port 8090, starts at boot
dovi_convert web --show-link   # print the login link again
```

Open the printed link (`http://<lxc-ip>:8090/?key=…`) once on each phone or PC. The page shows the percent converted, progress per folder, the running conversion with a Stop button, recent activity, tools and write access, and lets you choose when it runs (manual, every night at a set time, or every 30 minutes for new files), which backup to keep, and whether Simple FEL files are included. Saving sets up the schedule. Python standard library only, no extra packages. Without systemd: `dovi_convert web` runs it in the foreground.

### Jellyfin

```bash
dovi_convert jellyfin --url http://192.168.1.20:8096 --api-key <key>   # Dashboard > API Keys
dovi_convert jellyfin --path-map /mnt/media=/media                     # if Jellyfin sees another path
```

After every run that converted files, Jellyfin is told to re-read exactly those files, so they show up and play as Dolby Vision at once. Before a converted file replaces the original, it is also checked to be detected as Dolby Vision Profile 8.1 and to still have every audio track, subtitle and chapter; if not, the original stays untouched. Backup files (`.bak.dovi_convert`, `.dovi`) are not media files, so Jellyfin ignores them.

## Basic Usage

```bash
dovi_convert scan                     # Analyze files in current directory
dovi_convert convert Movie.mkv        # Convert a single file
dovi_convert convert /path/to/media   # Batch convert directory
```

## Before You Convert

- Not all Profile 7 files should be converted. Some use the Enhancement Layer for brightness expansion, which causes incorrect tone mapping if removed.
- The tool detects these "Complex FEL" files and skips them by default. Don't use `--force` unless you understand the consequences.
- FEL can also contain film grain, noise, and color data. Retaining this data during conversion requires re-encoding, which is out of scope. Your player can't decode FEL anyway, so this data is already inaccessible. You do retain the Dolby Vision dynamic metadata (RPU).
- Original files are backed up automatically. The `--delete` flag removes them permanently.
- Read [Before You Start](https://docs.doviconvert.com/before-you-start) for the full explanation.

## Changelog & Roadmap

- [CHANGELOG.md](CHANGELOG.md) - Version history
- [ROADMAP.md](ROADMAP.md) - Planned features

## Credits

- [dovi_tool](https://github.com/quietvoid/dovi_tool) by quietvoid
- [dovi_scripts](https://github.com/R3S3t9999/dovi_scripts) by R3S3t9999 - for inspiration and knowledge (the OG)
- [FFmpeg](https://ffmpeg.org/)
- [MKVToolNix](https://mkvtoolnix.download/)
- [MediaInfo](https://mediaarea.net/en/MediaInfo)

---
