#!/usr/bin/env python3
"""Minimal RFC 6455 WebSocket client (stdlib only).

Just enough to talk to a CRG scoreboard's /WS/ endpoint from test tooling:
text frames, masking, ping/pong, close. Not for production use.
"""

import base64
import json
import os
import socket
import struct


class WSError(Exception):
    pass


class MiniWS:
    def __init__(self, host: str, port: int, path: str = "/WS/", timeout: float = 5.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.buf = b""
        key = base64.b64encode(os.urandom(16)).decode()
        handshake = (
            "GET %s HTTP/1.1\r\n"
            "Host: %s:%d\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n" % (path, host, port, key)
        )
        self.sock.sendall(handshake.encode())
        response = self._read_until(b"\r\n\r\n")
        status = response.split(b"\r\n", 1)[0]
        if b"101" not in status:
            raise WSError("handshake failed: %r" % status)

    def _read_until(self, marker: bytes) -> bytes:
        while marker not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WSError("connection closed during handshake")
            self.buf += chunk
        data, self.buf = self.buf.split(marker, 1)
        return data + marker

    def _read_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WSError("connection closed")
            self.buf += chunk
        data, self.buf = self.buf[:n], self.buf[n:]
        return data

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        header = b"\x81"  # FIN + text opcode
        n = len(payload)
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(header + mask + masked)

    def recv_text(self):
        """Return the next text message, or None on clean close."""
        while True:
            b1, b2 = self._read_exact(2)
            opcode = b1 & 0x0F
            length = b2 & 0x7F
            if length == 126:
                (length,) = struct.unpack(">H", self._read_exact(2))
            elif length == 127:
                (length,) = struct.unpack(">Q", self._read_exact(8))
            if b2 & 0x80:  # server frames should be unmasked, but tolerate it
                mask = self._read_exact(4)
                payload = bytes(b ^ mask[i % 4]
                                for i, b in enumerate(self._read_exact(length)))
            else:
                payload = self._read_exact(length)
            if opcode == 0x1:  # text
                return payload.decode("utf-8")
            if opcode == 0x9:  # ping -> pong
                mask = os.urandom(4)
                masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
                self.sock.sendall(bytes([0x8A, 0x80 | len(payload)]) + mask + masked)
                continue
            if opcode == 0x8:  # close
                return None
            # ignore binary/continuation/pong for this tool

    # -------------------------------------------------- CRG-specific helpers

    def register(self, paths) -> None:
        self.send_text(json.dumps({"action": "Register", "paths": list(paths)}))

    def set(self, key, value, flag="") -> None:
        self.send_text(json.dumps(
            {"action": "Set", "key": key, "value": value, "flag": flag}))

    def close(self) -> None:
        try:
            self.sock.sendall(b"\x88\x80" + os.urandom(4))
        except OSError:
            pass
        self.sock.close()
