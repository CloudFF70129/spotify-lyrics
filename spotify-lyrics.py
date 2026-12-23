#!/usr/bin/python3
import ctypes
import gzip
import hashlib
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from bisect import bisect_right
from pathlib import Path
os.environ.setdefault("GSK_RENDERER", "ngl")


def _load_layer_shell():
    """Preload libgtk4-layer-shell globally before GTK pulls in libwayland-client."""
    for soname in ("libgtk4-layer-shell.so.0", "libgtk4-layer-shell.so"):
        try:
            ctypes.CDLL(soname, mode=ctypes.RTLD_GLOBAL)
            return
        except OSError:
            continue
    raise OSError("could not load libgtk4-layer-shell.so.0")


try:
    _load_layer_shell()
    import gi

    for namespace, version in (("Gtk", "4.0"), ("Gdk", "4.0"), ("Gsk", "4.0"), ("Graphene", "1.0")):
        gi.require_version(namespace, version)
    gi.require_version("Gtk4LayerShell", "1.0")
    from gi.repository import Gdk, Gio, GLib, Graphene, Gsk, Gtk, Pango
    from gi.repository import Gtk4LayerShell as LayerShell
except (OSError, ImportError, ValueError) as exc:
    sys.exit(
        f"Missing dependency: {exc}\n"
        "Install on Arch Linux with:\n"
        "  sudo pacman -S --needed python python-gobject gtk4 gtk4-layer-shell python-yaml"
    )

try:
    import yaml
except ImportError:
    yaml = None

APP_ID = "dev.fabricio.SpotifyLyrics"
WIDTH, HEIGHT = 600, 190
API = os.environ.get("SPOTIFY_LYRICS_API", "https://lrclib.net").rstrip("/")
PLAYERS = [
    p.strip()
    for p in os.environ.get("SPOTIFY_LYRICS_PLAYERS", "spotify,spotifyd,spotify_player,ncspot").split(",")
    if p.strip()
]
USER_AGENT = "spotify-lyrics/1.1 (Arch Linux)"


def xdg_dir(env_var, fallback_rel):
    base = os.environ.get(env_var, "")
    root = Path(base) if base.startswith("/") else Path.home() / fallback_rel
    return root / "spotify-lyrics"


CONFIG_DIR = xdg_dir("XDG_CONFIG_HOME", ".config")
CACHE_DIR = xdg_dir("XDG_CACHE_HOME", ".cache")
STATE_DIR = xdg_dir("XDG_STATE_HOME", ".local/state")


TIME_TAG = re.compile(r"\[(\d+):(\d+(?:[.:]\d+)?)\]")
WORD_TAG = re.compile(r"<(\d+):(\d+(?:[.:]\d+)?)>")
OFFSET_TAG = re.compile(r"^\[offset:\s*([+-]?\d+)\]", re.M | re.I)
TITLE_SUFFIX_RE = re.compile(r"\s+-\s+.*(?:remaster|version|edit|mix|live|mono|stereo|feat\.).*$", re.I)
TITLE_BRACKET_RE = re.compile(
    r"\s*[\(\[][^\)\]]*(?:feat|ft\.?|with|remaster|version|edit|mix|deluxe|bonus|explicit|live|mono|stereo)[^\)\]]*[\)\]]",
    re.I,
)


def to_seconds(minutes, secs):
    return int(minutes) * 60 + float(secs.replace(":", "."))


class Line:
    __slots__ = ("start", "text", "words", "end")

    def __init__(self, start, text, words=None, end=None):
        self.start = start
        self.text = text
        self.words = words or []
        self.end = end


def parse_lrc(lrc):
    """Parse standard and enhanced (<mm:ss.xx> word-timed) LRC text."""
    offset = 0.0
    if found := OFFSET_TAG.search(lrc):
        offset = int(found.group(1)) / 1000.0

    raw = []
    for row in lrc.splitlines():
        stamps, pos = [], 0
        while match := TIME_TAG.match(row, pos):
            stamps.append(to_seconds(*match.groups()) - offset)
            pos = match.end()
        if not stamps:
            continue

        parts = WORD_TAG.split(row[pos:])
        text, marks = parts[0], []
        for i in range(1, len(parts), 3):
            marks.append((to_seconds(parts[i], parts[i + 1]) - offset, len(text)))
            text += parts[i + 2]

        lead = len(text) - len(text.lstrip())
        text = text.strip()
        for stamp in stamps:
            words = []
            for i, (begin, idx) in enumerate(marks):
                stop = marks[i + 1][0] if i + 1 < len(marks) else None
                nxt = marks[i + 1][1] if i + 1 < len(marks) else len(text) + lead
                a = max(0, idx - lead)
                b = max(0, min(len(text), nxt - lead))
                if b > a:
                    words.append((begin, stop, a, b))
            raw.append(Line(stamp, text, words))

    raw.sort(key=lambda item: item.start)
    return finish_lines(raw)


