<div align="center">

# spotify-lyrics

**A lightweight, synchronized karaoke-style lyrics overlay for Wayland compositors via `gtk4-layer-shell`.**

[Quick start](#quick-start) · [Features](#features) · [Theming](#theming) · [Troubleshooting](#troubleshooting) · [Report bug](https://github.com/CloudFF70129/spotify-lyrics/issues) · [Request feature](https://github.com/CloudFF70129/spotify-lyrics/issues)

![Arch Linux](https://img.shields.io/badge/Arch_Linux-1793D1?style=flat-square&logo=arch-linux&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.10+-3776AB?style=flat-square&logo=python&logoColor=white)
![GTK4](https://img.shields.io/badge/GTK-4-4A86CF?style=flat-square&logo=gtk&logoColor=white)
![Wayland](https://img.shields.io/badge/Wayland-wlr--layer--shell-FFBC00?style=flat-square&logo=wayland&logoColor=black)
![License](https://img.shields.io/github/license/CloudFF70129/spotify-lyrics?style=flat-square)

</div>

---

`spotify-lyrics` is a single-instance Wayland overlay built for Arch Linux tiling setups. It listens to your active music player over MPRIS D-Bus, fetches synced lyrics from [LRCLIB](https://lrclib.net), and renders a smooth, non-intrusive floating card anchored to the top of your screen without ever stealing keyboard focus.

> **Showcase**
>
> _Add a screenshot or screen recording here once uploaded to your repository (e.g. `assets/preview.png`)._
> <!-- ![spotify-lyrics preview](assets/preview.png) -->

## Table of contents

- [Features](#features)
- [Components](#components)
- [Quick start](#quick-start)
- [Usage & controls](#usage--controls)
- [How it works](#how-it-works)
- [Theming](#theming)
- [Configuration & paths](#configuration--paths)
- [Project structure](#project-structure)
- [Notes & limitations](#notes--limitations)
- [Troubleshooting](#troubleshooting)
- [Bugs and feature requests](#bugs-and-feature-requests)
- [Contributing](#contributing)
- [License](#license)

## Features

- **Toggleable single-instance overlay:** Launching `spotify-lyrics` opens the overlay with a smooth slide-and-fade reveal; running the command a second time gracefully fades it out and exits.
- **Zero focus stealing:** Uses `wlr-layer-shell` on the `OVERLAY` layer with keyboard interactivity disabled (`KeyboardMode.NONE`), keeping your workflow uninterrupted.
- **Word-by-word karaoke highlighting:** Supports exact word timings from YAML `lyricsfile` payloads and enhanced LRC (`<mm:ss.xx>`), falling back seamlessly to smooth line-level estimation for standard LRC files.
- **Animated instrumental breaks:** Automatically detects long intros (`≥ 5 s`) and instrumental gaps (`≥ 7 s`), rendering an animated three-dot progress indicator (`•••`).
- **Real-time MPRIS tracking:** Subscribes to D-Bus `NameOwnerChanged`, `PropertiesChanged`, and `Seeked` signals with round-trip latency compensation and drift smoothing.
- **Per-track sync adjustment:** Scroll directly over the overlay to nudge lyrics in `0.1 s` increments; offsets are persisted atomically per track.
- **Live hot-reload theming:** Watches `$XDG_CONFIG_HOME/spotify-lyrics/colors.conf` with `Gio.FileMonitor` so palette updates from wallpaper or theme daemons apply immediately.
- **Smart local caching:** Caches LRCLIB responses locally in `$XDG_CACHE_HOME/spotify-lyrics/` for instant loading on repeat plays.

## Components

| Component | Technology / Source |
| --- | --- |
| Windowing & Layering | `gtk4` + `gtk4-layer-shell` (`wlr-layer-shell`) |
| Rendering Pipeline | GTK4 `Gsk` Snapshot API + `Pango` + `Graphene` |
| Playback Sync | MPRIS2 over Session D-Bus (`Gio.DBusConnection`) |
| Lyrics Provider | [LRCLIB API](https://lrclib.net) |
| Enhanced Lyrics Parser | Standard/Enhanced LRC + `PyYAML` (`lyricsfile`) |
| Hot-Reload Config | `Gio.FileMonitor` watching `colors.conf` |

## Quick start

Several installation options are available depending on how you grab the project.

### 1. Install system dependencies (Arch Linux)

```bash
sudo pacman -S --needed python python-gobject gtk4 gtk4-layer-shell python-yaml

    Requirement: You must be running a Wayland compositor that implements the wlr-layer-shell protocol (such as Hyprland, Niri, Sway, or River).

2. Download and install
Option A — Clone the repository
Bash

git clone https://github.com/CloudFF70129/spotify-lyrics.git
cd spotify-lyrics
bash install.sh

Option B — Extract from a release tarball
Bash

tar -xzf spotify-lyrics.tar.gz
cd spotify-lyrics
bash install.sh

Option C — Run directly without installing
Bash

chmod +x spotify-lyrics
./spotify-lyrics

3. Bind to your compositor shortcut (optional)

Map ~/.local/bin/spotify-lyrics to your preferred keybinding in your Wayland compositor configuration so you can toggle the lyrics card on demand.
Usage & controls

Once launched, the overlay automatically connects to a supported player and displays the current track, playback progress bar, and synchronized lyrics.
Action	Control
Open / close overlay	Run spotify-lyrics (or trigger your compositor shortcut)
Delay / advance lyrics (±0.1 s)	Scroll up / down over the overlay
Reset track sync offset (0.0 s)	Middle click on the overlay
Close overlay immediately	Right click on the overlay
Status states

    Looking for Spotify… — Searching the session D-Bus for an active MPRIS player.

    Open Spotify and play a track — No supported player is running or no track is currently loaded.

    Fetching lyrics… — Querying local cache or LRCLIB for the active song.

    ♪ Instrumental ♪ — Track is flagged as instrumental on LRCLIB.

    Only unsynced lyrics available — LRCLIB only has plain text lyrics without timestamps.

    Advertisement — Spotify ad detected; API lookup is skipped automatically.

How it works

    MPRIS Detection: Scans D-Bus names matching SPOTIFY_LYRICS_PLAYERS in priority order and tracks position using monotonic timestamps and D-Bus round-trip estimation.

    Two-Stage Lyrics Lookup:

        First requests an exact match from /api/get using track title, artist, album, and duration.

        If no synced lyrics are found, strips edition/remaster/featured suffixes and falls back to /api/search within a ±4 s duration window.

    Cache Policy: Synced and instrumental matches are cached permanently by track metadata hash; misses or unsynced-only results are re-checked after 24 hours.

Theming

spotify-lyrics reads color overrides from $XDG_CONFIG_HOME/spotify-lyrics/colors.conf (defaults to ~/.config/spotify-lyrics/colors.conf) and applies updates instantaneously without restarting.
Available color keys
Key	Default	Target element
surface	#16161e	Card background (rendered at 94% opacity)
on_surface	#e6e6f0	Inactive lyrics and status messages
on_surface_variant	#a9a9bd	Top header (track title, artist, and sync badge)
primary	#b4a1ff	Active karaoke fill, progress bar, and animated dots
outline	#3a3a4c	1px rounded card border
Example colors.conf
Ini

surface = #16161e
on_surface = #e6e6f0
on_surface_variant = #a9a9bd
primary = #b4a1ff
outline = #3a3a4c

    Dynamic wallpaper themes (e.g., Noctalia / Matugen): If your desktop theme engine generates colors.conf, change your wallpaper or restart the theme daemon once after installation so the initial palette file is created.

Configuration & paths
Environment variables
Variable	Default	Description
SPOTIFY_LYRICS_API	https://lrclib.net	Base URL for an LRCLIB-compatible lyrics server
SPOTIFY_LYRICS_PLAYERS	spotify,spotifyd,spotify_player,ncspot	Comma-separated list of MPRIS player names in priority order

You can override these in your shell profile or compositor environment—for example, to prioritize ncspot or include another MPRIS-compatible player:
Bash

SPOTIFY_LYRICS_PLAYERS="ncspot,spotify" spotify-lyrics

XDG directories
Path	Purpose
~/.config/spotify-lyrics/colors.conf	Custom hex color overrides
~/.cache/spotify-lyrics/	Cached LRCLIB JSON responses
~/.local/state/spotify-lyrics/offsets.json	Saved per-track sync offsets (Artist - Title)
Project structure
Text

spotify-lyrics/
├── spotify-lyrics      # Main GTK4 + Layer Shell overlay application
├── install.sh          # Installer script deploying to ~/.local/bin
├── .gitignore          # Python cache and temporary file exclusions
├── LICENSE             # Project license file
└── README.md           # Project documentation

Notes & limitations

    Lyrics source: Lyrics are fetched from LRCLIB, a free community-driven database—not directly from Spotify—so very new, niche, or local tracks may not be available yet.

    Timing precision: Most LRCLIB entries provide one timestamp per line, so word-by-word karaoke progression is estimated proportionally across the line duration. When LRCLIB includes word-level timestamps, exact word timings are used automatically.

    Sync offsets: Audio buffer latency or slight differences between releases (e.g., radio edit vs. album version) can cause minor drift. Use the mouse wheel over the overlay to adjust sync in 0.1 s steps; your offset is saved per song.

Troubleshooting

    Wayland compositor does not support wlr-layer-shell
    You are running under X11 or a compositor without wlr-layer-shell support (such as default GNOME Wayland). Ensure you are on a compatible Wayland compositor.

    Missing dependency: could not load libgtk4-layer-shell.so.0
    Install gtk4-layer-shell via pacman. The script automatically preloads the shared library via ctypes (RTLD_GLOBAL), so manual LD_PRELOAD wrappers are not required.

    Player is playing music, but overlay says Open Spotify and play a track
    Check the player's MPRIS bus name with busctl --user list | grep MediaPlayer2 and ensure its short name is included in SPOTIFY_LYRICS_PLAYERS.

Bugs and feature requests

Found a bug or have an idea for an improvement? Please check existing issues first. If your issue isn't listed, open a new one with your compositor name, player, and any terminal output from running spotify-lyrics.
Contributing

Contributions are welcome!

    Fork the repository and create your branch from main.

    Keep the code clean and self-contained (standard library + GTK4/GObject bindings).

    Test your changes on a wlr-layer-shell Wayland compositor.

    Open a pull request describing what changed and why.
