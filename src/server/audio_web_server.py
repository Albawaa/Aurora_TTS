import asyncio
import http.server
import json
import logging
import math
import os
import re
import shutil
import socketserver
import threading
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed


FRONTEND_DIR = os.path.join(Path(__file__).parents[1], "frontend")
TTS_AUDIO_DIR = os.path.join(Path(__file__).parents[2], "temp_logs")
PROJECT_DIR = Path(__file__).parents[2]
PLAYBACK_CONFIG_PATH = PROJECT_DIR / "config" / "playback.json"
LOGGER = logging.getLogger(Path(__file__).name)
GENERATED_AUDIO_FILENAME_PATTERN = re.compile(r"live_output_[0-9]+\.wav")


def validate_playback_settings(playback_settings):
    '''Validate JSON defaults and changes made in the browser.'''
    if not isinstance(playback_settings, dict):
        raise ValueError("Playback settings must be an object")
    chaos_mode_enabled = playback_settings.get("chaos_mode_enabled")
    minimum_playback_seconds = playback_settings.get("chaos_minimum_playback_seconds")
    if type(chaos_mode_enabled) is not bool:
        raise ValueError("chaos_mode_enabled must be true or false")
    if type(minimum_playback_seconds) not in (int, float):
        raise ValueError("chaos_minimum_playback_seconds must be a number")
    try:
        minimum_playback_seconds = float(minimum_playback_seconds)
    except OverflowError as exc:
        raise ValueError("chaos_minimum_playback_seconds is too large etto....") from exc
    if not math.isfinite(minimum_playback_seconds) or minimum_playback_seconds < 0:
        raise ValueError("chaos_minimum_playback_seconds must be finite and non-negative")
    return {
        "chaos_mode_enabled": chaos_mode_enabled,
        "chaos_minimum_playback_seconds": minimum_playback_seconds
    }


class AudioHTTPRequestHandler(http.server.SimpleHTTPRequestHandler):
    '''Serves the OBS webpage, startup jingle and completed generated WAV files.'''
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=FRONTEND_DIR, **kwargs)

    def do_GET(self) -> None:
        '''
        Redefined to catch specific requests sent by the frontend.
        '''
        request_path = urlsplit(self.path).path
        # Handle requests for the temp tts folder (sent by html audioPLayer)
        if request_path.startswith('/external-audio/'):
            # Extract the actual filename from the URL
            filename = request_path.replace('/external-audio/', '', 1)
            # Only serve WAV files with the name format produced by KokoroTTSHandler.
            if not GENERATED_AUDIO_FILENAME_PATTERN.fullmatch(filename):
                self.send_error(404, "File Not Found")
                return
            full_path = os.path.join(TTS_AUDIO_DIR, filename)
            audio_file_path = Path(full_path).resolve()

            # Verify the file exists before trying to serve it
            if audio_file_path.parent == Path(TTS_AUDIO_DIR).resolve() and os.path.exists(full_path) and os.path.isfile(full_path):
                try:
                    audio_file = open(full_path, 'rb')
                except OSError:
                    self.send_error(404, "File Not Found")
                    return
                with audio_file:
                    self.send_response(200)
                    self.send_header('Content-Type', 'audio/wav')
                    self.send_header('Content-Length', str(os.fstat(audio_file.fileno()).st_size))
                    self.end_headers()

                    # Stream the existing file without reading it all into memory.
                    shutil.copyfileobj(audio_file, self.wfile)
            else:
                self.send_error(404, "File Not Found")
            return

        # For all other requests, act normally
        super().do_GET()


