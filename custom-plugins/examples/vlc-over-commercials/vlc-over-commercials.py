
import ctypes
import json
import os
import re
import secrets
import socket
import struct
import subprocess
import tempfile
import threading
import time
import traceback
import urllib.parse
from pathlib import Path, PureWindowsPath

import requests
import win32api
import win32con
import win32gui
import win32process
from flask import Flask, jsonify, request


# -----------------------------------------------------------------------------
# Plugin information
# -----------------------------------------------------------------------------

PLUGIN_PROTOCOL_VERSION = 1  # DO NOT TOUCH

PLUGIN_NAME = "VLC Over Commercials"
PLUGIN_ID = "vlc-over-commercials"
PLUGIN_VERSION = "1.1.2"


# -----------------------------------------------------------------------------
# VLC settings
# -----------------------------------------------------------------------------

# VLC's web interface only listens on this computer (not the local network),
# on a free port with a new random password each time VLC is opened.
VLC_HTTP_HOST = "127.0.0.1"

DEFAULT_MEDIA_URL = "https://upload.wikimedia.org/wikipedia/commons/8/88/Big_Buck_Bunny_alt.webm"
DEFAULT_VOLUME = 256
FALLBACK_VOLUME = 205
FREEZE_TIMEOUT_SECONDS = 20
AUDIO_TIMEOUT_SECONDS = 20
HEALTH_CHECK_INTERVAL_SECONDS = 1
FOCUS_RETURN_DELAY_SECONDS = 0.3
WINDOW_SIZE_TOLERANCE_PIXELS = 2
HISTORY_SAVE_INTERVAL_SECONDS = 5
HISTORY_FILE = Path(__file__).resolve().parent / "vlc_media_history.json"
SNAPSHOT_DIR = Path(tempfile.gettempdir()) / "vlc-over-commercials-snapshots"
SNAPSHOT_TIMEOUT_SECONDS = 3
SNAPSHOT_RETRY_SECONDS = 30
# VLC shows the snapshot file name on top of the video for about a second.
SNAPSHOT_OSD_SECONDS = 1.2
# If VLC doesn't open properly or the video doesn't start, VLC is closed and
# started again, up to this many tries in total.
VLC_START_ATTEMPTS = 3
VLC_START_RETRY_DELAY_SECONDS = 2
# While waiting for the video to start, keep waiting as long as VLC is still
# downloading it, so slow connections get the time they need. VLC reads in
# blocks of about 32 KB, so on a very slow connection the downloaded amount
# goes up in steps several seconds apart.
PLAYBACK_STALL_TIMEOUT_SECONDS = 20  # No new data for this long means stuck.
PLAYBACK_MAX_WAIT_SECONDS = 180  # Stop waiting even if data is still arriving.
PLAYBACK_STOPPED_TIMEOUT_SECONDS = 5  # VLC gave up opening the video.
PLAYBACK_SLOW_NOTICE_SECONDS = 15  # Let the user know a slow video is loading.


# -----------------------------------------------------------------------------
# Errors shown to the user
# -----------------------------------------------------------------------------


class PluginError(Exception):
    """An error with a simple explanation for the user and technical details.

    display is shown to the user in the browser. debug has the technical
    details, which the extension logs to the console in debug mode.
    retry_reason is set for problems starting VLC that may go away if VLC is
    started again, and briefly says what went wrong.
    """

    def __init__(self, display, debug=None, retry_reason=None):
        super().__init__(display)
        self.display = display
        self.debug = debug or display
        self.retry_reason = retry_reason


LOST_VLC_MESSAGE = (
    "Lost connection to VLC. If VLC was closed, stop and restart the "
    "extension to reopen it."
)
UNEXPECTED_ERROR_MESSAGE = (
    "Something unexpected went wrong. Try stopping and restarting the "
    "extension. If it keeps happening, turn on debug mode in the extension "
    "to see the details."
)


# -----------------------------------------------------------------------------
# Runtime state
# -----------------------------------------------------------------------------

SCRIPT_DIR = Path(__file__).resolve().parent

optimized_width_percentage = 90
optimized_height_percentage = 85
# Display size of the current video, found from a VLC snapshot. The key is the
# media URL and the shape VLC reports, so it is only refreshed when one changes.
display_dimensions_cache_key = None
display_dimensions = None
last_snapshot_time = 0

vlc_process = None
vlc_window_handle = None
vlc_http_url = None
vlc_http_auth = None
original_foreground_window = None
is_setup_complete = False
# True while VLC is being started, including any retries.
is_vlc_starting = False
saved_volume = DEFAULT_VOLUME
current_media_url = None
current_media_has_audio = False
is_commercial_state = False
expected_commercial_window_rect = None
history_saving_disabled = False
last_history_save_time = 0

health_monitor_thread = None
health_monitor_stop_event = threading.Event()
vlc_command_lock = threading.Lock()
snapshot_lock = threading.Lock()
# Prevent media URL changes and health-triggered reloads from overlapping.
# RLock lets reset_unhealthy_media() safely call switch_vlc_media(), which also
# uses this same lock.
media_reload_lock = threading.RLock()


# -----------------------------------------------------------------------------
# General helpers
# -----------------------------------------------------------------------------


def find_main_window_for_process(process_id):
    """Return the first usable visible window owned by process_id."""
    matching_window = None

    def enum_handler(hwnd, _):
        nonlocal matching_window

        if matching_window is not None:
            return

        if not win32gui.IsWindowVisible(hwnd):
            return

        _, window_process_id = win32process.GetWindowThreadProcessId(hwnd)

        if window_process_id != process_id:
            return

        title = win32gui.GetWindowText(hwnd).strip()
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)

        width = right - left
        height = bottom - top

        if title and width > 0 and height > 0:
            matching_window = hwnd

    win32gui.EnumWindows(enum_handler, None)
    return matching_window


def wait_for_process_window(process_id, timeout=15):
    """Wait for the main window belonging to process_id."""
    start_time = time.time()

    while time.time() - start_time < timeout:
        hwnd = find_main_window_for_process(process_id)
        if hwnd and win32gui.IsWindow(hwnd):
            return hwnd

        time.sleep(0.1)

    return None


def find_vlc_exe(custom_path=None):
    """Use a custom VLC path first, then normal install folders."""
    if custom_path:
        custom_path = os.path.expandvars(os.path.expanduser(str(custom_path).strip()))
        if os.path.isdir(custom_path):
            custom_path = os.path.join(custom_path, "vlc.exe")
        if os.path.isfile(custom_path):
            return custom_path
        raise PluginError(
            'Could not find VLC at the location in the "Special VLC Application '
            'Path" setting. Check the location, or leave that setting blank to '
            "look in the usual place.",
            f"No vlc.exe found at the custom path: {custom_path}",
        )

    possible_paths = [
        r"C:\Program Files\VideoLAN\VLC\vlc.exe",
        r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe",
    ]

    for path in possible_paths:
        if os.path.exists(path):
            return path

    return None


def load_media_history():
    """Load previously played media from disk."""
    if not HISTORY_FILE.exists():
        return {}
    try:
        with HISTORY_FILE.open("r", encoding="utf-8") as file:
            data = json.load(file)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as error:
        print(f"Could not read media history: {error}")
        return {}


def save_media_history(history):
    if history_saving_disabled:
        return
    try:
        with HISTORY_FILE.open("w", encoding="utf-8") as file:
            json.dump(history, file, indent=4, ensure_ascii=False)
    except OSError as error:
        print(f"Could not save media history: {error}")


def clear_media_history():
    try:
        if HISTORY_FILE.exists():
            HISTORY_FILE.unlink()
        print("VLC media history cleared.")
    except OSError as error:
        print(f"Could not clear media history: {error}")


