import asyncio
import websockets
import json
import time
import queue
import sounddevice as sd
from vosk import Model, KaldiRecognizer
import os
import re
import shutil
import traceback
import urllib.request
import zipfile

PLUGIN_PROTOCOL_VERSION = 1 # DO NOT TOUCH

PLUGIN_NAME = "Voice Commercial Trigger"
PLUGIN_ID = "speak-keyword-trigger-plugin" # Must be unique
PLUGIN_VERSION = "1.0.3"

PORT = 64145

clients = set()

# --------------------------------------------------
# Configuration
# --------------------------------------------------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MODEL_DIR = os.path.join(BASE_DIR, "model")
MODEL_NAME = "vosk-model-small-en-us-0.15"
MODEL_PATH = os.path.join(MODEL_DIR, MODEL_NAME)
MODEL_URL = f"https://alphacephei.com/vosk/models/{MODEL_NAME}.zip"
MODEL_ZIP_PATH = os.path.join(MODEL_DIR, f"{MODEL_NAME}.zip")

DEFAULT_COMMERCIAL_PHRASE = "tomato"
DEFAULT_COMMERCIAL_EMOJI = "\U0001F345"
DEFAULT_CONTENT_PHRASE = "banana"
DEFAULT_CONTENT_EMOJI = "\U0001F34C"

TARGET_PHRASES = {}

COOLDOWN = 3.0

# How long to wait for the next block of microphone audio before checking
# again whether listening should stop.
AUDIO_WAIT_SECONDS = 0.5

UNEXPECTED_ERROR_MESSAGE = (
    "⚠️ Voice plugin error. Restart it, or turn on debug mode for details."
)


class PluginError(Exception):
    """An error with a simple explanation for the user and technical details.

    display is shown to the user in the browser. debug has the technical
    details, which the extension logs to the console in debug mode.
    """

    def __init__(self, display, debug=None):
        super().__init__(display)
        self.display = display
        self.debug = debug or display

# --------------------------------------------------
# Global state
# --------------------------------------------------

listening_task = None
listening_active = asyncio.Event()

# (display, debug) of the error that stopped listening, if any.
listening_error = None
audio_queue = queue.Queue()

current_is_commercial = None

# --------------------------------------------------
# Helpers
# --------------------------------------------------

