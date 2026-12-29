#!/usr/bin/env python3
# PYTHON_ARGCOMPLETE_OK
"""
Matrix Presence Updater.

A robust script to update Matrix presence and Element status based on
native Linux MPRIS (playerctl) events.
"""

import argparse
import asyncio
import fcntl
import html
import json
import logging
import math
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import traceback
import urllib.parse
from dataclasses import dataclass
from typing import Dict, Optional, Sequence

import aiohttp
import argcomplete
import keyring

# pylint: disable=too-many-lines

try:
    from matrix_premid._version import __version__
except ImportError:  # pragma: no cover
    __version__ = "unknown"


@dataclass
class ProviderMetadata:
    """Data class storing parsed regex patterns and priorities for media players."""

    name: str
    raw_regex: str
    priority: int
    is_video: bool
    enabled: bool
    template: str = ""
    pattern: Optional[re.Pattern] = None

    def __post_init__(self):
        if self.raw_regex:  # Disabled providers need it too, to be suppressed
            try:
                self.pattern = re.compile(self.raw_regex, re.IGNORECASE)
            except (re.error, OverflowError) as e:
                raise ValueError(
                    f"provider '{self.name}': invalid regex '{self.raw_regex}': {e}"
                ) from e


def _is_number(value) -> bool:
    """Check for a finite number. Python counts True and False as integers."""
    is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
    try:
        return is_number and math.isfinite(value)
    except OverflowError:  # An integer too large for a float
        return False


FIELD_CHECKS = {
    "text": lambda value: isinstance(value, str),
    "text or null": lambda value: value is None or isinstance(value, str),
    "a number": _is_number,
    "true or false": lambda value: isinstance(value, bool),
}

PROVIDER_FIELDS = {
    "regex": "text",
    "priority": "a number",
    "is_video": "true or false",
    "enabled": "true or false",
    "template": "text",
}

ACCOUNT_FIELDS = {
    "homeserver": "text",
    "username": "text",
    "access_token": "text or null",  # Read from the keyring if missing or empty
    "enabled": "true or false",
}


def _check_fields(owner: str, data, fields: Dict[str, str]):
    """Raise ValueError if data is not an object or has a field of the wrong type."""
    if not isinstance(data, dict):
        raise ValueError(f"{owner} must be an object")
    for field, expected in fields.items():
        if field in data and not FIELD_CHECKS[expected](data[field]):
            raise ValueError(f"{owner}: {field} must be {expected}")


def _check_accounts(accounts):
    """Raise ValueError for unusable accounts, without showing any access token."""
    if not isinstance(accounts, list):
        raise ValueError("accounts must be a list")
    for number, account in enumerate(accounts, 1):
        _check_fields(f"account {number}", account, ACCOUNT_FIELDS)
        for field in ("homeserver", "username"):
            if not account.get(field):
                raise ValueError(f"account {number}: {field} is missing")


class ProviderConfig:
    """Manager class that handles parsing and mapping media applications."""

    def __init__(self):
        self.providers: Dict[str, ProviderMetadata] = {}

    def load(self, custom_providers: dict):
        """Load default schemas and overwrite with user config.

        Raises ValueError for invalid settings, and then changes nothing.
        """
        if not isinstance(custom_providers, dict):
            raise ValueError("providers must be an object")
        for name, data in custom_providers.items():
            _check_fields(f"provider '{name}'", data, PROVIDER_FIELDS)

        defaults = {
            "YouTube Music": {
                "regex": "(music\\.youtube\\.com|yt music|youtube music)",
                "priority": 100,
                "is_video": False,
                "enabled": True,
            },
            "Methstreams": {
                "regex": "(methstreams)",
                "priority": 95,
                "is_video": True,
                "enabled": True,
                "template": "Watching: {title} | {provider}",
            },
            "YouTube": {
                "regex": "(youtube)",
                "priority": 90,
                "is_video": True,
                "enabled": True,
            },
            "Apple Music": {
                "regex": "(apple music|music\\.apple\\.com)",
                "priority": 90,
                "is_video": False,
                "enabled": True,
            },
            "Spotify": {
                "regex": "(spotify)",
                "priority": 80,
                "is_video": False,
                "enabled": True,
            },
            "Netflix": {
                "regex": "(netflix)",
                "priority": 80,
                "is_video": True,
                "enabled": True,
            },
            "Plex": {
                "regex": "(?<![a-z])plex",
                "priority": 80,
                "is_video": True,
                "enabled": True,
            },
            "SoundCloud": {
                "regex": "(soundcloud)",
                "priority": 70,
                "is_video": False,
                "enabled": True,
            },
            "Twitch": {
                "regex": "(twitch)",
                "priority": 70,
                "is_video": True,
                "enabled": True,
            },
            "Last.fm": {
                "regex": "(last\\.fm)",
                "priority": 70,
                "is_video": False,
                "enabled": True,
            },
        }

        merged = defaults.copy()
        for name, data in custom_providers.items():
            if name in merged:
                merged[name].update(data)
            else:
                merged[name] = data

        providers = {}
        for name, data in merged.items():
            providers[name] = ProviderMetadata(
                name=name,
                raw_regex=data.get("regex", ""),
                priority=data.get("priority", 50),
                is_video=data.get("is_video", False),
                enabled=data.get("enabled", True),
                template=data.get("template", ""),
            )
        self.providers = providers  # Last, so invalid data changes nothing

    def match_provider(self, text: str) -> Optional[ProviderMetadata]:
        """Find the highest-priority enabled provider matching the text."""
        if not text:
            return None
        matches = []
        for p in self.providers.values():
            if p.enabled and p.pattern and p.pattern.search(text):
                matches.append(p)
        if not matches:
            return None
        matches.sort(key=lambda p: (p.priority, len(p.raw_regex)), reverse=True)
        return matches[0]

    def mentions_disabled(self, text: str) -> bool:
        """Check whether the text matches a disabled provider.

        Text matching an enabled provider of higher priority is ignored, so that
        disabling YouTube does not also suppress YouTube Music.
        """
        for p in sorted(self.providers.values(), key=lambda p: -p.priority):
            if p.pattern and p.pattern.search(text):
                if not p.enabled:
                    return True
                text = p.pattern.sub(" ", text)
        return False


