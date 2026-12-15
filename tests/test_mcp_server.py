import importlib.util
import io
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import patch


def read_exact(sock, count):
    data = b""
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise ConnectionError("closed early")
        data += chunk
    return data


class FakeAuthSocks5Upstream:
    """Loopback SOCKS5 server that requires RFC 1929 username/password auth.
    Records each CONNECT target and echoes data back on success."""

    def __init__(self, username, password, connect_reply=0x00):
        self.username = username.encode()
        self.password = password.encode()
        self.connect_reply = connect_reply
        self.requests = []
        self.auth_attempts = []
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def _accept_loop(self):
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        with conn:
            conn.settimeout(5)
            _version, method_count = read_exact(conn, 2)
            methods = read_exact(conn, method_count)
            if 0x02 not in methods:
                conn.sendall(b"\x05\xff")
                return
            conn.sendall(b"\x05\x02")
            read_exact(conn, 1)  # sub-negotiation version
            user = read_exact(conn, read_exact(conn, 1)[0])
            password = read_exact(conn, read_exact(conn, 1)[0])
            self.auth_attempts.append((user, password))
            if (user, password) != (self.username, self.password):
                conn.sendall(b"\x01\x01")
                return
            conn.sendall(b"\x01\x00")

            _version, _command, _reserved, atyp = read_exact(conn, 4)
            if atyp == 0x03:
                host = read_exact(conn, read_exact(conn, 1)[0]).decode()
            elif atyp == 0x01:
                host = socket.inet_ntoa(read_exact(conn, 4))
            else:
                return
            port = struct.unpack(">H", read_exact(conn, 2))[0]
            self.requests.append((host, port))
            conn.sendall(bytes([5, self.connect_reply, 0, 1, 0, 0, 0, 0, 0, 0]))
            if self.connect_reply != 0x00:
                return
            while True:
                data = conn.recv(65536)
                if not data:
                    return
                conn.sendall(data)


def open_relay_connection(relay_port, host, port):
    client = socket.create_connection(("127.0.0.1", relay_port), timeout=5)
    client.sendall(b"\x05\x01\x00")
    if read_exact(client, 2) != b"\x05\x00":
        raise AssertionError("relay did not accept unauthenticated SOCKS5")
    encoded = host.encode()
    client.sendall(b"\x05\x01\x00\x03" + bytes([len(encoded)]) + encoded + struct.pack(">H", port))
    reply = read_exact(client, 10)
    return client, reply[1]


class FakeOptions:
    def __init__(self):
        self.arguments = []
        self.binary_location = None

    def add_argument(self, argument):
        self.arguments.append(argument)


class FakeDriver:
    def __init__(self):
        self.page_load_timeout = None
        self.closed = False

    def set_page_load_timeout(self, timeout):
        self.page_load_timeout = timeout

    def quit(self):
        self.closed = True


class FakeBrowser:
    def __init__(self, *args):
        self.args = args
        self.closed = False

    def call(self, name, arguments):
        return f"{name}: {arguments}"

    def close(self):
        self.closed = True


def load_server():
    webdriver = types.ModuleType("selenium.webdriver")
    webdriver.created_options = []

    def create_options():
        options = FakeOptions()
        webdriver.created_options.append(options)
        return options

    webdriver.ChromeOptions = create_options
    webdriver.Chrome = lambda options: FakeDriver()
    selenium = types.ModuleType("selenium")
    selenium.webdriver = webdriver

    by = types.ModuleType("selenium.webdriver.common.by")
    by.By = types.SimpleNamespace(
        CSS_SELECTOR="css selector",
        XPATH="xpath",
        ID="id",
        NAME="name",
        TAG_NAME="tag name",
        CLASS_NAME="class name",
        LINK_TEXT="link text",
    )
    select = types.ModuleType("selenium.webdriver.support.ui")
    select.Select = object
    exceptions = types.ModuleType("selenium.common.exceptions")
    exceptions.WebDriverException = type("WebDriverException", (Exception,), {})
    modules = {
        "selenium": selenium,
        "selenium.webdriver": webdriver,
        "selenium.webdriver.common": types.ModuleType("selenium.webdriver.common"),
        "selenium.webdriver.common.by": by,
        "selenium.webdriver.support": types.ModuleType("selenium.webdriver.support"),
        "selenium.webdriver.support.ui": select,
        "selenium.common": types.ModuleType("selenium.common"),
        "selenium.common.exceptions": exceptions,
    }

    patcher = patch.dict(sys.modules, modules)
    patcher.start()
    source = Path(__file__).resolve().parents[1] / "mcp_server.py"
    spec = importlib.util.spec_from_file_location("ghostfox_mcp_server_test", source)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    return server, webdriver, patcher


