# -*- coding: utf-8 -*-
"""
Created on Sun Mar 29 00:33:45 2026

@author: shane
Tests for MatrixStatusUpdater and monitor_mpris.
"""

# pylint: disable=protected-access,no-member,redefined-outer-name,broad-exception-caught
# pylint: disable=too-many-lines

import asyncio
import json
import logging
import os
import re
import signal
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
import pytest_asyncio  # pylint: disable=import-error

from matrix_premid.__main__ import (
    GLOBAL_PROVIDERS,
    SEP_STR,
    MatrixStatusUpdater,
    _default_lock_file,
    acquire_lock,
    cli,
    install_service,
    main,
    monitor_mpris,
    shutdown_daemon,
)

real_sleep = asyncio.sleep  # The autouse fixture below replaces asyncio.sleep


class FakeResponse:
    """Fake aiohttp response."""

    def __init__(self, status=200, text="OK", side_effect=None, headers=None):
        self.headers = headers or {}
        self.status = status
        self._text = text
        self._side_effect = side_effect

    async def text(self):
        """Mock text() method."""
        if self._side_effect:
            raise self._side_effect
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        pass


class FakeSession:
    """Fake aiohttp session."""

    def __init__(self):
        self.puts = []
        self.closed = False
        self.put_side_effect = None

    def put(self, url, **kwargs):
        """Mock put() method (synchronous returning an async context manager)."""
        if self.put_side_effect:
            if isinstance(self.put_side_effect, Exception):
                raise self.put_side_effect
            return self.put_side_effect
        self.puts.append((url, kwargs))
        return FakeResponse()

    async def close(self):
        """Mock close() method."""
        self.closed = True


@pytest.fixture(autouse=True)
def private_lock_file(tmp_path, monkeypatch):
    """Keep tests of main() from deleting the lock file of a running service."""
    lock = tmp_path / "locks" / "premid.lock"
    monkeypatch.setattr("matrix_premid.__main__.LOCK_FILE", str(lock))
    return lock


@pytest.fixture(autouse=True)
def patch_sleep():
    """Bypass asyncio.sleep delays globally."""

    async def dummy_sleep(_delay, *_args, **_kwargs):
        return

    with patch("matrix_premid.__main__.asyncio.sleep", side_effect=dummy_sleep):
        yield


@pytest_asyncio.fixture
async def matrix_updater_obj():
    """Fixture to provide a MatrixStatusUpdater with a FakeSession."""
    session = FakeSession()
    u = MatrixStatusUpdater("http://mock", "@test:mock", "tok", "dev", session=session)
    try:
        yield u
    finally:
        if u._update_task and not u._update_task.done():
            u._update_task.cancel()
            try:
                await u._update_task
            except (asyncio.CancelledError, Exception):
                pass
        await u.close()


def test_updater_init():
    """Test the updater initializes correctly."""
    u = MatrixStatusUpdater("http://mock", "@test:mock", "tok", "dev")
    assert u.homeserver == "http://mock"
    assert u.username == "@test:mock"
    assert u.access_token == "tok"
    assert u.device_id == "dev"


@pytest.mark.asyncio
async def test_updater_update(matrix_updater_obj):
    """Test pushing presence state to the Matrix room."""
    await matrix_updater_obj.update("Listening to: Song | YT Music")
    if matrix_updater_obj._update_task:
        await matrix_updater_obj._update_task

    assert len(matrix_updater_obj._session.puts) >= 1
    # Check if presence URL was used
    urls = [p[0] for p in matrix_updater_obj._session.puts]
    assert any("presence" in url for url in urls)


@pytest.mark.asyncio
async def test_updater_update_paused(matrix_updater_obj):
    """Test a paused song yields presence correctly."""
    await matrix_updater_obj.update("Paused: Song - Artist | YT Music")
    if matrix_updater_obj._update_task:
        await matrix_updater_obj._update_task
    assert len(matrix_updater_obj._session.puts) >= 1


@pytest.mark.asyncio
async def test_updater_update_empty(matrix_updater_obj):
    """Test empty string is ignored by default (new behavior)."""
    await matrix_updater_obj.update("")
    assert matrix_updater_obj._update_task is None


@pytest.mark.asyncio
async def test_updater_update_other(matrix_updater_obj):
    """Test non-music activities receive correct base quality attributes."""
    await matrix_updater_obj.update("Watching: Movie", title="Movie")
    if matrix_updater_obj._update_task:
        await matrix_updater_obj._update_task
    assert len(matrix_updater_obj._session.puts) >= 1


@pytest.mark.asyncio
async def test_updater_update_exception(matrix_updater_obj, capsys):
    """Test updating surviving network errors."""
    matrix_updater_obj._session.put_side_effect = Exception("Network Error")
    matrix_updater_obj.verbose = True

    await matrix_updater_obj.update("Listening to: Song")
    if matrix_updater_obj._update_task:
        await matrix_updater_obj._update_task

    _, err = capsys.readouterr()
    assert "presence error: Network Error" in err


@pytest.mark.asyncio
async def test_updater_update_same_song_ignored(matrix_updater_obj):
    """Test ignoring unchanged song status strings."""
    matrix_updater_obj.last_activity = "Listening to: Song"
    matrix_updater_obj.last_title = "Song"
    await matrix_updater_obj.update("Listening to: Song", title="Song")
    assert matrix_updater_obj._update_task is None


@pytest.mark.asyncio
@patch("matrix_premid.__main__.asyncio.create_subprocess_exec")
async def test_monitor_mpris_picks_best_activity(mock_exec, matrix_updater_obj):
    """Test MPRIS subprocess parsing defaults best output cleanly."""
    mock_proc = MagicMock()
    mock_proc.communicate = AsyncMock(
        side_effect=[
            (
                f"Playing{SEP_STR}Awesome Song{SEP_STR}"
                f"Awesome Artist{SEP_STR}firefox\n".encode("utf-8"),
                b"",
            ),
            asyncio.CancelledError,  # Break the loop
        ]
    )
    mock_exec.return_value = mock_proc

    matrix_updater_obj.update = AsyncMock()
    await monitor_mpris([matrix_updater_obj], 5, "mock_config.json")
    # Get the actual calls
    calls = matrix_updater_obj.update.await_args_list
    assert len(calls) > 0
    # ensure it was called with roughly the title
    args, _kwargs = calls[0]
    assert "Awesome Song" in args[0]