def get_media_title(status, media_url):
    """Get the best name for the Previously Played Media dropdown."""
    categories = status.get("information", {}).get("category", {})
    meta = categories.get("meta", {})
    if isinstance(meta, dict):
        title = meta.get("title")

        filename = None
        if not is_live_media(status):
            filename = (
                meta.get("filename")
                or meta.get("file_name")
                or meta.get("Filename")
            )

        # For non-live media, show both when VLC provides both pieces of
        # information, for example: "Movie Name - MovieFilename.mp4".
        if title and filename:
            return f"{title} - {filename}"

        if title:
            return str(title)

        if filename:
            return str(filename)

    # Last choice: show the full URL so the dropdown always has a useful label.
    return str(media_url)


def remember_media(media_url, status=None):
    if history_saving_disabled or not media_url:
        return
    if status is None:
        try:
            status = get_vlc_status()
        except requests.RequestException:
            status = {}
    history = load_media_history()
    item = history.get(media_url, {})
    item["url"] = media_url
    item["title"] = get_media_title(status, media_url)
    item["lastPlayed"] = time.time()
    live = is_live_media(status) if status else item.get("isLive", True)
    item["isLive"] = live
    item["resumeTime"] = 0 if live else max(0, int(status.get("time", item.get("resumeTime", 0)) or 0))
    history[media_url] = item
    save_media_history(history)


def get_saved_resume_time(media_url):
    if history_saving_disabled:
        return 0
    item = load_media_history().get(media_url, {})
    if item.get("isLive", True):
        return 0
    return max(0, int(item.get("resumeTime", 0) or 0))


def save_current_media_progress():
    if history_saving_disabled or not current_media_url:
        return
    try:
        remember_media(current_media_url, get_vlc_status())
    except requests.RequestException:
        pass


def get_history_dropdown_options():
    options = [{"label": "None", "value": ""}]
    items = sorted(load_media_history().values(), key=lambda item: item.get("lastPlayed", 0), reverse=True)
    for item in items:
        url = item.get("url")
        if url:
            options.append({"label": item.get("title") or url, "value": url})
    return options


def get_vlc_status(command=None, params=None, timeout=3):
    """Send a request to VLC and return its JSON response."""
    request_params = dict(params or {})

    if command:
        request_params["command"] = command

    if not vlc_http_url:
        raise requests.ConnectionError("VLC has not been opened by this plugin.")

    with vlc_command_lock:
        response = requests.get(
            vlc_http_url,
            params=request_params,
            auth=vlc_http_auth,
            timeout=timeout,
        )
        response.raise_for_status()
        return response.json()


def send_vlc_command(command, params=None, timeout=3):
    """Send a command to VLC."""
    get_vlc_status(command=command, params=params, timeout=timeout)


def set_vlc_volume(volume):
    """Set VLC's volume."""
    send_vlc_command("volume", {"val": int(volume)})


def get_vlc_window():
    """Return the main window owned by the VLC process this script opened."""
    global vlc_window_handle

    if vlc_window_handle and win32gui.IsWindow(vlc_window_handle):
        return vlc_window_handle

    if vlc_process and vlc_process.poll() is None:
        vlc_window_handle = find_main_window_for_process(vlc_process.pid)
        return vlc_window_handle

    return None


def safely_minimize_window(hwnd):
    if hwnd and win32gui.IsWindow(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)


# -----------------------------------------------------------------------------
# VLC startup and media information
# -----------------------------------------------------------------------------


def normalize_media_url(media_url):
    """Turn a local file path or file:/// URL into a URL VLC can open.

    VLC can't open file:/// URLs containing spaces, "#", or "%" unless they
    are written in URL form (like %20 for a space), and it can't open plain
    Windows paths sent to it this way. Web URLs are returned unchanged.
    """
    # File Explorer's "Copy as path" puts quotes around the path.
    media_url = media_url.strip().strip('"').strip()

    # A plain Windows path, like C:\Videos\My Movie.mp4 or \\server\share\movie.mp4
    if re.match(r"^[A-Za-z]:[\\/]", media_url) or media_url.startswith("\\\\"):
        return PureWindowsPath(media_url).as_uri()

    if media_url.lower().startswith("file:"):
        path = media_url[len("file:"):].replace("\\", "/")
        # Encode a "%" that isn't already part of an encoded character (like
        # %20), then encode spaces, "#", and other characters VLC can't take.
        path = re.sub(r"%(?![0-9A-Fa-f]{2})", "%25", path)
        path = urllib.parse.quote(path, safe="/:@!$&'()*+,;=~%")
        return "file:" + path

    return media_url


def get_media_url_from_preferences(preferences, use_default=False):
    """Use typed URL first, otherwise the previously-played dropdown."""
    plugin_preferences = preferences.get("custom_overlay_plugin_preferences", {})
    media_url = normalize_media_url(str(plugin_preferences.get("url", "") or ""))
    previous_media_url = normalize_media_url(
        str(plugin_preferences.get("previousMediaUrl", "") or "")
    )
    if media_url:
        return media_url
    if previous_media_url:
        return previous_media_url
    return DEFAULT_MEDIA_URL if use_default else None


def status_has_video(status):
    """Return True when VLC reports at least one video stream."""
    categories = status.get("information", {}).get("category", {})

    for stream_info in categories.values():
        if not isinstance(stream_info, dict):
            continue

        if str(stream_info.get("Type", "")).lower() == "video":
            return True

    return False


def status_has_audio(status):
    """Return True when VLC reports at least one audio stream."""
    categories = status.get("information", {}).get("category", {})

    for stream_info in categories.values():
        if not isinstance(stream_info, dict):
            continue

        if str(stream_info.get("Type", "")).lower() == "audio":
            return True

    return False


def update_current_media_audio_status(timeout=5):
    """Check whether the newly loaded media actually contains an audio stream."""
    global current_media_has_audio

    start_time = time.time()
    latest_status = {}

    while time.time() - start_time < timeout:
        try:
            latest_status = get_vlc_status()
        except requests.RequestException:
            time.sleep(0.25)
            continue

        if status_has_audio(latest_status):
            current_media_has_audio = True
            print("Current media contains an audio stream.")
            return True

        # Once VLC is playing video, give its stream metadata a little time to
        # populate before deciding that this source is intentionally video-only.
        time.sleep(0.25)

    current_media_has_audio = status_has_audio(latest_status)

    if current_media_has_audio:
        print("Current media contains an audio stream.")
    else:
        print("Current media does not report an audio stream. Audio monitoring disabled.")

    return current_media_has_audio


def switch_vlc_media(media_url, preserve_state=True, resume_time=None):
    """Replace VLC media while retaining reload locking and VOD resume."""
    global current_media_url

    if not media_url:
        return False

    # Keep the entire stop/load/wait sequence together so another request or
    # health check cannot start a second reload before this one finishes.
    with media_reload_lock:
        old_status = {}
        if preserve_state:
            try:
                old_status = get_vlc_status()
            except requests.RequestException:
                pass

        old_state = old_status.get("state")
        old_volume = old_status.get("volume")

        if current_media_url:
            save_current_media_progress()
        if resume_time is None:
            if media_url == current_media_url and old_status and not is_live_media(old_status):
                resume_time = int(old_status.get("time", 0) or 0)
            else:
                resume_time = get_saved_resume_time(media_url)

        print(f"Switching VLC media to: {media_url}")
        send_vlc_command("pl_stop")
        send_vlc_command("in_play", {"input": media_url})

        current_media_url = media_url

        if not wait_for_vlc_playing(timeout=30):
            print(f"VLC did not start playing: {media_url}")
            return False

        prepare_display_dimensions()
        update_current_media_audio_status()

        try:
            new_status = get_vlc_status()
            if not is_live_media(new_status) and resume_time and resume_time > 0:
                print(f"Resuming media at {resume_time} seconds.")
                send_vlc_command("seek", {"val": int(resume_time)})
                time.sleep(0.25)
                new_status = get_vlc_status()
            remember_media(media_url, new_status)
        except requests.RequestException:
            pass

        if old_volume is not None:
            set_vlc_volume(int(old_volume))

        if preserve_state and old_state == "paused":
            send_vlc_command("pl_forcepause")

        return True