class AudioWebServer():
    '''
    Server for the web client.
    '''
    def __init__(self, host: str = "127.0.0.1", port: int = 30001,
                 websocket_port: int = 30002):
        '''
        Parameters:
            - host(str): web server address
            - port(int): web server port
            - websocket_port(int): WebSocket playback port
        '''
        self._host = host
        self._port = port
        self._websocket_port = websocket_port
        with PLAYBACK_CONFIG_PATH.open(encoding='utf-8') as config_file:
            self._playback_settings = validate_playback_settings(json.load(config_file))

        self._websocket_event_loop = None
        self._server_ready_event = threading.Event()
        self._startup_error = None
        self._shutdown_event = None
        self._playback_state_changed_event = None
        self._httpd = None
        self._web_server_thread = None
        self._connected_browser_websocket = None
        self._playback_queue = deque()
        self._current_track = None
        self._next_track_id = 1

    def wait_until_ready(self) -> None:
        '''Called by the main server thread before starting the inference worker.'''
        self._server_ready_event.wait()
        if self._startup_error is not None:
            raise RuntimeError("Could not start the audio server") from self._startup_error

    def enqueue_generated_audio(self, generated_audio_filename: str) -> None:
        '''Thread-safe entry point used by the TTS generation thread.'''
        if not GENERATED_AUDIO_FILENAME_PATTERN.fullmatch(generated_audio_filename):
            raise ValueError(f"Unexpected generated filename: {generated_audio_filename!r}")
        if self._websocket_event_loop is None:
            raise RuntimeError("Playback server is not running")
        self._websocket_event_loop.call_soon_threadsafe(
            self._enqueue_track_on_websocket_loop, "external-audio/" + generated_audio_filename
        )

    def _enqueue_track_on_websocket_loop(self, audio_path: str) -> None:
        queued_track = {"trackId": self._next_track_id, "audioPath": audio_path}
        self._next_track_id += 1
        self._playback_queue.append(queued_track)
        self._playback_state_changed_event.set()

    def _build_playback_state_message(self) -> dict:
        return {
            "messageType": "playback_state",
            "currentTrack": self._current_track,
            "queuedTrackCount": len(self._playback_queue),
            "playbackSettings": dict(self._playback_settings)
        }

    async def _send_playback_state_updates(self, connection) -> None:
        '''Push a new snapshot when something changes'''
        while True:
            await self._playback_state_changed_event.wait()
            self._playback_state_changed_event.clear()
            # Assign the next track only when the previous one has finished
            if self._current_track is None and self._playback_queue:
                self._current_track = self._playback_queue.popleft()
            await connection.send(json.dumps(self._build_playback_state_message()))

    async def _receive_browser_messages(self, connection) -> None:
        '''Process playback settings and completion events from the active browser.'''
        async for raw_browser_message in connection:
            try:
                browser_message = json.loads(raw_browser_message)
            except (ValueError, TypeError, UnicodeError):
                continue
            if not isinstance(browser_message, dict):
                continue
            message_type = browser_message.get("messageType")
            if message_type == "update_playback_settings":
                try:
                    self._playback_settings = validate_playback_settings(
                        browser_message.get("playbackSettings")
                    )
                except ValueError as exc:
                    LOGGER.warning("Rejected playback settings: %s", exc)
                self._playback_state_changed_event.set()
            elif message_type == "track_finished":
                current_track = self._current_track
                # Ignore stale or duplicate events.
                completed_track_id = browser_message.get("trackId")
                if (current_track is None or type(completed_track_id) is not int
                        or completed_track_id != current_track["trackId"]):
                    continue
                playback_outcome = browser_message.get("playbackOutcome")
                if playback_outcome not in ("ended", "interrupted"):
                    continue
                if playback_outcome == "interrupted" and not self._playback_queue:
                    continue
                LOGGER.info("Playback %s: %s", playback_outcome, current_track["audioPath"])
                self._current_track = None
                self._playback_state_changed_event.set()

    async def _handle_browser_connection(self, connection) -> None:
        '''Allows only one playback browser at a time to avoid duplicated events.'''
        if connection.request.path != '/playback':
            await connection.close(code=1008, reason="Invalid WebSocket path")
            return
        if self._connected_browser_websocket is not None:
            await connection.send(json.dumps({"messageType": "playback_browser_busy"}))
            await connection.close(code=1008, reason="Another playback browser is connected")
            return
        self._connected_browser_websocket = connection
        LOGGER.info("Playback browser connected")
        self._playback_state_changed_event.set()
        send_state_task = asyncio.create_task(self._send_playback_state_updates(connection))
        receive_messages_task = asyncio.create_task(self._receive_browser_messages(connection))
        try:
            await asyncio.wait(
                (send_state_task, receive_messages_task),
                return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for task in (send_state_task, receive_messages_task):
                task.cancel()
            task_results = await asyncio.gather(
                send_state_task, receive_messages_task, return_exceptions=True
            )
            for task_result in task_results:
                if isinstance(task_result, Exception) and not isinstance(task_result, ConnectionClosed):
                    LOGGER.error("Playback connection error: %s", task_result)
            self._connected_browser_websocket = None
            LOGGER.info("Playback browser disconnected")

    async def _run_websocket_server(self) -> None:
        self._websocket_event_loop = asyncio.get_running_loop()
        self._shutdown_event = asyncio.Event()
        self._playback_state_changed_event = asyncio.Event()
        # Queue the startup jingle once per server launch, before any TTS
        self._enqueue_track_on_websocket_loop("startup_jingle.wav")

        # Accept WebSockets only from the local aurora browser source
        allowed_browser_origins = list({
            f"http://{self._host}:{self._port}",
            f"http://localhost:{self._port}",
            f"http://127.0.0.1:{self._port}"
        })
        async with serve(self._handle_browser_connection, self._host, self._websocket_port,
                         origins=allowed_browser_origins, max_size=4096, ping_interval=15,
                         ping_timeout=15, close_timeout=2):
            socketserver.TCPServer.allow_reuse_address = True
            self._httpd = socketserver.TCPServer((self._host, self._port), AudioHTTPRequestHandler)
            self._web_server_thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
            LOGGER.info(f"Web server running at http://{self._host}:{self._port}")
            self._web_server_thread.start()
            LOGGER.info("Playback WebSocket running at ws://%s:%s/playback",
                        self._host, self._websocket_port)
            self._server_ready_event.set()
            try:
                await self._shutdown_event.wait()
            finally:
                self._httpd.shutdown()  # This stops the serve_forever loop safely
                LOGGER.info("Set shutdown flag")
                self._httpd.server_close()  # This releases the port immediately
                LOGGER.info("Released server port")
                self._web_server_thread.join()
        LOGGER.info("Web server stopped.")

    def run(self) -> None:
        '''Runs the WebSocket event loop in the audio server thread.'''
        try:
            asyncio.run(self._run_websocket_server())
        except Exception as exc:
            self._startup_error = exc
            LOGGER.exception("Audio server failed")
        finally:
            self._server_ready_event.set()

    def stop(self) -> None:
        '''Signal the WebSocket event loop to shut down from the main thread.'''
        LOGGER.info("Stopping web server...")
        if self._websocket_event_loop is not None and not self._websocket_event_loop.is_closed():
            try:
                self._websocket_event_loop.call_soon_threadsafe(self._shutdown_event.set)
            except RuntimeError:
                pass  # The loop already closed.
        else:
            LOGGER.warning("Web server already stopped, can't stop again.")
