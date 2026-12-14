import importlib.util
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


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
    modules = {
        "selenium": selenium,
        "selenium.webdriver": webdriver,
        "selenium.webdriver.common": types.ModuleType("selenium.webdriver.common"),
        "selenium.webdriver.common.by": by,
        "selenium.webdriver.support": types.ModuleType("selenium.webdriver.support"),
        "selenium.webdriver.support.ui": select,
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


if __name__ == "__main__":
    unittest.main()