def update_media_url_if_changed(preferences):
    """Switch media when a later request contains a different URL."""
    media_url = get_media_url_from_preferences(preferences)

    if not media_url:
        return False

    if not is_setup_complete or not current_media_url:
        return False

    if media_url == current_media_url:
        return False

    if not switch_vlc_media(media_url, preserve_state=True):
        raise PluginError(
            'VLC could not play the new video. Check the "Video URL" in the plugin '
            "settings. It may be mistyped, offline, or in a format VLC can't play.",
            f"VLC did not start displaying video within 30 seconds. Media URL: {media_url}",
        )

    return True


def reset_unhealthy_media(reason):
    """Restart the current media after a video or audio playback failure."""
    # Hold the reload lock for the whole health recovery. This prevents a URL
    # change or another recovery from being started at the same time.
    with media_reload_lock:
        if not current_media_url:
            return

        try:
            status = get_vlc_status()
            volume = int(status.get("volume", saved_volume))
            media_url = current_media_url

            print(f"{reason} Restarting the media.")
            switch_vlc_media(media_url, preserve_state=False)
            set_vlc_volume(volume)
        except requests.RequestException as error:
            print(f"Could not reset VLC media: {error}")


def window_rect_changed(current_rect, expected_rect):
    """Return True when a window moved or resized beyond the small tolerance."""
    if not current_rect or not expected_rect:
        return False

    return any(
        abs(current - expected) > WINDOW_SIZE_TOLERANCE_PIXELS
        for current, expected in zip(current_rect, expected_rect)
    )


def restore_expected_commercial_window(hwnd):
    """Put VLC back at the commercial overlay position and size."""
    if not hwnd or not expected_commercial_window_rect:
        return

    left, top, right, bottom = expected_commercial_window_rect
    width = right - left
    height = bottom - top

    win32gui.SetWindowPos(
        hwnd,
        win32con.HWND_TOPMOST,
        left,
        top,
        width,
        height,
        win32con.SWP_NOACTIVATE,
    )


def monitor_vlc_health():
    """Monitor VLC health and periodically save non-live playback position."""
    global last_history_save_time
    last_displayed_count = None
    last_frame_time = time.monotonic()

    last_audio_count = None
    last_audio_time = time.monotonic()

    while not health_monitor_stop_event.wait(HEALTH_CHECK_INTERVAL_SECONDS):
        if not is_setup_complete or not current_media_url:
            last_displayed_count = None
            last_audio_count = None
            last_frame_time = time.monotonic()
            last_audio_time = time.monotonic()
            continue

        try:
            status = get_vlc_status()
        except requests.RequestException:
            continue

        if status.get("state") != "playing":
            last_displayed_count = None
            last_audio_count = None
            last_frame_time = time.monotonic()
            last_audio_time = time.monotonic()
            continue

        # VLC can sometimes resize its own window after a stream reload. While
        # commercials are playing, keep it at the exact overlay rectangle that
        # the plugin most recently requested.
        if is_commercial_state and expected_commercial_window_rect:
            hwnd = get_vlc_window()

            if hwnd:
                try:
                    current_rect = win32gui.GetWindowRect(hwnd)
                    if window_rect_changed(
                        current_rect,
                        expected_commercial_window_rect,
                    ):
                        print("VLC window changed size or position. Restoring overlay.")
                        restore_expected_commercial_window(hwnd)
                except win32gui.error:
                    pass

        if (not history_saving_disabled and not is_live_media(status)
                and time.monotonic() - last_history_save_time >= HISTORY_SAVE_INTERVAL_SECONDS):
            remember_media(current_media_url, status)
            last_history_save_time = time.monotonic()

        # Re-measure the video if its shape changed or an earlier measurement
        # failed. Only done while the overlay is not showing, since VLC briefly
        # shows the snapshot's file name.
        if (
            not is_commercial_state
            and time.time() - last_snapshot_time >= SNAPSHOT_RETRY_SECONDS
        ):
            get_vlc_video_dimensions(allow_snapshot=True, status=status)

        stats = status.get("stats", {})

        # Video freeze detection
        if status_has_video(status):
            displayed_count = int(stats.get("displayedpictures", 0) or 0)

            if (
                last_displayed_count is None
                or displayed_count > last_displayed_count
            ):
                last_displayed_count = displayed_count
                last_frame_time = time.monotonic()
            elif time.monotonic() - last_frame_time >= FREEZE_TIMEOUT_SECONDS:
                reset_unhealthy_media(
                    f"No new VLC video frames for {FREEZE_TIMEOUT_SECONDS} seconds."
                )
                last_displayed_count = None
                last_audio_count = None
                last_frame_time = time.monotonic()
                last_audio_time = time.monotonic()
                continue
        else:
            last_displayed_count = None
            last_frame_time = time.monotonic()

        # Audio failure detection. Only monitor audio when this media source was
        # confirmed to contain an audio stream when it began playing.
        if current_media_has_audio:
            played_audio_buffers = int(stats.get("playedabuffers", 0) or 0)
            decoded_audio = int(stats.get("decodedaudio", 0) or 0)
            audio_count = max(played_audio_buffers, decoded_audio)

            if last_audio_count is None or audio_count > last_audio_count:
                last_audio_count = audio_count
                last_audio_time = time.monotonic()
            elif time.monotonic() - last_audio_time >= AUDIO_TIMEOUT_SECONDS:
                reset_unhealthy_media(
                    f"No new VLC audio data for {AUDIO_TIMEOUT_SECONDS} seconds."
                )
                last_displayed_count = None
                last_audio_count = None
                last_frame_time = time.monotonic()
                last_audio_time = time.monotonic()
        else:
            last_audio_count = None
            last_audio_time = time.monotonic()


def start_health_monitor():
    """Start the VLC health-monitor thread once."""
    global health_monitor_thread

    if health_monitor_thread and health_monitor_thread.is_alive():
        return

    health_monitor_stop_event.clear()
    health_monitor_thread = threading.Thread(
        target=monitor_vlc_health,
        name="vlc-health-monitor",
        daemon=True,
    )
    health_monitor_thread.start()


def stop_health_monitor():
    """Tell the VLC health-monitor thread to stop."""
    health_monitor_stop_event.set()


def find_free_port():
    """Return a port on this computer that nothing is currently using."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as test_socket:
        test_socket.bind((VLC_HTTP_HOST, 0))
        return test_socket.getsockname()[1]


def get_english_environment():
    """Return environment variables that make VLC use English.

    The labels in VLC's status (like "Video_resolution") are translated into
    VLC's language, and this plugin reads them to find the video's size.
    Note: VLC's own --language option did not change them in testing, but
    the LANG environment variable did.
    """
    environment = dict(os.environ)
    environment["LANG"] = "en"
    environment["LANGUAGE"] = "en"
    return environment


def close_vlc_after_failed_start():
    """Close VLC when it couldn't be set up, so trying again starts fresh."""
    global vlc_process
    global vlc_window_handle
    global vlc_http_url
    global vlc_http_auth

    if vlc_process and vlc_process.poll() is None:
        vlc_process.terminate()

    vlc_process = None
    vlc_window_handle = None
    vlc_http_url = None
    vlc_http_auth = None