@pytest.mark.asyncio
async def test_pausing_replaces_the_playing_status(matrix_updater_obj):
    """Pausing shows, but lower quality metadata for the same state does not."""
    shown = []
    for activity in (
        "Listening to: Song - Artist",
        "Listening to: Song",
        "Paused: Song - Artist",
        "Paused: Song",
        "Listening to: Song - Artist",
    ):
        await matrix_updater_obj.update(activity, title="Song")
        shown.append(matrix_updater_obj.last_activity)
    assert shown == [
        "Listening to: Song - Artist",
        "Listening to: Song - Artist",
        "Paused: Song - Artist",
        "Paused: Song - Artist",
        "Listening to: Song - Artist",
    ]


@pytest.mark.asyncio
@patch("matrix_premid.__main__.sys.exit", side_effect=SystemExit)
@patch("matrix_premid.__main__.shutil.which", return_value="/usr/bin/playerctl")
@patch("matrix_premid.__main__.os.path.exists", return_value=False)
async def test_main_missing_env(_mock_exists, _mock_which, mock_exit):
    """Test main script breaks when config is lacking."""
    with patch("sys.argv", ["matrix_premid.py"]):
        with pytest.raises(SystemExit):
            await main()
    mock_exit.assert_called_with(1)


@pytest.mark.asyncio
@patch("matrix_premid.__main__.sys.exit", side_effect=SystemExit)
@patch("matrix_premid.__main__.shutil.which", return_value="/usr/bin/playerctl")
@patch("matrix_premid.__main__.acquire_lock")
@patch("matrix_premid.__main__.os.path.exists", return_value=True)
@patch("matrix_premid.__main__.json.load")
@patch("matrix_premid.__main__.keyring.get_password", return_value="mock_token")
@patch("matrix_premid.__main__.open", new_callable=MagicMock)
async def test_main_execution_mocked_gather(
    _mock_open,
    _mock_keyring,
    mock_json,
    _mock_exists,
    _mock_lock,
    _mock_which,
    mock_exit,
):
    """Test main entrypoint setups everything cleanly resolving without errors."""
    mock_json.return_value = {
        "accounts": [{"homeserver": "mock", "username": "@user", "device_id": "dev"}]
    }

    loop = asyncio.get_running_loop()

    def mock_create_task_side_effect(coro):
        # We must return a real task or future bound to the loop
        coro.close()
        f = loop.create_future()
        f.set_result(None)
        return f

    # Mock the background tasks to return immediately
    async def mock_bg_task(*_args, **_kwargs):
        return

    with (
        patch(
            "matrix_premid.__main__.asyncio.Event.wait", AsyncMock(return_value=None)
        ),
        patch(
            "matrix_premid.__main__.asyncio.create_task",
            side_effect=mock_create_task_side_effect,
        ),
        patch("matrix_premid.__main__.monitor_mpris", side_effect=mock_bg_task),
    ):
        # Mock MatrixStatusUpdater methods to ensure no real network or hangs
        with (
            patch(
                "matrix_premid.__main__.MatrixStatusUpdater.update",
                AsyncMock(return_value=None),
            ) as mock_update,
            patch(
                "matrix_premid.__main__.MatrixStatusUpdater.send_update",
                AsyncMock(return_value=None),
            ),
            patch(
                "matrix_premid.__main__.MatrixStatusUpdater.close",
                AsyncMock(return_value=None),
            ),
        ):
            with patch(
                "matrix_premid.__main__.asyncio.create_subprocess_exec"
            ) as mock_exec:
                mock_proc = MagicMock()
                mock_proc.communicate = AsyncMock(side_effect=asyncio.CancelledError())
                mock_exec.return_value = mock_proc

                with patch("sys.argv", ["matrix_premid.py"]):
                    await main()
        assert mock_update.called

    mock_exit.assert_not_called()


@pytest.mark.asyncio
async def test_updater_close():
    """Test shutdown cleanup of updater client sockets."""
    session = FakeSession()
    u = MatrixStatusUpdater("http://mock", "@test:mock", "tok", "dev", session=session)
    await u.close()
    assert session.closed


@pytest.mark.asyncio
@patch("matrix_premid.__main__.sys.exit", side_effect=SystemExit)
@patch("matrix_premid.__main__.shutil.which", return_value="/usr/bin/playerctl")
@patch("matrix_premid.__main__.MatrixStatusUpdater")
@patch("matrix_premid.__main__.logging.basicConfig")
@patch("matrix_premid.__main__.acquire_lock")
@patch("matrix_premid.__main__.os.path.exists", return_value=True)
@patch("matrix_premid.__main__.open", new_callable=MagicMock)
@patch("matrix_premid.__main__.json.load")
@patch("matrix_premid.__main__.keyring.get_password", return_value="mock_token")
async def test_main_debug_flag(
    _mock_keyring,
    mock_json,
    _mock_open,
    _mock_exists,
    _mock_lock,
    mock_config_logger,
    mock_updater_class,
    _mock_which,
    _mock_exit,
):
    """Test the --debug flag in main sets log level."""
    mock_json.return_value = {"accounts": [{"homeserver": "mock", "username": "@user"}]}

    mock_updater = MagicMock()
    mock_updater.send_update = AsyncMock()
    mock_updater.update = AsyncMock(return_value=None)
    mock_updater.close = AsyncMock()
    mock_updater_class.return_value = mock_updater
    _mock_lock.return_value = MagicMock()

    loop = asyncio.get_running_loop()

    def mock_create_task_side_effect(coro):
        coro.close()
        f = loop.create_future()
        f.set_result(None)
        return f

    # Mocking wait/create_task to exit immediately
    with (
        patch(
            "matrix_premid.__main__.asyncio.Event.wait", AsyncMock(return_value=None)
        ),
        patch(
            "matrix_premid.__main__.asyncio.create_task",
            side_effect=mock_create_task_side_effect,
        ),
    ):
        with patch("sys.argv", ["matrix_premid.py", "--debug"]):
            await main()

    mock_config_logger.assert_called_with(level=logging.DEBUG)