def parse_lyricsfile(source):
    """Parse YAML-based word-timed lyricsfile payloads if PyYAML is available."""
    if yaml is None:
        return []
    try:
        doc = yaml.safe_load(source) or {}
        if not isinstance(doc, dict):
            return []
        offset = ((doc.get("metadata") or {}).get("offset_ms") or 0) / 1000.0
        lines, any_words = [], False
        for item in doc.get("lines") or []:
            text, words, cursor = "", [], 0
            for word in item.get("words") or []:
                piece = str(word.get("text") or "").replace("\r", "").replace("\n", " ")
                end_ms = word.get("end_ms")
                words.append((
                    word["start_ms"] / 1000.0 - offset,
                    end_ms / 1000.0 - offset if end_ms is not None else None,
                    cursor,
                    cursor + len(piece),
                ))
                text += piece
                cursor += len(piece)

            any_words = any_words or bool(words)
            fallback_text = str(item.get("text") or "").replace("\r", "").replace("\n", " ")
            text = (text or fallback_text).strip()
            clamped_words = [
                (a, b, a_i, min(len(text), b_i))
                for a, b, a_i, b_i in words
                if a_i < len(text) and min(len(text), b_i) > a_i
            ]
            end_ms = item.get("end_ms")
            lines.append(Line(
                item["start_ms"] / 1000.0 - offset,
                text,
                clamped_words,
                end_ms / 1000.0 - offset if end_ms is not None else None,
            ))
        return finish_lines(sorted(lines, key=lambda item: item.start)) if any_words else []
    except (yaml.YAMLError, KeyError, TypeError, ValueError):
        return []


def finish_lines(lines):
    """Fill missing line/word end times and insert instrumental break indicators."""
    out = []
    for i, line in enumerate(lines):
        nxt = lines[i + 1].start if i + 1 < len(lines) else line.start + 6.0
        gap = max(0.2, nxt - line.start)
        if not line.text:
            if gap >= 4.0:
                if out and out[-1].text == "•••":
                    out[-1].end = nxt
                else:
                    out.append(Line(line.start, "•••", end=nxt))
            continue

        if line.end is None or line.end < line.start:
            line.end = line.start + min(gap * 0.96, 0.8 + len(line.text) * 0.11)

        line.words = [
            (a, max(a + 0.05, b) if b is not None else max(a + 0.3, line.end), i0, i1)
            for a, b, i0, i1 in line.words
        ]
        out.append(line)

        if nxt - line.end >= 7.0 and i + 1 < len(lines) and lines[i + 1].text:
            out.append(Line(line.end + 0.6, "•••", end=nxt))

    if out and out[0].start >= 5.0:
        if out[0].text == "•••":
            out[0].start = 0.0
        else:
            out.insert(0, Line(0.0, "•••", end=out[0].start))
    return out


def sung_chars(line, now):
    """Return fractional character count sung at the given playback timestamp."""
    total = len(line.text)
    if total == 0:
        return 0.0
    if line.words:
        done = 0.0
        for start, end, i0, i1 in line.words:
            if now >= end:
                done = i1
            elif now >= start:
                return min(total, i0 + (i1 - i0) * (now - start) / max(0.05, end - start))
            else:
                break
        return min(total, done)
    return total * max(0.0, min(1.0, (now - line.start) / max(0.05, line.end - line.start)))


def clean_title(title):
    cleaned = TITLE_SUFFIX_RE.sub("", title)
    cleaned = TITLE_BRACKET_RE.sub("", cleaned).strip()
    return cleaned or title


def http_json(path, params):
    url = f"{API}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept-Encoding": "gzip",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
            if "gzip" in (resp.headers.get("Content-Encoding") or "").lower():
                raw = gzip.decompress(raw)
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 404):
            return None
        raise


def _has_synced(record):
    return bool(
        isinstance(record, dict)
        and (record.get("lyricsfile") or record.get("syncedLyrics") or record.get("instrumental"))
    )