GLOBAL_PROVIDERS = ProviderConfig()
GLOBAL_PROVIDERS.load({})

SEP_STR = "_||_"
PLAYER_END = "_||END||_"

# Seconds between presence requests before a keep-alive is due. Synapse marks users
# offline after 30s by default, and accepts one presence update per 10s.
PRESENCE_REFRESH_SECONDS = 27.0

# Delay before sending a new activity, to absorb rapid metadata shifts.
DEBOUNCE_SECONDS = 2.0

# Limit for the set and --unset commands. Leaves room for a rate limit retry, which
# Synapse delays by up to 10s.
MANUAL_UPDATE_TIMEOUT = 20.0


def _default_lock_file() -> str:
    """Return a path in a directory that only this user can write to."""
    # XDG_RUNTIME_DIR is not set everywhere, for example in cron jobs. Its usual value
    # comes second, so that every command agrees on the path.
    for directory in (os.environ.get("XDG_RUNTIME_DIR"), f"/run/user/{os.getuid()}"):
        try:
            info = os.stat(directory or "")
        except OSError:
            continue
        if info.st_uid == os.getuid() and not info.st_mode & 0o022:
            return os.path.join(directory, "matrix-premid.lock")
    return os.path.expanduser("~/.cache/matrix-premid/matrix-premid.lock")


# Lock file to prevent multiple instances
LOCK_FILE = os.environ.get("PREMID_LOCK_FILE") or _default_lock_file()