@pytest.mark.asyncio
@patch("matrix_premid.__main__.sys.exit", side_effect=SystemExit)
@patch("matrix_premid.__main__.shutil.which", return_value="/usr/bin/playerctl")
@patch("matrix_premid.__main__.MatrixStatusUpdater")
@patch("matrix_premid.__main__.os.path.exists", return_value=True)
@patch("matrix_premid.__main__.open", new_callable=MagicMock)
@patch("matrix_premid.__main__.json.load")
@patch("matrix_premid.__main__.keyring.get_password", return_value="mock_token")
async def test_main_set_command(
    _mock_keyring,
    mock_json,
    _mock_open,
    _mock_exists,
    mock_updater_class,
    _mock_which,
    _mock_exit,
):
    """Test the manual 'set' command in main."""
    mock_json.return_value = {"accounts": [{"homeserver": "mock", "username": "@user"}]}

    mock_updater = MagicMock()
    mock_updater.send_update = AsyncMock()
    mock_updater.close = AsyncMock()
    mock_updater_class.return_value = mock_updater

    with patch("sys.argv", ["matrix_premid.py", "set", "Working", "Hard"]):
        await main()

    mock_updater.send_update.assert_awaited_with("Working Hard", False)
    mock_updater.close.assert_awaited()


@pytest.mark.asyncio
@patch("matrix_premid.__main__.sys.exit", side_effect=SystemExit)
@patch("matrix_premid.__main__.shutil.which", return_value="/usr/bin/playerctl")
@patch("matrix_premid.__main__.MatrixStatusUpdater")
@patch("matrix_premid.__main__.os.path.exists", return_value=True)
@patch("matrix_premid.__main__.open", new_callable=MagicMock)
@patch("matrix_premid.__main__.json.load")
@patch("matrix_premid.__main__.keyring.get_password", return_value="mock_token")
async def test_main_set_command_no_args(
    _mock_keyring,
    mock_json,
    _mock_open,
    _mock_exists,
    mock_updater_class,
    _mock_which,
    mock_exit,
    capsys,
):
    """Test the 'set' command with no status message (error case)."""
    mock_json.return_value = {"accounts": [{"homeserver": "mock", "username": "@user"}]}

    mock_updater = MagicMock()
    mock_updater.close = AsyncMock()
    mock_updater_class.return_value = mock_updater

    with patch("sys.argv", ["matrix_premid.py", "set"]):
        with pytest.raises(SystemExit):
            await main()

    mock_exit.assert_called_with(1)
    _, err = capsys.readouterr()
    assert "ERROR: 'set' command requires a status message." in err


@pytest.mark.asyncio
@patch("matrix_premid.__main__.sys.exit", side_effect=SystemExit)
@patch("matrix_premid.__main__.shutil.which", return_value="/usr/bin/playerctl")
@patch("matrix_premid.__main__.MatrixStatusUpdater")
@patch("matrix_premid.__main__.os.path.exists", return_value=True)
@patch("matrix_premid.__main__.open", new_callable=MagicMock)
@patch("matrix_premid.__main__.json.load")
@patch("matrix_premid.__main__.keyring.get_password", return_value="mock_token")
async def test_main_unset_flag(
    _mock_keyring,
    mock_json,
    _mock_open,
    _mock_exists,
    mock_updater_class,
    _mock_which,
    _mock_exit,
):
    """Test the manual --unset flag in main."""
    mock_json.return_value = {"accounts": [{"homeserver": "mock", "username": "@user"}]}

    mock_updater = MagicMock()
    mock_updater.send_update = AsyncMock()
    mock_updater.close = AsyncMock()
    mock_updater_class.return_value = mock_updater

    with patch("sys.argv", ["matrix_premid.py", "--unset"]):
        await main()

    mock_updater.send_update.assert_awaited_with("", True)
    mock_updater.close.assert_awaited()


@pytest.mark.asyncio
async def test_updater_update_lower_quality_ignored(matrix_updater_obj):
    """Test that lower quality metadata is ignored for the same song."""
    matrix_updater_obj.last_title = "Song"
    matrix_updater_obj.last_quality = 20  # High quality
    await matrix_updater_obj.update(
        "Listening to: Song", title="Song"  # Low quality (10)
    )
    assert matrix_updater_obj._update_task is None


@pytest.mark.asyncio
async def test_updater_update_resets_idle_strikes(matrix_updater_obj):
    """Test that non-idle activity resets idle strikes."""
    matrix_updater_obj.idle_strikes = 5
    with patch.object(matrix_updater_obj, "send_update", AsyncMock()):
        await matrix_updater_obj.update("Listening to: Song")
        if matrix_updater_obj._update_task:
            await matrix_updater_obj._update_task
        assert matrix_updater_obj.idle_strikes == 0


@pytest.mark.asyncio
async def test_updater_update_cancels_existing_task(matrix_updater_obj):
    """Test that starting a new update cancels any pending debounced update."""
    mock_task = MagicMock()
    mock_task.done.return_value = False
    matrix_updater_obj._update_task = mock_task

    with patch.object(matrix_updater_obj, "send_update", AsyncMock()):
        await matrix_updater_obj.update("Listening to: Song")
        mock_task.cancel.assert_called_once()


@pytest.mark.asyncio
async def test_updater_update_exit_sends_immediately(matrix_updater_obj):
    """Test that exiting sends the update immediately without debouncing."""
    with patch.object(matrix_updater_obj, "send_update", AsyncMock()) as mock_send:
        await matrix_updater_obj.update("", is_exit=True)
        mock_send.assert_awaited_once()
        assert matrix_updater_obj._update_task is None


