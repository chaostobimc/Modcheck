"""Music & Radio Cog: YouTube, Spotify, Live-Radio, Autoplay, Loop & Interaktive Controls."""
from __future__ import annotations

import asyncio
from collections import deque
import difflib
import os
import random
import re
import shlex
from typing import Any
from urllib.parse import parse_qs, quote, urlparse
import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot_core.config import (
    BASE_DIR,
    COLOR_ERROR,
    COLOR_GOLD,
    COLOR_MUSIC,
    COLOR_RADIO,
    COLOR_SPOTIFY,
    MUSIC_ENABLED,
    RADIO_STATIONS,
    SPOTIFY_CLIENT_ID,
    SPOTIFY_CLIENT_SECRET,
    STREAMER_CHANNEL,
    YOUTUBE_COOKIES_FILE,
    YOUTUBE_POT_PROVIDER_URL,
    runtime_settings,
)
from bot_core.storage import (
    clear_active_music_session,
    get_guild_music_prefs,
    get_guild_volume,
    get_user_favorites,
    load_active_music_sessions,
    remove_user_favorite,
    save_active_music_session,
    set_guild_music_prefs,
    set_guild_volume,
    toggle_user_favorite,
)

try:
    import yt_dlp
    YTDLP_AVAILABLE = True
except ImportError:
    yt_dlp = None  # type: ignore
    YTDLP_AVAILABLE = False

try:
    from spotdl import Spotdl
    SPOTDL_AVAILABLE = bool(SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET)
except Exception:
    Spotdl = None  # type: ignore
    SPOTDL_AVAILABLE = False

_spotdl_instance = None


def _get_spotdl():
    global _spotdl_instance
    if _spotdl_instance is None and SPOTDL_AVAILABLE and Spotdl is not None:
        try:
            _spotdl_instance = Spotdl(
                client_id=SPOTIFY_CLIENT_ID,
                client_secret=SPOTIFY_CLIENT_SECRET,
                no_cache=True,
            )
        except Exception as e:
            print(f"⚠️ [Spotify] Spotdl Init-Fehler: {e}")
    return _spotdl_instance


RADIO_FFMPEG_OPTIONS = {
    "before_options": "-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn",
}

YDL_TIMEOUTS = {
    "socket_timeout": 20,
    "request_timeout": 20,
    "extractor_retries": 2,
    # Deno is yt-dlp's default; Node >= 22 is also supported when installed.
    "js_runtimes": {"deno": {}, "node": {}},
}


def _cookie_and_pot_opts() -> dict[str, Any]:
    opts: dict[str, Any] = {}
    if YOUTUBE_COOKIES_FILE:
        cpath = (
            YOUTUBE_COOKIES_FILE
            if os.path.isabs(YOUTUBE_COOKIES_FILE)
            else os.path.join(BASE_DIR, YOUTUBE_COOKIES_FILE)
        )
        if os.path.isfile(cpath) and os.path.getsize(cpath) > 0:
            opts["cookiefile"] = cpath
    if YOUTUBE_POT_PROVIDER_URL:
        opts.setdefault("extractor_args", {})["youtubepot-bgutilhttp"] = {
            "base_url": [YOUTUBE_POT_PROVIDER_URL]
        }
    return opts


YTDL_SEARCH_OPTIONS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "nocheckcertificate": True,
    "ignoreerrors": True,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
    "extract_flat": True,
    "cachedir": False,
    **YDL_TIMEOUTS,
}

YTDL_PLAYLIST_OPTIONS = {
    "format": "bestaudio/best",
    "noplaylist": False,
    "nocheckcertificate": True,
    "ignoreerrors": True,
    "quiet": True,
    "no_warnings": True,
    "source_address": "0.0.0.0",
    "extract_flat": True,
    "playlistend": 50,
    "cachedir": False,
    **YDL_TIMEOUTS,
}

YDL_PLAYER_CLIENT_FALLBACKS: list[dict[str, Any] | None] = [
    None,
    {"extractor_args": {"youtube": {"player_client": ["visionos"]}}},
    {"extractor_args": {"youtube": {"player_client": ["tv_samsung"]}}},
    {"extractor_args": {"youtube": {"player_client": ["tv"]}}},
    {"extractor_args": {"youtube": {"player_client": ["web_embedded"]}}},
    {"extractor_args": {"youtube": {"player_client": ["android"]}}},
]


class SongInfo:
    __slots__ = (
        "title",
        "url",
        "webpage_url",
        "duration",
        "thumbnail",
        "requester",
        "is_radio",
        "artist",
    )

    def __init__(
        self,
        title: str,
        url: str,
        webpage_url: str,
        duration: int,
        thumbnail: str,
        requester: discord.abc.User | None,
        is_radio: bool = False,
        artist: str = "",
    ) -> None:
        self.title = title
        self.url = url
        self.webpage_url = webpage_url
        self.duration = int(duration) if duration else 0
        self.thumbnail = thumbnail or ""
        self.requester = requester
        self.is_radio = is_radio
        self.artist = artist or ""

    @property
    def duration_str(self) -> str:
        if self.is_radio or self.duration <= 0:
            return "🔴 LIVE"
        m, s = divmod(self.duration, 60)
        h, m = divmod(m, 60)
        return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m}:{s:02d}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "webpage_url": self.webpage_url,
            "duration": self.duration,
            "duration_str": self.duration_str,
            "thumbnail": self.thumbnail,
            "requester": getattr(self.requester, "display_name", "Autoplay") if self.requester else "Autoplay",
            "is_radio": self.is_radio,
        }


class GuildMusicState:
    def __init__(self, guild_id: int, bot: commands.Bot) -> None:
        self.guild_id = guild_id
        self.bot = bot
        self.queue: deque[SongInfo] = deque()
        self.current: SongInfo | None = None
        self.voice_client: discord.VoiceClient | None = None
        self.text_channel: discord.abc.Messageable | None = None
        self.last_np_message: discord.Message | None = None
        mprefs = get_guild_music_prefs(guild_id)
        self.autoplay: bool = bool(mprefs.get("autoplay", False))
        self.loop_mode: str = str(mprefs.get("loop_mode", "off"))
        self.volume_pct: int = get_guild_volume(guild_id)
        self.dj_user_id: int = 0
        self.history: deque[str] = deque(maxlen=60)
        self.played_tracks: deque[tuple[str, str, str]] = deque(maxlen=60)
        self.autoplay_pool: deque[SongInfo] = deque(maxlen=25)
        self.autoplay_seed_song: SongInfo | None = None
        self.is_loading: bool = False
        self._idle_seconds: int = 0
        self._empty_seconds: int = 0
        self._stale_current_seconds: int = 0
        self._lock = asyncio.Lock()
        self.consecutive_failures: int = 0

    def active_channel(self) -> discord.VoiceChannel | discord.StageChannel | None:
        """Gibt den aktuell verbundenen Voice-Kanal des Bots zurück (oder None)."""
        guild = self.bot.get_guild(self.guild_id)
        vc = (guild.voice_client if guild else None) or self.voice_client
        if vc is not None and vc.is_connected() and vc.channel is not None:
            return vc.channel
        if guild is not None and guild.me is not None and guild.me.voice and guild.me.voice.channel:
            return guild.me.voice.channel
        return None

    @staticmethod
    def _serialize_song(s: SongInfo) -> dict[str, Any]:
        return {
            "title": s.title,
            "url": s.url if s.is_radio else "",
            "webpage_url": s.webpage_url or s.url,
            "duration": int(s.duration or 0),
            "thumbnail": s.thumbnail or "",
            "is_radio": bool(s.is_radio),
            "artist": s.artist or "",
        }

    @staticmethod
    def _deserialize_song(d: dict[str, Any]) -> SongInfo:
        is_rad = bool(d.get("is_radio", False))
        wurl = str(d.get("webpage_url") or d.get("url") or "")
        return SongInfo(
            title=str(d.get("title") or "Unbekannt"),
            url=str(d.get("url") or wurl) if is_rad else "",
            webpage_url=wurl,
            duration=int(d.get("duration") or 0),
            thumbnail=str(d.get("thumbnail") or ""),
            requester=None,
            is_radio=is_rad,
            artist=str(d.get("artist") or ""),
        )

    def persist_session(self) -> None:
        """Sichert den aktuellen Song/Radiosender & die Queue für nahtlosen Auto-Resume nach Neustarts."""
        guild = self.bot.get_guild(self.guild_id)
        vc = self.voice_client or (guild.voice_client if guild else None)
        vc_ch = vc.channel if (vc and vc.is_connected() and vc.channel) else None
        if vc_ch is None or (self.current is None and not self.queue):
            clear_active_music_session(self.guild_id)
            return
        tc_id = getattr(self.text_channel, "id", 0) or 0
        save_active_music_session(
            self.guild_id,
            {
                "voice_channel_id": vc_ch.id,
                "text_channel_id": int(tc_id),
                "dj_user_id": int(self.dj_user_id or 0),
                "current": self._serialize_song(self.current) if self.current else None,
                "queue": [self._serialize_song(q) for q in list(self.queue)[:100]],
            },
        )

    def set_volume(self, pct: int) -> int:
        """Setzt die Lautstärke live (5%–200%) und speichert sie dauerhaft für diesen Server."""
        self.volume_pct = set_guild_volume(self.guild_id, pct)
        guild = self.bot.get_guild(self.guild_id)
        vc = self.voice_client or (guild.voice_client if guild else None)
        if vc is not None and getattr(vc, "source", None) is not None and hasattr(vc.source, "volume"):
            try:
                vc.source.volume = self.volume_pct / 100.0
            except Exception:
                pass
        return self.volume_pct

    async def restore_default_presence(self) -> None:
        try:
            default_act = discord.Activity(
                type=discord.ActivityType.watching,
                name=f"twitch.tv/{STREAMER_CHANNEL} • /help" if STREAMER_CHANNEL else "/help",
            )
            await self.bot.change_presence(activity=default_act)
        except Exception:
            pass

    async def clear_np_buttons_silently(self) -> None:
        msg = self.last_np_message
        self.last_np_message = None
        if msg is not None:
            try:
                await msg.edit(view=None)
            except Exception:
                pass

    async def cleanup(
        self,
        disconnect_voice: bool = True,
        clear_saved_session: bool = True,
    ) -> None:
        """Trennt die Voice-Verbindung zuverlässig & komplett lautlos (ohne Chat-Nachricht)."""
        if clear_saved_session:
            clear_active_music_session(self.guild_id)
            self.dj_user_id = 0
        self.queue.clear()
        self.current = None
        self.is_loading = False
        self._idle_seconds = 0
        self._empty_seconds = 0
        self._stale_current_seconds = 0
        self.history.clear()
        self.played_tracks.clear()
        self.autoplay_pool.clear()
        self.autoplay_seed_song = None
        await self.clear_np_buttons_silently()

        guild = self.bot.get_guild(self.guild_id)
        seen_vcs: list[discord.VoiceClient] = []
        for candidate in (self.voice_client, guild.voice_client if guild else None):
            if candidate is not None and candidate not in seen_vcs:
                seen_vcs.append(candidate)

        for vc in seen_vcs:
            try:
                if vc.is_playing() or vc.is_paused():
                    vc.stop()
            except Exception:
                pass
            if disconnect_voice:
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass

        # Falls der Bot auf dem Discord-Gateway noch im Kanal hängt (z. B. nach Neustart / Voice-Drop)
        if disconnect_voice and guild is not None:
            try:
                me = guild.me
                if me is not None and me.voice is not None and me.voice.channel is not None:
                    await guild.change_voice_state(channel=None)
            except Exception:
                pass

        self.voice_client = None
        await self.restore_default_presence()

    def reset_idle(self) -> None:
        self._idle_seconds = 0
        self._stale_current_seconds = 0

    def increment_idle(self, seconds: int = 1) -> None:
        self._idle_seconds += seconds

    @property
    def is_idle_timeout(self) -> bool:
        timeout = int(runtime_settings.get("music_idle_timeout") or 60)
        return self._idle_seconds >= max(5, timeout)


music_states: dict[int, GuildMusicState] = {}


def get_music_state(guild_id: int, bot: commands.Bot) -> GuildMusicState:
    if guild_id not in music_states:
        music_states[guild_id] = GuildMusicState(guild_id, bot)
    return music_states[guild_id]


def _count_humans_in_channel(
    guild: discord.Guild | None,
    channel: discord.abc.Snowflake | None,
    bot_id: int,
) -> int:
    """Zählt echte (nicht-Bot) Nutzer im Voice-Kanal über Gateway voice_states + Member-Liste."""
    if guild is None or channel is None:
        return 0
    fresh_ch = guild.get_channel(channel.id) or channel
    vstates = getattr(fresh_ch, "voice_states", None)
    if isinstance(vstates, dict) and vstates:
        humans = 0
        for uid in vstates:
            if uid == bot_id:
                continue
            member = guild.get_member(uid)
            if member is not None and member.bot:
                continue
            humans += 1
        return humans
    return sum(
        1
        for m in getattr(fresh_ch, "members", [])
        if not m.bot and m.id != bot_id
    )


