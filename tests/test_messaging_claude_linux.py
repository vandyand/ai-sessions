import unittest
from unittest.mock import MagicMock, Mock, patch

from ai_sessions.harnesses import messaging_claude as c


class LinuxClaudeTests(unittest.TestCase):
    def test_register_and_send_with_owned_unix_socket(self):
        owner = Mock()
        owner.pid = 42
        owner.name.return_value = "claude"
        owner.create_time.return_value = 1234.5
        owner.cmdline.return_value = ["claude"]
        process = Mock()
        process.parents.return_value = [owner]
        with (
            patch.object(c.sys, "platform", "linux"),
            patch.object(c.psutil, "Process", return_value=process),
            patch(
                "ai_sessions.messaging.store.secure_register",
                side_effect=lambda row, put: put()["status"] == "ok",
            ),
            patch.object(c, "_linux_helper", return_value={"status": "ok"}) as helper,
        ):
            row = c.register(
                {"session_id": "sid"},
                {
                    "CLAUDE_CODE_MESSAGING_TOKEN": "test-canary",
                    "CLAUDE_CODE_MESSAGING_SOCKET": "uds:/tmp/claude.sock",
                    "HOME": "/home/test",
                },
            )
            self.assertEqual(row["address"], "/tmp/claude.sock")
            self.assertEqual(row["home"], "/home/test/.claude")
            result = c.send(row, "hello", "id", {"session_id": "sender"})
            self.assertEqual(result["status"], "submitted")
            self.assertEqual(result["transport"], "claude-native-socket")
            self.assertEqual(helper.call_count, 2)

    def test_linux_rejects_relative_or_foreign_address(self):
        with patch.object(c.sys, "platform", "linux"), patch.object(c, "_linux_helper") as helper:
            for address in ["relative.sock", r"\\.\pipe\x", ""]:
                self.assertIsNone(
                    c.register(
                        {"session_id": "s"},
                        {
                            "CLAUDE_CODE_MESSAGING_TOKEN": "test",
                            "CLAUDE_CODE_MESSAGING_SOCKET": address,
                        },
                    )
                )
            helper.assert_not_called()


class LinuxTransportTests(unittest.TestCase):
    def test_registration_refuses_key_it_cannot_read_and_cleans_it_up(self):
        from ai_sessions.harnesses import messaging_claude_linux as linux

        library = Mock()
        library.add_key.return_value = 42
        with (
            patch.object(linux, "_library", return_value=library),
            patch.object(linux, "_read", side_effect=OSError("private detail")),
        ):
            result = linux.execute(
                {
                    "operation": "store",
                    "vault_name": "ai-sessions-claude-" + "a" * 64,
                    "token": "canary",
                }
            )
        self.assertEqual(result["status"], "unavailable")
        library.keyctl_unlink.assert_called_once_with(42, linux._USER_KEYRING)
        self.assertNotIn("canary", repr(result))

    def test_socket_peer_is_verified_before_reading_key_and_write_failure_is_uncertain(self):
        import struct

        from ai_sessions.harnesses import messaging_claude_linux as linux

        process = Mock()
        process.is_running.return_value = True
        process.create_time.return_value = 12.0
        sock = MagicMock()
        sock.__enter__.return_value = sock
        sock.getsockopt.return_value = struct.pack("3i", 99, 10, 10)
        request = {
            "operation": "send",
            "vault_name": "ai-sessions-claude-" + "a" * 64,
            "address": "/tmp/native.sock",
            "pid": 42,
            "started": 12.0,
            "text": "message",
            "message_id": "m",
            "sender": {},
        }
        with (
            patch.object(linux, "_library"),
            patch.object(linux, "_read", return_value=b"synthetic") as read,
            patch.object(linux.psutil, "Process", return_value=process),
            patch.object(linux.socket, "socket", return_value=sock),
            patch.object(linux.socket, "AF_UNIX", 1, create=True),
            patch.object(linux.socket, "SO_PEERCRED", 17, create=True),
            patch.object(linux.os, "getuid", return_value=10, create=True),
        ):
            self.assertEqual(linux.execute(request)["status"], "unavailable")
            read.assert_not_called()
            sock.getsockopt.return_value = struct.pack("3i", 42, 10, 10)
            sock.sendall.side_effect = OSError("private detail")
            result = linux.execute(request)
            self.assertEqual(result["status"], "uncertain")
            self.assertNotIn("private detail", repr(result))

    def test_fail_closed_on_keyring_error(self):
        from ai_sessions.harnesses import messaging_claude_linux as linux

        with patch.object(linux, "_library", side_effect=OSError("private detail")):
            result = linux.execute(
                {
                    "operation": "store",
                    "vault_name": "ai-sessions-claude-" + "a" * 64,
                    "token": "canary",
                }
            )
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("private detail", repr(result))

    def test_real_keyring_and_socket(self):
        import os
        import socket
        import sys
        import tempfile
        import threading

        import psutil

        if sys.platform != "linux":
            self.skipTest("Linux only")
        from ai_sessions.harnesses import messaging_claude_linux as linux

        name = "ai-sessions-claude-" + __import__("hashlib").sha256(os.urandom(32)).hexdigest()
        try:
            library = linux._library()
            key = library.add_key(b"user", name.encode(), b"probe", 5, linux._USER_KEYRING)
            if key < 0:
                self.skipTest("user keyring unavailable")
            try:
                self.assertEqual(linux._read(library, name), b"probe")
            finally:
                library.keyctl_unlink(key, linux._USER_KEYRING)
        except OSError as exc:
            self.skipTest(f"user keyring unreadable (errno {exc.errno})")
        stored = linux.execute(
            {"operation": "store", "vault_name": name, "token": "synthetic-value"}
        )
        self.assertEqual(stored["status"], "ok", stored.get("reason"))
        self.addCleanup(lambda: linux.execute({"operation": "remove", "vault_name": name}))
        received = []
        with tempfile.TemporaryDirectory() as directory:
            address = os.path.join(directory, "inbox.sock")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(address)
                server.listen()

                def receive():
                    conn, _ = server.accept()
                    with conn:
                        while True:
                            chunk = conn.recv(4096)
                            if not chunk:
                                break
                            received.append(chunk)

                thread = threading.Thread(target=receive)
                thread.start()
                request = {
                    "operation": "send",
                    "vault_name": name,
                    "address": address,
                    "pid": os.getpid(),
                    "started": psutil.Process().create_time(),
                    "text": "hello",
                    "message_id": "m",
                    "sender": {"session_id": "source"},
                }
                result = linux.execute(request)
                thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(result["status"], "submitted", result.get("reason"))
                import json

                auth, message = [json.loads(line) for line in b"".join(received).splitlines()]
                self.assertEqual(auth, {"type": "auth", "token": "synthetic-value"})
                self.assertEqual(message["message"]["content"], "hello")
                self.assertEqual(message["msg_id"], "m")
        self.assertEqual(linux.execute({"operation": "remove", "vault_name": name})["status"], "ok")