def open_vlc_with_media(media_url, custom_vlc_path=None):
    """Start VLC and remember the main window owned by that process."""
    global vlc_process
    global vlc_window_handle
    global vlc_http_url
    global vlc_http_auth
    global current_media_url

    vlc_path = find_vlc_exe(custom_vlc_path)
    if not vlc_path:
        raise PluginError(
            "Could not find VLC on this PC. Install VLC from videolan.org, or "
            'enter where it is installed in the "Special VLC Application Path" '
            "setting.",
            "vlc.exe was not found in Program Files or Program Files (x86).",
        )

    clear_snapshots()

    http_port = find_free_port()
    http_password = secrets.token_urlsafe(16)
    vlc_http_url = f"http://{VLC_HTTP_HOST}:{http_port}/requests/status.json"
    vlc_http_auth = ("", http_password)

    try:
        vlc_process = subprocess.Popen(
            [
                vlc_path,
                "--qt-start-minimized",
                "--qt-minimal-view",
                "--extraintf",
                "http",
                "--http-host",
                VLC_HTTP_HOST,
                "--http-port",
                str(http_port),
                "--http-password",
                http_password,
                "--qt-continue=2",
                "--qt-notification=0",
                "--no-video-title-show",
                "--no-qt-privacy-ask",
                "--no-qt-error-dialogs",
                "--no-qt-updates-notif",
                "--no-one-instance",
                "--no-one-instance-when-started-from-file",
                "--loop",
                # Snapshots are only used to measure the video's real shape.
                "--snapshot-path",
                str(SNAPSHOT_DIR),
                "--snapshot-format",
                "png",
                "--no-snapshot-preview",
            ],
            env=get_english_environment(),
        )
    except OSError as error:
        raise PluginError(
            "VLC could not be opened. Try reinstalling VLC from videolan.org.",
            f"Starting {vlc_path} failed: {error}",
        )

    print(f"Started VLC process with PID {vlc_process.pid}.")
    current_media_url = media_url

    # VLC's HTTP server may need a moment to start.
    start_time = time.time()
    while time.time() - start_time < 10:
        try:
            send_vlc_command("in_play", {"input": media_url})
            break
        except requests.RequestException:
            time.sleep(0.25)
    else:
        close_vlc_after_failed_start()
        raise PluginError(
            "VLC opened but did not respond to the plugin. Close any open VLC "
            "windows and try again.",
            "VLC's web interface did not respond within 10 seconds.",
            retry_reason="VLC didn't respond",
        )

    vlc_window_handle = wait_for_process_window(vlc_process.pid)
    if not vlc_window_handle:
        pid = vlc_process.pid
        close_vlc_after_failed_start()
        raise PluginError(
            "VLC opened but its window could not be found. Close any open VLC "
            "windows and try again.",
            f"No visible window was found for VLC process {pid} within 15 seconds.",
            retry_reason="VLC's window couldn't be found",
        )

    title = win32gui.GetWindowText(vlc_window_handle)
    print(
        f"Using VLC window hwnd={vlc_window_handle}, title={title!r}."
    )
    saved_resume_time = get_saved_resume_time(media_url)
    try:
        status = get_vlc_status()
        if not is_live_media(status) and saved_resume_time > 0:
            print(f"Resuming media at {saved_resume_time} seconds.")
            send_vlc_command("seek", {"val": saved_resume_time})
            time.sleep(0.25)
            status = get_vlc_status()
        remember_media(media_url, status)
    except requests.RequestException:
        pass


def get_vlc_stored_video_dimensions(status=None):
    """Return the current video's stored width and height from VLC's status.

    This is the size of the pixels in the file, which is not always the shape
    VLC displays. Videos with non-square pixels, like DVDs and many TV
    recordings, display wider than this.
    """
    if status is None:
        status = get_vlc_status()
    categories = status.get("information", {}).get("category", {})

    for stream_info in categories.values():
        if not isinstance(stream_info, dict):
            continue

        stream_type = str(stream_info.get("Type", "")).lower()
        if stream_type != "video":
            continue

        resolution = (
            stream_info.get("Video_resolution")
            or stream_info.get("Buffer_dimensions")
            or stream_info.get("Resolution")
        )

        if resolution:
            match = re.search(r"(\d+)\s*x\s*(\d+)", str(resolution))
            if match:
                return int(match.group(1)), int(match.group(2))

        width = stream_info.get("Width") or stream_info.get("width")
        height = stream_info.get("Height") or stream_info.get("height")

        if width and height:
            return int(width), int(height)

    return None


def read_png_dimensions(path):
    """Return a PNG file's width and height from its header."""
    try:
        with open(path, "rb") as file:
            header = file.read(24)
    except OSError:
        return None

    if (
        len(header) < 24
        or header[:8] != b"\x89PNG\r\n\x1a\n"
        or header[12:16] != b"IHDR"
    ):
        return None

    width, height = struct.unpack(">II", header[16:24])
    if width <= 0 or height <= 0:
        return None

    return width, height


def clear_snapshots():
    """Delete snapshots left over from measuring videos."""
    if not SNAPSHOT_DIR.exists():
        return

    for snapshot in SNAPSHOT_DIR.glob("*.png"):
        try:
            snapshot.unlink()
        except OSError:
            pass


def get_vlc_snapshot_dimensions():
    """Take a VLC snapshot and return the size it was saved at.

    VLC saves snapshots at the size it actually displays the video, so this
    gives the real shape of the picture even for videos with non-square pixels.
    """
    global last_snapshot_time

    with snapshot_lock:
        try:
            SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
            existing_snapshots = set(SNAPSHOT_DIR.glob("*.png"))
            last_snapshot_time = time.time()
            send_vlc_command("snapshot")
        except (OSError, requests.RequestException) as error:
            print(f"Could not take VLC snapshot: {error}")
            return None

        start_time = time.time()
        while time.time() - start_time < SNAPSHOT_TIMEOUT_SECONDS:
            for snapshot in set(SNAPSHOT_DIR.glob("*.png")) - existing_snapshots:
                dimensions = read_png_dimensions(snapshot)
                if dimensions:
                    clear_snapshots()
                    return dimensions

            time.sleep(0.1)

        return None


def get_vlc_video_dimensions(allow_snapshot=False, status=None):
    """Return the width and height the current video is displayed at.

    Snapshots are only taken when allow_snapshot is True, because VLC briefly
    shows the snapshot's file name on the video. Without a measured snapshot,
    the stored resolution is used.
    """
    global display_dimensions_cache_key
    global display_dimensions

    stored_dimensions = get_vlc_stored_video_dimensions(status)
    if not stored_dimensions:
        return None

    stored_width, stored_height = stored_dimensions
    cache_key = (current_media_url, round(stored_width / stored_height, 3))

    if cache_key == display_dimensions_cache_key and display_dimensions:
        return display_dimensions

    if not allow_snapshot:
        return stored_dimensions

    snapshot_dimensions = get_vlc_snapshot_dimensions()
    if not snapshot_dimensions:
        # Not cached, so the snapshot is tried again next time.
        print("Could not measure the video with a VLC snapshot. Using its stored resolution.")
        return stored_dimensions

    if snapshot_dimensions != stored_dimensions:
        print(
            f"Video is stored at {stored_width}x{stored_height} but displays at "
            f"{snapshot_dimensions[0]}x{snapshot_dimensions[1]}."
        )

    display_dimensions_cache_key = cache_key
    display_dimensions = snapshot_dimensions
    return display_dimensions


def prepare_display_dimensions():
    """Measure the video's display size while VLC is not being watched.

    Called right after new media starts playing, before VLC is shown, so the
    snapshot's file name is gone by the time the overlay appears.
    """
    try:
        get_vlc_video_dimensions(allow_snapshot=True)
    except requests.RequestException:
        return

    # Only wait when a snapshot was just taken (not when the size was cached).
    remaining_osd_time = SNAPSHOT_OSD_SECONDS - (time.time() - last_snapshot_time)
    if remaining_osd_time > 0:
        time.sleep(remaining_osd_time)


