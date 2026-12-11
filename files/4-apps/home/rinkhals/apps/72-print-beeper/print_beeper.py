import base64
import json
import logging
import os
import signal
import socket
import struct
import subprocess
import threading
import time
from types import FrameType
from typing import Optional

MOONRAKER_HOST: str = "127.0.0.1"
MOONRAKER_PORT: int = 7125
MOONRAKER_PATH: str = "/websocket"
RINKHALS_ROOT: str = os.environ.get("RINKHALS_ROOT", "/useremain/rinkhals/.current")
TOOLS_PATH: str = os.path.join(RINKHALS_ROOT, "tools.sh")
RECONNECT_DELAY: int = 5

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log: logging.Logger = logging.getLogger(__name__)


def _run_beep_worker(cmd: str) -> None:
    try:
        subprocess.run(["/bin/sh", "-c", cmd], check=False)
    except OSError as e:
        log.error("Failed to execute beep command: %s", e)


def _play_sound(pattern_cmd: str) -> None:
    if not os.path.exists(TOOLS_PATH):
        log.error("tools.sh not found at %s", TOOLS_PATH)
        return
    cmd: str = f'. "{TOOLS_PATH}" && {pattern_cmd}'
    threading.Thread(target=_run_beep_worker, args=(cmd,), daemon=True).start()


def handle_state_change(old_state: str, new_state: str) -> None:
    log.info("Print state changed: %s -> %s", old_state, new_state)

    if new_state == "complete" and old_state == "printing":
        _play_sound("beep 50; msleep 300; beep 400; msleep 100; beep 400; msleep 100; beep 400; msleep 100; beep 300; msleep 50; beep 120; msleep 50; beep 400; msleep 100; beep 300; msleep 50; beep 120; msleep 50; beep 700")

    elif new_state == "paused" and old_state == "printing":
        _play_sound("msleep 100; beep 100; msleep 50; beep 100; msleep 50; beep 250; msleep 100; beep 100; msleep 50; beep 100; msleep 50; beep 250; msleep 100; beep 100; msleep 50; beep 100; msleep 50; beep 100; msleep 50; beep 100; msleep 50; beep 350; msleep 200; beep 100; msleep 50; beep 100; msleep 50; beep 250; msleep 100; beep 100; msleep 50; beep 100; msleep 50; beep 250; msleep 100; beep 100; msleep 50; beep 100; msleep 50; beep 100; msleep 50; beep 100; msleep 50; beep 350")

    elif new_state == "error" and old_state in ("printing", "paused"):
        _play_sound("beep 2000; msleep 500; beep 2000; msleep 500; beep 2000")


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    buf: bytearray = bytearray()
    while len(buf) < size:
        chunk: bytes = sock.recv(size - len(buf))
        if not chunk:
            raise ConnectionError("WebSocket connection closed")
        buf.extend(chunk)
    return bytes(buf)


def _ws_send_text(sock: socket.socket, text: str) -> None:
    payload: bytes = text.encode("utf-8")
    length: int = len(payload)
    mask_key: bytes = os.urandom(4)

    header: bytearray = bytearray([0x81])
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))

    masked: bytearray = bytearray(length)
    for i in range(length):
        masked[i] = payload[i] ^ mask_key[i & 3]

    sock.sendall(bytes(header) + mask_key + bytes(masked))


def _ws_send_pong(sock: socket.socket, payload: bytes) -> None:
    length: int = len(payload)
    mask_key: bytes = os.urandom(4)
    header: bytes = bytes([0x8A, 0x80 | length])
    masked: bytearray = bytearray(length)
    for i in range(length):
        masked[i] = payload[i] ^ mask_key[i & 3]
    sock.sendall(header + mask_key + bytes(masked))


def _ws_recv_frame(sock: socket.socket) -> Optional[str]:
    hdr: bytes = _recv_exact(sock, 2)
    opcode: int = hdr[0] & 0x0F
    masked: bool = bool(hdr[1] & 0x80)
    length: int = hdr[1] & 0x7F

    if length == 126:
        length = struct.unpack("!H", _recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _recv_exact(sock, 8))[0]

    mask_key: bytes = _recv_exact(sock, 4) if masked else b""
    payload: bytes = _recv_exact(sock, length)

    if masked:
        unmasked: bytearray = bytearray(length)
        for i in range(length):
            unmasked[i] = payload[i] ^ mask_key[i & 3]
        payload = bytes(unmasked)

    if opcode == 0x8:
        raise ConnectionError("WebSocket closed by server")
    if opcode == 0x9:
        _ws_send_pong(sock, payload)
        return None
    if opcode == 0x1:
        return payload.decode("utf-8")
    return None


def _connect_ws() -> socket.socket:
    sock: socket.socket = socket.create_connection((MOONRAKER_HOST, MOONRAKER_PORT), timeout=10)
    key: str = base64.b64encode(os.urandom(16)).decode("ascii")
    request: str = (
        f"GET {MOONRAKER_PATH} HTTP/1.1\r\n"
        f"Host: {MOONRAKER_HOST}:{MOONRAKER_PORT}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    )
    sock.sendall(request.encode("ascii"))

    response: bytearray = bytearray()
    while b"\r\n\r\n" not in response:
        chunk: bytes = sock.recv(1024)
        if not chunk:
            sock.close()
            raise ConnectionError("Handshake failed")
        response.extend(chunk)

    if b"101 Switching Protocols" not in response:
        sock.close()
        raise ConnectionError("WebSocket upgrade rejected")

    sock.settimeout(60.0)
    return sock


def main() -> None:
    log.info("Starting Print Beeper")
    running: bool = True
    active_sock: Optional[socket.socket] = None

    def shutdown(_signum: int, _frame: Optional[FrameType]) -> None:
        nonlocal running
        log.info("Shutting down Print Beeper")
        running = False
        if active_sock is not None:
            try:
                active_sock.close()
            except OSError:
                pass

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    last_state: Optional[str] = None

    while running:
        try:
            active_sock = _connect_ws()
            log.info("Connected to Moonraker WebSocket")

            sub_payload: str = json.dumps({
                "jsonrpc": "2.0",
                "method": "printer.objects.subscribe",
                "params": {
                    "objects": {
                        "print_stats": ["state"]
                    }
                },
                "id": 1,
            })
            _ws_send_text(active_sock, sub_payload)

            while running:
                try:
                    raw_msg: Optional[str] = _ws_recv_frame(active_sock)
                except socket.timeout:
                    continue

                if not raw_msg:
                    continue

                data: dict = json.loads(raw_msg)

                if data.get("id") == 1 and "result" in data:
                    status: dict = data["result"].get("status", {})
                    current: Optional[str] = status.get("print_stats", {}).get("state")
                    if current:
                        last_state = current
                        log.info("Initial state: %s", last_state)

                elif data.get("method") == "notify_status_update":
                    params: list = data.get("params", [])
                    if params and isinstance(params[0], dict):
                        new_state: Optional[str] = params[0].get("print_stats", {}).get("state")
                        if new_state and new_state != last_state:
                            if last_state is not None:
                                handle_state_change(last_state, new_state)
                            last_state = new_state

        except Exception as e:
            if not running:
                break
            log.warning("WebSocket error: %s. Reconnecting in %ds...", e, RECONNECT_DELAY)
            last_state = None
            for _ in range(RECONNECT_DELAY * 10):
                if not running:
                    break
                time.sleep(0.1)
        finally:
            if active_sock is not None:
                try:
                    active_sock.close()
                except OSError:
                    pass
                active_sock = None


if __name__ == "__main__":
    main()