def fetch_record(track):
    """Fetch lyrics metadata from local cache or LRCLIB."""
    has_length = track["length"] > 0
    key = hashlib.sha1(
        f"{track['artist']}\0{track['title']}\0{track['album']}\0{round(track['length'])}".encode()
    ).hexdigest()
    cached = CACHE_DIR / f"{key}.json"

    if has_length and cached.exists():
        try:
            data = json.loads(cached.read_text())
            if isinstance(data, dict) and (_has_synced(data) or time.time() - cached.stat().st_mtime < 86400):
                return data
        except (OSError, ValueError):
            pass

    record = None
    if has_length:
        res = http_json("/api/get", {
            "track_name": track["title"],
            "artist_name": track["artist"],
            "album_name": track["album"],
            "duration": round(track["length"]),
        })
        if isinstance(res, dict):
            record = res

    if not _has_synced(record):
        results = http_json("/api/search", {
            "track_name": clean_title(track["title"]),
            "artist_name": track["artist"],
        })
        if not isinstance(results, list):
            results = []

        def matches_duration(item):
            return not has_length or abs((item.get("duration") or 0) - track["length"]) <= 4

        synced = [
            r for r in results
            if isinstance(r, dict) and (r.get("lyricsfile") or r.get("syncedLyrics")) and matches_duration(r)
        ]
        if synced:
            record = min(synced, key=lambda r: abs((r.get("duration") or 0) - track["length"])) if has_length else synced[0]
        elif not record:
            record = next(
                (r for r in results if isinstance(r, dict) and r.get("plainLyrics") and matches_duration(r)),
                None,
            )

    record = record if isinstance(record, dict) else {}
    if has_length:
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            tmp = cached.with_suffix(".tmp")
            tmp.write_text(json.dumps(record))
            tmp.replace(cached)
        except OSError:
            pass
    return record


def lyrics_from_record(record):
    if record.get("instrumental"):
        return [], "♪ Instrumental ♪"
    lines = parse_lyricsfile(record["lyricsfile"]) if record.get("lyricsfile") else []
    if not lines and record.get("syncedLyrics"):
        lines = parse_lrc(record["syncedLyrics"])
    if lines:
        return lines, ""
    if record.get("plainLyrics"):
        return [], "Only unsynced lyrics available"
    return [], "No lyrics found for this track"


