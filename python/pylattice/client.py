"""
client.py: Client Connection and Grain Factory for Lattice Clusters
"""

import math
import socket
import threading
from typing import Optional
from .wire import WireFrame, Opcode, HEADER_SIZE
from .proxy import GrainProxy


class LatticeClient:
    def __init__(self, host: str = "127.0.0.1", port: int = 9000, *, timeout: Optional[float] = None):
        """Optional socket timeout in seconds; by default keep the socket library policy."""
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("socket timeout must be finite and positive")
        self._timeout = timeout
        self.host = host
        self.port = port
        self._sock: Optional[socket.socket] = None
        self._seq = 0
        self._lock = threading.Lock()

    def __enter__(self) -> "LatticeClient":
        """Keep the lazy connection policy inside the client context."""
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def next_sequence(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def connect(self):
        with self._lock:
            self._connect_locked()

    def _connect_locked(self):
        if self._sock is None:
            # Use the resolver's address families and close failed candidates
            # before trying the next endpoint. Never replay a connected write.
            address = (self.host, self.port)
            if self._timeout is None:
                self._sock = socket.create_connection(address)
            else:
                self._sock = socket.create_connection(address, timeout=self._timeout)

    def close(self):
        with self._lock:
            self._close_locked()

    def _close_locked(self):
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            finally:
                self._sock = None

    def send_frame(self, frame: WireFrame) -> WireFrame:
        encoded = frame.encode()
        with self._lock:
            self._connect_locked()
            assert self._sock is not None
            try:
                self._sock.sendall(encoded)
                header_bytes = self._recv_exact(HEADER_SIZE)
                payload_len = WireFrame.payload_length(header_bytes)
                payload_bytes = self._recv_exact(payload_len) if payload_len > 0 else b""
                reply, _ = WireFrame.decode(header_bytes + payload_bytes)
                if reply.sequence_id != frame.sequence_id:
                    raise ValueError("Reply sequence does not match request")
                return reply
            except (OSError, ValueError):
                # This request may have reached the server. Do not replay it.
                self._close_locked()
                raise


    def _recv_exact(self, count: int) -> bytes:
        buf = bytearray()
        while len(buf) < count:
            assert self._sock is not None
            chunk = self._sock.recv(count - len(buf))
            if not chunk:
                raise ConnectionResetError("Connection closed while receiving frame")
            buf.extend(chunk)
        return bytes(buf)

    def ping(self) -> bool:
        frame = WireFrame(
            opcode=Opcode.HEARTBEAT,
            flags=0,
            sequence_id=self.next_sequence(),
            payload=b"PING",
        )
        reply = self.send_frame(frame)
        return reply.opcode == Opcode.ACK

    def grain(self, grain_type: str, key: str) -> GrainProxy:
        return GrainProxy(self, grain_type, key)