@pytest.mark.asyncio
async def test_send_update_failure_logs_error(matrix_updater_obj, capsys):
    """Test that failed API requests log errors to stderr."""
    matrix_updater_obj.verbose = True
    matrix_updater_obj._session.put_side_effect = FakeResponse(
        status=400, text="Bad Request"
    )

    await matrix_updater_obj.send_update("Activity")

    _, err = capsys.readouterr()
    assert "presence failed (400): Bad Request" in err
    assert "account_data failed (400): Bad Request" in err


@pytest.mark.asyncio
async def test_send_update_exception_logs_debug(matrix_updater_obj, capsys):
    """Test that exceptions during API requests log to stderr if verbose."""
    matrix_updater_obj.verbose = True
    matrix_updater_obj._session.put_side_effect = Exception("Crash")

    await matrix_updater_obj.send_update("Activity")

    _, err = capsys.readouterr()
    assert "presence error: Crash" in err
    assert "account_data error: Crash" in err


@pytest.mark.asyncio
@patch("matrix_premid.__main__.asyncio.create_subprocess_exec")
async def test_monitor_mpris_error_handling(mock_exec, capsys):
    """Test that monitor_mpris handles subprocess errors gracefully."""
    mock_exec.side_effect = OSError("Subprocess Error")

    async def dummy_sleep_cancel(*_args, **_kwargs):
        raise asyncio.CancelledError()

    with patch("matrix_premid.__main__.asyncio.sleep", side_effect=dummy_sleep_cancel):
        try:
            await monitor_mpris([], 1, "mock_config.json")
        except (asyncio.CancelledError, Exception):
            pass

        _, err = capsys.readouterr()
        assert "MPRIS Monitor Error: Subprocess Error" in err


def test_monitor_continues_after_an_unexpected_error(capsys):
    """An unexpected error is reported, and the next poll waits as usual."""
    updater = MatrixStatusUpdater("http://a", "@a:mock", "tok", session=FakeSession())
    updater.update = AsyncMock(
        side_effect=[TypeError("bug"), TypeError("bug"), None, TypeError("bug"), None]
    )
    delays = []

    async def next_poll(delay):
        delays.append(delay)
        if len(delays) == 5:
            raise asyncio.CancelledError

    with (
        patch("matrix_premid.__main__.asyncio.create_subprocess_exec") as spawn,
        patch("matrix_premid.__main__.asyncio.sleep", side_effect=next_poll),
        patch("matrix_premid.__main__.random.gauss", side_effect=lambda mean, _: mean),
    ):
        spawn.return_value.communicate = AsyncMock(return_value=(b"", b""))
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(monitor_mpris([updater], 5, "missing.json"))

    assert updater.update.await_count == 5
    assert delays == [5] * 5
    err = capsys.readouterr().err
    assert err.count("MPRIS Monitor Error: TypeError: bug") == 3
    assert err.count("Traceback") == 2, "a repeated error needs only one traceback"


@patch("matrix_premid.__main__.shutil.which", return_value="/usr/bin/matrix-premid")
@patch("matrix_premid.__main__.os.makedirs")
@patch("matrix_premid.__main__.open", new_callable=MagicMock)
@patch("matrix_premid.__main__.subprocess.run")
def test_install_service_flow(mock_run, _mock_open, _mock_makedirs, _mock_which):
    """Test the installation flow for systemd service."""
    # Patch the open in the target module specifically
    with patch("matrix_premid.__main__.open", new_callable=MagicMock):
        install_service()
    assert _mock_makedirs.called
    assert mock_run.called


@pytest.mark.asyncio
async def test_send_update_uses_custom_presence():
    """Test that non-default current_presence propagates to the presence payload."""
    session = FakeSession()
    u = MatrixStatusUpdater("http://mock", "@test:mock", "tok", "dev", session=session)
    u.current_presence = "unavailable"

    await u.send_update("Listening to: Song")

    # Find the presence PUT call and verify the payload
    presence_puts = [(url, kwargs) for url, kwargs in session.puts if "presence" in url]
    assert len(presence_puts) == 1
    _, kwargs = presence_puts[0]
    assert kwargs["json"]["presence"] == "unavailable"
    await u.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers,body,delay",
    [
        ({}, '{"retry_after_ms":8199}', 8.199),
        ({"Retry-After": "4"}, '{"retry_after_ms":900}', 4),
        ({}, "invalid", 1),
    ],
)
async def test_rate_limit_retries_only_presence(
    matrix_updater_obj, headers, body, delay
):
    """Release the response and retry only the limited endpoint."""
    limited = FakeResponse(429, body, headers=headers)
    responses = iter([limited, FakeResponse()])

    def respond(url, **_kwargs):
        return next(responses) if "/presence/" in url else FakeResponse()

    with (
        patch.object(matrix_updater_obj._session, "put", side_effect=respond) as put,
        patch("asyncio.sleep", new_callable=AsyncMock) as sleep,
    ):
        await matrix_updater_obj.send_update("Song")
    sleep.assert_awaited_once()
    assert sleep.await_args.args[0] == pytest.approx(delay, abs=0.01)
    assert sum("/presence/" in c.args[0] for c in put.call_args_list) == 2
    assert put.call_count == 3


@pytest.mark.asyncio
async def test_refresh_yields_to_playback(matrix_updater_obj):
    """Replace an old refresh and skip redundant refreshes after playback."""
    updater = matrix_updater_obj
    updater.refresh_if_due()
    refresh = updater._update_task
    await updater.update("Song", force=True)
    await updater._update_task
    assert refresh.cancelled()
    sent = updater._update_task
    updater.refresh_if_due()
    assert updater._update_task is sent
    assert len(updater._session.puts) == 2