class Player:
    """Tracks playback state and interpolated position via MPRIS D-Bus."""

    PATH = "/org/mpris/MediaPlayer2"
    IFACE = "org.mpris.MediaPlayer2.Player"

    def __init__(self, on_track):
        self.on_track = on_track
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.name = None
        self.owner = None
        self.track = None
        self.playing = False
        self.rate = 1.0
        self.anchor_pos = 0.0
        self.anchor_time = time.monotonic()
        self.pending = False
        self._repoll = False
        self._snap = False
        self._poll_id = 0
        self._notified = False
        self._last_raw_pos = None

        self.bus.signal_subscribe(
            "org.freedesktop.DBus", "org.freedesktop.DBus", "NameOwnerChanged",
            "/org/freedesktop/DBus", None, Gio.DBusSignalFlags.NONE, self._on_name_changed,
        )
        self.bus.signal_subscribe(
            None, "org.freedesktop.DBus.Properties", "PropertiesChanged",
            self.PATH, None, Gio.DBusSignalFlags.NONE, self._on_signal, False,
        )
        self.bus.signal_subscribe(
            None, self.IFACE, "Seeked",
            self.PATH, None, Gio.DBusSignalFlags.NONE, self._on_signal, True,
        )
        self.poll()
        GLib.timeout_add(400, self._tick)

    def _matches_player(self, name):
        for wanted in PLAYERS:
            base = f"org.mpris.MediaPlayer2.{wanted}"
            if name == base or name.startswith(base + "."):
                return True
        return False

    def _on_name_changed(self, _conn, _sender, _path, _iface, _sig, params):
        name, old_owner, new_owner = params.unpack()
        if self.owner and (old_owner == self.owner or name == self.name):
            if not new_owner:
                self.name = None
                self.owner = None
                self.playing = False
                self._poll_id += 1
                self.pending = False
                self._repoll = False
                self._last_raw_pos = None
                self._set_track(None)
            elif name == self.name:
                self.owner = new_owner
                self.poll()
        elif not self.name and new_owner and self._matches_player(name):
            self.poll()

    def _on_signal(self, _conn, sender, _path, _iface, _sig, _params, is_seek):
        if self.owner and sender == self.owner:
            if is_seek:
                self._snap = True
            self.poll()

    def _tick(self):
        self.poll()
        return True

    def position(self):
        if not self.playing:
            return self.anchor_pos
        return self.anchor_pos + (time.monotonic() - self.anchor_time) * self.rate

    def _find(self):
        names = self.bus.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus",
            "org.freedesktop.DBus", "ListNames", None, None,
            Gio.DBusCallFlags.NONE, 1000, None,
        ).unpack()[0]
        for wanted in PLAYERS:
            base = f"org.mpris.MediaPlayer2.{wanted}"
            for name in names:
                if name == base or name.startswith(base + "."):
                    try:
                        owner = self.bus.call_sync(
                            "org.freedesktop.DBus", "/org/freedesktop/DBus",
                            "org.freedesktop.DBus", "GetNameOwner", GLib.Variant("(s)", (name,)),
                            None, Gio.DBusCallFlags.NONE, 1000, None,
                        ).unpack()[0]
                        return name, owner
                    except GLib.Error:
                        continue
        return None, None

    def poll(self):
        if self.pending:
            self._repoll = True
            return
        if not self.name:
            self.name, self.owner = self._find()
            if not self.name:
                self._last_raw_pos = None
                self._set_track(None)
                return

        self._poll_id += 1
        self.pending = True
        self._repoll = False
        snap = self._snap
        self._snap = False
        state = (self._poll_id, time.monotonic(), snap)

        self.bus.call(
            self.name, self.PATH, "org.freedesktop.DBus.Properties", "GetAll",
            GLib.Variant("(s)", (self.IFACE,)), None, Gio.DBusCallFlags.NONE,
            1000, None, self._reply, state,
        )

    def _reply(self, bus, result, state):
        poll_id, sent, snap = state
        if poll_id != self._poll_id:
            return
        self.pending = False
        try:
            props = bus.call_finish(result).unpack()[0]
        except GLib.Error:
            self.name = None
            self.owner = None
            self.playing = False
            self._last_raw_pos = None
            self._set_track(None)
            return

        now = time.monotonic()
        meta = props.get("Metadata") or {}
        title = meta.get("xesam:title") or ""
        track = None
        if title:
            raw_artists = meta.get("xesam:artist")
            if isinstance(raw_artists, str):
                artist = raw_artists
            elif raw_artists:
                artist = str(raw_artists[0])
            else:
                artist = ""
            track = {
                "id": str(meta.get("mpris:trackid") or ""),
                "title": str(title),
                "artist": artist,
                "album": str(meta.get("xesam:album") or ""),
                "length": (meta.get("mpris:length") or 0) / 1e6,
            }

        playing = props.get("PlaybackStatus") == "Playing"
        rate = props.get("Rate") or 1.0
        self.rate = rate if rate > 0 else 1.0

        changed = self._key(track) != self._key(self.track)
        raw_pos = props.get("Position")

        if changed:
            self._last_raw_pos = None

        if raw_pos is None:
            position = 0.0 if changed else self.position()
        else:
            position = raw_pos / 1e6
            if playing:
                position += ((now - sent) / 2) * self.rate

            # Si el reproductor repite la misma posición (p. ej. 0 o saltos cada 1s)
            # mientras sigue reproduciendo, seguir interpolando con el reloj local.
            stale_pos = (
                not changed
                and not snap
                and playing
                and self.playing
                and raw_pos == self._last_raw_pos
            )
            if stale_pos:
                position = self.position()
            else:
                drift = position - self.position()
                if not changed and not snap and playing and self.playing and abs(drift) < 0.3:
                    position = self.position() + drift * 0.15

            self._last_raw_pos = raw_pos

        self.anchor_pos = position
        self.anchor_time = now
        self.playing = playing
        self._set_track(track)

        if self._repoll:
            self.poll()

    @staticmethod
    def _key(track):
        return (track["title"], track["artist"], track["id"], track["length"] > 0) if track else None

    def _set_track(self, track):
        if not self._notified or self._key(track) != self._key(self.track):
            self._notified = True
            self.track = track
            self.on_track(track)