class McpServerTests(unittest.TestCase):
    def setUp(self):
        self.server, self.webdriver, self.module_patch = load_server()

    def tearDown(self):
        self.module_patch.stop()

    def test_selenium_uses_the_selected_chrome_profile_and_proxy(self):
        with tempfile.TemporaryDirectory() as profile_dir:
            browser = self.server.SeleniumBrowser(
                "chrome.exe", profile_dir, "socks5://127.0.0.1:9050"
            )
            options = self.webdriver.created_options[0]
            self.assertEqual(options.binary_location, "chrome.exe")
            self.assertIn(f"--user-data-dir={profile_dir}", options.arguments)
            self.assertIn("--proxy-server=socks5://127.0.0.1:9050", options.arguments)
            self.assertTrue(Path(profile_dir).is_dir())
            browser.close()

    def test_stdio_protocol_lists_tools_and_dispatches_calls(self):
        browser = FakeBrowser()
        self.server.SeleniumBrowser = lambda *args: browser
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "browser_navigate", "arguments": {"url": "https://example.com"}},
            },
            {"jsonrpc": "2.0", "method": "notifications/exit", "params": {}},
        ]
        stdout = io.StringIO()
        with (
            patch.object(sys, "argv", ["mcp_server.py", "--chrome-path", "chrome.exe", "--profile-dir", "profile"]),
            patch.object(sys, "stdin", io.StringIO("\n".join(map(json.dumps, requests)) + "\n")),
            patch.object(sys, "stdout", stdout),
        ):
            self.server.main()

        responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(responses[0]["result"]["protocolVersion"], "2024-11-05")
        tools = responses[1]["result"]["tools"]
        self.assertIn("browser_navigate", {tool["name"] for tool in tools})
        self.assertEqual(
            responses[2]["result"]["content"][0]["text"],
            "browser_navigate: {'url': 'https://example.com'}",
        )
        self.assertTrue(browser.closed)

    def test_relay_authenticates_upstream_and_forwards_domain_connect(self):
        upstream = FakeAuthSocks5Upstream("user-1", "secret-2")
        relay = self.server.Socks5AuthRelay("127.0.0.1", upstream.port, "user-1", "secret-2")
        self.assertEqual(relay._listener.getsockname()[0], "127.0.0.1")

        client, reply_code = open_relay_connection(relay.port, "example.test", 80)
        self.assertEqual(reply_code, 0x00)
        client.sendall(b"ping")
        self.assertEqual(read_exact(client, 4), b"ping")
        client.close()

        self.assertEqual(upstream.requests, [("example.test", 80)])
        self.assertEqual(upstream.auth_attempts, [(b"user-1", b"secret-2")])

    def test_relay_passes_upstream_refusal_code_to_client(self):
        upstream = FakeAuthSocks5Upstream("u", "p", connect_reply=0x05)
        relay = self.server.Socks5AuthRelay("127.0.0.1", upstream.port, "u", "p")

        client, reply_code = open_relay_connection(relay.port, "blocked.test", 443)
        client.close()

        self.assertEqual(reply_code, 0x05)

    def test_relay_reports_wrong_password_as_failure(self):
        upstream = FakeAuthSocks5Upstream("u", "right")
        relay = self.server.Socks5AuthRelay("127.0.0.1", upstream.port, "u", "wrong")

        client, reply_code = open_relay_connection(relay.port, "example.test", 443)
        client.close()

        self.assertEqual(reply_code, 0x01)
        self.assertEqual(upstream.requests, [])

    def test_ensure_window_reattaches_when_user_closed_the_tracked_tab(self):
        exc = self.server.WebDriverException

        class StaleDriver(FakeDriver):
            def __init__(self):
                super().__init__()
                self.window_handles = ["surviving-window"]
                self.switched_to = []
                self.switch_to = types.SimpleNamespace(window=self.switched_to.append)

            @property
            def current_window_handle(self):
                raise exc("no such window: target window already closed")

        driver = StaleDriver()
        self.webdriver.Chrome = lambda options: driver
        with tempfile.TemporaryDirectory() as profile_dir:
            browser = self.server.SeleniumBrowser("chrome.exe", profile_dir, "")
            browser.ensure_window()

        self.assertEqual(driver.switched_to, ["surviving-window"])
        self.assertTrue(driver.closed is False)

    def test_ensure_window_starts_new_chrome_when_no_windows_remain(self):
        exc = self.server.WebDriverException

        class DeadDriver(FakeDriver):
            window_handles = []

            @property
            def current_window_handle(self):
                raise exc("no such window")

        dead = DeadDriver()
        fresh = FakeDriver()
        launches = []

        def launch(options):
            launches.append(options)
            return dead if len(launches) == 1 else fresh

        self.webdriver.Chrome = launch
        with tempfile.TemporaryDirectory() as profile_dir:
            browser = self.server.SeleniumBrowser("chrome.exe", profile_dir, "")
            browser.ensure_window()

        self.assertEqual(len(launches), 2)
        self.assertTrue(dead.closed)
        self.assertIs(browser.driver, fresh)

    def test_main_routes_chrome_through_relay_when_credentials_are_set(self):
        upstream = FakeAuthSocks5Upstream("user", "pass")
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/exit", "params": {}},
        ]
        env = {
            self.server.PROXY_USERNAME_ENV: "user",
            self.server.PROXY_PASSWORD_ENV: "pass",
        }
        with (
            tempfile.TemporaryDirectory() as profile_dir,
            patch.dict(os.environ, env),
            patch.object(
                sys,
                "argv",
                [
                    "mcp_server.py",
                    "--chrome-path", "chrome.exe",
                    "--profile-dir", profile_dir,
                    "--proxy", f"socks5://127.0.0.1:{upstream.port}",
                ],
            ),
            patch.object(sys, "stdin", io.StringIO("\n".join(map(json.dumps, requests)) + "\n")),
            patch.object(sys, "stdout", io.StringIO()),
        ):
            self.server.main()

        proxy_args = [
            argument
            for argument in self.webdriver.created_options[0].arguments
            if argument.startswith("--proxy-server=")
        ]
        self.assertEqual(len(proxy_args), 1)
        self.assertTrue(proxy_args[0].startswith("--proxy-server=socks5://127.0.0.1:"))
        self.assertNotIn(str(upstream.port), proxy_args[0])


if __name__ == "__main__":
    unittest.main()
