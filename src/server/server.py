import socket
import signal
from concurrent.futures import ThreadPoolExecutor
import queue
import threading
import logging
from pathlib import Path

from tts_handler import KokoroTTSHandler
from audio_web_server import AudioWebServer


HOST = '127.0.0.1'  # TTS Server address
PORT = 30000  # TTS server port (initiate port no above 1024 to avoid conflicts)
AUDIO_HOST = '127.0.0.1'  # Audio Web Server address (browser source)
AUDIO_PORT = 30001  # Audio Web Server port
PLAYBACK_WEBSOCKET_PORT = 30002  # Playback control connection to the browser
MAX_TTS_QUEUE = 100  # Max TTS queue lenght
MAX_CLIENT_QUEUE = 128 # Max client connecting queueueueueue
MAX_TWITCH_MSG_LENGTH = 500
CHAR_SIZE = 4
MAX_MSG_LENGTH = MAX_TWITCH_MSG_LENGTH*CHAR_SIZE
CLIENT_RECEIVE_TIMEOUT_SECONDS = 5.0


class AuroraServer():
    '''
    Backbone of the TTS server, handles the processor thread, thread pool executor for the client connections
    audio web server and the web server thread.
    '''
    def __init__(self):
        self._tts_input_queue = queue.Queue(MAX_TTS_QUEUE)
        self._shutdown_event = threading.Event()
        self._processor_thread = threading.Thread(target=self._process_queue, daemon=True)
        self._executor = ThreadPoolExecutor()
        self._web_server = AudioWebServer(
            host=AUDIO_HOST, port=AUDIO_PORT, websocket_port=PLAYBACK_WEBSOCKET_PORT
        )
        self._web_server_thread = threading.Thread(target=self._web_server.run, daemon=True)

        # Setup the main layout and logging rules
        logging.basicConfig(level=logging.INFO,
                            format="%(asctime)s [%(levelname)s] (%(name)s) %(message)s",
                            datefmt="%Y-%m-%d %H:%M:%S")
        self._logger = logging.getLogger(Path(__file__).name)
        signal.signal(signal.SIGINT, self._handle_shutdown)

    def _unqueues_your_queue(self) -> str | None:
        '''
        Dispenses the tts queue elements (tts text)
        Returns:
            - (str or None): Returns the tts text if there is, or None if the queue
                            is empty or if the tts is shutdown.
        '''
        if self._shutdown_event.is_set():
            return None
        try:
            return self._tts_input_queue.get(timeout=1)
        except queue.Empty:
            return None

    def _process_queue(self) -> None:
        '''
        Generate every queued message in order
        '''
        try:
            tts_handler = KokoroTTSHandler()
        except Exception:
            self._logger.exception("Could not initialize Kokoro TTS")
            self._shutdown_event.set()
            return

        while not self._shutdown_event.is_set():
            tts_message = self._unqueues_your_queue() # Unqueueuees ur message
            if tts_message is None:
                continue
            try:
                audio_filename = tts_handler.generate_audio_file(tts_message)
                if audio_filename:
                    self._web_server.enqueue_generated_audio(audio_filename)
                else:
                    self._logger.warning("No audio generated for queued message")
            except Exception:
                self._logger.exception("TTS generation failed; continuing with next message")
            finally:
                self._tts_input_queue.task_done()
        self._logger.info("TTS server stopped.")

    def _handle_client(self, client_socket: socket.socket) -> None:
        '''
        Receives client meesage and puts it into the tts queue.
        Parameters:
            - client_socket(socket): The socket to receive the message and
                                    close the connection once done.
        '''
        try:
            with client_socket:
                client_socket.settimeout(CLIENT_RECEIVE_TIMEOUT_SECONDS)
                received_message_bytes = bytearray()

                while not self._shutdown_event.is_set():
                    received_chunk = client_socket.recv(4096)
                    if not received_chunk:
                        break
                    received_message_bytes.extend(received_chunk)
                    if len(received_message_bytes) > MAX_MSG_LENGTH:
                        self._logger.warning("Rejected oversized TTS message")
                        return
                else:
                    return

            message_text = received_message_bytes.decode('utf-8')
            if not message_text.strip():
                return

            while not self._shutdown_event.is_set():
                try:
                    self._tts_input_queue.put(message_text, timeout=0.25)
                    return
                except queue.Full:
                    continue
        except (OSError, UnicodeDecodeError):
            self._logger.warning("Could not receive a valid TTS message", exc_info=True)

    def _handle_shutdown(self, signum, frame):
        self._shutdown_event.set()

    def start_server(self) -> None:
        '''Starts the TTS Server and sets up the network socket.'''
        self._logger.info("Starting server...")
        self._web_server_thread.start()
        try:
            # Make sure HTTP and WebSocket listeners have started before inference.
            self._web_server.wait_until_ready()
            if self._shutdown_event.is_set():
                return
            self._processor_thread.start()

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server_socket:  # IPv4 TCP socket
                server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # allow port reuse immediately after server shutdown
                server_socket.bind((HOST, PORT))  # bind host address and port together
                server_socket.listen(MAX_CLIENT_QUEUE)  # queue up to MAX_CLIENT_QUEUE connection requests
                server_socket.settimeout(1.0) # Break accept() blocks to process signals
                while not self._shutdown_event.is_set():
                    try:
                        client_socket, _ = server_socket.accept()  # accept new connection
                        self._executor.submit(self._handle_client, client_socket)
                    except TimeoutError:
                        continue
        finally:
            self._logger.info("Oki, stopping the tts server... :P")
            self._shutdown_event.set()
            self._logger.info("Shutdown event set")
            self._executor.shutdown(wait=True)
            self._logger.info("Stopped filling queue")
            if self._processor_thread.is_alive():
                self._processor_thread.join()
            self._logger.info("Stopped processing queue")
            self._web_server.stop()
            self._logger.info("Web server told to stop")
            self._web_server_thread.join()
            self._logger.info("Stopped web server")


if __name__ == '__main__':
    tts_server = AuroraServer()
    tts_server.start_server()