def run_keep_alive(updater, until, events=(), latency=0):
    """Run keep_alive on a virtual clock; return (time, endpoint) for each PUT."""
    loop = asyncio.new_event_loop()
    now = [0.0]
    select = loop._selector.select

    def advance(timeout):
        now[0] += timeout or 0
        return select(0)

    puts = []
    completed = updater._session.completed = []
    put = updater._session.put

    def record(url, **kwargs):
        puts.append((now[0], "presence" if "/presence/" in url else "account_data"))
        response = put(url, **kwargs)
        enter = response.__aenter__

        async def delayed_enter(*_args):
            await asyncio.sleep(latency)
            completed.append(kwargs["json"])
            return await enter()

        slow = MagicMock()
        slow.__aenter__ = delayed_enter
        return slow

    async def scenario():
        tasks = {asyncio.create_task(updater.keep_alive())}
        for at, *update in events:
            await asyncio.sleep(at - now[0])
            await updater.update(*update)
        await asyncio.sleep(until - now[0])
        tasks |= asyncio.all_tasks() - {asyncio.current_task()}
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    with (
        patch.object(loop, "time", lambda: now[0]),
        patch.object(loop._selector, "select", advance),
        patch.object(updater._session, "put", record),
        patch("asyncio.sleep", real_sleep),
    ):
        try:
            loop.run_until_complete(scenario())
        finally:
            loop.close()
    return puts


def keep_alive_updater(**kwargs):
    """Create an updater with a FakeSession, outside of any event loop."""
    return MatrixStatusUpdater(
        "http://mock", "@test:mock", "tok", session=FakeSession(), **kwargs
    )


def longest_presence_gap(puts, until):
    """Return the longest time without a presence request, from the start."""
    times = [0, *(at for at, endpoint in puts if endpoint == "presence"), until]
    return max(b - a for a, b in zip(times, times[1:]))


@pytest.mark.parametrize("offset", [0, 4, 9, 14, 19, 24, 25, 26])
def test_keep_alive_has_no_gap_after_pause(offset):
    """Presence never lapses from the start, wherever a pause lands in the cycle."""
    puts = run_keep_alive(
        keep_alive_updater(), 300, [(60 + offset, "Paused: Song - Artist")]
    )
    assert longest_presence_gap(puts, 300) < 30


@pytest.mark.parametrize("changes", [range(26, 30), range(26, 90)])
def test_keep_alive_has_no_gap_while_tracks_change(changes):
    """Skipping through tracks postpones their status, but not presence."""
    events = [(t, f"Listening to: Song {t}", f"Song {t}") for t in changes]
    updater = keep_alive_updater()
    puts = run_keep_alive(updater, 150, events)
    assert longest_presence_gap(puts, 150) < 30
    last = f"Listening to: Song {changes[-1]}"
    assert updater._session.completed[-1]["status_msg"] == last


@pytest.mark.parametrize("retry_after", [5, 40, 90])
def test_keep_alive_has_no_gap_while_the_status_is_rate_limited(retry_after):
    """A long wait to retry the Element status does not hold up presence."""
    updater = keep_alive_updater()
    limit = FakeResponse(429, json.dumps({"retry_after_ms": retry_after * 1000}))
    responses = iter([FakeResponse(), limit])

    def put(url, **_kwargs):
        return (
            FakeResponse() if "/presence/" in url else next(responses, FakeResponse())
        )

    updater._session.put = put
    puts = run_keep_alive(updater, 150, [(10, "Listening to: Song", "Song")])
    assert longest_presence_gap(puts, 150) < 30
    status_puts = [at for at, endpoint in puts if endpoint == "account_data"]
    assert status_puts == [0, 12, 12 + retry_after]


def test_refresh_waits_for_a_presence_rate_limit():
    """Presence is retried when the server allows it, and only once."""
    updater = keep_alive_updater()
    responses = iter([FakeResponse(429, '{"retry_after_ms": 40000}')])

    def put(url, **_kwargs):
        return (
            next(responses, FakeResponse()) if "/presence/" in url else FakeResponse()
        )

    updater._session.put = put
    puts = run_keep_alive(updater, 90)
    assert [at for at, endpoint in puts if endpoint == "presence"] == [0, 40, 67]


@pytest.mark.parametrize("latency", [0, 0.5])
def test_position_changes_do_not_postpone_updates(latency):
    """Polling faster than the debounce still sends the current position."""
    updater = keep_alive_updater(poll_interval=1)
    events = [(t, f"Listening to: Song [{t}]", "Song") for t in range(10, 60)]
    run_keep_alive(updater, 60, events, latency)
    sent = [body["status"] for body in updater._session.completed if "status" in body]
    seconds = [int(status[len("Listening to: Song [") : -1]) for status in sent]
    assert seconds[0] == 12
    assert max(b - a for a, b in zip(seconds, seconds[1:])) <= 4
    assert seconds[-1] >= 56


@pytest.mark.parametrize(
    "events",
    [
        [(t, f"Listening to: Song {t}", f"Song {t}") for t in (10, 11, 12)],
        [
            (10, "Listening to: Song", "Song"),
            (11, "Paused: Song", "Song"),
            (12, "Listening to: Song", "Song"),
        ],
    ],
)
def test_rapid_track_and_state_changes_are_debounced(events):
    """Skipping tracks or toggling pause sends only the final state."""
    puts = run_keep_alive(keep_alive_updater(), 20, events)
    assert [at for at, _ in puts if at >= 10] == [14, 14]


@pytest.mark.parametrize("poll_interval,latency", [(1, 1.5), (1, 7), (5, 4), (5, 7)])
def test_slow_responses_do_not_stop_updates(poll_interval, latency):
    """A new position waits for the previous request instead of cancelling it."""
    updater = keep_alive_updater(poll_interval=poll_interval)
    times = range(10, 100, poll_interval)
    events = [(t, f"Listening to: Song [{t}]", "Song") for t in times]
    puts = run_keep_alive(updater, 120, events, latency)
    completed = updater._session.completed
    assert len(completed) == len(puts), "every request should finish"
    for endpoint in ("presence", "account_data"):
        starts = [at for at, name in puts if name == endpoint]
        assert min(b - a for a, b in zip(starts, starts[1:])) >= latency
    sent = [body["status"] for body in completed if "status" in body]
    seconds = [int(status[len("Listening to: Song [") : -1]) for status in sent]
    assert max(b - a for a, b in zip([10, *seconds], seconds)) <= 10
    assert seconds[-1] == times[-1]