def wait_for_vlc_playing(timeout=60):
    """Wait until VLC is playing and has displayed at least one new frame."""
    start_time = time.time()
    last_displayed_count = None

    while time.time() - start_time < timeout:
        try:
            status = get_vlc_status()
        except requests.RequestException:
            time.sleep(0.2)
            continue

        if status.get("state") != "playing":
            time.sleep(0.2)
            continue

        displayed_count = status.get("stats", {}).get("displayedpictures", 0)

        if (
            last_displayed_count is not None
            and displayed_count > last_displayed_count
        ):
            return True

        last_displayed_count = displayed_count
        time.sleep(0.2)

    return False


def wait_for_setup_complete(timeout=30):
    """Wait until the init request has finished setting up VLC.

    Keeps waiting past the timeout while VLC is still being started, since
    retries can take longer than the timeout.
    """
    if is_setup_complete:
        return True

    start_time = time.time()

    while time.time() - start_time < timeout or is_vlc_starting:
        if is_setup_complete:
            return True
        time.sleep(0.5)

    return False


def is_live_media(status):
    """Treat media without a known duration as a live stream."""
    length = status.get("length", 0)
    return not length or length <= 0


# -----------------------------------------------------------------------------
# Window sizing and styling
# -----------------------------------------------------------------------------


def make_process_dpi_aware():
    """Work in real screen pixels instead of Windows' scaled ones.

    With display scaling (like 125% or 150%), Windows otherwise hands this
    program scaled sizes and positions, so windows end up the wrong size or
    in the wrong place, especially on a second monitor with different
    scaling. Note: this applies to the whole program and can only be set
    once. In the Party Pack the first plugin to call it sets it for all of
    them, and later calls are simply refused.
    """
    try:
        # Per-monitor DPI awareness (version 2), Windows 10 1703 and newer.
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except (AttributeError, OSError):
        pass

    try:
        # Per-monitor DPI awareness on older Windows versions.
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        pass


make_process_dpi_aware()


def get_browser_monitor_area():
    """Return (left, top, width, height) of the monitor the browser is on.

    Uses the main monitor if the browser window isn't known.
    """
    try:
        if original_foreground_window and win32gui.IsWindow(original_foreground_window):
            monitor = win32api.MonitorFromWindow(
                original_foreground_window,
                win32con.MONITOR_DEFAULTTONEAREST,
            )
        else:
            monitor = win32api.MonitorFromPoint(
                (0, 0),
                win32con.MONITOR_DEFAULTTOPRIMARY,
            )

        left, top, right, bottom = win32api.GetMonitorInfo(monitor)["Monitor"]
        return left, top, right - left, bottom - top

    except win32api.error:
        return 0, 0, win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1)


def calculate_largest_aspect_fit(max_width_percent=90, max_height_percent=75):
    """Fit the video inside a percentage-based box without stretching it."""
    _, _, screen_width, screen_height = get_browser_monitor_area()

    max_width_pixels = int(screen_width * max_width_percent / 100)
    max_height_pixels = int(screen_height * max_height_percent / 100)

    dimensions = get_vlc_video_dimensions()
    if not dimensions:
        return max_width_percent, max_height_percent

    video_width, video_height = dimensions
    video_aspect_ratio = video_width / video_height
    max_box_aspect_ratio = max_width_pixels / max_height_pixels

    if video_aspect_ratio > max_box_aspect_ratio:
        final_width_pixels = max_width_pixels
        final_height_pixels = int(final_width_pixels / video_aspect_ratio)
    else:
        final_height_pixels = max_height_pixels
        final_width_pixels = int(final_height_pixels * video_aspect_ratio)

    final_width_percent = final_width_pixels / screen_width * 100
    final_height_percent = final_height_pixels / screen_height * 100

    return final_width_percent, final_height_percent


def position_and_resize_window(
    hwnd,
    width_percent=90,
    height_percent=75,
    vertical="middle",
    horizontal="middle",
):
    """Show, position, resize, and keep a window above fullscreen apps."""
    if not hwnd or not win32gui.IsWindow(hwnd):
        return

    # Positioned on the browser's monitor, which may not be the main one.
    screen_left, screen_top, screen_width, screen_height = get_browser_monitor_area()

    target_width = int(screen_width * width_percent / 100)
    target_height = int(screen_height * height_percent / 100)

    if horizontal == "left":
        x = screen_left
    elif horizontal == "right":
        x = screen_left + screen_width - target_width
    else:
        x = screen_left + (screen_width - target_width) // 2

    if vertical == "top":
        y = screen_top
    elif vertical == "bottom":
        y = screen_top + screen_height - target_height
    else:
        y = screen_top + (screen_height - target_height) // 2

    print(
        f"Positioning VLC: {target_width}x{target_height} at ({x}, {y})"
    )

    win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
    win32gui.SetWindowPos(
        hwnd,
        win32con.HWND_TOPMOST,
        x,
        y,
        target_width,
        target_height,
        win32con.SWP_NOACTIVATE,
    )


def remove_topmost(hwnd, width_percent=90, height_percent=75):
    """Remove a window's topmost state and leave it centered."""
    if not hwnd or not win32gui.IsWindow(hwnd):
        return

    screen_left, screen_top, screen_width, screen_height = get_browser_monitor_area()

    target_width = int(screen_width * width_percent / 100)
    target_height = int(screen_height * height_percent / 100)

    x = screen_left + (screen_width - target_width) // 2
    y = screen_top + (screen_height - target_height) // 2

    win32gui.SetWindowPos(
        hwnd,
        win32con.HWND_NOTOPMOST,
        x,
        y,
        target_width,
        target_height,
        win32con.SWP_NOACTIVATE,
    )


def make_borderless(hwnd):
    """Remove the title bar and resize borders from a window."""
    if not hwnd or not win32gui.IsWindow(hwnd):
        return

    style = win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE)
    style &= ~(
        win32con.WS_CAPTION
        | win32con.WS_THICKFRAME
        | win32con.WS_MINIMIZEBOX
        | win32con.WS_MAXIMIZEBOX
        | win32con.WS_SYSMENU
    )

    win32gui.SetWindowLong(hwnd, win32con.GWL_STYLE, style)
    win32gui.SetWindowPos(
        hwnd,
        None,
        0,
        0,
        0,
        0,
        win32con.SWP_NOMOVE
        | win32con.SWP_NOSIZE
        | win32con.SWP_NOZORDER
        | win32con.SWP_FRAMECHANGED,
    )


def restore_borders(hwnd):
    """Restore the normal title bar and resize borders."""
    if not hwnd or not win32gui.IsWindow(hwnd):
        return

    style = win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE)
    style |= (
        win32con.WS_CAPTION
        | win32con.WS_THICKFRAME
        | win32con.WS_MINIMIZEBOX
        | win32con.WS_MAXIMIZEBOX
        | win32con.WS_SYSMENU
    )

    win32gui.SetWindowLong(hwnd, win32con.GWL_STYLE, style)
    win32gui.SetWindowPos(
        hwnd,
        None,
        0,
        0,
        0,
        0,
        win32con.SWP_FRAMECHANGED
        | win32con.SWP_NOMOVE
        | win32con.SWP_NOSIZE
        | win32con.SWP_NOZORDER,
    )


def close_window_by_hwnd(hwnd):
    """Ask a window to close, like clicking its X button."""
    if hwnd and win32gui.IsWindow(hwnd):
        win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)