DEFAULT_COLORS = {
    "surface": "#16161e",
    "on_surface": "#e6e6f0",
    "on_surface_variant": "#a9a9bd",
    "primary": "#b4a1ff",
    "outline": "#3a3a4c",
}

PAD_X = 28
HEADER_H = 34
BOTTOM_PAD = 6
CORNER_RADIUS = 22
LEAD_TIME = 0.12


def parse_rgba(value, fallback="#ffffff"):
    color = Gdk.RGBA()
    if not color.parse(value):
        color.parse(fallback)
    return color


def with_alpha(base, alpha):
    color = Gdk.RGBA()
    color.red = base.red
    color.green = base.green
    color.blue = base.blue
    color.alpha = alpha
    return color


def rect(x, y, w, h):
    return Graphene.Rect().init(x, y, w, h)


class LyricsView(Gtk.Widget):
    """Custom GTK4 widget rendering animated, karaoke-highlighted lyrics."""

    def __init__(self):
        super().__init__()
        self.set_size_request(WIDTH, HEIGHT)
        self.player = None
        self.lines, self.starts = [], []
        self.message = "Looking for Spotify…"
        self.track = None
        self.index = -1
        self.scroll = 0.0
        self.last_frame = None
        self.last_draw = 0.0
        self.offset = 0.0
        self.offset_shown_until = 0.0
        self.reveal = 0.0
        self.closing = False
        self.on_closed = None
        self.generation = 0
        self.layouts = {}
        self.offsets = self._read_offsets()
        self._save_timer = 0

        self.palette = {}
        self.load_colors()
        self.monitor = None
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            self.monitor = Gio.File.new_for_path(str(CONFIG_DIR)).monitor_directory(
                Gio.FileMonitorFlags.NONE, None
            )
            self.monitor.connect("changed", self._on_config_changed)
        except (OSError, GLib.Error):
            pass
        self.add_tick_callback(self.on_frame)

    def _on_config_changed(self, _monitor, file, _other, event):
        if event not in (
            Gio.FileMonitorEvent.CHANGED,
            Gio.FileMonitorEvent.CHANGES_DONE_HINT,
            Gio.FileMonitorEvent.CREATED,
            Gio.FileMonitorEvent.MOVED_IN,
        ):
            return
        if file is None or file.get_basename() == "colors.conf":
            self.load_colors()

    def load_colors(self):
        """Load key=#rrggbb overrides from $XDG_CONFIG_HOME/spotify-lyrics/colors.conf."""
        colors = dict(DEFAULT_COLORS)
        try:
            for row in (CONFIG_DIR / "colors.conf").read_text().splitlines():
                key, sep, value = row.partition("=")
                key, value = key.strip(), value.strip()
                if sep and key in colors and value.startswith("#"):
                    colors[key] = value
        except OSError:
            pass
        self.palette = {k: parse_rgba(v, DEFAULT_COLORS[k]) for k, v in colors.items()}
        self.queue_draw()

    def set_track(self, track):
        same_song = (
            track is not None
            and self.track is not None
            and track["id"] == self.track["id"]
            and track["title"] == self.track["title"]
            and track["artist"] == self.track["artist"]
        )
        self.track = track
        if same_song and self.lines:
            self.queue_draw()
            return

        self.generation += 1
        self.lines, self.starts, self.index, self.scroll = [], [], -1, 0.0
        self.layouts.clear()
        self.offset = self.offsets.get(self.offset_key(), 0.0)

        if not track:
            self.message = "Open Spotify and play a track"
            self.queue_draw()
            return
        if "/ad/" in track["id"] or track["id"].startswith("spotify:ad"):
            self.message = "Advertisement"
            self.queue_draw()
            return

        self.message = "Fetching lyrics…"
        self.queue_draw()
        threading.Thread(target=self.download, args=(track, self.generation), daemon=True).start()

    def download(self, track, generation):
        try:
            lines, message = lyrics_from_record(fetch_record(track))
        except Exception as exc:
            print(f"spotify-lyrics: {exc}", file=sys.stderr)
            lines, message = [], "Could not reach LRCLIB"
        GLib.idle_add(self.apply, lines, message, generation)

    def apply(self, lines, message, generation):
        if generation == self.generation:
            self.lines, self.message = lines, message
            self.starts = [line.start for line in lines]
            self.index = -1
            self.layouts.clear()
            self.queue_draw()
        return GLib.SOURCE_REMOVE

    def offset_key(self):
        return f"{self.track['artist']} - {self.track['title']}" if self.track else ""

    @staticmethod
    def _read_offsets():
        try:
            data = json.loads((STATE_DIR / "offsets.json").read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_offsets(self):
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            target = STATE_DIR / "offsets.json"
            tmp = target.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.offsets, ensure_ascii=False))
            tmp.replace(target)
        except OSError:
            pass

    def _on_save_timeout(self):
        self._save_timer = 0
        self._write_offsets()
        return GLib.SOURCE_REMOVE

    def flush_offsets(self):
        if self._save_timer:
            GLib.source_remove(self._save_timer)
            self._save_timer = 0
            self._write_offsets()

    def _schedule_save(self):
        if self._save_timer:
            GLib.source_remove(self._save_timer)
        self._save_timer = GLib.timeout_add(300, self._on_save_timeout)

    def nudge(self, delta):
        if not self.track:
            return
        self.offset = round(self.offset + delta, 2) or 0.0
        self._store_offset()

    def reset_offset(self):
        if not self.track:
            return
        self.offset = 0.0
        self._store_offset()

    def _store_offset(self):
        self.offset_shown_until = time.monotonic() + 1.6
        key = self.offset_key()
        if self.offset == 0.0:
            self.offsets.pop(key, None)
        else:
            self.offsets[key] = self.offset
        self._schedule_save()
        self.queue_draw()

    def now(self):
        return (self.player.position() if self.player else 0.0) + self.offset

    def on_frame(self, _widget, clock):
        t = clock.get_frame_time() / 1e6
        dt = min(0.1, t - self.last_frame) if self.last_frame else 0.016
        self.last_frame = t
        step = dt / 0.22

        if self.closing:
            self.reveal = max(0.0, self.reveal - step)
            if self.reveal == 0.0 and self.on_closed:
                self.on_closed()
                return GLib.SOURCE_REMOVE
        else:
            self.reveal = min(1.0, self.reveal + step)

        if self.lines:
            self.index = bisect_right(self.starts, self.now() + LEAD_TIME) - 1
            target = max(0, self.index)
            if abs(target - self.scroll) > 4:
                self.scroll = target - (1 if target > self.scroll else -1)
            self.scroll += (target - self.scroll) * min(1.0, dt * 11)
            moving = abs(target - self.scroll) > 0.002
        else:
            moving = False

        playing = bool(self.player and self.player.playing)
        if moving or playing or self.closing or self.reveal < 1.0 or t - self.last_draw > 0.25:
            self.last_draw = t
            self.queue_draw()
        return GLib.SOURCE_CONTINUE

    def layout(self, text, size, weight, wrap=True):
        key = (text, size, weight, wrap)
        if key not in self.layouts:
            if len(self.layouts) > 300:
                self.layouts.clear()
            pango = self.create_pango_layout(text)
            font = self.get_pango_context().get_font_description().copy()
            font.set_absolute_size(size * Pango.SCALE)
            font.set_weight(weight)
            pango.set_font_description(font)
            pango.set_width((WIDTH - PAD_X * 2) * Pango.SCALE)
            pango.set_alignment(Pango.Alignment.CENTER)
            pango.set_ellipsize(Pango.EllipsizeMode.END)
            if wrap:
                pango.set_wrap(Pango.WrapMode.WORD_CHAR)
                pango.set_height(-2)
            self.layouts[key] = pango
        return self.layouts[key]

    def draw_text(self, snap, pango, color, x, y):
        snap.save()
        snap.translate(Graphene.Point().init(x, y))
        snap.append_layout(pango, color)
        snap.restore()

    def draw_karaoke(self, snap, line, pango, y):
        """Render the active line with a clipped accent fill tracking sung progress."""
        self.draw_text(snap, pango, with_alpha(self.palette["on_surface"], 0.38), PAD_X, y)
        chars = sung_chars(line, self.now())
        whole = int(chars)
        byte_idx = len(line.text[:whole].encode())
        has_next = whole < len(line.text)
        accent = self.palette["primary"]

        cursor = pango.get_iter()
        while True:
            row = cursor.get_line_readonly()
            _, logical = cursor.get_line_extents()
            top = y + logical.y / Pango.SCALE
            left = PAD_X + logical.x / Pango.SCALE
            height = logical.height / Pango.SCALE

            if byte_idx >= row.start_index + row.length:
                fill = logical.width / Pango.SCALE
            elif byte_idx >= row.start_index:
                x0 = row.index_to_x(byte_idx, False) / Pango.SCALE
                x1 = row.index_to_x(byte_idx, True) / Pango.SCALE if has_next else x0
                fill = min(x0, x1) + abs(x1 - x0) * (chars - whole)
            else:
                fill = 0.0

            if fill > 0:
                snap.push_clip(rect(left, top, fill, height))
                self.draw_text(snap, pango, accent, PAD_X, y)
                snap.pop()

            if not cursor.next_line():
                break

    def fade_mask(self, snap, y, height):
        white = parse_rgba("#ffffff")
        stops = []
        for offset, alpha in ((0.0, 0.0), (20 / height, 1.0), (1 - 14 / height, 1.0), (1.0, 0.0)):
            stop = Gsk.ColorStop()
            stop.offset = offset
            stop.color = with_alpha(white, alpha)
            stops.append(stop)
        snap.append_linear_gradient(
            rect(0, y, WIDTH, height),
            Graphene.Point().init(0, y),
            Graphene.Point().init(0, y + height),
            stops,
        )

    def draw_dots(self, snap, line, y):
        progress = max(0.0, min(1.0, (self.now() - line.start) / max(0.1, line.end - line.start)))
        for i in range(3):
            level = max(0.0, min(1.0, progress * 3 - i))
            radius = 5 + 2 * level
            cx = WIDTH / 2 + (i - 1) * 26
            bounds = rect(cx - radius, y - radius, radius * 2, radius * 2)
            dot = Gsk.RoundedRect()
            dot.init_from_rect(bounds, radius)
            snap.push_rounded_clip(dot)
            base = self.palette["primary" if level > 0 else "on_surface"]
            snap.append_color(with_alpha(base, 0.3 + 0.7 * level), bounds)
            snap.pop()

    def do_snapshot(self, snap):
        ease = 1 - (1 - self.reveal) ** 3
        snap.push_opacity(ease)
        snap.save()
        snap.translate(Graphene.Point().init(0, (ease - 1) * 28))

        card = Gsk.RoundedRect()
        card.init_from_rect(rect(0, 0, WIDTH, HEIGHT), CORNER_RADIUS)
        snap.push_rounded_clip(card)
        snap.append_color(with_alpha(self.palette["surface"], 0.94), rect(0, 0, WIDTH, HEIGHT))

        if self.track:
            header = (
                f"{self.track['title']}  ·  {self.track['artist']}"
                if self.track["artist"]
                else self.track["title"]
            )
            if time.monotonic() < self.offset_shown_until:
                header = f"Sync: {self.offset:+.1f} s"
            elif self.player and not self.player.playing:
                header = "⏸  " + header
            self.draw_text(
                snap,
                self.layout(header, 12, Pango.Weight.MEDIUM, False),
                self.palette["on_surface_variant"],
                PAD_X,
                11,
            )
            if self.track["length"] > 0 and self.player:
                part = max(0.0, min(1.0, self.player.position() / self.track["length"]))
                snap.append_color(with_alpha(self.palette["primary"], 0.9), rect(0, HEIGHT - 3, WIDTH * part, 3))

        body_h = HEIGHT - HEADER_H - BOTTOM_PAD
        snap.push_clip(rect(0, HEADER_H, WIDTH, body_h))
        if self.lines:
            snap.push_mask(Gsk.MaskMode.ALPHA)
            self.fade_mask(snap, HEADER_H, body_h)
            snap.pop()
            self.draw_lines(snap)
            snap.pop()
        else:
            pango = self.layout(self.message, 17, Pango.Weight.MEDIUM)
            height = pango.get_pixel_size()[1]
            self.draw_text(
                snap,
                pango,
                with_alpha(self.palette["on_surface"], 0.85),
                PAD_X,
                HEADER_H + (body_h - height) / 2,
            )
        snap.pop()

        snap.pop()
        snap.append_border(card, [1, 1, 1, 1], [with_alpha(self.palette["outline"], 0.8)] * 4)
        snap.restore()
        snap.pop()

    def draw_lines(self, snap):
        middle = HEADER_H + (HEIGHT - HEADER_H - BOTTOM_PAD) / 2
        gap = 9
        first = max(0, int(self.scroll) - 2)
        visible = range(first, min(len(self.lines), int(self.scroll) + 4))

        blocks = {}
        for i in visible:
            focus = max(0.0, 1.0 - abs(i - self.scroll))
            pango = self.layout(self.lines[i].text, 24, Pango.Weight.BOLD)
            scale = 0.68 + 0.32 * focus
            blocks[i] = (pango, scale, pango.get_pixel_size()[1] * scale)

        base = min(int(self.scroll), len(self.lines) - 1)
        frac = self.scroll - base
        centers = {base: 0.0}
        for i in range(base + 1, visible.stop):
            centers[i] = centers[i - 1] + (blocks[i - 1][2] + blocks[i][2]) / 2 + gap
        for i in range(base - 1, visible.start - 1, -1):
            centers[i] = centers[i + 1] - (blocks[i + 1][2] + blocks[i][2]) / 2 - gap
        shift = centers.get(base + 1, 0.0) * frac

        for i in visible:
            pango, scale, _ = blocks[i]
            line = self.lines[i]
            cy = middle + centers[i] - shift

            snap.save()
            snap.translate(Graphene.Point().init(WIDTH / 2, cy))
            snap.scale(scale, scale)
            snap.translate(Graphene.Point().init(-WIDTH / 2, -cy))
            top = cy - pango.get_pixel_size()[1] / 2

            if line.text == "•••":
                if i == self.index:
                    self.draw_dots(snap, line, cy)
                else:
                    self.draw_text(snap, pango, with_alpha(self.palette["on_surface"], 0.25), PAD_X, top)
            elif i == self.index:
                self.draw_karaoke(snap, line, pango, top)
            else:
                alpha = 0.22 if i < self.index else 0.42
                self.draw_text(snap, pango, with_alpha(self.palette["on_surface"], alpha), PAD_X, top)
            snap.restore()