def test_exit_does_not_wait_for_a_slow_request():
    """Going offline replaces the request in progress, which could arrive later."""
    updater = keep_alive_updater()
    events = [(10, "Listening to: Song", "Song"), (13, "", "", True, True)]
    puts = run_keep_alive(updater, 25, events, latency=7)
    assert [at for at, _ in puts] == [0, 0, 12, 12, 13, 13]
    assert updater._session.completed[2:] == [
        {"presence": "offline", "status_msg": ""},
        {},
    ]


def test_keep_alive_skips_accepted_status():
    """Refreshes send presence alone once the Element status is accepted."""
    puts = run_keep_alive(keep_alive_updater(), 200, [(60, "Paused: Song")])
    assert sum(endpoint == "account_data" for _, endpoint in puts) == 2
    assert sum(endpoint == "presence" for _, endpoint in puts) >= 7


def test_keep_alive_repairs_rejected_status():
    """A refresh resends an Element status the server did not accept."""
    updater = keep_alive_updater()
    responses = iter([FakeResponse(500, "boom")])

    def put(url, **_kwargs):
        return (
            FakeResponse() if "/presence/" in url else next(responses, FakeResponse())
        )

    updater._session.put = put
    puts = run_keep_alive(updater, 100)
    assert [at for at, endpoint in puts if endpoint == "account_data"] == [0, 27]


def test_keep_alive_ignores_disabled_account():
    """A disabled account sends nothing and does not spin."""
    assert not run_keep_alive(keep_alive_updater(enabled=False), 100)


def run_cli(tmp_path, accounts, *args, put=None, config=None, playerctl="playerctl"):
    """Run the real CLI against fake responses; return (exit code, PUT urls)."""
    config_file = tmp_path / "config.json"
    config_file.write_text(
        json.dumps({"accounts": accounts, **(config or {})}), encoding="utf-8"
    )
    session = FakeSession()
    urls = []

    def record(url, **_kwargs):
        urls.append(url)
        return put(url) if put else FakeResponse()

    session.put = record
    with (
        patch("sys.argv", ["matrix-premid", "--config", str(config_file), *args]),
        patch("matrix_premid.__main__.shutil.which", return_value=playerctl),
        patch("matrix_premid.__main__.keyring.get_password", return_value=None),
        patch("matrix_premid.__main__.aiohttp.ClientSession", return_value=session),
    ):
        try:
            cli()
        except SystemExit as e:
            return e.code, urls
    return 0, urls


def make_account(name, **kwargs):
    """Create an account entry for config.json."""
    return {
        "homeserver": f"http://{name}",
        "username": f"@{name}:mock",
        "access_token": "tok",
        **kwargs,
    }


@pytest.mark.parametrize("accounts", [[], [make_account("a", access_token="")]])
def test_cli_configuration_failure_exits_nonzero(tmp_path, accounts):
    """Startup failures reach the shell and systemd."""
    assert run_cli(tmp_path, accounts, "set", "Busy") == (1, [])


BAD_INTERVALS = pytest.mark.parametrize(
    "setting",
    [
        {"poll_interval": 0},
        {"poll_interval": -5},
        {"poll_interval": "5"},
        {"poll_interval": None},
        {"poll_interval": True},
        {"poll_interval": float("nan")},
        {"idle_timeout": -1},
        {"idle_timeout": "15"},
        {"idle_timeout": float("inf")},
        {"idle_timeout": 10**400},
    ],
)


@BAD_INTERVALS
def test_cli_invalid_interval_exits_nonzero(tmp_path, capsys, setting):
    """An unusable interval is reported by name at startup."""
    result = run_cli(tmp_path, [make_account("a")], "set", "Busy", config=setting)
    assert result == (1, [])
    assert next(iter(setting)) in capsys.readouterr().err


@pytest.mark.usefixtures("restore_providers")
@pytest.mark.parametrize(
    "setting, message",
    [
        ({"regex": "(plex"}, "invalid regex '(plex'"),
        ({"priority": "high"}, "priority must be a number"),
    ],
)
def test_cli_invalid_provider_exits_nonzero(tmp_path, capsys, setting, message):
    """An unusable provider setting is reported by name at startup."""
    config = {"providers": {"Plex": setting}}
    result = run_cli(tmp_path, [make_account("a")], "set", "Busy", config=config)
    assert result == (1, [])
    assert f"provider 'Plex': {message}" in capsys.readouterr().err


@pytest.mark.parametrize(
    "accounts, message",
    [
        ("secret", "accounts must be a list"),
        ({"a": make_account("a")}, "accounts must be a list"),
        (["secret"], "account 1 must be an object"),
        ([make_account("a"), 5], "account 2 must be an object"),
        ([{"homeserver": "http://a"}], "account 1: username is missing"),
        ([{"username": "@a:mock"}], "account 1: homeserver is missing"),
        ([make_account("a", homeserver="")], "account 1: homeserver is missing"),
        ([make_account("a", username=5)], "account 1: username must be text"),
        (
            [make_account("a", access_token=["secret"])],
            "account 1: access_token must be text or null",
        ),
        (
            [make_account("a", enabled="false")],
            "account 1: enabled must be true or false",
        ),
    ],
)
def test_cli_invalid_accounts_exit_nonzero(tmp_path, capsys, accounts, message):
    """Unusable accounts are reported by number, without printing a token."""
    assert run_cli(tmp_path, accounts, "set", "Busy") == (1, [])
    err = capsys.readouterr().err
    assert f": {message}\n" in err
    assert "secret" not in err


def test_cli_null_token_is_read_from_the_keyring(tmp_path, capsys):
    """A null token counts as missing, as it did before validation was added."""
    accounts = [make_account("a", access_token=None)]
    assert run_cli(tmp_path, accounts, "set", "Busy") == (1, [])
    assert "Missing access token for @a:mock" in capsys.readouterr().err


def test_cli_accepts_fractional_poll_interval_and_no_idle_timeout(tmp_path):
    """These worked before validation was added."""
    setting = {"poll_interval": 2.5, "idle_timeout": 0}
    result = run_cli(tmp_path, [make_account("a")], "set", "Busy", config=setting)
    assert result[0] == 0