def activate_window(hwnd):
    """Make a window the active window.

    Windows only lets the app currently in use change the active window, so
    this briefly shares input with that app (AttachThreadInput) to be allowed.
    """
    foreground_window = win32gui.GetForegroundWindow()
    current_thread = win32api.GetCurrentThreadId()
    foreground_thread = (
        win32process.GetWindowThreadProcessId(foreground_window)[0]
        if foreground_window
        else 0
    )

    is_attached = False
    try:
        if foreground_thread and foreground_thread != current_thread:
            win32process.AttachThreadInput(current_thread, foreground_thread, True)
            is_attached = True

        win32gui.BringWindowToTop(hwnd)
        win32gui.SetForegroundWindow(hwnd)
    except win32gui.error as error:
        print(f"Could not activate window: {error}")
    finally:
        if is_attached:
            win32process.AttachThreadInput(current_thread, foreground_thread, False)


def is_vlc_window(hwnd):
    """Return True when a window belongs to the VLC process this plugin opened."""
    if not hwnd or not vlc_process:
        return False

    try:
        _, process_id = win32process.GetWindowThreadProcessId(hwnd)
    except win32gui.error:
        return False

    return process_id == vlc_process.pid


def return_focus_to_browser(delay_seconds=FOCUS_RETURN_DELAY_SECONDS):
    """Give keyboard focus back to the browser if VLC took it.

    Windows only hides the taskbar while the fullscreen browser is the active
    window, so VLC taking focus is what makes the taskbar show over the
    stream. Focus is only taken back from VLC, so a window the user switched
    to on purpose is left alone.

    Returns True when the browser is the active window afterwards.
    """
    browser_window = original_foreground_window
    if not browser_window or not win32gui.IsWindow(browser_window):
        return False

    # VLC can take focus a moment after it is shown.
    time.sleep(delay_seconds)

    foreground_window = win32gui.GetForegroundWindow()
    if foreground_window == browser_window:
        return True

    if foreground_window and not is_vlc_window(foreground_window):
        return False

    print("VLC took focus from the browser. Giving it back.")
    activate_window(browser_window)
    return win32gui.GetForegroundWindow() == browser_window


# -----------------------------------------------------------------------------
# Plugin request handlers
# -----------------------------------------------------------------------------


def read_preferences(data):
    """Read and convert the preferences used by all request types."""
    preferences = data.get("data", {}).get("preferences", {})

    return {
        "overlay_width": float(preferences.get("videoOverlayWidth", 90)),
        "overlay_height": float(preferences.get("videoOverlayHeight", 75)),
        "overlay_horizontal": preferences.get(
            "overlayVideoLocationHorizontal", "middle"
        ),
        "overlay_vertical": preferences.get(
            "overlayVideoLocationVertical", "middle"
        ),
        "is_pip_mode": bool(preferences.get("isPiPMode", False)),
        "pip_width": float(preferences.get("pipWidth", 30)),
        "pip_height": float(preferences.get("pipHeight", 30)),
        "pip_horizontal": preferences.get("pipLocationHorizontal", "right"),
        "pip_vertical": preferences.get("pipLocationVertical", "bottom"),
        "custom_overlay_plugin_preferences": preferences.get("pluginPreferencesById", {}).get(PLUGIN_ID, {}).get("preferences", {})
    }


def show_commercial_overlay(hwnd, preferences):
    global optimized_width_percentage
    global optimized_height_percentage
    global expected_commercial_window_rect

    # Recalculated every commercial so a size measured after the last one (or a
    # stream that changed shape) is always used. The video's display size is
    # cached, so this is cheap.
    (
        optimized_width_percentage,
        optimized_height_percentage,
    ) = calculate_largest_aspect_fit(
        max_width_percent=preferences["overlay_width"],
        max_height_percent=preferences["overlay_height"],
    )

    position_and_resize_window(
        hwnd,
        width_percent=optimized_width_percentage,
        height_percent=optimized_height_percentage,
        vertical=preferences["overlay_vertical"],
        horizontal=preferences["overlay_horizontal"],
    )

    if hwnd and win32gui.IsWindow(hwnd):
        expected_commercial_window_rect = win32gui.GetWindowRect(hwnd)

    time.sleep(0.1)
    send_vlc_command("pl_forceresume")

    #status = get_vlc_status()
    #if is_live_media(status):
    set_vlc_volume(saved_volume)

    return_focus_to_browser()


def hide_commercial_overlay(hwnd, preferences):
    global saved_volume

    status = get_vlc_status()
    current_volume = int(status.get("volume", FALLBACK_VOLUME))
    saved_volume = current_volume or FALLBACK_VOLUME

    if not is_live_media(status):
        send_vlc_command("pl_forcepause")
        safely_minimize_window(hwnd)
        return_focus_to_browser()
        return

    set_vlc_volume(0)

    if preferences["is_pip_mode"]:
        pip_width, pip_height = calculate_largest_aspect_fit(
            max_width_percent=preferences["pip_width"],
            max_height_percent=preferences["pip_height"],
        )
        position_and_resize_window(
            hwnd,
            width_percent=pip_width,
            height_percent=pip_height,
            vertical=preferences["pip_vertical"],
            horizontal=preferences["pip_horizontal"],
        )
    else:
        safely_minimize_window(hwnd)

    return_focus_to_browser()


def resume_fullscreen(hwnd, preferences):
    make_borderless(hwnd)

    status = get_vlc_status()

    if is_live_media(status):
        set_vlc_volume(0)

        if preferences["is_pip_mode"]:
            pip_width, pip_height = calculate_largest_aspect_fit(
                max_width_percent=preferences["pip_width"],
                max_height_percent=preferences["pip_height"],
            )
            position_and_resize_window(
                hwnd,
                width_percent=pip_width,
                height_percent=pip_height,
                vertical=preferences["pip_vertical"],
                horizontal=preferences["pip_horizontal"],
            )

    return_focus_to_browser()


def get_bytes_read(status):
    """Return how much of the media VLC has downloaded or read so far."""
    stats = status.get("stats") or {}
    return max(stats.get("readbytes") or 0, stats.get("demuxreadbytes") or 0)