async def ensure_vosk_model(ws):
    """Create, download, and extract the Vosk model when it is missing."""
    if os.path.isdir(MODEL_PATH):
        return True

    os.makedirs(MODEL_DIR, exist_ok=True)

    await send_status(
        ws,
        "Downloading voice model: 0%",
        f"Vosk model not found at {MODEL_PATH}",
    )

    loop = asyncio.get_running_loop()
    last_reported_percent = -1

    def download_progress(block_number, block_size, total_size):
        """Report download progress from urllib's worker thread."""
        nonlocal last_reported_percent

        if total_size <= 0:
            return

        downloaded = block_number * block_size
        percent = min(100, int(downloaded * 100 / total_size))

        # Updating every 5% avoids flooding the WebSocket with messages.
        report_percent = min(100, (percent // 5) * 5)
        if report_percent == last_reported_percent:
            return

        last_reported_percent = report_percent
        print(
            f"\rDownloading Vosk model: {percent:3d}%",
            end="",
            flush=True,
        )

        loop.call_soon_threadsafe(
            asyncio.create_task,
            send_status(
                ws,
                f"Downloading voice model: {report_percent}%",
                f"Downloading {MODEL_NAME}",
            ),
        )

    try:
        print(f"Vosk model not found at: {MODEL_PATH}")
        print(f"Downloading {MODEL_NAME}...")

        # urlretrieve is blocking, so run it outside the asyncio event loop.
        await asyncio.to_thread(
            urllib.request.urlretrieve,
            MODEL_URL,
            MODEL_ZIP_PATH,
            download_progress,
        )
        print()

        await send_status(
            ws,
            "Extracting voice model...",
            f"Extracting {MODEL_NAME}",
        )
        print("Extracting Vosk model...")

        def extract_model():
            with zipfile.ZipFile(MODEL_ZIP_PATH, "r") as archive:
                archive.extractall(MODEL_DIR)

        await asyncio.to_thread(extract_model)

        if not os.path.isdir(MODEL_PATH):
            raise FileNotFoundError(
                f"The archive was extracted, but {MODEL_PATH} was not created."
            )

        print("Vosk model is ready.")
        await send_status(
            ws,
            "Voice model downloaded",
            f"{MODEL_NAME} is ready",
        )
        return True

    except Exception as error:
        print(f"Could not download or extract the Vosk model: {error}")
        await report_listening_error(
            ws,
            "⚠️ Voice model download failed. Check your internet and restart the plugin.",
            f"Downloading {MODEL_URL} failed: {error}",
        )

        # Remove an incomplete model folder so the next run can retry cleanly.
        if os.path.isdir(MODEL_PATH):
            await asyncio.to_thread(shutil.rmtree, MODEL_PATH, True)

        return False

    finally:
        if os.path.isfile(MODEL_ZIP_PATH):
            try:
                os.remove(MODEL_ZIP_PATH)
            except OSError:
                pass


def normalize_unicode(value):
    """Combine UTF-16 surrogate pairs into normal Unicode characters."""
    if not isinstance(value, str):
        return value

    try:
        return value.encode("utf-16", "surrogatepass").decode("utf-16")
    except UnicodeError:
        return value


def clean_preference(value, default):
    """Return a trimmed preference value, or its default when blank/missing."""
    if not isinstance(value, str):
        return default

    value = normalize_unicode(value).strip()
    return value if value else default


def apply_preferences(preferences):
    """Build the active phrase configuration from plugin preferences."""
    global TARGET_PHRASES

    commercial_phrase = clean_preference(
        preferences.get("commercial-trigger-phrase"),
        DEFAULT_COMMERCIAL_PHRASE,
    ).lower()
    commercial_emoji = clean_preference(
        preferences.get("commercial-trigger-emoji"),
        DEFAULT_COMMERCIAL_EMOJI,
    )
    content_phrase = clean_preference(
        preferences.get("content-trigger-phrase"),
        DEFAULT_CONTENT_PHRASE,
    ).lower()
    content_emoji = clean_preference(
        preferences.get("content-trigger-emoji"),
        DEFAULT_CONTENT_EMOJI,
    )

    TARGET_PHRASES = {
        commercial_phrase: {
            "action": "commercial",
            "emoji": commercial_emoji,
        },
        content_phrase: {
            "action": "content",
            "emoji": content_emoji,
        },
    }

    print("Active voice triggers:")
    print(f"  Commercial: {commercial_phrase!r} {commercial_emoji}")
    print(f"  Content:    {content_phrase!r} {content_emoji}")


def get_all_emojis_for_action(action):
    return " ".join(
        config["emoji"]
        for config in TARGET_PHRASES.values()
        if config.get("action") == action
    )

def audio_callback(indata, frames, time_info, status):
    if status:
        print("Audio status:", status)
    audio_queue.put(bytes(indata))


def get_next_audio_block():
    """Wait briefly for the next block of microphone audio.

    Returns None if none arrives in time, so the listen loop can check whether
    it should stop, and a microphone that stops sending audio can't hang the
    plugin.
    """
    try:
        return audio_queue.get(timeout=AUDIO_WAIT_SECONDS)
    except queue.Empty:
        return None


def clear_audio_queue():
    """Throw away audio left over from the last time listening was stopped."""
    while True:
        try:
            audio_queue.get_nowait()
        except queue.Empty:
            return


def recognize_audio_block(recognizer, data):
    """Run speech recognition on one block of audio.

    Returns ("final" or "partial", recognized text).
    """
    if recognizer.AcceptWaveform(data):
        return "final", json.loads(recognizer.Result()).get("text", "")

    return "partial", json.loads(recognizer.PartialResult()).get("partial", "")

def find_trigger_config(text):
    """Find a configured word or multi-word phrase in recognized speech."""
    normalized_text = " ".join(text.lower().split())

    # Check longer phrases first in case one trigger is contained in another.
    sorted_phrases = sorted(TARGET_PHRASES, key=len, reverse=True)

    for phrase in sorted_phrases:
        pattern = rf"(?<!\w){re.escape(phrase)}(?!\w)"
        if re.search(pattern, normalized_text):
            return phrase, TARGET_PHRASES[phrase]

    return None, None

async def handle_trigger(ws, phrase, config, now, last_trigger_time, source):
    global current_is_commercial

    if now - last_trigger_time <= COOLDOWN:
        return last_trigger_time

    # Determine desired state
    new_is_commercial = config["action"] == "commercial"

    # Only trigger if state would change
    if current_is_commercial is not None and new_is_commercial == current_is_commercial:
        print(f"IGNORED ({source}): already in desired state")
        return last_trigger_time

    print(f"TRIGGERED ({source}):", config["action"])

    display = "\U0001F5E3 \u2705"

    await send_commercial_state_change(
        ws,
        new_is_commercial,
        display,
        f"Keyword Detected ({source})"
    )

    current_is_commercial = new_is_commercial

    return now

async def process_text(ws, text, now, last_trigger_time, source, last_partial_text):
    if not text:
        return last_trigger_time, last_partial_text

    if source == "partial":
        if text == last_partial_text:
            return last_trigger_time, last_partial_text

        print("[PARTIAL]", text)
        last_partial_text = text

        #await send_status(ws, None, text)

    else:
        print("[FINAL]", text)

    await send_status(ws, None, source + ":" + text) #TODO: does this make sense here?

    phrase, config = find_trigger_config(text)

    if config:
        last_trigger_time = await handle_trigger(
            ws,
            phrase,
            config,
            now,
            last_trigger_time,
            source
        )

    return last_trigger_time, last_partial_text

# --------------------------------------------------
# Voice loop
# --------------------------------------------------

async def listen_loop(ws):
    try:
        if not await ensure_vosk_model(ws):
            return

        print("Loading Vosk model...")
        await send_status(
            ws,
            "Loading Voice model...",
            "Loading Vosk model...",
        )
        # Loading the model takes a few seconds, so it runs on a worker thread
        # to keep the WebSocket (and, in the Party Pack, every other plugin)
        # responsive in the meantime.
        try:
            model = await asyncio.to_thread(Model, MODEL_PATH)
        except Exception as error:
            raise PluginError(
                '⚠️ Voice model won\'t load. Delete the plugin\'s "model" '
                "folder and restart to download it again.",
                f"Loading the Vosk model at {MODEL_PATH} failed: {error}",
            )

        recognizer = KaldiRecognizer(model, 16000)

        last_trigger_time = 0
        last_partial_text = ""

        while True:
            await listening_active.wait()
            print("Listening started")
            await send_status(
                ws,
                "\U0001F5E3 " + get_all_emojis_for_action("commercial"),
                "Ready"
            )

            # Don't react to things said before listening started.
            clear_audio_queue()

            with sd.RawInputStream(
                samplerate=16000,
                blocksize=4000,
                dtype="int16",
                channels=1,
                callback=audio_callback
            ):
                while listening_active.is_set():
                    # Waiting for audio and recognizing speech both block, so
                    # they run on a worker thread for the same reason.
                    data = await asyncio.to_thread(get_next_audio_block)
                    if data is None:
                        continue

                    now = time.time()
                    source, text = await asyncio.to_thread(
                        recognize_audio_block, recognizer, data
                    )

                    last_trigger_time, last_partial_text = await process_text(
                        ws, text.lower().strip(), now, last_trigger_time, source, last_partial_text
                    )

            print("Listening stopped")

    except asyncio.CancelledError:
        print("listen_loop shutting down")
        raise

    except PluginError as error:
        await report_listening_error(ws, error.display, error.debug)

    except sd.PortAudioError as error:
        await report_listening_error(
            ws,
            (
                "⚠️ Can't use your microphone. Check it's plugged in and "
                "allowed in Windows privacy settings."
            ),
            f"Opening the default microphone failed: {error}\n\n{traceback.format_exc()}",
        )

    except Exception:
        await report_listening_error(ws, UNEXPECTED_ERROR_MESSAGE, traceback.format_exc())


async def report_listening_error(ws, display, debug):
    """Show why listening stopped, and keep showing it until listening restarts."""
    global listening_error

    print(f"Plugin error: {display}\n{debug}")
    listening_error = (display, debug)
    await send_status(ws, display, debug)

# --------------------------------------------------
# WebSocket handling
# --------------------------------------------------

async def handle_client(websocket):
    global listening_task

    print("Client connected")
    clients.add(websocket)

    try:
        async for message in websocket:
            try:
                msg = json.loads(message)
            except json.JSONDecodeError as error:
                # A bad message shouldn't drop the connection to the extension.
                print("Received invalid JSON:", error)
                continue

            await handle_message(websocket, msg)

    except websockets.exceptions.ConnectionClosed:
        pass

    finally:
        clients.remove(websocket)

        if len(clients) == 0:
            print("Stopping listener (no clients)")
            listening_active.clear()

            if listening_task:
                listening_task.cancel()
                try:
                    await listening_task
                except asyncio.CancelledError:
                    print("Listening task cancelled")

                listening_task = None

        print("Client disconnected")

# --------------------------------------------------
# Message handling
# --------------------------------------------------

async def handle_message(ws, msg):
    """Handle a message, showing the user a simple explanation if anything fails."""
    try:
        await handle_extension_message(ws, msg)
    except Exception:
        debug = traceback.format_exc()
        print(f"Plugin error: {UNEXPECTED_ERROR_MESSAGE}\n{debug}")
        await send_status(ws, UNEXPECTED_ERROR_MESSAGE, debug)


async def handle_extension_message(ws, msg):
    global listening_task, current_is_commercial, listening_error

    message_type = msg.get("type")
    data = msg.get("data", {})
    full_preferences = data.get("preferences", {})
    custom_trigger_plugin_preferences = full_preferences.get("pluginPreferencesById", {}).get(PLUGIN_ID, {}).get("preferences", {})

    # Preference values are normally returned with init, but applying them
    # whenever present also supports preference updates without restarting.
    if custom_trigger_plugin_preferences:
        apply_preferences(custom_trigger_plugin_preferences)

    if message_type == "plugin_manifest":
        await send_manifest(ws)

    elif message_type == "init":
        # Initialize global state if provided
        current_is_commercial = msg.get("data", {}).get("isCommercialState")

        await send_status(
            ws,
            "\U0001F5E3 " + get_all_emojis_for_action("commercial"),
            "Ready"
        )

        listening_active.set()

        # Also restart it if it stopped because of an error (like a missing
        # microphone), so restarting the extension tries again.
        if not listening_task or listening_task.done():
            print("Starting listening task")
            listening_error = None
            listening_task = asyncio.create_task(listen_loop(ws))

    elif message_type == "commercial_state_change":
        current_is_commercial = msg["data"]["isCommercialState"]

        new_display = "\U0001F5E3 " + get_all_emojis_for_action("commercial")

        if current_is_commercial:
            new_display = "\U0001F5E3 " + get_all_emojis_for_action("content")

        # Keep showing the error if listening stopped because of one.
        if listening_error:
            await send_status(ws, *listening_error)
        else:
            await send_status(ws, new_display, "update display")

    elif message_type == "browser_fullscreen_state_change":
        print("Fullscreen:", msg["data"]["isFullscreen"])

# --------------------------------------------------
# Send helpers
# --------------------------------------------------

async def send_commercial_state_change(ws, is_commercial, display, debug):
    try:
        await ws.send(json.dumps({
            "type": "commercial_state_change",
            "timestamp": time.time(),
            "data": {"isCommercial": is_commercial},
            "meta": {"display": display, "debug": debug}
        }))
    except websockets.exceptions.ConnectionClosed:
        print("send_commercial_state_change failed")

async def send_status(ws, display, debug):
    try:
        await ws.send(json.dumps({
            "type": "status",
            "timestamp": time.time(),
            "data": {},
            "meta": {"display": display, "debug": debug}
        }))
    except websockets.exceptions.ConnectionClosed:
        pass

async def send_manifest(ws):
    try:
        await ws.send(json.dumps({
            "type": "plugin_manifest",
            "timestamp": time.time(),
            "pluginProtocolVersion": PLUGIN_PROTOCOL_VERSION,
            "data": {
                "name": PLUGIN_NAME,
                "id": PLUGIN_ID,
                "version": PLUGIN_VERSION,
                "description": (
                    "Use keywords and/or phrases to block out commercials! Note: If mic is "
                    "close to TV speakers, it is best to set as single words that are not "
                    "commonly used in the broadcast and to shout the word three times "
                    "to guarantee trigger. Otherwise, set mic away from TV speakers for better results."
                ),
                "primaryColor": "#8B0000", # Optional
                "secondaryColor": "#FFFFE0", # Optional
                "capabilities": ["detection"],
                "preferences": [
                    {
                        "key": "commercial-trigger-phrase",
                        "label": "Commercial Trigger Word or Phrase",
                        "tooltip": "Say this word or phrase to mark a commercial break.",
                        "type": "text",
                        "default": DEFAULT_COMMERCIAL_PHRASE,
                    },
                    {
                        "key": "commercial-trigger-emoji",
                        "label": "Commercial Trigger Emoji",
                        "tooltip": "Emoji shown while waiting for the commercial trigger.",
                        "type": "text",
                        "default": DEFAULT_COMMERCIAL_EMOJI,
                    },
                    {
                        "key": "content-trigger-phrase",
                        "label": "Content Trigger Word or Phrase",
                        "tooltip": "Say this word or phrase when regular content resumes.",
                        "type": "text",
                        "default": DEFAULT_CONTENT_PHRASE,
                    },
                    {
                        "key": "content-trigger-emoji",
                        "label": "Content Trigger Emoji",
                        "tooltip": "Emoji shown while waiting for the content trigger.",
                        "type": "text",
                        "default": DEFAULT_CONTENT_EMOJI,
                    },
                ], # Optional
            },
            "meta": {
                "display": "Sending Manifest",
                "debug": "Sending Manifest",
            },
        }))
    except websockets.exceptions.ConnectionClosed:
        print("send_status send stopped: client disconnected")


# Start with defaults until preferences arrive from the extension.
apply_preferences({})

# --------------------------------------------------
# Main
# --------------------------------------------------

async def main():
    async with websockets.serve(handle_client, "localhost", PORT):
        print(f"Server running on ws://localhost:{PORT}")
        await asyncio.Future()

asyncio.run(main())