def run_reload(tmp_path, *contents):
    """Run the monitor, replacing the config file before each poll."""
    config = tmp_path / "config.json"
    updater = MatrixStatusUpdater("http://a", "@a:mock", "tok", session=FakeSession())
    updater.update = AsyncMock(return_value=None)
    pending = list(contents)

    async def next_poll(*_args):
        if not pending:
            raise asyncio.CancelledError
        config.write_text(pending.pop(0), encoding="utf-8")
        mtime = 1000 - len(pending)
        os.utime(config, (mtime, mtime))

    async def run():
        await next_poll()
        with (
            patch("matrix_premid.__main__.asyncio.create_subprocess_exec") as spawn,
            patch("matrix_premid.__main__.asyncio.sleep", side_effect=next_poll),
        ):
            spawn.return_value.communicate = AsyncMock(return_value=(b"", b""))
            with pytest.raises(asyncio.CancelledError):
                await monitor_mpris([updater], 5, str(config))

    asyncio.run(run())
    return updater


@pytest.fixture(name="restore_providers")
def fixture_restore_providers():
    """Restore the default providers after a test."""
    yield
    GLOBAL_PROVIDERS.load({})


def poll_players(*players):
    """Return the activity after one poll of players with the given metadata."""
    updater = keep_alive_updater()
    updater.update = AsyncMock(return_value=None)

    async def playerctl(*args, **_kwargs):
        def render(player):
            fields = {"status": "Playing", "playerName": "chromium", **player}
            template = args[args.index("--format") + 1]
            return re.sub("{{(.*?)}}", lambda m: fields.get(m[1], ""), template)

        output = "".join(render(player) + "\n" for player in players)
        process = MagicMock()
        process.communicate = AsyncMock(return_value=(output.encode(), b""))
        return process

    with (
        patch("matrix_premid.__main__.asyncio.create_subprocess_exec", playerctl),
        patch("matrix_premid.__main__.asyncio.sleep", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        asyncio.run(monitor_mpris([updater], 5, "missing.json"))
    return updater.update.await_args.args[0]


@pytest.mark.usefixtures("restore_providers")
@pytest.mark.parametrize(
    "title", ["Private\nFilm", "\nFilm", "Film\nPlaying", "A\r\nB", "A\u2028B"]
)
def test_line_breaks_in_a_title_do_not_reveal_a_disabled_provider(title):
    """The URL that identifies the provider comes after the title."""
    GLOBAL_PROVIDERS.load({"Netflix": {"enabled": False}})
    film = {"title": title, "xesam:url": "https://www.netflix.com/watch/1"}
    song = {"title": "Two\nlines", "artist": "Band"}
    assert poll_players(film) == "Idle"
    assert poll_players(film, song) == "Listening to: Two lines - Band"
    assert poll_players(song, film) == "Listening to: Two lines - Band"


GOOD_CONFIG = {
    "poll_interval": 7,
    "idle_timeout": 21,
    "providers": {"Netflix": {"enabled": False}},
}


@pytest.mark.usefixtures("restore_providers")
@pytest.mark.parametrize(
    "broken",
    [
        json.dumps({"poll_interval": 9, "idle_timeout": "15", "providers": {}}),
        json.dumps({"poll_interval": 0, "providers": {}}),
        json.dumps({"poll_interval": 9, "providers": {"Plex": {"regex": 5}}}),
        json.dumps({"poll_interval": 9, "providers": {"Plex": {"regex": "(plex"}}}),
        json.dumps({"poll_interval": 9, "providers": {"Plex": {"priority": "high"}}}),
        json.dumps({"poll_interval": 9, "providers": {}, "accounts": [5]}),
        "{",
        "[]",
    ],
)
def test_reload_ignores_invalid_config(tmp_path, capsys, broken):
    """A broken edit keeps every previous setting and the monitor running."""
    updater = run_reload(tmp_path, json.dumps(GOOD_CONFIG), broken, broken)
    assert (updater.poll_interval, updater.idle_timeout) == (7, 21)
    assert GLOBAL_PROVIDERS.providers["Netflix"].enabled is False
    assert updater.update.await_count == 3
    assert "ERROR: Ignoring changes" in capsys.readouterr().err


@pytest.mark.usefixtures("restore_providers")
def test_reload_applies_valid_config(tmp_path, capsys):
    """A valid edit takes effect without a restart."""
    updater = run_reload(tmp_path, "{}", json.dumps(GOOD_CONFIG))
    assert (updater.poll_interval, updater.idle_timeout) == (7, 21)
    assert GLOBAL_PROVIDERS.providers["Netflix"].enabled is False
    assert capsys.readouterr().err == ""


def test_cli_missing_configuration_exits_nonzero(tmp_path):
    """A missing config file is a failure."""
    argv = ["matrix-premid", "--config", str(tmp_path / "missing.json"), "--unset"]
    with patch("sys.argv", argv), pytest.raises(SystemExit) as error:
        cli()
    assert error.value.code == 1


def test_cli_disabled_account_needs_no_token(tmp_path):
    """A disabled account without a token does not block the others."""
    accounts = [make_account("a"), make_account("b", access_token="", enabled=False)]
    del accounts[1]["access_token"]
    code, urls = run_cli(tmp_path, accounts, "set", "Busy")
    assert code == 0
    assert len(urls) == 2
    assert all(url.startswith("http://a/") for url in urls)


class HangingResponse(FakeResponse):
    """A response that never arrives."""

    async def __aenter__(self):
        await asyncio.Event().wait()


def refuse_connection(_url):
    """Fail like an unreachable homeserver."""
    raise OSError("Connection refused")


def test_daemon_resolves_relative_config_path(tmp_path, monkeypatch):
    """The path still works after the daemon changes directory."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["matrix-premid", "--config", "c.json", "daemon"])
    monkeypatch.setattr("matrix_premid.__main__.daemonize", lambda: os.chdir("/"))
    fake_main = AsyncMock()
    monkeypatch.setattr("matrix_premid.__main__.main", fake_main)
    cli()
    assert fake_main.await_args.args[0].config == str(tmp_path / "c.json")


@pytest.mark.parametrize("mode,is_private", [(0o700, True), (0o777, False)])
def test_lock_file_is_in_a_private_directory(tmp_path, monkeypatch, mode, is_private):
    """Users do not share a lock, or trust a directory that others can write to."""
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    runtime_dir.chmod(mode)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))
    path = _default_lock_file()
    assert (path == str(runtime_dir / "matrix-premid.lock")) is is_private
    assert not path.startswith("/tmp/matrix-premid")


@pytest.mark.parametrize("value", [None, "", "/nonexistent", "/tmp"])
def test_lock_file_falls_back_to_the_home_directory(tmp_path, monkeypatch, value):
    """Without a usable runtime directory, the lock goes in the user's cache."""
    monkeypatch.setattr("matrix_premid.__main__.os.getuid", lambda: 4294967294)
    monkeypatch.setenv("HOME", str(tmp_path))
    if value is None:
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    else:
        monkeypatch.setenv("XDG_RUNTIME_DIR", value)
    expected = tmp_path / ".cache" / "matrix-premid" / "matrix-premid.lock"
    assert _default_lock_file() == str(expected)


def test_acquire_lock_creates_its_directory(private_lock_file):
    """The lock names this process, and only this user can reach it."""
    with acquire_lock():
        assert private_lock_file.read_text(encoding="utf-8") == str(os.getpid())
        assert private_lock_file.parent.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(
    "error,message",
    [
        (BlockingIOError(), "Another instance is already running"),
        (PermissionError("denied"), "Cannot lock"),
    ],
)
def test_acquire_lock_reports_the_reason(monkeypatch, capsys, error, message):
    """Only a held lock means that another instance is running."""
    lockf = MagicMock(side_effect=error)
    monkeypatch.setattr("matrix_premid.__main__.fcntl.lockf", lockf)
    with pytest.raises(SystemExit) as exit_info:
        acquire_lock()
    assert exit_info.value.code == 1
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("running", [True, False])
def test_shutdown_only_signals_a_running_daemon(
    private_lock_file, monkeypatch, running
):
    """A lock file left by a crash may name an unrelated process."""
    private_lock_file.parent.mkdir()
    private_lock_file.write_text("4242", encoding="utf-8")
    kill = MagicMock()
    monkeypatch.setattr("matrix_premid.__main__.os.kill", kill)
    if running:  # The daemon holds the lock
        lockf = MagicMock(side_effect=BlockingIOError)
        monkeypatch.setattr("matrix_premid.__main__.fcntl.lockf", lockf)
    shutdown_daemon()
    assert kill.call_args_list == ([call(4242, signal.SIGTERM)] if running else [])


MANUAL_COMMANDS = pytest.mark.parametrize("args", [["set", "Busy"], ["--unset"]])


@MANUAL_COMMANDS
def test_manual_commands_do_not_need_playerctl(tmp_path, args):
    """Only monitoring uses playerctl."""
    code, urls = run_cli(tmp_path, [make_account("a")], *args, playerctl=None)
    assert code == 0
    assert urls


def test_cli_monitoring_needs_playerctl(tmp_path, capsys):
    """Monitoring without playerctl is a startup failure."""
    assert run_cli(tmp_path, [make_account("a")], playerctl=None) == (1, [])
    assert "playerctl command not found" in capsys.readouterr().err


@MANUAL_COMMANDS
@pytest.mark.parametrize(
    "put",
    [
        lambda url: FakeResponse(500, "boom"),
        lambda url: FakeResponse(500 if "/presence/" in url else 200, "boom"),
        lambda url: FakeResponse(500 if "/account_data/" in url else 200, "boom"),
        refuse_connection,
    ],
    ids=["both", "presence", "account_data", "connection"],
)
def test_cli_update_failure_exits_nonzero(tmp_path, capsys, args, put):
    """A request that fails is not reported as a success."""
    code, _ = run_cli(tmp_path, [make_account("a")], *args, put=put)
    out, err = capsys.readouterr()
    assert code == 1
    assert "Update failed for @a:mock" in err
    assert "Successfully" not in out


@MANUAL_COMMANDS
def test_cli_update_names_only_failed_accounts(tmp_path, capsys, args):
    """One failing account does not hide the result of the others."""
    accounts = [make_account("a"), make_account("b"), make_account("c", enabled=False)]
    code, urls = run_cli(
        tmp_path,
        accounts,
        *args,
        put=lambda url: FakeResponse(500 if "http://b/" in url else 200, "boom"),
    )
    assert code == 1
    assert len(urls) == 4
    assert "Update failed for @b:mock (" in capsys.readouterr().err


@MANUAL_COMMANDS
def test_cli_update_timeout_exits_nonzero(tmp_path, capsys, args):
    """A homeserver that never answers is reported as a timeout."""
    with patch("matrix_premid.__main__.MANUAL_UPDATE_TIMEOUT", 0.05):
        code, _ = run_cli(
            tmp_path, [make_account("a")], *args, put=lambda url: HangingResponse()
        )
    out, err = capsys.readouterr()
    assert code == 1
    assert "Update timed out" in err
    assert "Successfully" not in out


@MANUAL_COMMANDS
def test_cli_update_timeout_names_every_failed_account(tmp_path, capsys, args):
    """An account that times out does not hide another that fails."""
    accounts = [make_account("a"), make_account("b"), make_account("c")]

    def put(url):
        if "http://a/" in url:
            return HangingResponse()
        return FakeResponse(500 if "http://b/" in url else 200, "boom")

    with patch("matrix_premid.__main__.MANUAL_UPDATE_TIMEOUT", 0.05):
        code, _ = run_cli(tmp_path, accounts, *args, put=put)
    err = capsys.readouterr().err
    assert code == 1
    assert err.count("Update timed out") == 1
    assert "ERROR [@a:mock]: Update timed out" in err
    assert "Update failed for @a:mock, @b:mock (" in err


@MANUAL_COMMANDS
def test_cli_update_success_exits_zero(tmp_path, capsys, args):
    """Accepted requests are reported as a success."""
    code, urls = run_cli(tmp_path, [make_account("a")], *args)
    assert (code, len(urls)) == (0, 2)
    assert "Successfully" in capsys.readouterr().out