def wait_for_playback_to_start(media_url, notify_user=None):
    """Wait until VLC is showing the video.

    Keeps waiting while the video is still downloading, so slow connections
    get the time they need. Raises PluginError if VLC can't open the video,
    the download stalls, VLC closes, or it takes longer than
    PLAYBACK_MAX_WAIT_SECONDS.
    """
    start_time = time.time()
    last_progress_time = start_time
    stopped_since = None
    bytes_read = 0
    last_displayed_count = None
    has_shown_slow_notice = False

    while True:
        now = time.time()

        if vlc_process is None or vlc_process.poll() is not None:
            raise PluginError(
                "VLC closed while it was starting. Try again.",
                f"The VLC process exited while waiting for playback. Media URL: {media_url}",
                retry_reason="VLC closed while starting",
            )

        try:
            status = get_vlc_status()
        except requests.RequestException:
            # VLC can be too busy to answer while opening media. If it never
            # answers again, the stall check below gives up.
            status = None

        if status:
            state = status.get("state")

            if state == "stopped":
                stopped_since = stopped_since or now
                if now - stopped_since >= PLAYBACK_STOPPED_TIMEOUT_SECONDS:
                    raise PluginError(
                        'VLC could not open your video. Check the "Video URL" in the '
                        "plugin settings. It may be mistyped, offline, or in a format "
                        "VLC can't play.",
                        f"VLC stopped trying to open the media. Media URL: {media_url}",
                        retry_reason="VLC couldn't open your video",
                    )
            else:
                stopped_since = None

            new_bytes_read = get_bytes_read(status)
            if new_bytes_read > bytes_read:
                bytes_read = new_bytes_read
                last_progress_time = now

            if state == "playing":
                displayed_count = (status.get("stats") or {}).get("displayedpictures") or 0
                if (
                    last_displayed_count is not None
                    and displayed_count > last_displayed_count
                ):
                    return
                last_displayed_count = displayed_count

        waited = now - start_time

        if now - last_progress_time >= PLAYBACK_STALL_TIMEOUT_SECONDS:
            debug = (
                f"No new data was received for {PLAYBACK_STALL_TIMEOUT_SECONDS} seconds "
                f"({bytes_read} bytes received in {waited:.0f} seconds). Media URL: {media_url}"
            )
            if bytes_read == 0:
                raise PluginError(
                    "Your video didn't start downloading. Check your internet "
                    'connection and the "Video URL" in the plugin settings.',
                    debug,
                    retry_reason="Your video isn't downloading",
                )
            raise PluginError(
                "Your video stopped downloading before it could start playing. "
                "Check your internet connection.",
                debug,
                retry_reason="Your video stopped downloading",
            )

        if waited >= PLAYBACK_MAX_WAIT_SECONDS:
            # Not retried, since starting again would restart the download.
            raise PluginError(
                f"Your video was still loading after {PLAYBACK_MAX_WAIT_SECONDS // 60} "
                "minutes, so the plugin stopped waiting. Your internet may be too slow "
                "for this video. Try a lower quality version, or download the video "
                "and play the file instead.",
                f"Video did not start within {PLAYBACK_MAX_WAIT_SECONDS} seconds while "
                f"still downloading ({bytes_read} bytes received, about "
                f"{bytes_read / waited / 1000:.1f} KB/s). Media URL: {media_url}",
            )

        if (
            not has_shown_slow_notice
            and waited >= PLAYBACK_SLOW_NOTICE_SECONDS
            and bytes_read > 0
        ):
            has_shown_slow_notice = True
            display = "Your video is loading slowly. Waiting for it to start..."
            debug = f"{bytes_read} bytes received in {waited:.0f} seconds. Media URL: {media_url}"
            print(f"{display} {debug}")
            if notify_user:
                notify_user(display, debug)

        time.sleep(0.2)


def start_vlc_and_wait_for_playback(media_url, custom_vlc_path, notify_user=None):
    """Open VLC with the media and wait until it is playing. Returns VLC's window."""
    open_vlc_with_media(media_url, custom_vlc_path=custom_vlc_path)

    print("Waiting for VLC to begin playing...")
    wait_for_playback_to_start(media_url, notify_user)

    prepare_display_dimensions()
    update_current_media_audio_status()
    time.sleep(0.5)

    hwnd = get_vlc_window()
    if not hwnd:
        raise PluginError(
            "VLC closed while it was starting. Try again.",
            "The VLC window or process was gone after it started playing.",
            retry_reason="VLC closed while starting",
        )

    return hwnd


def start_vlc_with_retries(media_url, custom_vlc_path, notify_user=None):
    """Start VLC, closing it and trying again if it doesn't start properly.

    notify_user(display, debug) is called before each new try so the user can be
    told. Returns VLC's window and how many tries it took.
    """
    global is_vlc_starting

    is_vlc_starting = True
    try:
        return try_starting_vlc(media_url, custom_vlc_path, notify_user)
    finally:
        is_vlc_starting = False


def try_starting_vlc(media_url, custom_vlc_path, notify_user):
    """The retry loop for start_vlc_with_retries()."""
    for attempt in range(1, VLC_START_ATTEMPTS + 1):
        try:
            hwnd = start_vlc_and_wait_for_playback(media_url, custom_vlc_path, notify_user)
            return hwnd, attempt

        except PluginError as error:
            if not error.retry_reason:
                raise
            reason, debug = error.retry_reason, error.debug
            final_error = PluginError(
                f"{error.display} (Tried {VLC_START_ATTEMPTS} times.)", error.debug
            )

        except requests.RequestException as error:
            reason = "VLC stopped responding"
            debug = f"{type(error).__name__}: {error}"
            final_error = PluginError(
                f"{LOST_VLC_MESSAGE} (Tried {VLC_START_ATTEMPTS} times.)", debug
            )

        close_vlc_after_failed_start()

        if attempt == VLC_START_ATTEMPTS:
            raise final_error

        display = (
            f"{reason}. Trying again (attempt {attempt + 1} of {VLC_START_ATTEMPTS})..."
        )
        print(f"VLC start attempt {attempt} failed: {debug}\n{display}")
        if notify_user:
            notify_user(display, f"Start attempt {attempt} failed: {debug}")

        time.sleep(VLC_START_RETRY_DELAY_SECONDS)


def initialize_plugin(preferences, notify_user=None):
    """Open VLC and get it ready.

    notify_user(display, debug) is called to tell the user when VLC is being
    started again or the video is loading slowly.
    Returns whether the browser has keyboard focus afterwards, and how many
    tries it took to start VLC.
    """
    global original_foreground_window
    global is_setup_complete
    global saved_volume
    global history_saving_disabled
    global last_history_save_time

    is_setup_complete = False
    plugin_preferences = preferences.get("custom_overlay_plugin_preferences", {})
    history_saving_disabled = bool(plugin_preferences.get("clearAndDisableHistory", False))
    if history_saving_disabled:
        clear_media_history()
    last_history_save_time = time.monotonic()
    original_foreground_window = win32gui.GetForegroundWindow()

    if original_foreground_window:
        title = win32gui.GetWindowText(original_foreground_window)
        print(f"Original foreground window: {title}")

    media_url = get_media_url_from_preferences(preferences, use_default=True)
    custom_vlc_path = plugin_preferences.get("vlcPath", "")
    hwnd, attempts = start_vlc_with_retries(media_url, custom_vlc_path, notify_user)

    make_borderless(hwnd)

    status = get_vlc_status()
    current_volume = int(status.get("volume", FALLBACK_VOLUME))
    saved_volume = current_volume or FALLBACK_VOLUME

    if not is_live_media(status):
        send_vlc_command("pl_forcepause")
        time.sleep(0.2)
        set_vlc_volume(saved_volume) # in case VLC opened with volume as 0, this should set it to the fallback
        safely_minimize_window(hwnd)
    else:
        set_vlc_volume(0)

        if preferences["is_pip_mode"]:
            pip_width, pip_height = calculate_largest_aspect_fit(
                max_width_percent=preferences["pip_width"],
                max_height_percent=preferences["pip_height"],
            )
            position_and_resize_window(
                hwnd,
                width_percent=pip_width,
                height_percent=pip_height,
                vertical=preferences["pip_vertical"],
                horizontal=preferences["pip_horizontal"],
            )
        else:
            safely_minimize_window(hwnd)

    is_setup_complete = True
    start_health_monitor()

    # Opening VLC takes focus away from the browser, which is what makes the
    # Windows taskbar show over the stream.
    return return_focus_to_browser(), attempts


def end_plugin():
    global vlc_process
    global vlc_window_handle
    global vlc_http_url
    global vlc_http_auth
    global is_setup_complete
    global current_media_url
    global current_media_has_audio
    global is_commercial_state
    global history_saving_disabled
    global expected_commercial_window_rect
    global display_dimensions_cache_key
    global display_dimensions

    stop_health_monitor()
    save_current_media_progress()

    hwnd = get_vlc_window()
    remove_topmost(
        hwnd,
        width_percent=optimized_width_percentage,
        height_percent=optimized_height_percentage,
    )
    restore_borders(hwnd)

    try:
        status = get_vlc_status()
        if is_live_media(status):
            set_vlc_volume(saved_volume)

        send_vlc_command("pl_stop")
    except requests.RequestException as error:
        print(f"Could not send final command to VLC: {error}")

    close_window_by_hwnd(hwnd)

    if vlc_process and vlc_process.poll() is None:
        vlc_process.terminate()
        print("Terminated VLC process.")

    vlc_process = None
    vlc_window_handle = None
    vlc_http_url = None
    vlc_http_auth = None
    current_media_url = None
    current_media_has_audio = False
    is_commercial_state = False
    expected_commercial_window_rect = None
    display_dimensions_cache_key = None
    display_dimensions = None
    is_setup_complete = False
    clear_snapshots()
    print("Extension stopped.")