def _human_user_ids_in_channel(
    guild: discord.Guild | None,
    channel: discord.abc.Snowflake | None,
    bot_id: int,
) -> set[int]:
    """Gibt die User-IDs aller menschlichen Nutzer im Voice-Kanal zurück."""
    if guild is None or channel is None:
        return set()
    fresh_ch = guild.get_channel(channel.id) or channel
    vstates = getattr(fresh_ch, "voice_states", None)
    if isinstance(vstates, dict) and vstates:
        out: set[int] = set()
        for uid in vstates:
            if uid == bot_id:
                continue
            member = guild.get_member(uid)
            if member is not None and member.bot:
                continue
            out.add(uid)
        return out
    return {
        m.id
        for m in getattr(fresh_ch, "members", [])
        if not m.bot and m.id != bot_id
    }


def _step_volume(current_pct: int, delta: int) -> int:
    """Berechnet den nächsten sauberen 10%-Schritt (10%–200%) und rastet zuverlässig auf 100% ein."""
    cur = max(5, min(200, int(current_pct)))
    if delta > 0:
        nxt = ((cur // 10) + 1) * 10
        if cur < 100 < nxt:
            nxt = 100
        return min(200, max(10, nxt))
    prev = ((cur - 1) // 10) * 10
    if prev < 100 < cur:
        prev = 100
    return max(10, min(200, prev))


def claim_or_check_dj(
    state: GuildMusicState,
    member: discord.abc.User | discord.Member,
    *,
    require_dj: bool = False,
) -> tuple[bool, str]:
    """Stellt sicher, dass nur die Person, die die Musik zuerst gestartet hat, steuern darf.

    - Startet jemand Musik, während der Bot in keinem Kanal ist, erhält diese Person die Steuerung (`dj_user_id`),
      bis der Bot den Kanal wieder verlässt.
    - Bei `require_dj=True` (Buttons, /skip, /stop, /volume, /shuffle, /autoplay, /radio) darf NUR diese Person bedienen.
    """
    guild = state.bot.get_guild(state.guild_id)
    bot_id = state.bot.user.id if state.bot.user else 0
    bot_ch = state.active_channel()

    if not isinstance(member, discord.Member) or not member.voice or not member.voice.channel:
        return False, "❌ Du musst in einem Voice-Kanal sein!"

    user_ch = member.voice.channel

    # Bot noch in keinem Voice-Kanal -> der Starter übernimmt die Sitzung!
    if bot_ch is None:
        if require_dj:
            return False, "❌ Keine aktive Wiedergabe."
        state.dj_user_id = member.id
        return True, ""

    # Bot ist bereits in einem anderen Kanal mit Zuhörern gebunden
    if user_ch.id != bot_ch.id:
        humans_there = _human_user_ids_in_channel(guild, bot_ch, bot_id)
        if humans_there:
            return False, f"❌ Der Bot spielt bereits in **{bot_ch.name}**!"
        state.dj_user_id = member.id
        return True, ""

    # Gleicher Voice-Kanal: Falls der ursprüngliche Starter den Kanal verlassen hat, übernimmt der Nächste
    humans_in_vc = _human_user_ids_in_channel(guild, bot_ch, bot_id)
    if state.dj_user_id == 0 or (humans_in_vc and state.dj_user_id not in humans_in_vc):
        state.dj_user_id = member.id

    if require_dj and member.id != state.dj_user_id:
        return (
            False,
            f"🔒 Nur <@{state.dj_user_id}> hat die Musik gestartet und kann den Player bedienen, "
            "bis der Bot den Kanal verlässt!",
        )
    return True, ""


async def ensure_voice_connected(
    state: GuildMusicState,
    target_channel: discord.VoiceChannel | discord.StageChannel,
) -> discord.VoiceClient:
    """Verbindet oder verschiebt den VoiceClient sauber (inkl. Sync mit guild.voice_client)."""
    guild = target_channel.guild
    existing: discord.VoiceClient | None = guild.voice_client or state.voice_client
    if existing is not None:
        if existing.is_connected():
            if existing.channel is None or existing.channel.id != target_channel.id:
                await existing.move_to(target_channel)
            state.voice_client = existing
            state.reset_idle()
            return existing
        try:
            await existing.disconnect(force=True)
        except Exception:
            pass

    vc = await target_channel.connect(self_deaf=True)
    state.voice_client = vc
    state.reset_idle()
    return vc


# ── YouTube Helpers ────────────────────────────────────────────────────────

def _is_url(q: str) -> bool:
    return q.startswith(("http://", "https://"))


def _is_playlist_url(q: str) -> bool:
    return _is_url(q) and ("list=" in q or "/playlist" in q)


def _entry_thumbnail(entry: dict[str, Any]) -> str:
    if entry.get("thumbnail"):
        return str(entry["thumbnail"])
    thumbs = entry.get("thumbnails")
    if isinstance(thumbs, list) and thumbs:
        return str(thumbs[-1].get("url", ""))
    vid = entry.get("id")
    if vid and len(str(vid)) == 11:
        return f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
    return ""


def _get_reference_url(entry: dict[str, Any], fallback_query: str = "") -> str:
    for key in ("webpage_url", "original_url", "url"):
        val = entry.get(key)
        if isinstance(val, str) and val.startswith("http") and "googlevideo.com" not in val:
            return val
    vid = entry.get("id")
    if vid:
        return f"https://www.youtube.com/watch?v={vid}"
    return fallback_query if _is_url(fallback_query) else ""


def _extract_yt_video_id(url: str) -> str:
    """Extrahiert die 11-stellige YouTube-Video-ID aus beliebigen YouTube-/YT-Music-URLs."""
    if not url:
        return ""
    try:
        parsed = urlparse(url)
        host = (parsed.netloc or "").lower()
        if "youtu.be" in host:
            vid = parsed.path.strip("/").split("/")[0]
            return vid if len(vid) == 11 else ""
        if "youtube.com" in host:
            qs = parse_qs(parsed.query)
            if "v" in qs and qs["v"]:
                vid = qs["v"][0]
                return vid if len(vid) == 11 else ""
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live", "v"):
                return parts[1] if len(parts[1]) == 11 else ""
    except Exception:
        pass
    m = re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else ""


def _clean_artist_name(raw: str) -> str:
    """Bereinigt Kanal-/Uploader-Namen wie 'Bonez MC - Topic' oder 'Rammstein Official' zum reinen Künstlernamen."""
    if not raw:
        return ""
    s = str(raw).strip()
    s = re.sub(r"\s*-\s*topic\b", "", s, flags=re.IGNORECASE)
    s = re.sub(
        r"\b(vevo|official\s*channel|official\s*music|official|offiziell|musik|music|records|recordings|tv)\b",
        "",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"\s+", " ", s).strip(" -–—|_•·")
    return s


def _entry_artist(entry: dict[str, Any] | None) -> str:
    if not entry:
        return ""
    for key in ("artist", "creator", "uploader", "channel"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            # Falls mehrere Künstler komma-separiert sind, den Hauptkünstler sauber behalten
            cleaned = _clean_artist_name(val.split(",")[0])
            if cleaned and cleaned.lower() not in ("various artists", "youtube", "unknown", "unbekannt"):
                return cleaned
    return ""


def _norm_tokens(text: str) -> str:
    s = text.lower()
    s = (
        s.replace("ä", "ae")
        .replace("ö", "oe")
        .replace("ü", "ue")
        .replace("ß", "ss")
    )
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _split_artist_track(title: str, fallback_artist: str = "") -> tuple[str, str]:
    """Zerlegt einen Videotitel in normalisierten `(artist_norm, track_norm)` ohne Reupload-/Video-Zusätze."""
    if not title:
        return _norm_tokens(fallback_artist), ""

    s = str(title)
    # 1) Klammern wie (Official Video), [Lyrics], (Prod. by ...), (HD), (Slowed), etc. entfernen
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]|\{[^}]*\}|【[^】]*】", " ", s)
    # 2) Nachgestellte Metadaten nach Pipe / Doppelslash abschneiden (z. B. "Artist - Song | 16BARS")
    s = re.split(r"\s(?:\||//|•)\s", s)[0]
    # 3) feat./ft./prod. Anhängsel für den Kern-Titelvergleich entfernen
    s = re.sub(r"\b(?:feat\.?|ft\.?|prod\.?\s*by|produced\s*by)\b.*$", " ", s, flags=re.IGNORECASE)
    s = re.sub(
        r"\b(?:official\s*(?:music\s*)?(?:video|audio|lyric\s*video|visualizer)|musikvideo|lyric\s*video|lyrics|audio|hd|4k|hq|remastered|radio\s*edit)\b",
        " ",
        s,
        flags=re.IGNORECASE,
    )

    artist_part = ""
    track_part = s
    for sep in (" - ", " – ", " — ", " ― "):
        if sep in s:
            left, right = s.split(sep, 1)
            if left.strip() and right.strip():
                artist_part = left.strip()
                track_part = right.strip()
                break

    if not artist_part and fallback_artist:
        artist_part = _clean_artist_name(fallback_artist)

    # Primären Künstler vor 'x', '&', ',', 'feat' isolieren für stabilen Vergleich
    primary_artist = re.split(r"\s(?:&|x|X|und|and|,|feat\.?|ft\.?)\s", artist_part)[0].strip()
    artist_norm = _norm_tokens(primary_artist or artist_part)
    track_norm = _norm_tokens(track_part)

    # Falls im Titel ohne Bindestrich der Künstlername am Anfang stand (z. B. "Apache 207 Roller") -> abziehen
    if artist_norm and track_norm.startswith(artist_norm + " "):
        stripped = track_norm[len(artist_norm) :].strip()
        if len(stripped) >= 2:
            track_norm = stripped

    return artist_norm, track_norm


def _build_song_record(song: SongInfo) -> tuple[str, str, str]:
    vid = _extract_yt_video_id(song.webpage_url) or (song.webpage_url or "").strip()
    a_norm, t_norm = _split_artist_track(song.title, song.artist)
    return (vid, a_norm, t_norm)


def _is_same_or_reupload(
    cand_title: str,
    cand_artist: str,
    cand_url: str,
    seen_records: list[tuple[str, str, str]],
) -> bool:
    """Erkennt zuverlässig denselben Song sowie Reuploads, Lyrics-Videos, Live-/Remix-/Topic-Kopien."""
    cand_vid = _extract_yt_video_id(cand_url) or cand_url.strip()
    cand_a, cand_t = _split_artist_track(cand_title, cand_artist)
    if not cand_t:
        return True

    cand_tokens = set(cand_t.split())

    for seen_vid, seen_a, seen_t in seen_records:
        if cand_vid and seen_vid and cand_vid == seen_vid:
            return True
        if not seen_t:
            continue

        seen_full = f"{seen_a} {seen_t}".strip() if seen_a else seen_t
        cand_full = f"{cand_a} {cand_t}".strip() if cand_a else cand_t

        # 1) Exakter Kern-Titel-Treffer oder voller "Künstler + Titel"-Treffer (auch ohne Bindestrich bei Reuploads!)
        if cand_t == seen_t or cand_t == seen_full or cand_full == seen_full:
            same_artist = bool(cand_a and seen_a and (cand_a in seen_a or seen_a in cand_a))
            if same_artist or cand_t == seen_full or cand_full == seen_full or len(cand_tokens) >= 2 or len(cand_t) >= 6:
                return True

        # 2) Teilstring-Treffer bei gleichem Künstler (z. B. "Roller" vs "Roller Live" / "Roller Pt 2")
        same_artist = bool(cand_a and seen_a and (cand_a in seen_a or seen_a in cand_a))
        if same_artist and len(cand_t) >= 4 and len(seen_t) >= 4:
            if cand_t in seen_t or seen_t in cand_t:
                return True

        # 3) Hohe Fuzzy-Ähnlichkeit des Songtitels (Reuploads mit leicht anderer Schreibweise)
        ratio = difflib.SequenceMatcher(None, cand_t, seen_t).ratio()
        if ratio >= 0.84 or (same_artist and ratio >= 0.74):
            return True

        # 4) Token-Überlappung (z. B. gleiche Wörter in anderer Reihenfolge oder mit Zusatzwort)
        seen_tokens = set(seen_t.split())
        min_len = min(len(cand_tokens), len(seen_tokens))
        if min_len >= 2:
            overlap = len(cand_tokens & seen_tokens) / min_len
            if overlap >= 0.85 or (same_artist and overlap >= 0.75):
                return True

    return False


_AUTOPLAY_JUNK_PATTERNS = re.compile(
    r"\b("
    r"slowed|reverb|sped\s*up|nightcore|8d\s*audio|bass\s*boosted|karaoke|instrumental|acapella|"
    r"backing\s*track|tutorial|piano\s*cover|guitar\s*cover|drum\s*cover|ai\s*cover|"
    r"reaction|reagiert|reacts\s*to|interview|podcast|gameplay|let'?s\s*play|walkthrough|"
    r"trailer|teaser|making\s*of|behind\s*the\s*scenes|vlog|prank|challenge|"
    r"compilation|best\s*of|full\s*album|ganzes\s*album|1\s*hour|1\s*stunde|10\s*hours|"
    r"stream\s*highlights|#shorts|shorts|tiktok\s*compilation"
    r")\b",
    re.IGNORECASE,
)


def _is_junk_autoplay_entry(
    entry: dict[str, Any],
    title: str,
    duration: int,
    seed_song: SongInfo,
) -> bool:
    """Filtert Nicht-Musik, Shorts, stundenlange Compilations, Livestreams und verfremdete Reuploads heraus."""
    if not title or title.lower() in ("unbekannt", "[deleted video]", "[private video]"):
        return True
    if entry.get("is_live") or entry.get("live_status") in ("is_live", "is_upcoming"):
        return True

    # Dauer-Check: Keine Shorts/Soundeffekte (< 70s) und keine langen Mixes/Podcasts (> 10 Min)
    max_dur = max(600, int(seed_song.duration * 1.8)) if seed_song.duration > 480 else 600
    if duration > 0 and (duration < 70 or duration > max_dur):
        return True

    # Verfremdete Versionen / Nicht-Musik ablehnen (außer der Nutzer hat selbst genau so etwas gestartet)
    m = _AUTOPLAY_JUNK_PATTERNS.search(title)
    if m:
        matched_word = m.group(1).lower()
        if matched_word not in seed_song.title.lower():
            return True

    return False


async def ytdl_extract(query: str, options: dict[str, Any]) -> dict[str, Any] | None:
    if not YTDLP_AVAILABLE or not runtime_settings.get("music_enabled", MUSIC_ENABLED):
        return None
    opts = {**YDL_TIMEOUTS, **_cookie_and_pot_opts(), **options}
    loop = asyncio.get_running_loop()

    def _run():
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(query, download=False)

    try:
        return await loop.run_in_executor(None, _run)
    except Exception as e:
        print(f"⚠️ [Music] yt-dlp Extract-Fehler: {e}")
        return None


async def search_tracks(query: str, limit: int = 5) -> list[dict[str, Any]]:
    q = query if _is_url(query) else f"ytsearch{limit}:{query}"
    info = await ytdl_extract(q, YTDL_SEARCH_OPTIONS)
    if not info:
        return []
    if "entries" in info:
        return [e for e in (info["entries"] or []) if e]
    return [info]


async def extract_playlist(url: str) -> list[dict[str, Any]]:
    info = await ytdl_extract(url, YTDL_PLAYLIST_OPTIONS)
    if not info or "entries" not in info:
        return []
    return [e for e in (info["entries"] or []) if e]


def _resolve_with_client(webpage_url: str, extra_opts: dict[str, Any] | None = None) -> tuple[str | None, dict | None]:
    ydl_opts: dict[str, Any] = {
        "format": "bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "source_address": "0.0.0.0",
        "extract_flat": False,
        "nocheckcertificate": True,
        "cachedir": False,
        **YDL_TIMEOUTS,
        **_cookie_and_pot_opts(),
    }
    if extra_opts:
        merged_ext = dict(ydl_opts.get("extractor_args", {}))
        for k, v in extra_opts.get("extractor_args", {}).items():
            merged_ext[k] = v
        ydl_opts.update(extra_opts)
        if merged_ext:
            ydl_opts["extractor_args"] = merged_ext

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(webpage_url, download=False)
    if not info:
        return None, None
    if info.get("url"):
        return info["url"], info
    entries = info.get("entries") or []
    if entries and entries[0] and entries[0].get("url"):
        return entries[0]["url"], entries[0]
    return None, info


YTDL_MIX_OPTIONS = {
    "format": "bestaudio/best",
    "noplaylist": False,
    "nocheckcertificate": True,
    "ignoreerrors": True,
    "quiet": True,
    "no_warnings": True,
    "source_address": "0.0.0.0",
    "extract_flat": True,
    "playlistend": 25,
    "cachedir": False,
    **YDL_TIMEOUTS,
}


async def _extract_youtube_mix(video_id: str) -> tuple[list[dict[str, Any]], str]:
    """Lädt YouTubes echten algorithmischen Song-Mix (zuerst YouTube Music RDAMVM, sonst YouTube RD)."""
    if not video_id:
        return [], ""
    mix_urls = [
        (f"https://music.youtube.com/watch?v={video_id}&list=RDAMVM{video_id}", "ytm_mix"),
        (f"https://www.youtube.com/watch?v={video_id}&list=RD{video_id}", "yt_mix"),
    ]
    for url, source_tag in mix_urls:
        info = await ytdl_extract(url, YTDL_MIX_OPTIONS)
        entries = [e for e in ((info or {}).get("entries") or []) if isinstance(e, dict)]
        if len(entries) >= 2:
            return entries, source_tag
    return [], ""


def _collect_seen_records(state: GuildMusicState, base_song: SongInfo) -> list[tuple[str, str, str]]:
    seen: list[tuple[str, str, str]] = list(state.played_tracks)
    seen.append(_build_song_record(base_song))
    if state.autoplay_seed_song is not None:
        seen.append(_build_song_record(state.autoplay_seed_song))
    for q_song in state.queue:
        seen.append(_build_song_record(q_song))
    for h_url in state.history:
        vid = _extract_yt_video_id(h_url) or h_url
        seen.append((vid, "", ""))
    return seen


def _score_autoplay_entry(
    entry: dict[str, Any],
    cand_artist: str,
    duration: int,
    last_artist_norm: str,
    seed_artist_norm: str,
    source_tag: str,
    rank_idx: int,
) -> float:
    score = 100.0 - (rank_idx * 1.8)
    if source_tag == "ytm_mix":
        score += 25.0
    elif source_tag == "yt_mix":
        score += 18.0

    raw_uploader = str(entry.get("uploader") or entry.get("channel") or "")
    if "- topic" in raw_uploader.lower():
        score += 14.0
    elif "vevo" in raw_uploader.lower() or "official" in raw_uploader.lower():
        score += 9.0

    # Typische Studio-Song-Länge (2:00 – 5:30) leicht bevorzugen
    if 115 <= duration <= 330:
        score += 8.0
    elif duration == 0:
        score -= 6.0

    cand_a_norm = _norm_tokens(cand_artist)
    # Abwechslung: Nicht direkt denselben Künstler zweimal direkt hintereinander erzwingen, wenn Alternativen da sind
    if cand_a_norm and last_artist_norm and cand_a_norm == last_artist_norm:
        score -= 11.0
    elif cand_a_norm and seed_artist_norm and cand_a_norm == seed_artist_norm:
        score += 6.0

    return score


async def _find_autoplay_song(state: GuildMusicState, base_song: SongInfo) -> SongInfo | None:
    """Intelligentes Autoplay v2.0:
    1) Nutzt YouTube Music / YouTube Radio-Mix (`RDAMVM` / `RD`) für genre- & stimmungstreue Empfehlungen.
    2) Verankert am letzten aktiv vom User gewünschten Song (`autoplay_seed_song`) gegen Genre-Drift.
    3) Blockiert Reuploads, Lyrics-Kopien, Remixe desselben Titels sowie Shorts, Compilations & Nicht-Musik.
    """
    seed_song = state.autoplay_seed_song or base_song
    seen_records = _collect_seen_records(state, base_song)

    # 1) Bereits kuratierte Empfehlungen aus dem aktuellen Mix-Pool prüfen
    while state.autoplay_pool:
        pooled = state.autoplay_pool.popleft()
        if not _is_same_or_reupload(pooled.title, pooled.artist, pooled.webpage_url, seen_records):
            print(f"🔄 [Autoplay] Aus Mix-Pool gewählt: {pooled.title}")
            return pooled

    last_artist_norm, _ = _split_artist_track(base_song.title, base_song.artist)
    seed_artist_norm, _ = _split_artist_track(seed_song.title, seed_song.artist)

    raw_batches: list[tuple[list[dict[str, Any]], str]] = []

    # 2) Primärquelle: Algorithmischer YouTube Music / YouTube Radio-Mix zum Seed-Song (und ggf. aktuellem Song)
    checked_vids: set[str] = set()
    for ref_song in (base_song, seed_song):
        vid = _extract_yt_video_id(ref_song.webpage_url)
        if vid and vid not in checked_vids:
            checked_vids.add(vid)
            mix_entries, mix_tag = await _extract_youtube_mix(vid)
            if mix_entries:
                raw_batches.append((mix_entries, mix_tag))
                break

    # 3) Fallback (falls kein Mix verfügbar): Gezielte Künstler-Katalogsuche OHNE den aktuellen Songtitel!
    if not raw_batches:
        artist_name = _clean_artist_name(seed_song.artist or base_song.artist)
        if not artist_name:
            for s_try in (seed_song, base_song):
                if " - " in s_try.title:
                    artist_name = _clean_artist_name(s_try.title.split(" - ", 1)[0])
                    if artist_name:
                        break

        if artist_name:
            topic_res = await search_tracks(f"{artist_name} - Topic", limit=12)
            if topic_res:
                raw_batches.append((topic_res, "artist_topic"))
            audio_res = await search_tracks(f"{artist_name} official audio", limit=12)
            if audio_res:
                raw_batches.append((audio_res, "artist_catalog"))
        else:
            clean_title = re.sub(r"\(.*?\)|\[.*?\]", "", seed_song.title).strip()
            fallback_res = await search_tracks(f"{clean_title} music mix", limit=15)
            if fallback_res:
                raw_batches.append((fallback_res, "search_fallback"))

    scored_candidates: list[tuple[float, SongInfo]] = []
    batch_records = list(seen_records)

    for entries, source_tag in raw_batches:
        for idx, entry in enumerate(entries):
            ref = _get_reference_url(entry)
            if not ref:
                continue
            # Immer auf saubere Standard-Watch-URL normalisieren für zuverlässige Extraktion
            vid = _extract_yt_video_id(ref)
            if vid:
                ref = f"https://www.youtube.com/watch?v={vid}"

            title = str(entry.get("title") or "").strip()
            dur = int(entry.get("duration") or 0)
            cand_artist = _entry_artist(entry)

            if _is_junk_autoplay_entry(entry, title, dur, seed_song):
                continue
            if _is_same_or_reupload(title, cand_artist, ref, batch_records):
                continue

            # Falls YouTube Music im Titel nur den Tracknamen ohne Künstler liefert, für klare Anzeige ergänzen
            display_title = title
            if cand_artist and " - " not in title and cand_artist.lower() not in title.lower():
                display_title = f"{cand_artist} - {title}"

            cand_song = SongInfo(
                title=display_title,
                url="",
                webpage_url=ref,
                duration=dur,
                thumbnail=_entry_thumbnail(entry),
                requester=None,
                artist=cand_artist,
            )
            batch_records.append(_build_song_record(cand_song))
            sc = _score_autoplay_entry(
                entry, cand_artist, dur, last_artist_norm, seed_artist_norm, source_tag, idx
            )
            scored_candidates.append((sc, cand_song))

    if not scored_candidates:
        return None

    scored_candidates.sort(key=lambda item: item[0], reverse=True)

    # Leichte Variation unter den Top-3-Treffern für natürliches Radio-Feeling, Rest in den Pool legen
    top_slice = scored_candidates[: min(3, len(scored_candidates))]
    chosen_pair = random.choice(top_slice)
    chosen_song = chosen_pair[1]

    for _, s_cand in scored_candidates[:14]:
        if s_cand is not chosen_song:
            state.autoplay_pool.append(s_cand)

    print(f"🔄 [Autoplay] Nächster Song gewählt: {chosen_song.title} (Pool: {len(state.autoplay_pool)})")
    return chosen_song


# ── Spotify Helpers ────────────────────────────────────────────────────────

def is_spotify_url(query: str) -> bool:
    return "open.spotify.com/" in query or query.startswith("spotify:")


async def fetch_spotify_tracks(url: str) -> list[dict[str, Any]]:
    spotdl_client = _get_spotdl()
    loop = asyncio.get_running_loop()
    if spotdl_client is not None:
        try:
            songs = await loop.run_in_executor(None, spotdl_client.search, [url])
            out = []
            for s in (songs or [])[:50]:
                artist = getattr(s, "artist", "") or ""
                name = getattr(s, "name", "") or "Unbekannt"
                full = f"{artist} - {name}".strip(" -")
                out.append({
                    "title": full,
                    "search_query": full,
                    "duration": int(getattr(s, "duration", 0) or 0),
                    "thumbnail": getattr(s, "cover_url", "") or "",
                })
            if out:
                return out
        except Exception as e:
            print(f"⚠️ [Spotify] spotdl Fallback auf Web-Embed: {e}")

    # Leichter oEmbed / HTML Fallback ohne API-Keys
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                "https://open.spotify.com/oembed",
                params={"url": url},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    title = data.get("title", "").strip()
                    thumb = data.get("thumbnail_url", "")
                    if title:
                        return [{
                            "title": title,
                            "search_query": title,
                            "duration": 0,
                            "thumbnail": thumb,
                        }]
    except Exception as e:
        print(f"⚠️ [Spotify] oEmbed Fehler: {e}")
    return []


# ── Radio Helpers ──────────────────────────────────────────────────────────

RADIO_API_HOSTS = [
    "https://de1.api.radio-browser.info",
    "https://at1.api.radio-browser.info",
    "https://nl1.api.radio-browser.info",
]


async def search_radio_stations_list(query: str, limit: int = 10) -> list[dict[str, Any]]:
    encoded = quote(query.strip())
    headers = {"User-Agent": "ModcheckDiscordBot/2.0"}
    for host in RADIO_API_HOSTS:
        url = (
            f"{host}/json/stations/byname/{encoded}"
            f"?limit={limit}&hidebroken=true&order=clickcount&reverse=true"
        )
        try:
            async with aiohttp.ClientSession(headers=headers) as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status == 200:
                        raw = await resp.json()
                        stations = []
                        seen = set()
                        for s in raw:
                            stream_url = (s.get("url_resolved") or s.get("url") or "").strip()
                            name = (s.get("name") or "").strip()
                            if not stream_url or not name or name.lower() in seen:
                                continue
                            seen.add(name.lower())
                            stations.append({
                                "name": name[:80],
                                "url": stream_url,
                                "country": s.get("country", ""),
                                "bitrate": int(s.get("bitrate") or 0),
                                "favicon": s.get("favicon", ""),
                            })
                        return stations[:limit]
        except Exception:
            continue
    return []


# ── Playback Engine ────────────────────────────────────────────────────────

def _make_volume_bar(pct: int) -> str:
    icon = "🔇" if pct <= 10 else "🔉" if pct < 75 else "🔊"
    ratio = min(max(pct / 100.0, 0.0), 1.0)
    filled = round(ratio * 10)
    bar = "█" * filled + "░" * (10 - filled)
    boost = " `⚡BOOST`" if pct > 100 else ""
    return f"{icon} `{bar}` **{pct}%**{boost}"


def _create_audio_source(
    stream_url: str,
    base_ffmpeg_opts: dict[str, str],
    volume_pct: int,
) -> discord.AudioSource:
    vol_float = max(0.05, min(2.0, volume_pct / 100.0))
    raw = discord.FFmpegPCMAudio(stream_url, **base_ffmpeg_opts)
    if hasattr(discord, "PCMVolumeTransformer"):
        try:
            return discord.PCMVolumeTransformer(raw, volume=vol_float)
        except Exception:
            pass
    # Fallback über FFmpeg-Filter falls PCMVolumeTransformer auf einer Plattform nicht verfügbar ist
    fallback_opts = {
        "before_options": base_ffmpeg_opts.get("before_options", ""),
        "options": f"{base_ffmpeg_opts.get('options', '-vn')} -filter:a volume={vol_float:.2f}".strip(),
    }
    return discord.FFmpegPCMAudio(stream_url, **fallback_opts)


def _ffmpeg_opts_for_info(info: dict[str, Any] | None) -> dict[str, str]:
    """Pass yt-dlp's format headers unchanged to FFmpeg, without header injection."""
    hdrs = (info or {}).get("http_headers")
    headers = []
    if isinstance(hdrs, dict):
        for key, value in hdrs.items():
            if not isinstance(key, str) or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key):
                continue
            if not isinstance(value, str) or "\r" in value or "\n" in value:
                continue
            headers.append(f"{key}: {value}\r\n")
    # Never log FFmpeg's input URL: YouTube URLs contain short-lived credentials.
    before = "-nostdin -loglevel quiet -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
    if headers:
        before += " -headers " + shlex.quote("".join(headers))
    return {"before_options": before, "options": "-vn"}


def _playback_start_callback(loop, after_cb):
    """Bridge the Discord audio thread to the event loop, including startup races."""
    finished = loop.create_future()
    state = {"started": False}

    def on_loop(err):
        if state["started"]:
            after_cb(err)
        elif not finished.done():
            finished.set_result(err)

    def callback(err):
        loop.call_soon_threadsafe(on_loop, err)

    return finished, state, callback


async def _wait_for_dave_ready(vc: discord.VoiceClient | None, timeout: float = 3.0) -> None:
    """Wartet kurz ab, bis der Discord-DAVE-E2EE-Handshake inkl. Schlüssel-Transition bereit ist."""
    if vc is None:
        return
    conn = getattr(vc, "_connection", None)
    if conn is None:
        return
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        dave_ver = getattr(conn, "dave_protocol_version", 0)
        dave_sess = getattr(conn, "dave_session", None)
        if dave_ver == 0:
            break
        if (
            dave_sess is not None
            and getattr(dave_sess, "ready", False)
            and getattr(dave_sess, "can_encrypt", True)
        ):
            break
        await asyncio.sleep(0.05)


async def _play_song_robust(
    state: GuildMusicState, song: SongInfo, after_cb
) -> bool:
    if not state.voice_client or not state.voice_client.is_connected():
        return False

    if song.is_radio and song.url:
        try:
            await _wait_for_dave_ready(state.voice_client)
            source = _create_audio_source(song.url, RADIO_FFMPEG_OPTIONS, state.volume_pct)
            state.voice_client.play(source, after=after_cb)
            await asyncio.sleep(1.5)
            return state.voice_client.is_playing() or state.voice_client.is_paused()
        except Exception as e:
            print(f"❌ [Radio] Stream-Fehler: {e}")
            return False

    loop = asyncio.get_running_loop()
    for extra_opts in YDL_PLAYER_CLIENT_FALLBACKS:
        if not state.voice_client or not state.voice_client.is_connected():
            return False
        client_label = (
            ",".join(extra_opts.get("extractor_args", {}).get("youtube", {}).get("player_client", []))
            if extra_opts
            else "default"
        )
        try:
            stream_url, info = await loop.run_in_executor(
                None, _resolve_with_client, song.webpage_url, extra_opts
            )
        except Exception as e:
            print(f"⚠️ [Music] Client '{client_label}' Extraktionsfehler: {e}")
            continue
        if not stream_url:
            continue

        if info:
            if not song.duration and info.get("duration"):
                song.duration = int(info["duration"])
            if not song.thumbnail:
                song.thumbnail = _entry_thumbnail(info)
            if not song.artist:
                song.artist = _entry_artist(info)

        finished, playback_state, _wrapped_after = _playback_start_callback(loop, after_cb)

        try:
            await _wait_for_dave_ready(state.voice_client)
            conn = getattr(state.voice_client, "_connection", None)
            dave_v = getattr(conn, "dave_protocol_version", "?") if conn else "?"
            dave_sess = getattr(conn, "dave_session", None) if conn else None
            dave_r = getattr(dave_sess, "ready", None) if dave_sess else None
            dave_enc = getattr(dave_sess, "can_encrypt", None) if dave_sess else None
            source = _create_audio_source(stream_url, _ffmpeg_opts_for_info(info), state.volume_pct)
            state.voice_client.play(source, after=_wrapped_after)
            print(
                f"🎵 [Music] Starte Stream ({client_label}, dave_v={dave_v}, ready={dave_r}, can_encrypt={dave_enc}, vol={state.volume_pct}%): "
                f"{song.title}"
            )
        except Exception as e:
            print(f"⚠️ [Music] Konnte FFmpeg für Client '{client_label}' nicht starten: {e}")
            continue

        done, _ = await asyncio.wait({finished}, timeout=2.2)
        if done:
            err = finished.result()
            # Short tracks may legitimately finish during the startup window.
            if song.duration == 0 or song.duration > 4 or err:
                print(
                    f"⚠️ [Music] Stream über '{client_label}' brach früh ab "
                    f"(err={err if err else 'EOF'}) – teste Fallback..."
                )
                continue
            song.url = stream_url
            after_cb(None)
            return True
        playback_state["started"] = True
        song.url = stream_url
        return True

    return False


async def play_next(state: GuildMusicState, text_channel: discord.abc.Messageable | None = None) -> None:
    if text_channel is not None:
        state.text_channel = text_channel
    channel = state.text_channel

    async with state._lock:
        guild = state.bot.get_guild(state.guild_id)
        vc = state.voice_client or (guild.voice_client if guild else None)
        if vc is not None and state.voice_client is not vc:
            state.voice_client = vc

        if not vc or not vc.is_connected():
            # Kurz auf eventuelles Discord-Voice-Reconnect warten, bevor die Sitzung beendet wird
            for _ in range(8):
                await asyncio.sleep(0.5)
                vc = (guild.voice_client if guild else None) or state.voice_client
                if vc is not None and vc.is_connected():
                    state.voice_client = vc
                    break
            else:
                await state.cleanup()
                return

        state.is_loading = True
        try:
            prev_song = state.current
            next_song: SongInfo | None = None

            if prev_song and not prev_song.is_radio:
                if state.loop_mode == "track":
                    next_song = prev_song
                elif state.loop_mode == "queue":
                    state.queue.append(prev_song)

            if next_song is None and state.queue:
                next_song = state.queue.popleft()

            if next_song is None and state.autoplay and prev_song and not prev_song.is_radio:
                next_song = await _find_autoplay_song(state, prev_song)

            if next_song is None:
                state.current = None
                clear_active_music_session(state.guild_id)
                await state.clear_np_buttons_silently()
                await state.restore_default_presence()
                # Falls inzwischen auch niemand mehr im Kanal ist -> sofort lautlos leaven!
                bot_id = state.bot.user.id if state.bot.user else 0
                if guild and _count_humans_in_channel(guild, vc.channel, bot_id) == 0:
                    await state.cleanup()
                return

            state.current = next_song
            state.reset_idle()
            state.persist_session()
            if next_song.webpage_url:
                state.history.append(next_song.webpage_url)
            if not next_song.is_radio:
                # Wenn ein Nutzer aktiv einen Song gewünscht hat, Autoplay-Anker & Pool auf diesen Song ausrichten
                if next_song.requester is not None:
                    prev_seed_url = state.autoplay_seed_song.webpage_url if state.autoplay_seed_song else ""
                    state.autoplay_seed_song = next_song
                    if next_song.webpage_url != prev_seed_url:
                        state.autoplay_pool.clear()
                state.played_tracks.append(_build_song_record(next_song))

            bot_loop = state.bot.loop

            def _after_playback(err: Exception | None) -> None:
                if err:
                    print(f"⚠️ [Music] Playback beendet mit Fehler: {err}")
                asyncio.run_coroutine_threadsafe(play_next(state), bot_loop)

            ok = await _play_song_robust(state, next_song, _after_playback)
            # Nach erfolgreichem Resolve ggf. angereicherten Artist ebenfalls in played_tracks aktualisieren
            if ok and not next_song.is_radio and next_song.artist:
                rec = _build_song_record(next_song)
                if not state.played_tracks or state.played_tracks[-1] != rec:
                    state.played_tracks.append(rec)
        finally:
            state.is_loading = False
        if not ok:
            state.consecutive_failures += 1
            state.current = None
            if channel and state.consecutive_failures <= 3:
                try:
                    await channel.send(
                        f"⚠️ Konnte **{next_song.title}** nicht abspielen – überspringe...",
                        delete_after=8,
                    )
                except Exception:
                    pass
            if state.consecutive_failures >= 5:
                state.consecutive_failures = 0
                if channel:
                    try:
                        await channel.send(
                            "❌ Zu viele fehlerhafte Streams in Folge – Wiedergabe pausiert.",
                            delete_after=15,
                        )
                    except Exception:
                        pass
                return
            asyncio.create_task(play_next(state, channel))
            return

        state.consecutive_failures = 0

        try:
            await state.bot.change_presence(
                activity=discord.Activity(
                    type=discord.ActivityType.listening,
                    name=next_song.title[:120],
                )
            )
        except Exception:
            pass

        if channel and state.loop_mode != "track":
            await state.clear_np_buttons_silently()
            embed = build_now_playing_embed(state)
            view = MusicPlayerControlView(state)
            try:
                state.last_np_message = await channel.send(embed=embed, view=view)
            except Exception:
                pass


def build_now_playing_embed(state: GuildMusicState) -> discord.Embed:
    song = state.current
    if not song:
        return discord.Embed(title="⏹️ Keine aktive Wiedergabe", color=COLOR_MUSIC)

    title_prefix = "📻 Radio spielt" if song.is_radio else "🎶 Jetzt spielt"
    desc = (
        f"**{song.title}**"
        if not song.webpage_url or not song.webpage_url.startswith("http")
        else f"[{song.title}]({song.webpage_url})"
    )
    embed = discord.Embed(
        title=title_prefix,
        description=desc,
        color=COLOR_RADIO if song.is_radio else COLOR_MUSIC,
    )
    req_str = song.requester.mention if song.requester else "🔄 Autoplay"
    embed.add_field(name="⏱️ Dauer", value=song.duration_str, inline=True)
    embed.add_field(name="👤 Angefragt von", value=req_str, inline=True)
    embed.add_field(name="📋 Queue", value=f"{len(state.queue)} Songs", inline=True)
    if song.thumbnail:
        embed.set_thumbnail(url=song.thumbnail)

    loop_labels = {"off": "Aus", "track": "🔂 Song", "queue": "🔁 Queue"}
    status_str = "⏸️ Pausiert" if (state.voice_client and state.voice_client.is_paused()) else "▶️ Spielt"
    embed.set_footer(
        text=(
            f"{status_str} • 🔊 {state.volume_pct}% • Loop: {loop_labels.get(state.loop_mode, 'Aus')} • "
            f"Autoplay: {'✅ An' if state.autoplay else '❌ Aus'}"
        )
    )
    return embed


# ── Discord UI Views (Player Controls, Queue Pagination, Search, Radio, Favoriten) ───

class MusicPlayerControlView(discord.ui.View):
    def __init__(self, state: GuildMusicState) -> None:
        super().__init__(timeout=600)
        self.state = state
        self._sync_labels()
        if state.current and state.current.webpage_url.startswith("http") and not state.current.is_radio:
            self.add_item(
                discord.ui.Button(
                    label="Öffnen",
                    emoji="🔗",
                    style=discord.ButtonStyle.link,
                    url=state.current.webpage_url,
                    row=1,
                )
            )

    def _sync_labels(self) -> None:
        paused = bool(self.state.voice_client and self.state.voice_client.is_paused())
        self.btn_pause.label = "Weiter" if paused else "Pause"
        self.btn_pause.emoji = "▶️" if paused else "⏸️"
        self.btn_pause.style = discord.ButtonStyle.success if paused else discord.ButtonStyle.secondary

        loop_map = {
            "off": ("Loop: Aus", discord.ButtonStyle.secondary),
            "track": ("Loop: Song", discord.ButtonStyle.primary),
            "queue": ("Loop: Queue", discord.ButtonStyle.success),
        }
        lbl, st = loop_map.get(self.state.loop_mode, loop_map["off"])
        self.btn_loop.label = lbl
        self.btn_loop.style = st

        self.btn_vol_up.label = f"{self.state.volume_pct}% +"
        self.btn_autoplay.label = "Autoplay: An" if self.state.autoplay else "Autoplay: Aus"
        self.btn_autoplay.style = (
            discord.ButtonStyle.success if self.state.autoplay else discord.ButtonStyle.secondary
        )

    async def _check_vc(self, interaction: discord.Interaction) -> bool:
        if not self.state.voice_client or not self.state.voice_client.is_connected():
            await interaction.response.send_message("❌ Keine aktive Wiedergabe.", ephemeral=True)
            return False
        ok, reason = claim_or_check_dj(self.state, interaction.user, require_dj=True)
        if not ok:
            await interaction.response.send_message(reason, ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Pause", emoji="⏸️", style=discord.ButtonStyle.secondary, row=0)
    async def btn_pause(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._check_vc(interaction):
            return
        vc = self.state.voice_client
        if vc.is_paused():
            vc.resume()
        elif vc.is_playing():
            vc.pause()
        self._sync_labels()
        await interaction.response.edit_message(embed=build_now_playing_embed(self.state), view=self)

    @discord.ui.button(label="Skip", emoji="⏭️", style=discord.ButtonStyle.primary, row=0)
    async def btn_skip(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._check_vc(interaction):
            return
        if self.state.loop_mode == "track":
            self.state.loop_mode = "off"
        if self.state.voice_client:
            self.state.voice_client.stop()
        await interaction.response.send_message("⏭️ Song übersprungen!", ephemeral=True, delete_after=4)

    @discord.ui.button(label="Loop: Aus", emoji="🔁", style=discord.ButtonStyle.secondary, row=0)
    async def btn_loop(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._check_vc(interaction):
            return
        order = ["off", "track", "queue"]
        self.state.loop_mode = order[(order.index(self.state.loop_mode) + 1) % len(order)]
        set_guild_music_prefs(self.state.guild_id, loop_mode=self.state.loop_mode)
        self._sync_labels()
        await interaction.response.edit_message(embed=build_now_playing_embed(self.state), view=self)

    @discord.ui.button(label="Shuffle", emoji="🔀", style=discord.ButtonStyle.secondary, row=0)
    async def btn_shuffle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._check_vc(interaction):
            return
        if len(self.state.queue) < 2:
            await interaction.response.send_message("❌ Zu wenig Songs in der Queue.", ephemeral=True)
            return
        qlist = list(self.state.queue)
        random.shuffle(qlist)
        self.state.queue = deque(qlist)
        self.state.persist_session()
        await interaction.response.send_message(
            f"🔀 **{len(qlist)}** Songs wurden gemischt!", ephemeral=True, delete_after=5
        )

    @discord.ui.button(label="Stop", emoji="⏹️", style=discord.ButtonStyle.danger, row=0)
    async def btn_stop(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._check_vc(interaction):
            return
        await self.state.cleanup()
        self.stop()
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="⏹️ Wiedergabe beendet",
                description=f"Gestoppt von {interaction.user.mention}.",
                color=COLOR_ERROR,
            ),
            view=None,
        )

    @discord.ui.button(label="-", emoji="🔉", style=discord.ButtonStyle.secondary, row=1)
    async def btn_vol_down(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._check_vc(interaction):
            return
        self.state.set_volume(_step_volume(self.state.volume_pct, -10))
        self._sync_labels()
        await interaction.response.edit_message(embed=build_now_playing_embed(self.state), view=self)

    @discord.ui.button(label="100% +", emoji="🔊", style=discord.ButtonStyle.secondary, row=1)
    async def btn_vol_up(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._check_vc(interaction):
            return
        self.state.set_volume(_step_volume(self.state.volume_pct, +10))
        self._sync_labels()
        await interaction.response.edit_message(embed=build_now_playing_embed(self.state), view=self)

    @discord.ui.button(label="Favorit", emoji="⭐", style=discord.ButtonStyle.secondary, row=1)
    async def btn_favorite(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        song = self.state.current
        if not song:
            await interaction.response.send_message("❌ Es läuft gerade kein Song.", ephemeral=True)
            return
        fav_url = song.url if song.is_radio else (song.webpage_url or song.url)
        if not fav_url:
            await interaction.response.send_message("❌ Dieser Stream hat keine speicherbare URL.", ephemeral=True)
            return
        status, total = toggle_user_favorite(
            interaction.user.id,
            {
                "title": song.title,
                "url": fav_url,
                "duration": song.duration,
                "thumbnail": song.thumbnail,
                "is_radio": song.is_radio,
            },
        )
        if status == "added":
            await interaction.response.send_message(
                f"⭐ **{song.title}** wurde zu deinen Favoriten hinzugefügt! (`{total}/25` • `/fav`)",
                ephemeral=True,
            )
        elif status == "removed":
            await interaction.response.send_message(
                f"🗑️ **{song.title}** wurde aus deinen Favoriten entfernt. (`{total}/25`)",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                "❌ Deine Favoritenliste ist voll (`25/25`). Nutze `/fav`, um alte Einträge zu löschen.",
                ephemeral=True,
            )

    @discord.ui.button(label="Autoplay: Aus", emoji="🔄", style=discord.ButtonStyle.secondary, row=1)
    async def btn_autoplay(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._check_vc(interaction):
            return
        self.state.autoplay = not self.state.autoplay
        set_guild_music_prefs(self.state.guild_id, autoplay=self.state.autoplay)
        self._sync_labels()
        await interaction.response.edit_message(embed=build_now_playing_embed(self.state), view=self)


class QueuePaginationView(discord.ui.View):
    PER_PAGE = 10

    def __init__(self, state: GuildMusicState, page: int = 0) -> None:
        super().__init__(timeout=120)
        self.state = state
        self.page = page
        self._sync()

    def _max_page(self) -> int:
        return max(0, (len(self.state.queue) - 1) // self.PER_PAGE)

    def _sync(self) -> None:
        mp = self._max_page()
        self.page = max(0, min(self.page, mp))
        self.btn_prev.disabled = self.page <= 0
        self.btn_next.disabled = self.page >= mp

    def build_embed(self) -> discord.Embed:
        embed = discord.Embed(title="📋 Musik-Warteschlange", color=COLOR_MUSIC)
        if self.state.current:
            c = self.state.current
            embed.add_field(
                name="🎶 Spielt gerade",
                value=f"**{c.title}** (`{c.duration_str}`)",
                inline=False,
            )
        qlist = list(self.state.queue)
        if not qlist:
            embed.description = "*Die Warteschlange ist leer.*"
        else:
            start = self.page * self.PER_PAGE
            chunk = qlist[start : start + self.PER_PAGE]
            lines = [
                f"`{start + idx}.` **{s.title}** — `{s.duration_str}`"
                for idx, s in enumerate(chunk, 1)
            ]
            embed.add_field(
                name=f"⏭️ Als Nächstes ({len(qlist)} Songs)",
                value="\n".join(lines),
                inline=False,
            )
        embed.set_footer(
            text=f"Seite {self.page + 1}/{self._max_page() + 1} • Autoplay: {'An' if self.state.autoplay else 'Aus'}"
        )
        return embed

    @discord.ui.button(label="◀️ Zurück", style=discord.ButtonStyle.secondary)
    async def btn_prev(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page -= 1
        self._sync()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Weiter ▶️", style=discord.ButtonStyle.secondary)
    async def btn_next(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page += 1
        self._sync()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)


class SearchResultSelectView(discord.ui.View):
    def __init__(self, results: list[dict[str, Any]], user: discord.abc.User, bot: commands.Bot) -> None:
        super().__init__(timeout=60)
        self.results = results
        self.user = user
        self.bot = bot
        options = []
        for idx, entry in enumerate(results[:10]):
            title = (entry.get("title") or "Unbekannt")[:95]
            dur = int(entry.get("duration") or 0)
            m, s = divmod(dur, 60)
            dur_str = f"{m}:{s:02d}" if dur > 0 else "Live/Unbekannt"
            options.append(discord.SelectOption(label=f"{idx + 1}. {title}", description=dur_str, value=str(idx)))
        self.picker = discord.ui.Select(placeholder="🎵 Song auswählen...", options=options)
        self.picker.callback = self._on_select
        self.add_item(self.picker)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user.id:
            await interaction.response.send_message("❌ Nicht deine Suche!", ephemeral=True)
            return
        if not isinstance(interaction.user, discord.Member) or not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message("❌ Du musst in einem Voice-Kanal sein!", ephemeral=True)
            return

        await interaction.response.defer()
        entry = self.results[int(self.picker.values[0])]
        state = get_music_state(interaction.guild_id, self.bot)
        ok_dj, reason_dj = claim_or_check_dj(state, interaction.user, require_dj=False)
        if not ok_dj:
            await interaction.edit_original_response(content=reason_dj, embed=None, view=None)
            return
        vc_target = interaction.user.voice.channel

        try:
            await ensure_voice_connected(state, vc_target)
        except Exception as e:
            await interaction.edit_original_response(
                content=f"❌ Konnte dem Voice-Kanal nicht beitreten: {e}", embed=None, view=None
            )
            return

        song = SongInfo(
            title=entry.get("title", "Unbekannt"),
            url="",
            webpage_url=_get_reference_url(entry),
            duration=int(entry.get("duration") or 0),
            thumbnail=_entry_thumbnail(entry),
            requester=interaction.user,
            artist=_entry_artist(entry),
        )
        state.queue.append(song)
        await interaction.edit_original_response(
            content=f"✅ **{song.title}** ausgewählt!", embed=None, view=None
        )
        if state.voice_client and not state.voice_client.is_playing() and not state.voice_client.is_paused() and state.current is None:
            await play_next(state, interaction.channel)


async def start_radio_stream(
    interaction: discord.Interaction,
    station: dict[str, Any],
    state: GuildMusicState,
) -> None:
    if not isinstance(interaction.user, discord.Member) or not interaction.user.voice or not interaction.user.voice.channel:
        msg = "❌ Du musst in einem Voice-Kanal sein!"
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
        return

    ok_dj, reason_dj = claim_or_check_dj(state, interaction.user, require_dj=bool(state.active_channel()))
    if not ok_dj:
        if interaction.response.is_done():
            await interaction.followup.send(reason_dj, ephemeral=True)
        else:
            await interaction.response.send_message(reason_dj, ephemeral=True)
        return

    user_vc = interaction.user.voice.channel
    try:
        await ensure_voice_connected(state, user_vc)
    except Exception as e:
        err_msg = f"❌ Konnte dem Voice-Kanal nicht beitreten: {e}"
        if interaction.response.is_done():
            await interaction.followup.send(err_msg, ephemeral=True)
        else:
            await interaction.response.send_message(err_msg, ephemeral=True)
        return

    state.queue.clear()
    state.autoplay = False
    state.loop_mode = "off"
    if state.voice_client.is_playing() or state.voice_client.is_paused():
        state.current = None
        state.voice_client.stop()
        await asyncio.sleep(0.3)

    radio_song = SongInfo(
        title=f"📻 {station['name']}",
        url=station["url"],
        webpage_url=station["url"],
        duration=0,
        thumbnail=station.get("favicon", ""),
        requester=interaction.user,
        is_radio=True,
    )
    state.queue.appendleft(radio_song)
    await play_next(state, interaction.channel)

    reply_text = f"📻 Starte Livestream: **{station['name']}**"
    if interaction.response.is_done():
        await interaction.followup.send(reply_text, ephemeral=True)
    else:
        await interaction.response.send_message(reply_text, ephemeral=True)


class RadioPresetSelectView(discord.ui.View):
    def __init__(self, user: discord.abc.User, bot: commands.Bot) -> None:
        super().__init__(timeout=60)
        self.user = user
        self.bot = bot
        options = [
            discord.SelectOption(
                label=s["name"],
                description=s["description"][:95],
                emoji=s["emoji"],
                value=key,
            )
            for key, s in RADIO_STATIONS.items()
        ]
        self.picker = discord.ui.Select(placeholder="📻 Preset-Sender auswählen...", options=options)
        self.picker.callback = self._on_pick
        self.add_item(self.picker)

    async def _on_pick(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user.id:
            await interaction.response.send_message("❌ Nicht dein Menü!", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        station = RADIO_STATIONS[self.picker.values[0]]
        state = get_music_state(interaction.guild_id, self.bot)
        await start_radio_stream(interaction, station, state)


class RadioSearchSelectView(discord.ui.View):
    def __init__(self, user: discord.abc.User, stations: list[dict[str, Any]], bot: commands.Bot) -> None:
        super().__init__(timeout=60)
        self.user = user
        self.stations = stations
        self.bot = bot
        options = []
        for idx, st in enumerate(stations[:10]):
            desc_parts = []
            if st.get("country"):
                desc_parts.append(st["country"])
            if st.get("bitrate"):
                desc_parts.append(f"{st['bitrate']} kbps")
            options.append(
                discord.SelectOption(
                    label=f"{idx + 1}. {st['name'][:85]}",
                    description=" • ".join(desc_parts)[:95] or "Live-Stream",
                    value=str(idx),
                )
            )
        self.picker = discord.ui.Select(placeholder="📻 Gefundenen Sender starten...", options=options)
        self.picker.callback = self._on_pick
        self.add_item(self.picker)

    async def _on_pick(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user.id:
            await interaction.response.send_message("❌ Nicht dein Menü!", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        station = self.stations[int(self.picker.values[0])]
        state = get_music_state(interaction.guild_id, self.bot)
        await start_radio_stream(interaction, station, state)


# ═══════════════════════════════════════════════════════════════════════════
# MUSIC COG
# ═══════════════════════════════════════════════════════════════════════════

class MusicCog(commands.Cog, name="Music"):
    """YouTube-, Spotify- & Radio-Musik-Bot."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._sessions_restored: bool = False

    async def cog_load(self) -> None:
        self.music_idle_checker.start()

    async def cog_unload(self) -> None:
        self.music_idle_checker.cancel()
        for state in list(music_states.values()):
            state.persist_session()
            await state.cleanup(clear_saved_session=False)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._sessions_restored:
            return
        self._sessions_restored = True
        sessions = load_active_music_sessions()
        if not sessions:
            return
        bot_id = self.bot.user.id if self.bot.user else 0
        for gid, sess in sessions.items():
            guild = self.bot.get_guild(gid)
            if guild is None:
                continue
            vc_ch = guild.get_channel(int(sess.get("voice_channel_id") or 0))
            if not isinstance(vc_ch, discord.VoiceChannel) or _count_humans_in_channel(guild, vc_ch, bot_id) == 0:
                clear_active_music_session(gid)
                continue
            try:
                state = get_music_state(gid, self.bot)
                saved_dj = int(sess.get("dj_user_id") or 0)
                if saved_dj in _human_user_ids_in_channel(guild, vc_ch, bot_id):
                    state.dj_user_id = saved_dj
                await ensure_voice_connected(state, vc_ch)
                tc = guild.get_channel(int(sess.get("text_channel_id") or 0))
                if tc is not None:
                    state.text_channel = tc  # type: ignore[assignment]
                if sess.get("current"):
                    state.queue.append(GuildMusicState._deserialize_song(sess["current"]))
                for q_item in sess.get("queue") or []:
                    state.queue.append(GuildMusicState._deserialize_song(q_item))
                if state.queue:
                    print(f"🎵 [Music] Stelle unterbrochene Musik-Sitzung in Guild {gid} wieder her...")
                    await play_next(state, state.text_channel)
            except Exception as e:
                print(f"⚠️ [Music] Konnte Musik-Sitzung in Guild {gid} nicht wiederherstellen: {e}")
                clear_active_music_session(gid)

    def active_player_count(self) -> int:
        return sum(1 for vc in self.bot.voice_clients if vc.is_connected())

    async def _leave_if_still_empty(self, guild_id: int) -> None:
        """Prüft nach 2s Verzögerung erneut, ob der Bot allein im Voice-Kanal ist, und verlässt ihn lautlos."""
        await asyncio.sleep(2.0)
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return
        state = get_music_state(guild_id, self.bot)
        vc = guild.voice_client or state.voice_client
        bot_ch = (
            (guild.me.voice.channel if guild.me and guild.me.voice else None)
            or (vc.channel if vc else None)
        )
        if bot_ch is None and vc is None:
            return
        bot_id = self.bot.user.id if self.bot.user else 0
        if _count_humans_in_channel(guild, bot_ch, bot_id) == 0:
            print(f"🎵 [Music] Kanal leer in Guild {guild_id} – verlasse Voice-Kanal lautlos.")
            await state.cleanup()

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        bot_id = self.bot.user.id if self.bot.user else 0

        # 1) Der Bot selbst hat den Kanal gewechselt oder wurde getrennt
        if bot_id and member.id == bot_id:
            if before.channel is not None and after.channel is None:
                state = music_states.get(member.guild.id)
                if state:
                    await state.cleanup(disconnect_voice=False)
            elif after.channel is not None:
                state = get_music_state(member.guild.id, self.bot)
                if member.guild.voice_client is not None:
                    state.voice_client = member.guild.voice_client
                if _count_humans_in_channel(member.guild, after.channel, bot_id) == 0:
                    asyncio.create_task(self._leave_if_still_empty(member.guild.id))
            return

        # 2) Ein menschlicher User hat einen Kanal verlassen oder gewechselt -> sofort prüfen!
        if not member.bot and before.channel is not None:
            if after.channel is None or after.channel.id != before.channel.id:
                guild = member.guild
                vc = guild.voice_client or (
                    music_states[guild.id].voice_client if guild.id in music_states else None
                )
                bot_ch = (
                    (guild.me.voice.channel if guild.me and guild.me.voice else None)
                    or (vc.channel if vc else None)
                )
                if bot_ch is not None and bot_ch.id == before.channel.id:
                    if _count_humans_in_channel(guild, bot_ch, bot_id) == 0:
                        asyncio.create_task(self._leave_if_still_empty(guild.id))

    # ── Idle Checker Task (verlässt den Kanal bei Leere / Inaktivität komplett lautlos!) ──

    @tasks.loop(seconds=2)
    async def music_idle_checker(self) -> None:
        try:
            bot_id = self.bot.user.id if self.bot.user else 0
            checked_guild_ids: set[int] = set()

            guilds_to_check: list[discord.Guild] = list(self.bot.guilds)
            for gid in list(music_states.keys()):
                g = self.bot.get_guild(gid)
                if g and g not in guilds_to_check:
                    guilds_to_check.append(g)

            for guild in guilds_to_check:
                if guild.id in checked_guild_ids:
                    continue
                checked_guild_ids.add(guild.id)

                existing_state = music_states.get(guild.id)
                vc = guild.voice_client or (existing_state.voice_client if existing_state else None)
                bot_ch = (
                    (guild.me.voice.channel if guild.me and guild.me.voice else None)
                    or (vc.channel if vc else None)
                )

                # Bot ist in dieser Guild in keinem Voice-Kanal
                if vc is None and bot_ch is None:
                    continue

                state = get_music_state(guild.id, self.bot)
                if vc is not None and state.voice_client is not vc:
                    state.voice_client = vc

                # Fall A: Niemand (kein echter Mensch) im Voice-Kanal -> nach 2 Bestätigungs-Ticks (4s) lautlos leaven!
                humans = _count_humans_in_channel(guild, bot_ch, bot_id)
                if humans == 0:
                    state._empty_seconds += 2
                    if state._empty_seconds >= 4:
                        print(f"🎵 [Music] Niemand im Voice-Kanal (Guild {guild.id}) – verlasse Kanal lautlos.")
                        await state.cleanup()
                    continue

                state._empty_seconds = 0
                humans_ids = _human_user_ids_in_channel(guild, bot_ch, bot_id)
                if state.dj_user_id and humans_ids and state.dj_user_id not in humans_ids:
                    state.dj_user_id = next(iter(humans_ids))

                # Fall B: Leute sind im Kanal – prüfen ob Musik läuft oder geladen wird
                is_playing_or_paused = bool(vc and (vc.is_playing() or vc.is_paused()))
                if is_playing_or_paused or state.is_loading:
                    state.reset_idle()
                    continue

                # Falls noch Songs in der Queue warten, Wiedergabe anstoßen
                if vc is not None and vc.is_connected() and state.queue:
                    state.reset_idle()
                    asyncio.create_task(play_next(state))
                    continue

                # Falls state.current noch hing, obwohl weder Audio läuft noch geladen wird -> nach 4s bereinigen
                if state.current is not None:
                    state._stale_current_seconds += 2
                    if state._stale_current_seconds >= 4:
                        state.current = None
                    else:
                        continue

                # Weder Musik noch Queue noch Ladevorgang aktiv -> Idle-Timer hochzählen
                state.increment_idle(2)
                # Bei verwaistem Gateway-Voice-State ohne aktiven VoiceClient nach 6s trennen, sonst nach Timeout
                if (vc is None and state._idle_seconds >= 6) or state.is_idle_timeout:
                    print(f"🎵 [Music] Keine Musik aktiv (Guild {guild.id}) – verlasse Kanal lautlos.")
                    await state.cleanup()
        except Exception as e:
            print(f"⚠️ [Music] Idle-Checker Fehler: {e}")

    @music_idle_checker.before_loop
    async def _before_idle(self) -> None:
        await self.bot.wait_until_ready()

    # ── Slash Commands: Music ─────────────────────────────────────────────

    @app_commands.command(
        name="play",
        description="🎵 Spielt einen Song oder eine Playlist ab (YouTube + Spotify)",
    )
    @app_commands.describe(query="Songtitel, YouTube-URL, Spotify-URL oder Playlist")
    async def cmd_play(self, interaction: discord.Interaction, query: str) -> None:
        if not runtime_settings.get("music_enabled", MUSIC_ENABLED) or not YTDLP_AVAILABLE:
            await interaction.response.send_message("❌ Musik-Modul ist deaktiviert.", ephemeral=True)
            return
        if not isinstance(interaction.user, discord.Member) or not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message("❌ Du musst in einem Voice-Kanal sein!", ephemeral=True)
            return

        state = get_music_state(interaction.guild_id, self.bot)
        ok_dj, reason_dj = claim_or_check_dj(state, interaction.user, require_dj=False)
        if not ok_dj:
            await interaction.response.send_message(reason_dj, ephemeral=True)
            return

        await interaction.response.defer()
        user_vc = interaction.user.voice.channel

        perms = user_vc.permissions_for(interaction.guild.me)
        if not perms.connect or not perms.speak:
            await interaction.followup.send(
                f"❌ Keine Berechtigung (`Verbinden` & `Sprechen`) für **{user_vc.name}**!"
            )
            return

        state.is_loading = True
        try:
            try:
                await ensure_voice_connected(state, user_vc)
            except Exception as e:
                await interaction.followup.send(f"❌ Konnte dem Voice-Kanal nicht beitreten: {e}")
                return

            # Falls Radio lief -> beenden für reguläre Queue
            if state.current and state.current.is_radio:
                state.current = None
                if state.voice_client:
                    state.voice_client.stop()
                await asyncio.sleep(0.2)

            state.reset_idle()

            # 1) Spotify
            if is_spotify_url(query):
                sp_tracks = await fetch_spotify_tracks(query)
                if not sp_tracks:
                    await interaction.followup.send("❌ Konnte keine Songs von Spotify laden.")
                    return
                if len(sp_tracks) == 1:
                    sp = sp_tracks[0]
                    results = await search_tracks(sp["search_query"], limit=1)
                    if not results:
                        await interaction.followup.send(f"❌ Konnte **{sp['title']}** nicht auf YouTube finden.")
                        return
                    entry = results[0]
                    song = SongInfo(
                        title=sp["title"],
                        url="",
                        webpage_url=_get_reference_url(entry),
                        duration=sp.get("duration") or int(entry.get("duration") or 0),
                        thumbnail=sp.get("thumbnail") or _entry_thumbnail(entry),
                        requester=interaction.user,
                        artist=_entry_artist(entry),
                    )
                    state.queue.append(song)
                    if state.voice_client and not state.voice_client.is_playing() and not state.voice_client.is_paused() and state.current is None:
                        msg = await interaction.followup.send(f"🟢 **{sp['title']}** wird geladen...", wait=True)
                        try:
                            await msg.delete(delay=4)
                        except Exception:
                            pass
                        await play_next(state, interaction.channel)
                    else:
                        embed = discord.Embed(
                            title="➕ Spotify → Warteschlange",
                            description=f"🟢 **{song.title}**",
                            color=COLOR_SPOTIFY,
                        )
                        embed.add_field(name="⏱️ Dauer", value=song.duration_str, inline=True)
                        embed.add_field(name="📋 Position", value=f"#{len(state.queue)}", inline=True)
                        if song.thumbnail:
                            embed.set_thumbnail(url=song.thumbnail)
                        await interaction.followup.send(embed=embed)
                    return

                # Spotify Playlist / Album (ersten Track sofort auflösen, Rest asynchron)
                first = sp_tracks[0]
                first_res = await search_tracks(first["search_query"], limit=1)
                if first_res:
                    e0 = first_res[0]
                    state.queue.append(
                        SongInfo(
                            first["title"], "", _get_reference_url(e0),
                            first.get("duration") or int(e0.get("duration") or 0),
                            first.get("thumbnail") or _entry_thumbnail(e0),
                            interaction.user,
                        )
                    )

                async def _queue_remaining() -> None:
                    for sp in sp_tracks[1:]:
                        res = await search_tracks(sp["search_query"], limit=1)
                        if res:
                            en = res[0]
                            state.queue.append(
                                SongInfo(
                                    sp["title"], "", _get_reference_url(en),
                                    sp.get("duration") or int(en.get("duration") or 0),
                                    sp.get("thumbnail") or _entry_thumbnail(en),
                                    interaction.user,
                                )
                            )
                        await asyncio.sleep(0.2)

                asyncio.create_task(_queue_remaining())
                embed = discord.Embed(
                    title="🟢 Spotify Playlist/Album erkannt!",
                    description=f"**{len(sp_tracks)}** Songs werden zur Warteschlange hinzugefügt.",
                    color=COLOR_SPOTIFY,
                )
                await interaction.followup.send(embed=embed)
                if state.voice_client and not state.voice_client.is_playing() and not state.voice_client.is_paused() and state.current is None:
                    await play_next(state, interaction.channel)
                return

            # 2) YouTube Playlist
            if _is_playlist_url(query):
                entries = await extract_playlist(query)
                if not entries:
                    await interaction.followup.send("❌ Konnte keine Songs aus der Playlist laden.")
                    return
                added = 0
                for entry in entries:
                    ref = _get_reference_url(entry)
                    if not ref:
                        continue
                    state.queue.append(
                        SongInfo(
                            entry.get("title", "Unbekannt"),
                            "",
                            ref,
                            int(entry.get("duration") or 0),
                            _entry_thumbnail(entry),
                            interaction.user,
                        )
                    )
                    added += 1
                embed = discord.Embed(
                    title="📋 Playlist hinzugefügt",
                    description=f"**{added}** Songs zur Warteschlange hinzugefügt!",
                    color=COLOR_MUSIC,
                )
                await interaction.followup.send(embed=embed)
                if state.voice_client and not state.voice_client.is_playing() and not state.voice_client.is_paused() and state.current is None:
                    await play_next(state, interaction.channel)
                return

            # 3) Einzelner Song / Direktlink
            results = await search_tracks(query, limit=1)
            if not results:
                await interaction.followup.send(f"❌ Keine Ergebnisse für: `{query}`")
                return
            entry = results[0]
            song = SongInfo(
                title=entry.get("title", "Unbekannt"),
                url="",
                webpage_url=_get_reference_url(entry, query),
                duration=int(entry.get("duration") or 0),
                thumbnail=_entry_thumbnail(entry),
                requester=interaction.user,
                artist=_entry_artist(entry),
            )
            state.queue.append(song)

            if state.voice_client and not state.voice_client.is_playing() and not state.voice_client.is_paused() and state.current is None:
                msg = await interaction.followup.send(f"🎵 **{song.title}** wird geladen...", wait=True)
                try:
                    await msg.delete(delay=4)
                except Exception:
                    pass
                await play_next(state, interaction.channel)
            else:
                embed = discord.Embed(
                    title="➕ Zur Warteschlange hinzugefügt",
                    description=f"[{song.title}]({song.webpage_url})",
                    color=COLOR_MUSIC,
                )
                embed.add_field(name="⏱️ Dauer", value=song.duration_str, inline=True)
                embed.add_field(name="📋 Position", value=f"#{len(state.queue)}", inline=True)
                if song.thumbnail:
                    embed.set_thumbnail(url=song.thumbnail)
                await interaction.followup.send(embed=embed)
        finally:
            state.is_loading = False

    @app_commands.command(name="search", description="🎵 Suche nach Songs und wähle einen aus")
    @app_commands.describe(query="Songtitel zum Suchen")
    async def cmd_search(self, interaction: discord.Interaction, query: str) -> None:
        if not runtime_settings.get("music_enabled", MUSIC_ENABLED) or not YTDLP_AVAILABLE:
            await interaction.response.send_message("❌ Musik-Modul ist deaktiviert.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        results = await search_tracks(query, limit=10)
        if not results:
            await interaction.followup.send(f"❌ Keine Ergebnisse für: `{query}`", ephemeral=True)
            return

        lines = []
        for idx, entry in enumerate(results[:10], 1):
            dur = int(entry.get("duration") or 0)
            m, s = divmod(dur, 60)
            dur_str = f"{m}:{s:02d}" if dur > 0 else "Live"
            lines.append(f"`{idx}.` **{entry.get('title', 'Unbekannt')}** — `{dur_str}`")

        embed = discord.Embed(
            title=f"🔍 Suchergebnisse für: {query}",
            description="\n".join(lines),
            color=COLOR_MUSIC,
        )
        embed.set_footer(text="Wähle einen Song aus dem Dropdown-Menü")
        view = SearchResultSelectView(results[:10], interaction.user, self.bot)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    @app_commands.command(name="skip", description="🎵 Überspringt den aktuellen Song")
    async def cmd_skip(self, interaction: discord.Interaction) -> None:
        state = get_music_state(interaction.guild_id, self.bot)
        if not state.voice_client or (not state.voice_client.is_playing() and not state.voice_client.is_paused()):
            await interaction.response.send_message("❌ Es wird gerade nichts abgespielt.", ephemeral=True)
            return
        ok_dj, reason_dj = claim_or_check_dj(state, interaction.user, require_dj=True)
        if not ok_dj:
            await interaction.response.send_message(reason_dj, ephemeral=True)
            return
        if state.loop_mode == "track":
            state.loop_mode = "off"
        state.voice_client.stop()
        await interaction.response.send_message("⏭️ Song übersprungen!", delete_after=5)

    @app_commands.command(name="stop", description="🎵 Stoppt die Musik und leert die Warteschlange")
    async def cmd_stop(self, interaction: discord.Interaction) -> None:
        state = get_music_state(interaction.guild_id, self.bot)
        if not state.voice_client or not state.voice_client.is_connected():
            await interaction.response.send_message("❌ Ich bin in keinem Voice-Kanal.", ephemeral=True)
            return
        ok_dj, reason_dj = claim_or_check_dj(state, interaction.user, require_dj=True)
        if not ok_dj:
            await interaction.response.send_message(reason_dj, ephemeral=True)
            return
        await state.cleanup()
        await interaction.response.send_message(
            "⏹️ Musik gestoppt, Warteschlange geleert und Kanal verlassen.",
            delete_after=10,
        )

    @app_commands.command(name="queue", description="🎵 Zeigt die aktuelle Warteschlange")
    async def cmd_queue(self, interaction: discord.Interaction) -> None:
        state = get_music_state(interaction.guild_id, self.bot)
        view = QueuePaginationView(state, page=0)
        await interaction.response.send_message(embed=view.build_embed(), view=view, ephemeral=True)

    @app_commands.command(name="shuffle", description="🎵 Mischt die Warteschlange zufällig")
    async def cmd_shuffle(self, interaction: discord.Interaction) -> None:
        state = get_music_state(interaction.guild_id, self.bot)
        if state.active_channel() is not None:
            ok_dj, reason_dj = claim_or_check_dj(state, interaction.user, require_dj=True)
            if not ok_dj:
                await interaction.response.send_message(reason_dj, ephemeral=True)
                return
        if len(state.queue) < 2:
            await interaction.response.send_message("❌ Zu wenig Songs zum Mischen.", ephemeral=True)
            return
        qlist = list(state.queue)
        random.shuffle(qlist)
        state.queue = deque(qlist)
        state.persist_session()
        await interaction.response.send_message(f"🔀 **{len(qlist)}** Songs wurden gemischt!", delete_after=10)

    @app_commands.command(
        name="autoplay",
        description="🎵 Automatisch ähnliche Songs spielen wenn die Queue leer ist",
    )
    @app_commands.describe(mode="Autoplay ein- oder ausschalten")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="An", value="on"),
            app_commands.Choice(name="Aus", value="off"),
        ]
    )
    async def cmd_autoplay(self, interaction: discord.Interaction, mode: str) -> None:
        state = get_music_state(interaction.guild_id, self.bot)
        if state.active_channel() is not None:
            ok_dj, reason_dj = claim_or_check_dj(state, interaction.user, require_dj=True)
            if not ok_dj:
                await interaction.response.send_message(reason_dj, ephemeral=True)
                return
        state.autoplay = mode == "on"
        set_guild_music_prefs(interaction.guild_id, autoplay=state.autoplay)
        if state.autoplay:
            await interaction.response.send_message(
                "🔄 **Autoplay aktiviert!** Ähnliche Songs werden automatisch gespielt.", delete_after=10
            )
        else:
            await interaction.response.send_message("⏹️ **Autoplay deaktiviert.**", delete_after=10)

    @app_commands.command(
        name="nowplaying",
        description="🎵 Zeigt den aktuellen Song inkl. interaktiver Steuerung",
    )
    async def cmd_nowplaying(self, interaction: discord.Interaction) -> None:
        state = get_music_state(interaction.guild_id, self.bot)
        if not state.current:
            await interaction.response.send_message("❌ Es wird gerade nichts abgespielt.", ephemeral=True)
            return
        await interaction.response.send_message(
            embed=build_now_playing_embed(state),
            view=MusicPlayerControlView(state),
            ephemeral=True,
        )

    # ── Slash Commands: Radio ─────────────────────────────────────────────

    @app_commands.command(name="radio", description="📻 Starte einen Radiosender (Preset oder weltweite Suche)")
    @app_commands.describe(sender="Optional: Name des Senders oder Genres (leer = Preset-Liste)")
    async def cmd_radio(
        self, interaction: discord.Interaction, sender: str | None = None
    ) -> None:
        if not runtime_settings.get("music_enabled", MUSIC_ENABLED):
            await interaction.response.send_message("❌ Musik-Modul deaktiviert.", ephemeral=True)
            return
        if not isinstance(interaction.user, discord.Member) or not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message("❌ Du musst in einem Voice-Kanal sein!", ephemeral=True)
            return

        state_chk = get_music_state(interaction.guild_id, self.bot)
        if state_chk.active_channel() is not None:
            ok_dj, reason_dj = claim_or_check_dj(state_chk, interaction.user, require_dj=True)
            if not ok_dj:
                await interaction.response.send_message(reason_dj, ephemeral=True)
                return

        if sender is None:
            stations_list = "\n".join(
                f"{s['emoji']} **{s['name']}** — {s['description']}"
                for s in RADIO_STATIONS.values()
            )
            embed = discord.Embed(
                title="📻 Radio – Sender auswählen",
                description="Wähle einen Sender aus dem Menü oder nutze `/radio <name>` zur weltweiten Suche!",
                color=COLOR_RADIO,
            )
            embed.add_field(name="📡 Preset-Sender", value=stations_list, inline=False)
            embed.set_footer(text="💡 Tipp: /radio Bayern 3 oder /radio Lofi")
            await interaction.response.send_message(
                embed=embed, view=RadioPresetSelectView(interaction.user, self.bot), ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        stations = await search_radio_stations_list(sender, limit=10)
        if not stations:
            await interaction.followup.send(
                f"❌ Kein Radiosender für **{sender}** gefunden!", ephemeral=True
            )
            return

        if len(stations) == 1:
            state = get_music_state(interaction.guild_id, self.bot)
            await start_radio_stream(interaction, stations[0], state)
            return

        lines = []
        for idx, st in enumerate(stations[:10], 1):
            meta = " • ".join(
                p for p in (st.get("country", ""), f"{st['bitrate']}kbps" if st.get("bitrate") else "") if p
            )
            lines.append(f"`{idx}.` **{st['name']}**" + (f"\n╰ {meta}" if meta else ""))

        embed = discord.Embed(
            title=f"📻 Suchergebnisse: {sender}",
            description="\n".join(lines),
            color=COLOR_RADIO,
        )
        embed.set_footer(text="Wähle einen Sender aus dem Dropdown-Menü!")
        await interaction.followup.send(
            embed=embed, view=RadioSearchSelectView(interaction.user, stations, self.bot), ephemeral=True
        )

    @app_commands.command(name="stations", description="📻 Zeigt alle Preset-Radiosender")
    async def cmd_stations(self, interaction: discord.Interaction, ) -> None:
        lines = [
            f"{s['emoji']} **{s['name']}**\n╰ {s['description']}"
            for s in RADIO_STATIONS.values()
        ]
        embed = discord.Embed(
            title="📻 Preset-Radiosender",
            description="\n\n".join(lines),
            color=COLOR_RADIO,
        )
        embed.add_field(
            name="💡 Bedienung",
            value=(
                "`/radio` — Aus Preset-Sendern wählen\n"
                "`/radio <Name>` — Weltweit nach Radiosendern suchen\n"
                "`/stop` — Radio beenden"
            ),
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # ── Slash Commands: Lautstärke & Favoriten ────────────────────────────

    @app_commands.command(
        name="volume",
        description="🔊 Ändert die Musik-Lautstärke live (5% – 200%) oder zeigt sie an",
    )
    @app_commands.describe(prozent="Gewünschte Lautstärke in Prozent (5–200, Standard: 100)")
    async def cmd_volume(
        self,
        interaction: discord.Interaction,
        prozent: app_commands.Range[int, 5, 200] | None = None,
    ) -> None:
        state = get_music_state(interaction.guild_id, self.bot)
        if prozent is None:
            embed = discord.Embed(
                title="🔊 Aktuelle Lautstärke",
                description=_make_volume_bar(state.volume_pct),
                color=COLOR_MUSIC,
            )
            embed.set_footer(text="Tipp: /volume <5–200> zum Anpassen • Einstellung wird gespeichert")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        if state.voice_client and state.voice_client.is_connected():
            ok_dj, reason_dj = claim_or_check_dj(state, interaction.user, require_dj=True)
            if not ok_dj:
                await interaction.response.send_message(reason_dj, ephemeral=True)
                return

        new_pct = state.set_volume(prozent)
        if state.last_np_message is not None and state.current is not None:
            try:
                await state.last_np_message.edit(
                    embed=build_now_playing_embed(state),
                    view=MusicPlayerControlView(state),
                )
            except Exception:
                pass

        embed = discord.Embed(
            title="🔊 Lautstärke angepasst",
            description=_make_volume_bar(new_pct),
            color=COLOR_MUSIC,
        )
        embed.set_footer(text=f"Gesetzt von {interaction.user.display_name} • Für diesen Server gemerkt")
        await interaction.response.send_message(embed=embed, delete_after=10)

    @app_commands.command(
        name="fav",
        description="⭐ Öffnet deine persönlichen Musik- & Radio-Favoriten zum direkten Abspielen",
    )
    async def cmd_fav(self, interaction: discord.Interaction) -> None:
        favs = get_user_favorites(interaction.user.id)
        view = FavoritesView(interaction.user, self.bot, favs)
        await interaction.response.send_message(
            embed=view.build_embed(),
            view=view,
            ephemeral=True,
        )

    @app_commands.command(
        name="favadd",
        description="⭐ Speichert den aktuellen Song oder eine Suche/URL in deinen Favoriten",
    )
    @app_commands.describe(query="Optional: Songtitel, YouTube- oder Spotify-URL (leer = aktueller Song)")
    async def cmd_favadd(
        self,
        interaction: discord.Interaction,
        query: str | None = None,
    ) -> None:
        # 1) Ohne Query: aktuell laufenden Song / Radiosender speichern
        if not query or not query.strip():
            state = get_music_state(interaction.guild_id, self.bot)
            song = state.current
            if not song:
                await interaction.response.send_message(
                    "❌ Es läuft gerade kein Song! Übergib alternativ einen Titel/Link: `/favadd <song>`.",
                    ephemeral=True,
                )
                return
            fav_url = song.url if song.is_radio else (song.webpage_url or song.url)
            status, total = toggle_user_favorite(
                interaction.user.id,
                {
                    "title": song.title,
                    "url": fav_url,
                    "duration": song.duration,
                    "thumbnail": song.thumbnail,
                    "is_radio": song.is_radio,
                },
            )
            if status == "added":
                await interaction.response.send_message(
                    f"⭐ **{song.title}** zu deinen Favoriten hinzugefügt! (`{total}/25` • `/fav`)",
                    ephemeral=True,
                )
            elif status == "removed":
                await interaction.response.send_message(
                    f"🗑️ **{song.title}** war bereits gespeichert und wurde entfernt (`{total}/25`).",
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    "❌ Deine Favoritenliste ist voll (`25/25`). Öffne `/fav` zum Verwalten.",
                    ephemeral=True,
                )
            return

        # 2) Mit Query: auf Spotify / YouTube suchen und direkt speichern
        await interaction.response.defer(ephemeral=True)
        q = query.strip()
        title = ""
        url = ""
        dur = 0
        thumb = ""

        if is_spotify_url(q):
            sp_tracks = await fetch_spotify_tracks(q)
            if sp_tracks:
                sp = sp_tracks[0]
                res = await search_tracks(sp["search_query"], limit=1)
                if res:
                    e0 = res[0]
                    title = sp["title"]
                    url = _get_reference_url(e0)
                    dur = sp.get("duration") or int(e0.get("duration") or 0)
                    thumb = sp.get("thumbnail") or _entry_thumbnail(e0)
        else:
            res = await search_tracks(q, limit=1)
            if res:
                e0 = res[0]
                title = e0.get("title", "Unbekannt")
                url = _get_reference_url(e0, q)
                dur = int(e0.get("duration") or 0)
                thumb = _entry_thumbnail(e0)

        if not url:
            await interaction.followup.send(f"❌ Konnte keinen Song für `{q}` finden.", ephemeral=True)
            return

        from bot_core.storage import is_user_favorite
        if is_user_favorite(interaction.user.id, url):
            await interaction.followup.send(
                f"ℹ️ **{title}** befindet sich bereits in deinen Favoriten (`/fav`).",
                ephemeral=True,
            )
            return

        status, total = toggle_user_favorite(
            interaction.user.id,
            {"title": title, "url": url, "duration": dur, "thumbnail": thumb, "is_radio": False},
        )
        if status == "full":
            await interaction.followup.send(
                "❌ Deine Favoritenliste ist voll (`25/25`). Öffne `/fav`, um Platz zu schaffen.",
                ephemeral=True,
            )
            return

        embed = discord.Embed(
            title="⭐ Favorit gespeichert!",
            description=f"[{title}]({url})",
            color=COLOR_GOLD,
        )
        m, s = divmod(dur, 60)
        embed.add_field(name="⏱️ Dauer", value=f"{m}:{s:02d}" if dur > 0 else "Live", inline=True)
        embed.add_field(name="📚 Gespeichert", value=f"`{total}/25`", inline=True)
        if thumb:
            embed.set_thumbnail(url=thumb)
        embed.set_footer(text="Nutze /fav zum Abspielen deiner gesamten Liste")
        await interaction.followup.send(embed=embed, ephemeral=True)


class FavoritesView(discord.ui.View):
    """Interaktives Favoriten-Panel: Einzelwahl, Alle abspielen, Shuffle & Löschen."""

    def __init__(
        self,
        user: discord.abc.User,
        bot: commands.Bot,
        favs: list[dict[str, Any]],
        delete_mode: bool = False,
    ) -> None:
        super().__init__(timeout=180)
        self.user = user
        self.bot = bot
        self.favs = favs
        self.delete_mode = delete_mode
        self._rebuild_items()

    @staticmethod
    def _fmt_dur(dur: int, is_radio: bool) -> str:
        if is_radio or dur <= 0:
            return "📻 LIVE"
        m, s = divmod(int(dur), 60)
        h, m = divmod(m, 60)
        return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m}:{s:02d}"

    def build_embed(self) -> discord.Embed:
        embed = discord.Embed(
            title=f"⭐ Musik-Favoriten – {self.user.display_name}",
            color=COLOR_ERROR if self.delete_mode else COLOR_GOLD,
        )
        if not self.favs:
            embed.description = (
                "*Du hast noch keine Favoriten gespeichert.*\n\n"
                "💡 **So speicherst du Songs & Radiosender:**\n"
                "• Klicke beim Abspielen unter *Jetzt spielt* auf **`⭐ Favorit`**\n"
                "• Oder nutze jederzeit **`/favadd [Song / Link]`**"
            )
            embed.set_footer(text="0/25 Plätze belegt")
            return embed

        mode_hint = (
            "🗑️ **Lösch-Modus aktiv:** Wähle unten einen Eintrag aus, um ihn zu entfernen.\n\n"
            if self.delete_mode
            else ""
        )
        lines = []
        for idx, f in enumerate(self.favs[:25], 1):
            icon = "📻" if f.get("is_radio") else "🎵"
            dur_s = self._fmt_dur(int(f.get("duration") or 0), bool(f.get("is_radio")))
            title = f.get("title", "Unbekannt")
            url = f.get("url", "")
            link_str = f"[{title}]({url})" if url.startswith("http") and not f.get("is_radio") else f"**{title}**"
            lines.append(f"`{idx:02d}.` {icon} {link_str} — `{dur_s}`")

        embed.description = (mode_hint + "\n".join(lines))[:4000]
        embed.set_footer(text=f"{len(self.favs)}/25 Favoriten gespeichert • Klicke unten zum Abspielen")
        return embed

    def _rebuild_items(self) -> None:
        self.clear_items()
        if not self.favs:
            return

        options = []
        for idx, f in enumerate(self.favs[:25]):
            dur_s = self._fmt_dur(int(f.get("duration") or 0), bool(f.get("is_radio")))
            emoji = "🗑️" if self.delete_mode else ("📻" if f.get("is_radio") else "🎵")
            options.append(
                discord.SelectOption(
                    label=f"{idx + 1}. {str(f.get('title', 'Unbekannt'))[:85]}",
                    description=dur_s,
                    emoji=emoji,
                    value=str(idx),
                )
            )

        placeholder = (
            "🗑️ Favorit zum Löschen auswählen..."
            if self.delete_mode
            else "🎵 Favorit auswählen & abspielen..."
        )
        picker = discord.ui.Select(placeholder=placeholder, options=options, row=0)
        picker.callback = self._on_select
        self.add_item(picker)

        btn_all = discord.ui.Button(
            label="Alle in Queue",
            emoji="▶️",
            style=discord.ButtonStyle.success,
            disabled=self.delete_mode,
            row=1,
        )
        btn_all.callback = self._on_play_all
        self.add_item(btn_all)

        btn_shuf = discord.ui.Button(
            label="Gemischt starten",
            emoji="🔀",
            style=discord.ButtonStyle.primary,
            disabled=self.delete_mode or len(self.favs) < 2,
            row=1,
        )
        btn_shuf.callback = self._on_shuffle_all
        self.add_item(btn_shuf)

        btn_del = discord.ui.Button(
            label="Abbrechen" if self.delete_mode else "Verwalten / Löschen",
            emoji="↩️" if self.delete_mode else "🗑️",
            style=discord.ButtonStyle.secondary if self.delete_mode else discord.ButtonStyle.danger,
            row=1,
        )
        btn_del.callback = self._on_toggle_delete
        self.add_item(btn_del)

    async def _guard(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            await interaction.response.send_message("❌ Nicht deine Favoritenliste!", ephemeral=True)
            return False
        return True

    async def _on_toggle_delete(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        self.delete_mode = not self.delete_mode
        self._rebuild_items()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        idx = int(interaction.data["values"][0])  # type: ignore[index]
        if self.delete_mode:
            removed = remove_user_favorite(self.user.id, idx)
            self.favs = get_user_favorites(self.user.id)
            if not self.favs:
                self.delete_mode = False
            self._rebuild_items()
            await interaction.response.edit_message(embed=self.build_embed(), view=self)
            if removed:
                await interaction.followup.send(
                    f"🗑️ **{removed.get('title', 'Eintrag')}** wurde entfernt.",
                    ephemeral=True,
                )
            return

        if not isinstance(interaction.user, discord.Member) or not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message("❌ Du musst in einem Voice-Kanal sein!", ephemeral=True)
            return
        if idx < 0 or idx >= len(self.favs):
            await interaction.response.send_message("❌ Ungültiger Eintrag.", ephemeral=True)
            return

        chosen = self.favs[idx]
        state = get_music_state(interaction.guild_id, self.bot)
        ok_dj, reason_dj = claim_or_check_dj(
            state,
            interaction.user,
            require_dj=bool(chosen.get("is_radio") and state.active_channel()),
        )
        if not ok_dj:
            await interaction.response.send_message(reason_dj, ephemeral=True)
            return

        if chosen.get("is_radio"):
            await interaction.response.defer(ephemeral=True)
            station = {
                "name": str(chosen.get("title", "Radio")).removeprefix("📻 ").strip(),
                "url": chosen["url"],
                "favicon": chosen.get("thumbnail", ""),
            }
            await start_radio_stream(interaction, station, state)
            return

        await interaction.response.defer(ephemeral=True)
        try:
            await ensure_voice_connected(state, interaction.user.voice.channel)
        except Exception as e:
            await interaction.followup.send(f"❌ Konnte Voice-Kanal nicht beitreten: {e}", ephemeral=True)
            return

        if state.current and state.current.is_radio:
            state.current = None
            if state.voice_client:
                state.voice_client.stop()
            await asyncio.sleep(0.2)

        song = SongInfo(
            title=chosen.get("title", "Unbekannt"),
            url="",
            webpage_url=chosen["url"],
            duration=int(chosen.get("duration") or 0),
            thumbnail=chosen.get("thumbnail", ""),
            requester=interaction.user,
        )
        state.queue.append(song)
        if state.voice_client and not state.voice_client.is_playing() and not state.voice_client.is_paused() and state.current is None:
            await play_next(state, interaction.channel)
            await interaction.followup.send(f"▶️ Starte Favorit: **{song.title}**", ephemeral=True)
        else:
            await interaction.followup.send(
                f"➕ Favorit **{song.title}** auf Position `#{len(state.queue)}` eingereiht!",
                ephemeral=True,
            )

    async def _enqueue_all(self, interaction: discord.Interaction, shuffle: bool) -> None:
        if not await self._guard(interaction):
            return
        if not isinstance(interaction.user, discord.Member) or not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message("❌ Du musst in einem Voice-Kanal sein!", ephemeral=True)
            return

        tracks = [f for f in self.favs if not f.get("is_radio") and f.get("url")]
        if not tracks:
            await interaction.response.send_message(
                "❌ Keine normalen Musik-Tracks in deinen Favoriten (Radiosender bitte einzeln auswählen).",
                ephemeral=True,
            )
            return

        state = get_music_state(interaction.guild_id, self.bot)
        ok_dj, reason_dj = claim_or_check_dj(state, interaction.user, require_dj=False)
        if not ok_dj:
            await interaction.response.send_message(reason_dj, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        try:
            await ensure_voice_connected(state, interaction.user.voice.channel)
        except Exception as e:
            await interaction.followup.send(f"❌ Konnte Voice-Kanal nicht beitreten: {e}", ephemeral=True)
            return

        if state.current and state.current.is_radio:
            state.current = None
            if state.voice_client:
                state.voice_client.stop()
            await asyncio.sleep(0.2)

        if shuffle:
            random.shuffle(tracks)

        for t in tracks:
            state.queue.append(
                SongInfo(
                    title=t.get("title", "Unbekannt"),
                    url="",
                    webpage_url=t["url"],
                    duration=int(t.get("duration") or 0),
                    thumbnail=t.get("thumbnail", ""),
                    requester=interaction.user,
                )
            )

        if state.voice_client and not state.voice_client.is_playing() and not state.voice_client.is_paused() and state.current is None:
            await play_next(state, interaction.channel)

        mode_txt = "gemischt " if shuffle else ""
        await interaction.followup.send(
            f"⭐ **{len(tracks)}** Favoriten wurden {mode_txt}zur Warteschlange hinzugefügt!",
            ephemeral=True,
        )

    async def _on_play_all(self, interaction: discord.Interaction) -> None:
        await self._enqueue_all(interaction, shuffle=False)

    async def _on_shuffle_all(self, interaction: discord.Interaction) -> None:
        await self._enqueue_all(interaction, shuffle=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MusicCog(bot))
