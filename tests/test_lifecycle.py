import os
import socket
import sys
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from cvdeploy import lifecycle  # noqa: E402


class PortProbeTest(unittest.TestCase):
    def test_listening_port_is_busy(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = listener.getsockname()[1]
            self.assertFalse(lifecycle._port_free(port))
        finally:
            listener.close()

    def test_time_wait_port_is_free(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # curvine (tokio) listens with SO_REUSEADDR; accepted sockets inherit
        # it, and only then may a probe socket with reuse bind to TIME_WAIT.
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        client = socket.create_connection(("127.0.0.1", port))
        accepted, _ = listener.accept()
        # The server side closes first, so the port stays in TIME_WAIT.
        accepted.close()
        client.close()
        listener.close()
        # Wait out the FIN_WAIT_2 -> TIME_WAIT transition; TIME_WAIT itself
        # lasts ~60s, far longer than this poll window.
        deadline = time.time() + 2.0
        while time.time() < deadline and not lifecycle._port_free(port):
            time.sleep(0.05)
        self.assertTrue(lifecycle._port_free(port))


if __name__ == "__main__":
    unittest.main()