# -----------------------------------------------------------------------------
# Flask API
# -----------------------------------------------------------------------------

app = Flask(__name__)


def get_error_response(display, debug, http_status=500):
    """Build the response that shows an error to the user in the browser."""
    print(f"Plugin error: {display}\n{debug}")

    return jsonify(
        {
            "status": "error",
            "message": f"Message from VLC Over Commercials plugin: {display}",
            # Logged to the browser console when the extension is in debug mode.
            "debug": debug,
            "messageDisplayTime": 15000,
        }
    ), http_status


@app.route("/custom-plugin-overlay-api", methods=["POST"])
def custom_plugin_overlay():
    global is_commercial_state
    global history_saving_disabled

    request_type = None

    try:
        data = request.get_json(silent=True) or {}
        request_type = data.get("type")

        try:
            preferences = read_preferences(data)
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise PluginError(
                "The plugin received settings it couldn't read. Make sure the "
                "extension and plugin are both up to date.",
                f"Invalid request data ({type(error).__name__}): {error}",
            )
        plugin_preferences = preferences.get("custom_overlay_plugin_preferences", {})
        disable_history = bool(plugin_preferences.get("clearAndDisableHistory", False))
        if disable_history and not history_saving_disabled:
            clear_media_history()
        history_saving_disabled = disable_history

        print(f"Received request: {request_type}")

        if request_type == "commercial_state_change":
            if not wait_for_setup_complete():
                raise PluginError(
                    "VLC isn't ready. It may still be starting, or it may have "
                    "failed to start. Wait a moment, or stop and restart the extension.",
                    "VLC setup did not complete within 30 seconds (plus any time VLC was still starting).",
                )

            hwnd = get_vlc_window()
            if not hwnd:
                raise PluginError(
                    "The VLC window was closed. Stop and restart the extension to "
                    "reopen VLC.",
                    "The VLC window could not be found (VLC may have been closed).",
                )

            is_commercial = bool(
                data.get("data", {}).get("isCommercialState", False)
            )

            is_commercial_state = is_commercial

            if is_commercial:
                print("Starting overlay.")
                update_media_url_if_changed(preferences)
                show_commercial_overlay(hwnd, preferences)
            else:
                print("Stopping overlay.")
                hide_commercial_overlay(hwnd, preferences)

        elif request_type == "browser_fullscreen_state_change":
            hwnd = get_vlc_window()
            is_fullscreen = bool(
                data.get("data", {}).get("isFullscreen", False)
            )

            if is_fullscreen:
                print("User entered browser fullscreen.")
                update_media_url_if_changed(preferences)
                resume_fullscreen(hwnd, preferences)
            else:
                print("User exited browser fullscreen.")

                safely_minimize_window(hwnd)
                time.sleep(0.1)
                remove_topmost(
                    hwnd,
                    width_percent=optimized_width_percentage,
                    height_percent=optimized_height_percentage,
                )
                restore_borders(hwnd)

        elif request_type == "init":
            is_browser_focused, attempts = initialize_plugin(preferences)

            message = "Message from VLC Over Commercials plugin: Success!"
            if attempts > 1:
                # This API can only reply once, so mention any retries here.
                message += f" (VLC needed {attempts} tries to start.)"
            if is_browser_focused:
                message += " You are good to go!"
            else:
                message += " Click in this window to return focus and you are good to go!"

            return jsonify(
                {
                    "status": "info",
                    "message": message,
                    "messageDisplayTime": 7000,
                }
            )

        elif request_type == "end":
            end_plugin()

        else:
            return get_error_response(
                "The plugin received a request it doesn't understand. Make sure "
                "the extension and plugin are both up to date.",
                f"Unknown request type: {request_type}",
                400,
            )

        return jsonify({"status": "ok"})

    except PluginError as error:
        if request_type == "init":
            close_vlc_after_failed_start()
        return get_error_response(error.display, error.debug)

    except requests.RequestException as error:
        if request_type == "init":
            close_vlc_after_failed_start()
        return get_error_response(LOST_VLC_MESSAGE, f"{type(error).__name__}: {error}")

    except Exception:
        if request_type == "init":
            close_vlc_after_failed_start()
        return get_error_response(UNEXPECTED_ERROR_MESSAGE, traceback.format_exc())


@app.route("/plugin-manifest", methods=["GET"])
def plugin_manifest():
    return jsonify(
        {
            "type": "plugin_manifest",
            "timestamp": time.time(),
            "pluginProtocolVersion": PLUGIN_PROTOCOL_VERSION,
            "data": {
                "name": PLUGIN_NAME,
                "id": PLUGIN_ID,
                "version": PLUGIN_VERSION,
                "description": (
                    "Automatically plays VLC media over commercial breaks. "
                    "Install the latest VLC version and close VLC before "
                    "starting the plugin. Note: This plugin uses the overlay "
                    "and PiP size and location settings in additional "
                    "settings above. Some helpful VLC keyboard shortcuts: "
                    "Adjust volume: Ctrl + Up/Down, Show/Hide UI: Ctrl + H. "
                    "VLC is a trademark of the VideoLAN organization. "
                    "This plugin is not affiliated with VLC or VideoLAN."
                ),
                "primaryColor": "#E85E00",
                "secondaryColor": "#f0ccb4",
                "capabilities": ["overlay"],
                "preferences": [
                    {
                        "key": "url",
                        "label": "Video URL",
                        "description": (
                            "Enter a show/movie stream URL, live-stream URL, or local "
                            "file path. Leave blank to play previously watched from "
                            "dropdown below."
                        ),
                        "tooltip": (
                            "Enter a show/movie stream URL, live-stream URL, or local "
                            "file path. For a local file, you can paste its path "
                            "(like C:\\Users\\user\\Downloads\\My Video.mp4) or a file "
                            "URL (like file:///C:/Users/user/Downloads/My Video.mp4). "
                            "This field takes priority over Previously Played "
                            "Media below. Leave it blank to use the dropdown."
                        ),
                        "type": "text",
                        "default": "https://upload.wikimedia.org/wikipedia/commons/8/88/Big_Buck_Bunny_alt.webm",
                    },
                    {
                        "key": "previousMediaUrl",
                        "label": "Previously Played Media",
                        "description": (
                            "Choose previously played media. "
                            "Leave Video URL field above blank to play from this dropdown."
                        ),
                        "type": "select",
                        "default": "",
                        "options": get_history_dropdown_options(),
                    },
                    {
                        "key": "clearAndDisableHistory",
                        "label": "Clear and Stop Saving Media History",
                        "description": (
                            "When checked, saved URLs and resume positions are cleared "
                            "and no new history is saved. Uncheck it to begin saving again."
                        ),
                        "type": "checkbox",
                        "default": False,
                    },
                    {
                        "key": "vlcPath",
                        "label": "Special VLC Application Path",
                        "description": (
                            "**Optional** Leave blank to automatically look in the normal "
                            "Program Files locations. If plugin has issues finding the VLC "
                            "application on your PC, enter either the full path to "
                            "vlc.exe or the folder containing vlc.exe."
                        ),
                        "type": "text",
                        "default": "",
                    },
                ],
            },
        }
    )


@app.route("/ping", methods=["GET"])
def ping():
    return jsonify({"status": "alive"})


if __name__ == "__main__":
    print("API running on http://localhost:64144")
    app.run(port=64144)