def acquire_lock():
    """Ensure only one instance runs. Returns the file descriptor."""
    try:
        os.makedirs(os.path.dirname(os.path.abspath(LOCK_FILE)), 0o700, exist_ok=True)
        # We need to keep the file open for the duration of the process
        # pylint: disable=consider-using-with
        lock_fd = open(LOCK_FILE, "a+", encoding="utf-8")
        lock_fd.seek(0)
        fcntl.lockf(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock_fd.truncate()
        lock_fd.write(str(os.getpid()))
        lock_fd.flush()
        return lock_fd
    except BlockingIOError:
        print("ERROR: Another instance is already running.", file=sys.stderr)
    except OSError as e:
        print(f"ERROR: Cannot lock {LOCK_FILE}: {e}", file=sys.stderr)
    sys.exit(1)


class MatrixStatusUpdater:
    """Manages Matrix status updates with state tracking and error handling."""

    # pylint: disable=too-many-instance-attributes

    def __init__(
        self,
        homeserver,
        username,
        access_token,
        device_id=None,
        enabled=True,
        idle_timeout=15,
        poll_interval=5,
        verbose=False,
        session=None,
    ):
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        self.homeserver = homeserver.rstrip("/")
        self.username = username
        self.access_token = access_token
        self.device_id = device_id
        self.enabled = enabled

        self.idle_timeout = idle_timeout
        self.poll_interval = poll_interval
        self.verbose = verbose
        self.last_activity = ""
        self.last_title = ""
        self.last_quality = 0  # 0: Idle, 1: Basic, 2: Full (Artist)
        self.current_presence = "online"  # Default fallback
        self.idle_strikes = 0
        self.lock = asyncio.Lock()
        self._update_task = None
        self._in_flight = {}  # The latest request to each endpoint
        self._send_at = None  # When the unsent activity is due
        self._retry_at = {}
        self._refresh_after = 0.0
        self._accepted_status = None  # Last account_data the server accepted
        self._session = session

    async def _get_session(self):
        """Create or return existing aiohttp ClientSession."""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self):
        """Close the Matrix client session."""
        if self._session and not self._session.closed:
            await self._session.close()

    async def update(
        self, activity: str, title: str = "", force: bool = False, is_exit: bool = False
    ):
        """Update Matrix presence with metadata quality filtering."""
        # pylint: disable=too-many-branches, too-many-statements, too-many-locals
        if not activity and not is_exit:
            # If no activity detected, we don't force 'Idle' immediately.
            # We preserve the last activity unless it's explicitly 'Idle'
            # or we are exiting.
            return

        if activity.startswith("Idle"):
            activity = "Idle"

        # Determine metadata quality
        quality = 0
        if activity.startswith("Listening to:") or activity.startswith("Watching:"):
            quality = 20 if " - " in activity else 10
            if "YT Music" in activity or "YouTube Music" in activity:
                quality += 1
        elif activity.startswith("Paused:"):
            quality = 6 if " - " in activity else 4
            if "YT Music" in activity or "YouTube Music" in activity:
                quality += 1
        elif activity != "Idle" and not activity.startswith("Idle") and activity != "":
            quality = 10

        async with self.lock:
            # If same song but lower quality metadata, ignore it, unless the song
            # was paused or resumed
            same_state = activity.startswith("Paused:") == (
                self.last_activity.startswith("Paused:")
            )
            if not force and not is_exit and title and title == self.last_title:
                if same_state and quality < self.last_quality:
                    return None

            is_new = activity != self.last_activity
            if not force and not is_new and not is_exit:
                # Reset strikes if we are consistently playing the same non-idle song
                if activity != "Idle":
                    self.idle_strikes = 0
                return None

            is_idle = activity == "Idle" or activity.startswith("Idle")
            if is_idle and not is_exit:
                self.idle_strikes += 1
                max_strikes = max(1, self.idle_timeout // self.poll_interval)
                if self.idle_strikes < max_strikes and not force:
                    # Debounce idle state
                    return None
            else:
                self.idle_strikes = 0

            log_res = None
            if is_new or is_exit or force:
                if not self.enabled:
                    log_res = (None, f"[{self.username}] (Disabled)", True)
                else:
                    activity_str = "Offline" if is_exit else activity
                    user_str = f"[{self.username}] [{self.current_presence}]"
                    log_res = (activity_str, user_str, False)

            # Keep the deadline of an unsent update for the same song, or a position
            # that changes on every poll could postpone it forever.
            now = asyncio.get_running_loop().time()
            is_same_song = same_state and title == self.last_title
            if self._send_at is None or not is_same_song:
                self._send_at = now + DEBOUNCE_SECONDS
            # This may replace a refresh that has not started, so it cannot wait then
            is_urgent = force or now >= self._refresh_due()
            delay = 0 if is_urgent else self._send_at - now

            if not is_exit:
                self.last_activity = activity
                self.last_title = title
                self.last_quality = quality

            if self._update_task and not self._update_task.done():
                self._update_task.cancel()

            if is_exit:
                for request in self._in_flight.values():
                    request.cancel()  # There is little time left to wait for it
                await self.send_update(activity, is_exit)
                return log_res

            async def debounced_send():
                if delay > 0:
                    await asyncio.sleep(delay)
                await self.send_update(activity, is_exit)

            self._update_task = asyncio.create_task(debounced_send())
            return log_res

    def _refresh_due(self) -> float:
        """Return when presence needs a request. Starting one moves this time."""
        # After a rate limit, leave a second for the retry
        return max(self._refresh_after, self._retry_at.get("presence", -math.inf) + 1)

    def refresh_if_due(self) -> float:
        """Refresh presence if it is due, and return the seconds until the next check.

        A refresh replaces a pending update and sends the same activity at once. The
        update could be waiting for the debounce, or for a rate limit on the status.
        """
        wait = self._refresh_due() - asyncio.get_running_loop().time()
        if wait > 0:
            return wait
        if self._update_task and not self._update_task.done():
            self._update_task.cancel()
        self._update_task = asyncio.create_task(
            self.send_update(self.last_activity, is_refresh=True)
        )
        return 1.0

    async def keep_alive(self):
        """Keep presence from expiring while playback is unchanged."""
        while self.enabled:
            # Requests only move the deadline later, so waking at the old one is safe.
            await asyncio.sleep(self.refresh_if_due())

    def _log_failure(self, endpoint, status, data):
        """Report a failed Matrix request and suggest how to fix an invalid token."""
        print(
            f"ERROR [{self.username}]: {endpoint} failed " f"({status}): {data}",
            file=sys.stderr,
        )
        if status == 401:
            print(
                f"HINT [{self.username}]: Token may be invalid. "
                f"Update it using: {sys.executable} -m keyring set "
                f"matrix-premid {self.username}",
                file=sys.stderr,
            )

    async def _put(self, endpoint, payload, is_exit, can_retry) -> int:
        """Send one request and return the response status, or 0 if there is none."""
        user = urllib.parse.quote(self.username)
        path = (
            f"presence/{user}/status"
            if endpoint == "presence"
            else f"user/{user}/account_data/im.vector.user_status"
        )
        try:
            session = await self._get_session()
            async with session.put(
                f"{self.homeserver}/_matrix/client/v3/{path}",
                json=payload,
                headers={"Authorization": f"Bearer {self.access_token}"},
                timeout=aiohttp.ClientTimeout(total=5.0 if is_exit else 10.0),
            ) as resp:
                if resp.status < 400:
                    if endpoint == "account_data":
                        self._accepted_status = payload
                    return resp.status
                data = await resp.text()
                if resp.status == 429:
                    delay = _retry_delay(resp.headers, data)
                    self._retry_at[endpoint] = asyncio.get_running_loop().time() + delay
                    if can_retry:
                        if self.verbose:
                            print(
                                f"DEBUG [{self.username}]: {endpoint} "
                                f"rate limited, retrying in {delay:g}s"
                            )
                        return resp.status
                self._log_failure(endpoint, resp.status, data)
                return resp.status
        except Exception as e:  # pylint: disable=broad-exception-caught
            if self.verbose:
                print(
                    f"DEBUG [{self.username}]: {endpoint} error: {e}",
                    file=sys.stderr,
                )
        return 0

    async def _send(self, endpoint, payload, is_exit) -> bool:
        """Send a payload once the endpoint is free, and retry once if rate limited.

        A newer activity cancels the waits here, but it inherits the cooldown and lets
        a request finish. If responses took longer than a poll, none would otherwise.
        """
        loop = asyncio.get_running_loop()
        status = 0
        for can_retry in (not is_exit, False):
            request = self._in_flight.get(endpoint)
            if request and not request.done():
                await asyncio.wait({request})
            wait = self._retry_at.get(endpoint, 0) - loop.time()
            if wait > 0:
                await asyncio.sleep(wait)
            if self.verbose:
                print(f"DEBUG [{self.username}]: PUT {endpoint}")
            self._send_at = None
            if endpoint == "presence":
                self._refresh_after = loop.time() + PRESENCE_REFRESH_SECONDS
            else:
                self._accepted_status = None
            request = asyncio.create_task(
                self._put(endpoint, payload, is_exit, can_retry)
            )
            self._in_flight[endpoint] = request
            status = await asyncio.shield(request)
            if status != 429 or not can_retry:
                break
        return 0 < status < 400

    async def send_update(
        self, activity: str, is_exit: bool = False, is_refresh: bool = False
    ) -> bool:
        """Send presence and status update to Matrix; return whether it succeeded.

        A refresh skips the Element status if the server already accepted it.
        """
        if not self.enabled:
            return True
        status = "" if is_exit or not activity or activity == "Idle" else activity
        payload_p = {
            "presence": "offline" if is_exit else self.current_presence,
            "status_msg": status,
        }
        payload_s = {"status": status} if status else {}
        requests = [self._send("presence", payload_p, is_exit)]
        if not is_refresh or payload_s != self._accepted_status:
            requests.append(self._send("account_data", payload_s, is_exit))
        return all(await asyncio.gather(*requests))


def _retry_delay(headers, data):
    """Read Retry-After seconds or Matrix retry_after_ms, defaulting to 1s."""
    try:
        seconds = int(headers.get("Retry-After", ""))
        if seconds >= 0:
            return float(seconds)
    except (ValueError, OverflowError):
        pass
    try:
        milliseconds = json.loads(data)["retry_after_ms"]
        if (
            isinstance(milliseconds, int)
            and not isinstance(milliseconds, bool)
            and milliseconds >= 0
        ):
            return milliseconds / 1000
    except (ValueError, TypeError, KeyError, OverflowError):
        pass
    return 1.0


def _detect_provider_from_url(url: str) -> str:
    """Detect the provider based on the xesam:url metadata."""
    if not url:
        return ""
    url_lower = url.lower()
    if "music.youtube.com" in url_lower:
        return "YouTube Music"
    if "youtube.com/watch" in url_lower or "youtube.com/v/" in url_lower:
        return "YouTube"
    if "netflix.com" in url_lower:
        return "Netflix"
    if "twitch.tv" in url_lower:
        return "Twitch"
    return ""


def _clean_suffixes(title: str, artist: str) -> tuple[str, str]:
    """Remove provider suffixes from title and artist."""
    norm_title = title.strip()
    norm_artist = artist.strip()
    # Check longest providers first to prevent substring bugs
    # (e.g. YouTube vs YouTube Music)
    for provider in sorted(GLOBAL_PROVIDERS.providers.keys(), key=len, reverse=True):
        for suffix in [
            f" - {provider}",
            f" | {provider}",
            f" - {provider.lower()}",
            f" | {provider.lower()}",
        ]:
            if norm_title.endswith(suffix):
                norm_title = norm_title[: -len(suffix)].strip()
            if norm_artist.endswith(suffix):
                norm_artist = norm_artist[: -len(suffix)].strip()
    return norm_title, norm_artist


def _format_duration(microseconds: str) -> str:
    """Format microseconds into M:SS or H:MM:SS."""
    try:
        if not microseconds or microseconds == "0":
            return ""
        total_seconds = int(float(microseconds)) // 1_000_000
        if total_seconds == 0:
            return ""

        is_negative = total_seconds < 0
        abs_seconds = abs(total_seconds)

        minutes, seconds = divmod(abs_seconds, 60)
        hours, minutes = divmod(minutes, 60)

        sign = "- " if is_negative else ""
        if hours > 0:
            return f"{sign}{hours}:{minutes:02d}:{seconds:02d}"
        return f"{sign}{minutes}:{seconds:02d}"
    except (ValueError, TypeError, OverflowError):
        return ""


def parse_mpris_data(
    data: str, global_provider: str = "", url: str = ""
) -> tuple[str, str]:
    """Parse playerctl data into (activity_string, normalized_title)."""
    # pylint: disable=too-many-branches,too-many-statements,too-many-locals
    # Browsers often double-escape MPRIS metadata, so we unescape aggressively
    data = html.unescape(html.unescape(data))
    data = data.replace("&quot;", '"').replace("&apos;", "'").replace("&#39;", "'")

    parts = [p.strip() for p in data.split(SEP_STR)]
    if not parts or not parts[0]:
        return "", ""

    def _deep_clean(text: str) -> str:
        import ast  # pylint: disable=import-outside-toplevel

        text = html.unescape(html.unescape(text))
        cleaned = (
            text.replace("&quot;", '"')
            .replace("&apos;", "'")
            .replace("&#39;", "'")
            .replace("&amp;", "&")
            .strip()
        )

        if cleaned.startswith("[") and cleaned.endswith("]"):
            try:
                parsed = ast.literal_eval(cleaned)
                if isinstance(parsed, list):  # pragma: no branch
                    return ", ".join(str(x) for x in parsed)
            except (ValueError, SyntaxError):  # pragma: no cover
                pass

        return cleaned

    title = _deep_clean(parts[1]) if len(parts) > 1 else "Unknown Title"
    artist = _deep_clean(parts[2]) if len(parts) > 2 else ""

    if parts[0] not in ("Playing", "Paused"):
        return "", ""

    # Use URL to explicitly set/refine the provider if available
    url_provider = _detect_provider_from_url(url)
    if url_provider:
        global_provider = url_provider

    norm_title, norm_artist = _clean_suffixes(title, artist)

    if title == "YouTube Music" and not artist:
        return "Idle (YouTube Music)", norm_title

    banned = {"plasma-browser-integration", "firefox", "chrome", "chromium"}
    is_banned = norm_artist.lower() in banned
    clean_artist = "" if is_banned else norm_artist
    if not norm_title and not clean_artist:
        return "", ""  # KDE Connect lists idle phone players with only a position

    if parts[0] == "Playing":
        is_video = False
        if global_provider and global_provider in GLOBAL_PROVIDERS.providers:
            is_video = GLOBAL_PROVIDERS.providers[global_provider].is_video
        prefix = "Watching:" if is_video else "Listening to:"
    else:
        prefix = "Paused:"

    names = " - ".join(name for name in (norm_title, clean_artist) if name)
    activity = f"{prefix} {names}"

    # Playback timestamp (e.g. [0:36 / 5:44])
    pos_raw = parts[5] if len(parts) > 5 else ""
    len_raw = parts[6] if len(parts) > 6 else ""
    pos_str = _format_duration(pos_raw)
    len_str = _format_duration(len_raw)

    timestamp = ""
    if pos_str and len_str:
        timestamp = f" [{pos_str} / {len_str}]"
    elif pos_str:
        timestamp = f" [{pos_str}]"

    if global_provider and global_provider in GLOBAL_PROVIDERS.providers:
        tpl = GLOBAL_PROVIDERS.providers[global_provider].template
        if tpl:
            raw_time_str = ""
            if pos_str and len_str:
                raw_time_str = f"{pos_str} / {len_str}"
            elif pos_str:
                raw_time_str = pos_str

            activity = (
                tpl.replace("{prefix}", prefix)
                .replace("{title}", norm_title)
                .replace("{artist}", clean_artist)
                .replace("{time}", raw_time_str)
                .replace("{provider}", global_provider)
            ).strip()

            # Clean up artifacts if {artist} or {time} were empty
            if not clean_artist:
                activity = activity.replace(" -  ", " ")
            if not raw_time_str:
                activity = activity.replace(" []", "")
            activity = activity.replace("  ", " ").strip()

            return activity, norm_title

    if timestamp:
        activity += timestamp

    if global_provider and global_provider not in activity:
        activity += f" | {global_provider}"

    return activity, norm_title


def _get_line_provider(raw: str) -> str:
    """Detect provider for a single line."""
    match = GLOBAL_PROVIDERS.match_provider(raw)
    if match:
        return match.name
    return ""


def _is_disabled(raw: str) -> bool:
    """Check the URL, title, artist, and player of a line for a disabled provider."""
    parts = raw.split(SEP_STR)
    url = parts[4] if len(parts) > 4 else ""
    provider = GLOBAL_PROVIDERS.providers.get(_detect_provider_from_url(url))
    if provider and not provider.enabled:
        return True
    return GLOBAL_PROVIDERS.mentions_disabled(raw)


def _drop_disabled(lines: list[str]) -> list[str]:
    """Remove media from disabled providers, including copies in other players.

    A browser can expose the same media twice, with the URL on only one of them.
    """

    def get_title(raw: str) -> str:
        parts = raw.split(SEP_STR)
        title = parts[1] if len(parts) > 1 else ""
        return html.unescape(html.unescape(title)).strip().casefold()

    hidden = [get_title(raw) for raw in lines if _is_disabled(raw)]
    kept = []
    for raw in lines:
        title = get_title(raw)
        is_copy = title and any(title in other for other in hidden)
        if not is_copy and not _is_disabled(raw):
            kept.append(raw)
    return kept


def _apply_provider_inheritance(parsed_lines: list[dict]):
    """Second pass: Inheritance for players without provider."""
    providers = {p["provider"] for p in parsed_lines if p["provider"]}
    for item in parsed_lines:
        if item["provider"]:
            continue
        raw_parts = item["raw"].split(SEP_STR)
        raw_title = raw_parts[1] if len(raw_parts) > 1 else ""
        for other in parsed_lines:
            if not other["provider"]:
                continue
            # Inherit if titles match OR if there is only one provider in the batch
            has_same_title = raw_title and raw_title in other["raw"]
            if has_same_title or len(providers) == 1:
                item["provider"] = other["provider"]
                break


def _get_player(raw: str) -> str:
    """Return the player name of a line, or an empty string if it has none."""
    parts = raw.split(SEP_STR)
    return parts[3] if len(parts) > 3 else ""


def _get_best_mpris_activity(
    lines: list[str], shown_lines: Sequence[str] = ()
) -> tuple[str, str]:
    """Parse multiple player lines and extract the best metadata.

    Given the lines of the media shown before, paused media only counts if it has the
    same title or player.
    """
    # pylint: disable=too-many-branches,too-many-locals,too-many-statements
    best_activity, best_title, best_quality = "", "", 0
    shown_titles = {parse_mpris_data(raw)[1] for raw in shown_lines}
    shown_players = {_get_player(raw) for raw in shown_lines}

    # First pass: Parse each line and detect its own provider
    parsed_lines = []
    for raw in _drop_disabled(lines):
        raw = raw.strip()
        if not raw or SEP_STR not in raw:
            continue
        parts = raw.split(SEP_STR)
        url = parts[4] if len(parts) > 4 else ""
        parsed_lines.append(
            {"raw": raw, "provider": _get_line_provider(raw), "url": url}
        )

    _apply_provider_inheritance(parsed_lines)

    # Third pass: Evaluate quality
    for item in parsed_lines:
        activity, title = parse_mpris_data(item["raw"], item["provider"], item["url"])
        if not activity:
            continue

        raw_parts = item["raw"].split(SEP_STR)
        status = raw_parts[0].strip() if raw_parts else ""
        raw_artist = raw_parts[2].strip() if len(raw_parts) > 2 else ""
        raw_pos = raw_parts[5].strip() if len(raw_parts) > 5 else ""
        raw_len = raw_parts[6].strip() if len(raw_parts) > 6 else ""

        banned_artists = {"plasma-browser-integration", "firefox", "chrome", "chromium"}
        _, clean_raw_artist = _clean_suffixes("", raw_artist)
        has_real_artist = bool(
            clean_raw_artist and clean_raw_artist.lower() not in banned_artists
        )
        has_time = False
        pos_val = len_val = 0.0
        try:
            if raw_pos and raw_len:
                pos_val = float(raw_pos)
                len_val = float(raw_len)
                if pos_val >= 0 and len_val > 0:
                    has_time = True
        except (ValueError, TypeError):
            pass

        is_at_end = has_time and pos_val >= len_val - 2_000_000
        is_related = title in shown_titles or _get_player(item["raw"]) in shown_players
        if status == "Paused" and (is_at_end or (shown_lines and not is_related)):
            continue

        quality = 0
        if status == "Paused":
            quality = 500
        elif (
            status == "Playing"
            and activity not in ("", "Idle")
            and not activity.startswith("Idle")
        ):
            quality = 1000
            if has_real_artist:
                quality += 1000
            if has_time:
                quality += 500

        provider = _detect_provider_from_url(item["url"]) or item["provider"]
        if quality and provider:
            provider_meta = GLOBAL_PROVIDERS.providers.get(provider)
            if provider_meta:
                quality += provider_meta.priority
            else:
                quality += 1

        # Add fractional priority based on elapsed position to break ties
        # (e.g., between two streams, pick the one with a larger elapsed time)
        try:
            if raw_pos:
                # Add tiny fraction (max 0.999) based on hours of playback
                pos_seconds = abs(int(float(raw_pos))) / 1_000_000
                quality += min(0.999, pos_seconds / 3600.0)
        except (ValueError, TypeError):
            pass

        if quality > best_quality:
            best_activity, best_title, best_quality = activity, title, quality

    return best_activity, best_title


def _seconds_left(raw: str) -> float:
    """Return how soon playing media could end, or infinity if unknown."""
    parts = raw.split(SEP_STR)
    try:
        position, length = float(parts[5]), float(parts[6])
    except (IndexError, ValueError):
        return math.inf
    if parts[0] != "Playing" or length <= 0:
        return math.inf
    return (length - position) / 1_000_000 / 2  # It may play at double speed


class PlaybackTracker:  # pylint: disable=too-few-public-methods
    """Choose the activity for each poll, given the media shown before it."""

    def __init__(self):
        self.lines: list[str] = []  # The players that reported the shown media
        self.ends_at = math.inf

    def poll(self, lines: list[str], now: float) -> tuple[str, str]:
        """Return the activity and title. An empty activity keeps the last status."""
        activity, title = _get_best_mpris_activity(lines, self.lines)
        if activity and not activity.startswith("Idle"):
            self.lines = [raw for raw in lines if parse_mpris_data(raw)[1] == title]
            self.ends_at = now + min(map(_seconds_left, self.lines), default=math.inf)
            return activity, title
        # Keep showing media that played to its end, unless its provider has since
        # been disabled. Media that was closed earlier becomes idle.
        if now >= self.ends_at and not any(map(_is_disabled, self.lines)):
            return "", ""
        self.ends_at = math.inf  # It stays closed, even once it would have ended
        return "Idle", ""


def _apply_config(config: dict, poll_interval=5, idle_timeout=15) -> tuple:
    """Load the providers and return the poll interval and idle timeout.

    Raises ValueError for invalid settings, and then changes nothing.
    """
    poll_interval = config.get("poll_interval", poll_interval)
    idle_timeout = config.get("idle_timeout", idle_timeout)
    for name, value in (
        ("poll_interval", poll_interval),
        ("idle_timeout", idle_timeout),
    ):
        if not _is_number(value) or value < 0:
            raise ValueError(f"{name} must be a positive number, not {value!r}")
    if poll_interval == 0:  # An idle_timeout of 0 is allowed: no delay
        raise ValueError("poll_interval must be a positive number, not 0")
    _check_accounts(config.get("accounts", []))
    GLOBAL_PROVIDERS.load(config.get("providers", {}))
    return poll_interval, idle_timeout


def _reload_config(
    config_file: str, updaters: list[MatrixStatusUpdater], poll_interval: float
) -> float:
    """Apply an edited config file, or keep every current setting if it is invalid."""
    idle_timeout = updaters[0].idle_timeout if updaters else 15
    try:
        with open(config_file, "r", encoding="utf-8") as f:
            config = json.load(f)
        poll_interval, idle_timeout = _apply_config(config, poll_interval, idle_timeout)
    except Exception as e:  # pylint: disable=broad-exception-caught
        print(f"ERROR: Ignoring changes to {config_file}: {e}", file=sys.stderr)
        return poll_interval
    for u in updaters:
        u.poll_interval = poll_interval
        u.idle_timeout = idle_timeout
    if updaters and updaters[0].verbose:
        print("DEBUG: Reloaded config successfully.")
    return poll_interval


def _split_players(output: str) -> list[str]:
    """Return one line per player, although a title can contain line breaks."""
    records = (raw.strip() for raw in output.split(PLAYER_END))
    return [" ".join(raw.splitlines()) for raw in records if raw]


async def monitor_mpris(
    updaters: list[MatrixStatusUpdater], poll_interval: int, config_file: str
):
    """Monitor MPRIS events via playerctl by polling all players."""

    # pylint: disable=too-many-locals,too-many-branches

    tracker = PlaybackTracker()
    last_mtime = 0.0
    last_error = ""

    while True:
        try:
            if os.path.exists(config_file):  # pragma: no cover
                current_mtime = os.stat(config_file).st_mtime
                if current_mtime > last_mtime:
                    # Even if it is broken, to avoid parsing it again every time
                    last_mtime = current_mtime
                    poll_interval = _reload_config(config_file, updaters, poll_interval)
            # We poll playerctl instead of --follow to avoid holding a persistent
            # D-Bus connection.
            process = await asyncio.create_subprocess_exec(
                "playerctl",
                "--all-players",
                "metadata",
                "--format",
                f"{{{{status}}}}{SEP_STR}{{{{title}}}}{SEP_STR}"
                f"{{{{artist}}}}{SEP_STR}{{{{playerName}}}}"
                f"{SEP_STR}{{{{xesam:url}}}}{SEP_STR}"
                f"{{{{position}}}}{SEP_STR}{{{{mpris:length}}}}{PLAYER_END}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await process.communicate()
            lines = _split_players(stdout.decode("utf-8"))
            if updaters and updaters[0].verbose:  # pragma: no cover
                print(f"DEBUG: raw playerctl lines: {lines}", flush=True)
            now = asyncio.get_running_loop().time()
            activity, title = tracker.poll(lines, now)

            updates_by_status = {}
            disabled_users = []

            for updater in updaters:
                log_res = await updater.update(activity, title=title)
                if log_res:
                    act_str, usr_str, is_disabled = log_res
                    if is_disabled:
                        disabled_users.append(usr_str)
                    else:
                        updates_by_status.setdefault(act_str, []).append(usr_str)

            for act_str, users in updates_by_status.items():
                print(f"Matrix Status -> {act_str}", flush=True)
                for user in users:
                    print(f"  {user}", flush=True)

            for user in disabled_users:
                print(f"  {user}", flush=True)
            last_error = ""

        except asyncio.CancelledError:
            break
        except (OSError, ValueError) as e:
            print(f"MPRIS Monitor Error: {e}", file=sys.stderr)
        except Exception as e:  # pylint: disable=broad-exception-caught
            # A bug. Without this the monitor would stop, but not the program.
            error = f"{type(e).__name__}: {e}"
            print(f"MPRIS Monitor Error: {error}", file=sys.stderr)
            if error != last_error:  # Once, not at every poll
                traceback.print_exc()
            last_error = error

        # Use a random normal distribution around the poll_interval
        # (e.g. sigma = 0.1 * poll_interval) to prevent tight sync loops
        # Minimum wait time of 1s as a fallback
        jittered_interval = max(1.0, random.gauss(poll_interval, poll_interval * 0.1))
        await asyncio.sleep(jittered_interval)


def install_service():
    """Install the systemd user service."""
    executable = shutil.which("matrix-premid")
    if not executable:
        # Fallback if not in PATH
        executable = sys.executable + " -m matrix_premid"

    service_content = f"""[Unit]
Description=Matrix Presence Updater
After=network.target

[Service]
Type=simple
Environment=PYTHONUNBUFFERED=1
ExecStart={executable}
Restart=on-failure
RestartSec=120

[Install]
WantedBy=default.target
"""
    config_dir = os.path.expanduser("~/.config/systemd/user")
    os.makedirs(config_dir, exist_ok=True)
    service_file = os.path.join(config_dir, "matrix-premid.service")

    with open(service_file, "w", encoding="utf-8") as f:
        f.write(service_content)

    print(f"Created systemd user service at {service_file}")

    app_config_dir = os.path.expanduser("~/.config/matrix-premid")
    os.makedirs(app_config_dir, exist_ok=True)
    config_file = os.path.join(app_config_dir, "config.json")
    if not os.path.exists(config_file):
        sample_config = {
            "accounts": [
                {
                    "enabled": True,
                    "homeserver": "https://matrix.org",
                    "username": "@user:matrix.org",
                    "device_id": "",
                }
            ],
            "idle_timeout": 15,
            "poll_interval": 5,
        }
        with open(config_file, "w", encoding="utf-8") as f:
            json.dump(sample_config, f, indent=4)
        print(f"Created empty config at {config_file} (Please edit!)")
        print(
            "Note: Store your access token using keyring: "
            f"{sys.executable} -m keyring set matrix-premid @user:matrix.org"
        )
    else:
        print(f"Config already exists at: {config_file}")

    try:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(
            ["systemctl", "--user", "enable", "matrix-premid.service"],
            check=True,
        )
        print(
            "Service enabled successfully. Start it with: "
            "systemctl --user start matrix-premid.service"
        )
    except Exception as e:  # pylint: disable=broad-exception-caught
        print(f"Failed to enable service: {e}", file=sys.stderr)


def parse_args(args=None):
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        description="Matrix Presence/PreMiD Updater",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
configuration:
  %(prog)s install-service   create config and systemd user service
  config file                ~/.config/matrix-premid/config.json

token management (via keyring):
  add/update   python -m keyring set matrix-premid @user:example.com
  view         python -m keyring get matrix-premid @user:example.com
  remove       python -m keyring del matrix-premid @user:example.com
""",
    )
    parser.add_argument(
        "command",
        nargs="?",
        choices=["install-service", "daemon", "shutdown", "set"],
        help="Optional command (e.g., install-service, daemon, shutdown, set)",
    )
    parser.add_argument(
        "status_args",
        nargs="*",
        help="Status message for the 'set' command",
    )
    parser.add_argument(
        "--debug", action="store_true", help="Enable verbose debug logging"
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
        help="Show program's version number and exit",
    )
    parser.add_argument(
        "--unset",
        "--clear",
        action="store_true",
        help="Manually clear status (Offline) and exit",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get(
            "PREMID_CONFIG",
            os.path.expanduser("~/.config/matrix-premid/config.json"),
        ),
        help="Path to config.json (default: ~/.config/matrix-premid/config.json, "
        "or PREMID_CONFIG env var)",
    )
    argcomplete.autocomplete(parser)
    return parser.parse_args(args)


async def _update_once(
    updaters: list[MatrixStatusUpdater], activity: str, is_exit: bool = False
) -> bool:
    """Send one update to the given accounts and report any that failed."""

    async def send(updater):
        try:
            return await asyncio.wait_for(
                updater.send_update(activity, is_exit), timeout=MANUAL_UPDATE_TIMEOUT
            )
        except asyncio.TimeoutError:
            print(
                f"ERROR [{updater.username}]: Update timed out after "
                f"{MANUAL_UPDATE_TIMEOUT:g}s.",
                file=sys.stderr,
            )
            return False

    results = await asyncio.gather(*map(send, updaters))
    failed = [u.username for u, ok in zip(updaters, results) if not ok]
    if failed:
        print(
            f"ERROR: Update failed for {', '.join(failed)} (use --debug for details).",
            file=sys.stderr,
        )
    return not failed


async def main(args=None):
    """Start the Matrix updater."""
    # pylint: disable=too-many-statements,too-many-locals,too-many-branches
    if args is None:
        args = parse_args()

    if args.command == "install-service":  # pragma: no cover
        install_service()
        return

    if args.debug:
        logging.basicConfig(level=logging.DEBUG)
    else:
        logging.basicConfig(level=logging.CRITICAL)

    is_manual = args.unset or args.command == "set"
    if not is_manual and not shutil.which("playerctl"):
        print("ERROR: playerctl command not found. Please install it.", file=sys.stderr)
        sys.exit(1)

    # Load configuration
    config_file = args.config
    if not os.path.exists(config_file):
        print(
            "ERROR: Missing configuration. Please run 'matrix-premid install-service' "
            "to create a config.json template.",
            file=sys.stderr,
        )
        sys.exit(1)

    try:
        with open(config_file, "r", encoding="utf-8") as f:
            config = json.load(f)
        poll_interval, idle_timeout = _apply_config(config)
    except (AttributeError, TypeError, ValueError) as e:
        print(f"ERROR: Invalid configuration in {config_file}: {e}", file=sys.stderr)
        sys.exit(1)
    accounts = config.get("accounts", [])

    if not accounts:
        print("ERROR: No accounts defined in config.json.", file=sys.stderr)
        sys.exit(1)

    # Resolve tokens from keyring if missing
    for account in accounts:
        if account.get("enabled", True) and not account.get("access_token"):
            token = keyring.get_password("matrix-premid", account["username"])
            if token:
                account["access_token"] = token
            else:
                print(
                    f"ERROR: Missing access token for {account['username']}. "
                    f"Set it using: {sys.executable} -m keyring set matrix-premid "
                    f"{account['username']}",
                    file=sys.stderr,
                )
                sys.exit(1)

    updaters = []
    is_debug = args.debug
    for account in accounts:
        updaters.append(
            MatrixStatusUpdater(
                account["homeserver"],
                account["username"],
                account.get("access_token"),  # Only disabled accounts may lack one
                device_id=account.get("device_id", ""),
                enabled=account.get("enabled", True),
                idle_timeout=idle_timeout,
                poll_interval=poll_interval,
                verbose=is_debug,
            )
        )

    enabled = [u for u in updaters if u.enabled]
    if args.command == "set":
        status_msg = " ".join(args.status_args)
        if not status_msg:
            print("ERROR: 'set' command requires a status message.", file=sys.stderr)
            for u in updaters:
                await u.close()
            sys.exit(1)

        print(
            f"Setting status to: '{status_msg}' for {len(enabled)} accounts...",
            flush=True,
        )
        success = await _update_once(enabled, status_msg)
        for u in updaters:
            await u.close()
        if not success:
            sys.exit(1)
        print("Successfully updated status.")
        return

    if args.unset:
        print(
            f"Manual status clear requested (Offline) for {len(enabled)} accounts...",
            flush=True,
        )
        success = await _update_once(enabled, "", is_exit=True)
        for u in updaters:
            await u.close()
        if not success:
            sys.exit(1)
        print(f"Successfully cleared status for {len(enabled)} accounts.")
        return

    # pylint: disable=unused-variable
    lock_fd = acquire_lock()  # noqa: F841

    users_str = ", ".join([a["username"] for a in accounts])
    print(f"Matrix Users: {users_str}", flush=True)

    shutdown_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def signal_handler():
        print("\nInitiating graceful shutdown...", flush=True)
        shutdown_event.set()

    try:
        loop.add_signal_handler(signal.SIGINT, signal_handler)
        loop.add_signal_handler(signal.SIGTERM, signal_handler)
    except NotImplementedError:  # pragma: no cover
        pass

    print("Listening for MPRIS events...", flush=True)

    # Run tasks in background
    tasks = [asyncio.create_task(monitor_mpris(updaters, poll_interval, config_file))]
    for u in updaters:
        tasks.append(asyncio.create_task(u.keep_alive()))

    # Wait for a shutdown signal
    await shutdown_event.wait()

    # Cancel background tasks
    for t in tasks:
        t.cancel()

    # Wait for tasks to acknowledge cancellation
    await asyncio.gather(*tasks, return_exceptions=True)

    print(
        f"Clearing Matrix status before exit for {len(updaters)} accounts...",
        flush=True,
    )
    try:
        await asyncio.wait_for(
            asyncio.gather(*(u.update("", force=True, is_exit=True) for u in updaters)),
            timeout=5.0,
        )
    except (  # pylint: disable=broad-exception-caught
        Exception,
        asyncio.CancelledError,
    ):
        pass

    for u in updaters:
        await u.close()

    # Clean up lock file so next start works cleanly
    try:
        os.unlink(LOCK_FILE)
    except OSError:
        pass

    print("Done.")


def daemonize():  # pragma: no cover
    """Fork the process to run in the background."""
    try:
        pid = os.fork()
        if pid > 0:
            sys.exit(0)
    except OSError as e:
        print(f"Fork #1 failed: {e}", file=sys.stderr)
        sys.exit(1)

    os.chdir("/")
    os.setsid()
    os.umask(0o077)  # Keep other users from changing the PID in the lock file

    try:
        pid = os.fork()
        if pid > 0:
            sys.exit(0)
    except OSError as e:
        print(f"Fork #2 failed: {e}", file=sys.stderr)
        sys.exit(1)

    sys.stdout.flush()
    sys.stderr.flush()
    try:
        nul_r = os.open(os.devnull, os.O_RDWR)
        os.dup2(nul_r, sys.stdin.fileno())
        os.dup2(nul_r, sys.stdout.fileno())
        os.dup2(nul_r, sys.stderr.fileno())
    except Exception:  # pylint: disable=broad-exception-caught
        pass


def shutdown_daemon():
    """Send SIGTERM to the running background daemon."""
    try:
        with open(LOCK_FILE, "r+", encoding="utf-8") as f:
            try:
                fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # Left by a crash, so another process may have the PID by now
                print("No matrix-premid daemon is currently running.")
                return
            except BlockingIOError:
                pid = int(f.read().strip())
        os.kill(pid, signal.SIGTERM)
        print(f"Sent shutdown signal to matrix-premid daemon (PID {pid}).")
    except FileNotFoundError:
        print("No matrix-premid daemon is currently running (lock file not found).")
    except ProcessLookupError:
        print("Daemon is not running (PID not found).")
    except ValueError:
        print("Invalid PID in lock file.")
    except Exception as e:  # pylint: disable=broad-exception-caught
        print(f"Failed to shutdown daemon: {e}")


def cli():
    """Synchronous entry point for the package."""
    args = parse_args()

    if args.command == "shutdown":  # pragma: no cover
        shutdown_daemon()
        return

    if args.command == "daemon":
        print("Starting matrix-premid in the background...", flush=True)
        args.config = os.path.abspath(args.config)  # daemonize() changes directory
        daemonize()

    try:
        asyncio.run(main(args))
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass


if __name__ == "__main__":
    cli()
