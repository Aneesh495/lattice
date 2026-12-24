"""
test_pylattice.py: Unit and Wire Integration Tests for Python Client SDK
"""

import copy
import inspect
import socket
import struct
import unittest
from unittest.mock import Mock, patch
from pylattice.client import LatticeClient
from pylattice.wire import CRC32C, WireFrame, Opcode
from pylattice.proxy import GrainProxy


class DummyClient:
    def __init__(self):
        self.seq = 0
        self.last_sent_frame = None

    def next_sequence(self):
        self.seq += 1
        return self.seq

    def send_frame(self, frame):
        self.last_sent_frame = frame
        # Return mock grain reply
        return WireFrame(
            opcode=Opcode.GRAIN_REPLY,
            flags=0,
            sequence_id=frame.sequence_id,
            payload=b'{"balance": 500, "status": "ok"}',
        )


class TestPyLattice(unittest.TestCase):

    def test_client_context_closes_on_normal_and_exceptional_exit(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                client = LatticeClient()
                connection = Mock()
                with patch("pylattice.client.socket.create_connection", return_value=connection) as dial:
                    def use_client():
                        with client as active:
                            self.assertIs(active, client)
                            dial.assert_not_called()
                            active.connect()
                            if fail:
                                raise RuntimeError("application failure")
                    if fail:
                        with self.assertRaisesRegex(RuntimeError, "application failure"):
                            use_client()
                    else:
                        use_client()
                dial.assert_called_once()
                connection.close.assert_called_once()
                self.assertIsNone(client._sock)

    def test_connect_uses_ipv6_address_candidates(self):
        ipv6 = ("2001:db8::10", 9000, 0, 0)
        addresses = [(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ipv6)]
        client = LatticeClient(host="mesh.example")
        with patch("pylattice.client.socket.getaddrinfo", return_value=addresses), \
             patch("pylattice.client.socket.socket") as make_socket:
            client.connect()
        make_socket.assert_called_once_with(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        make_socket.return_value.connect.assert_called_once_with(ipv6)
        client.close()

    def test_socket_timeout_is_explicit_and_does_not_replay_a_request(self):
        client = LatticeClient(timeout=0.25)
        connection = Mock()
        connection.recv.side_effect = TimeoutError("response did not arrive")
        with patch("pylattice.client.socket.create_connection", return_value=connection) as connect:
            with self.assertRaises(TimeoutError):
                client.ping()
        connect.assert_called_once_with(("127.0.0.1", 9000), timeout=0.25)
        connection.sendall.assert_called_once()
        connection.close.assert_called_once_with()

    def test_invalid_socket_timeout_is_rejected_before_connect(self):
        for timeout in (0.0, -1.0, float("nan"), float("inf")):
            with self.subTest(timeout=timeout), self.assertRaisesRegex(ValueError, "positive"):
                LatticeClient(timeout=timeout)

    def test_connect_closes_failed_socket_and_can_retry(self):
        client = LatticeClient()
        with patch("pylattice.client.socket.socket") as make_socket:
            failed = make_socket.return_value
            failed.connect.side_effect = ConnectionRefusedError("test refusal")
            with self.assertRaises(ConnectionRefusedError):
                client.connect()
            failed.close.assert_called_once_with()
            failed.connect.side_effect = None
            client.connect()
            self.assertEqual(make_socket.call_count, 2)

    def test_ping_reconnects_after_eof_without_replaying_the_failed_request(self):
        client = LatticeClient()
        old, fresh = Mock(), Mock()
        truncated = iter([b"LAT"])
        old.recv.side_effect = lambda _count: next(truncated, b"")
        response = WireFrame(Opcode.ACK, flags=0, sequence_id=2, payload=b"").encode()
        fresh.recv.side_effect = [response[:7], response[7:]]
        with patch("pylattice.client.socket.socket", side_effect=[old, fresh]) as make_socket:
            with self.assertRaisesRegex(ConnectionResetError, "receiving frame"):
                client.ping()
            self.assertEqual(make_socket.call_count, 1)
            self.assertTrue(client.ping())
            self.assertEqual(make_socket.call_count, 2)
        old.close.assert_called_once_with()
        old.sendall.assert_called_once()
        fresh.sendall.assert_called_once()

    def test_reply_header_must_be_valid_before_reading_payload(self):
        for header in (
            struct.pack(">4sBBHQII", b"NOPE", 1, 3, 0, 1, 1, 0),
            struct.pack(">4sBBHQII", b"LATX", 2, 3, 0, 1, 1, 0),
            struct.pack(">4sBBHQII", b"LATX", 1, 3, 0, 1, 16777217, 0),
        ):
            with self.subTest(header=header):
                connection = Mock()
                connection.recv.side_effect = [header, TimeoutError("unwanted payload read")]
                client = LatticeClient()
                with patch("pylattice.client.socket.create_connection", return_value=connection):
                    with self.assertRaises(ValueError):
                        client.ping()
                connection.recv.assert_called_once_with(24)
                connection.close.assert_called_once()
                self.assertIsNone(client._sock)

    def test_invalid_crc_or_sequence_disconnects_without_retry(self):
        for wrong in (
            WireFrame(Opcode.ACK, 0, 2, b"").encode(),
            WireFrame(Opcode.ACK, 0, 1, b"X").encode()[:-1] + b"Y",
        ):
            with self.subTest(wrong=wrong):
                first, second = Mock(), Mock()
                first.recv.side_effect = [wrong[:24], wrong[24:]]
                second.recv.return_value = WireFrame(Opcode.ACK, 0, 2, b"").encode()
                client = LatticeClient()
                with patch("pylattice.client.socket.create_connection", side_effect=[first, second]):
                    with self.assertRaises(ValueError):
                        client.ping()
                    self.assertIsNone(client._sock)
                    self.assertTrue(client.ping())
                first.close.assert_called_once()
                first.sendall.assert_called_once()
                second.sendall.assert_called_once()

    def test_wire_payload_length_limit_matches_spec(self):
        malformed = struct.pack(">4sBBHQII", b"LATX", 1, 3, 0, 1, 16777217, 0)
        with self.assertRaisesRegex(ValueError, "payload length"):
            WireFrame.decode(malformed)
        with self.assertRaisesRegex(ValueError, "payload length"):
            WireFrame(Opcode.ACK, 0, 1, bytes(16777217)).encode()

    def test_crc32c_standard_rfc_vector(self):
        data = b"123456789"
        crc = CRC32C.checksum(data)
        self.assertEqual(crc, 0xE3069283)

    def test_crc32c_corruption_detection(self):
        data = b"Lattice Distributed Object Graph"
        crc1 = CRC32C.checksum(data)
        corrupted = bytearray(data)
        corrupted[0] ^= 0x01
        crc2 = CRC32C.checksum(bytes(corrupted))
        self.assertNotEqual(crc1, crc2)

    def test_wire_frame_encode_decode(self):
        payload = b"Hello from Python client"
        frame = WireFrame(
            opcode=Opcode.GRAIN_MESSAGE,
            flags=0,
            sequence_id=42000,
            payload=payload,
        )
        encoded = frame.encode()
        self.assertEqual(len(encoded), 24 + len(payload))

        decoded, consumed = WireFrame.decode(encoded)
        self.assertEqual(consumed, len(encoded))
        self.assertEqual(decoded.opcode, Opcode.GRAIN_MESSAGE)
        self.assertEqual(decoded.sequence_id, 42000)
        self.assertEqual(decoded.payload, payload)
        self.assertEqual(decoded.checksum, frame.checksum)

    def test_wire_frame_corruption_rejected(self):
        payload = b"Immutable state"
        frame = WireFrame(Opcode.HEARTBEAT, 0, 1, payload)
        encoded = bytearray(frame.encode())
        # Corrupt one payload byte
        encoded[-1] ^= 0xFF
        with self.assertRaises(ValueError):
            WireFrame.decode(bytes(encoded))

    def test_nonfinite_grain_argument_does_not_use_the_transport(self):
        client = DummyClient()
        proxy = GrainProxy(client, "Example", "key")
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "JSON compliant"):
                proxy.echo({"values": [value]})
        self.assertIsNone(client.last_sent_frame)
        self.assertEqual(client.seq, 0)
        self.assertEqual(proxy.echo({"values": [1.25]})["status"], "ok")

    def test_grain_proxy_python_introspection_does_not_wrap(self):
        client = DummyClient()
        proxy = GrainProxy(client, "Example", "key")
        self.assertIs(inspect.unwrap(proxy), proxy)
        self.assertIsNone(client.last_sent_frame)

    def test_grain_proxy_copy_stays_local(self):
        client = DummyClient()
        proxy = GrainProxy(client, "Example", "key")
        duplicate = copy.deepcopy(proxy)
        self.assertIsNone(client.last_sent_frame)
        self.assertIsInstance(duplicate, GrainProxy)
        self.assertEqual(duplicate.grain_id, proxy.grain_id)

    def test_copy_of_real_client_proxy_keeps_live_client_without_connecting(self):
        client = LatticeClient()
        proxy = client.grain("Example", "key")
        with patch("pylattice.client.socket.create_connection") as connect:
            duplicate = copy.deepcopy(proxy)
            connect.assert_not_called()
        self.assertIsNot(duplicate, proxy)
        self.assertIs(duplicate._client, client)
        self.assertEqual(duplicate.grain_id, "Example/key")

    def test_grain_proxy_dynamic_invocation(self):
        client = DummyClient()
        proxy = GrainProxy(client, "BankAccount", "acc-500")

        res = proxy.deposit(200)
        self.assertEqual(res, {"balance": 500, "status": "ok"})
        self.assertEqual(client.last_sent_frame.opcode, Opcode.GRAIN_MESSAGE)
        self.assertIn(b"BankAccount", client.last_sent_frame.payload)
        self.assertIn(b"deposit", client.last_sent_frame.payload)


if __name__ == "__main__":
    unittest.main()