class App(Gtk.Application):
    """Single-instance GTK application managing the Wayland overlay window."""

    def __init__(self):
        super().__init__(application_id=APP_ID)
        self.view = None
        self.exit_code = 0

    def do_activate(self):
        if self.view:
            self.toggle_close()
            return
        if not LayerShell.is_supported():
            print("spotify-lyrics: Wayland compositor does not support wlr-layer-shell", file=sys.stderr)
            self.exit_code = 1
            self.quit()
            return

        css = Gtk.CssProvider()
        css.load_from_string("window.lyrics { background: transparent; box-shadow: none; }")
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        window = Gtk.ApplicationWindow(application=self)
        window.add_css_class("lyrics")
        window.set_decorated(False)
        window.set_resizable(False)
        LayerShell.init_for_window(window)
        LayerShell.set_namespace(window, "spotify-lyrics")
        LayerShell.set_layer(window, LayerShell.Layer.OVERLAY)
        LayerShell.set_anchor(window, LayerShell.Edge.TOP, True)
        LayerShell.set_margin(window, LayerShell.Edge.TOP, 8)
        LayerShell.set_keyboard_mode(window, LayerShell.KeyboardMode.NONE)

        self.view = LyricsView()
        window.set_child(self.view)

        wheel = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.VERTICAL | Gtk.EventControllerScrollFlags.DISCRETE
        )
        wheel.connect("scroll", self._on_scroll)
        window.add_controller(wheel)

        mid_click = Gtk.GestureClick(button=2)
        mid_click.connect("pressed", self._on_middle_click)
        window.add_controller(mid_click)

        right_click = Gtk.GestureClick(button=3)
        right_click.connect("pressed", self._on_right_click)
        window.add_controller(right_click)

        for sig in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self._on_signal)

        self.view.on_closed = self.quit
        self.view.player = Player(self.view.set_track)
        window.present()

    def do_shutdown(self):
        if self.view:
            self.view.flush_offsets()
            self.view = None
        Gtk.Application.do_shutdown(self)

    def _on_scroll(self, _controller, _dx, dy):
        if dy != 0 and self.view:
            self.view.nudge(-0.1 if dy > 0 else 0.1)
        return True

    def _on_middle_click(self, _gesture, _n_press, _x, _y):
        if self.view:
            self.view.reset_offset()

    def _on_right_click(self, _gesture, _n_press, _x, _y):
        self.toggle_close()

    def _on_signal(self):
        self.quit()
        return GLib.SOURCE_REMOVE

    def toggle_close(self):
        if self.view:
            self.view.closing = not self.view.closing
        else:
            self.quit()


if __name__ == "__main__":
    app = App()
    rc = app.run(sys.argv)
    sys.exit(app.exit_code or rc)
