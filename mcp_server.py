import argparse
import json
import logging
import os
import socket
import struct
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import Select

logging.basicConfig(stream=sys.stderr, level=logging.INFO)

PROTOCOL_VERSION = "2024-11-05"
MAX_TEXT_LENGTH = 20000
PROXY_USERNAME_ENV = "GHOSTFOX_PROXY_USERNAME"
PROXY_PASSWORD_ENV = "GHOSTFOX_PROXY_PASSWORD"
RELAY_TIMEOUT_SECONDS = 20
SOCKS_VERSION = 5
SOCKS_AUTH_NONE = 0x00
SOCKS_AUTH_USER_PASS = 0x02
SOCKS_AUTH_NO_ACCEPTABLE = 0xFF
SOCKS_CMD_CONNECT = 0x01
SOCKS_REPLY_SUCCESS = 0x00
SOCKS_REPLY_FAILURE = 0x01
SOCKS_REPLY_COMMAND_NOT_SUPPORTED = 0x07
SOCKS_REPLY_ADDRESS_NOT_SUPPORTED = 0x08
LOCATORS = {
    "css": By.CSS_SELECTOR,
    "xpath": By.XPATH,
    "id": By.ID,
    "name": By.NAME,
    "tag": By.TAG_NAME,
    "class": By.CLASS_NAME,
    "link_text": By.LINK_TEXT,
}

TOOLS = [
    {
        "name": "browser_navigate",
        "description": "Open an HTTP or HTTPS URL in the GhostFox browser.",
        "inputSchema": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "URL to open"}},
            "required": ["url"],
        },
    },
    {
        "name": "browser_page_info",
        "description": "Get the current page URL, title, and visible text.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "browser_find",
        "description": "Find matching elements and return their visible text and common attributes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "selector": {"type": "string"},
                "by": {
                    "type": "string",
                    "enum": ["css", "xpath", "id", "name", "tag", "class", "link_text"],
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "required": ["selector"],
        },
    },
    {
        "name": "browser_click",
        "description": "Click the first matching element.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "selector": {"type": "string"},
                "by": {
                    "type": "string",
                    "enum": ["css", "xpath", "id", "name", "tag", "class", "link_text"],
                },
            },
            "required": ["selector"],
        },
    },
    {
        "name": "browser_type",
        "description": "Type text into a matching input or editable element.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "selector": {"type": "string"},
                "text": {"type": "string"},
                "by": {
                    "type": "string",
                    "enum": ["css", "xpath", "id", "name", "tag", "class", "link_text"],
                },
                "clear_first": {"type": "boolean"},
            },
            "required": ["selector", "text"],
        },
    },
    {
        "name": "browser_select",
        "description": "Select an option in a native HTML select element by visible text or value.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "selector": {"type": "string"},
                "value": {"type": "string"},
                "by": {
                    "type": "string",
                    "enum": ["css", "xpath", "id", "name", "tag", "class", "link_text"],
                },
                "match_by": {"type": "string", "enum": ["text", "value"]},
            },
            "required": ["selector", "value"],
        },
    },
    {
        "name": "browser_scroll",
        "description": "Scroll the current page vertically.",
        "inputSchema": {
            "type": "object",
            "properties": {"delta_y": {"type": "integer"}},
            "required": ["delta_y"],
        },
    },
    {
        "name": "browser_wait",
        "description": "Wait briefly for page content to update.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "seconds": {"type": "number", "minimum": 0, "maximum": 30}
            },
            "required": ["seconds"],
        },
    },
    {
        "name": "browser_back",
        "description": "Navigate back one page in browser history.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class SocksError(Exception):
    """A SOCKS5 failure; reply_code is passed back to the client unchanged."""

    def __init__(self, reply_code, message):
        super().__init__(message)
        self.reply_code = reply_code


def recv_exact(sock, count):
    data = bytearray()
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise ConnectionError("connection closed during SOCKS5 handshake")
        data.extend(chunk)
    return bytes(data)


def read_socks_address(sock, atyp):
    """Read a SOCKS5 address and return its raw bytes, length prefix included for domains."""
    if atyp == 0x01:
        return recv_exact(sock, 4)
    if atyp == 0x04:
        return recv_exact(sock, 16)
    if atyp == 0x03:
        length = recv_exact(sock, 1)
        return length + recv_exact(sock, length[0])
    raise SocksError(SOCKS_REPLY_ADDRESS_NOT_SUPPORTED, f"unsupported address type {atyp}")


def socks_reply(reply_code):
    # Bound address is reported as 0.0.0.0:0; Chrome does not use it.
    return bytes([SOCKS_VERSION, reply_code, 0x00, 0x01, 0, 0, 0, 0, 0, 0])


def pipe(source, destination):
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            destination.sendall(data)
    except OSError:
        pass
    for sock in (source, destination):
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class Socks5AuthRelay:
    """Local SOCKS5 server without authentication that forwards to an upstream
    SOCKS5 proxy requiring username/password (RFC 1929). Chrome cannot send
    SOCKS5 credentials itself, so it connects here instead. Bound to loopback only.
    Credentials are never logged."""

    def __init__(self, upstream_host, upstream_port, username, password):
        username_bytes = username.encode("utf-8")
        password_bytes = password.encode("utf-8")
        if not username_bytes or len(username_bytes) > 255 or len(password_bytes) > 255:
            raise ValueError("Proxy username must be 1-255 bytes and password 255 bytes or fewer.")
        self._upstream = (upstream_host, upstream_port)
        self._username = username_bytes
        self._password = password_bytes
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept_loop, name="proxy-relay", daemon=True).start()

    def _accept_loop(self):
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._handle_client, args=(client,), daemon=True).start()

    def _handle_client(self, client):
        upstream = None
        try:
            client.settimeout(RELAY_TIMEOUT_SECONDS)
            atyp, address, port = self._read_client_request(client)
            upstream = self._connect_upstream(atyp, address, port)
            client.sendall(socks_reply(SOCKS_REPLY_SUCCESS))
            client.settimeout(None)
            upstream.settimeout(None)
        except SocksError as error:
            logging.warning("Proxy relay refused a connection: %s", error)
            try:
                client.sendall(socks_reply(error.reply_code))
            except OSError:
                pass
            self._close(client, upstream)
            return
        except OSError as error:
            logging.warning("Proxy relay connection failed: %s", error)
            self._close(client, upstream)
            return

        downstream = threading.Thread(target=pipe, args=(upstream, client), daemon=True)
        downstream.start()
        pipe(client, upstream)
        downstream.join()
        self._close(client, upstream)

    def _read_client_request(self, client):
        version, method_count = recv_exact(client, 2)
        methods = recv_exact(client, method_count)
        if version != SOCKS_VERSION or SOCKS_AUTH_NONE not in methods:
            client.sendall(bytes([SOCKS_VERSION, SOCKS_AUTH_NO_ACCEPTABLE]))
            raise ConnectionError("client did not offer unauthenticated SOCKS5")
        client.sendall(bytes([SOCKS_VERSION, SOCKS_AUTH_NONE]))

        version, command, _reserved, atyp = recv_exact(client, 4)
        if version != SOCKS_VERSION:
            raise ConnectionError("client sent a non-SOCKS5 request")
        if command != SOCKS_CMD_CONNECT:
            raise SocksError(SOCKS_REPLY_COMMAND_NOT_SUPPORTED, "only CONNECT is supported")
        address = read_socks_address(client, atyp)
        port = recv_exact(client, 2)
        return atyp, address, port

    def _connect_upstream(self, atyp, address, port):
        sock = socket.create_connection(self._upstream, timeout=RELAY_TIMEOUT_SECONDS)
        try:
            sock.sendall(bytes([SOCKS_VERSION, 2, SOCKS_AUTH_NONE, SOCKS_AUTH_USER_PASS]))
            version, method = recv_exact(sock, 2)
            if version != SOCKS_VERSION:
                raise ConnectionError("upstream is not a SOCKS5 proxy")
            if method == SOCKS_AUTH_USER_PASS:
                sock.sendall(
                    bytes([0x01, len(self._username)])
                    + self._username
                    + bytes([len(self._password)])
                    + self._password
                )
                _auth_version, status = recv_exact(sock, 2)
                if status != 0x00:
                    raise SocksError(
                        SOCKS_REPLY_FAILURE,
                        "upstream proxy rejected the username or password",
                    )
            elif method != SOCKS_AUTH_NONE:
                raise SocksError(
                    SOCKS_REPLY_FAILURE,
                    "upstream proxy requires an unsupported authentication method",
                )

            sock.sendall(bytes([SOCKS_VERSION, SOCKS_CMD_CONNECT, 0x00, atyp]) + address + port)
            reply_version, reply, _reserved, reply_atyp = recv_exact(sock, 4)
            if reply_version != SOCKS_VERSION:
                raise ConnectionError("upstream sent a malformed reply")
            read_socks_address(sock, reply_atyp)
            recv_exact(sock, 2)
            if reply != SOCKS_REPLY_SUCCESS:
                raise SocksError(reply, f"upstream proxy refused the connection (code {reply})")
            return sock
        except BaseException:
            sock.close()
            raise

    @staticmethod
    def _close(client, upstream):
        for sock in (client, upstream):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


def send(message):
    sys.stdout.write(json.dumps(message, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def text_result(text, is_error=False):
    return {
        "content": [{"type": "text", "text": str(text)[:MAX_TEXT_LENGTH]}],
        "isError": is_error,
    }


class SeleniumBrowser:
    def __init__(self, chrome_path, profile_dir, proxy):
        profile = Path(profile_dir)
        profile.mkdir(parents=True, exist_ok=True)
        options = webdriver.ChromeOptions()
        options.binary_location = chrome_path
        options.add_argument(f"--user-data-dir={profile}")
        options.add_argument("--no-first-run")
        options.add_argument("--no-default-browser-check")
        if proxy:
            options.add_argument(f"--proxy-server={proxy}")
        logging.info("Starting Chrome with profile %s", profile)
        self._options = options
        self.driver = webdriver.Chrome(options=options)
        self.driver.set_page_load_timeout(60)

    def ensure_window(self):
        """Re-attach if the window we were using was closed or replaced.

        Chromedriver keeps a stale handle after the user closes or replaces a tab,
        and every later call would fail with "no such window"."""
        try:
            self.driver.current_window_handle
            return
        except WebDriverException:
            logging.info("The browser window we were using is gone; re-attaching")

        try:
            handles = self.driver.window_handles
        except WebDriverException:
            handles = []
        if handles:
            self.driver.switch_to.window(handles[-1])
            return

        logging.info("No browser windows are open; starting a new Chrome with the same profile")
        try:
            self.driver.quit()
        except WebDriverException:
            pass
        self.driver = webdriver.Chrome(options=self._options)
        self.driver.set_page_load_timeout(60)

    def locate(self, selector, by):
        locator = LOCATORS.get(by or "css")
        if locator is None:
            raise ValueError(f"Unsupported locator type: {by}")
        return self.driver.find_element(locator, selector)

    def call(self, name, args):
        self.ensure_window()

        if name == "browser_navigate":
            url = args.get("url", "")
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError("URL must be a complete http:// or https:// address.")
            self.driver.get(url)
            return f"Opened {self.driver.current_url}"

        if name == "browser_page_info":
            return json.dumps(
                {
                    "url": self.driver.current_url,
                    "title": self.driver.title,
                    "text": self.driver.find_element("tag name", "body").text[:MAX_TEXT_LENGTH],
                },
                ensure_ascii=False,
            )

        if name == "browser_find":
            locator = LOCATORS.get(args.get("by", "css"))
            if locator is None:
                raise ValueError(f"Unsupported locator type: {args.get('by')}")
            limit = max(1, min(int(args.get("limit", 20)), 50))
            found = self.driver.find_elements(locator, args["selector"])[:limit]
            return json.dumps(
                [
                    {
                        "tag": element.tag_name,
                        "text": element.text[:1000],
                        "href": element.get_attribute("href"),
                        "aria_label": element.get_attribute("aria-label"),
                        "placeholder": element.get_attribute("placeholder"),
                        "type": element.get_attribute("type"),
                    }
                    for element in found
                ],
                ensure_ascii=False,
            )

        if name == "browser_click":
            self.locate(args["selector"], args.get("by", "css")).click()
            return "Clicked the matching element."

        if name == "browser_type":
            element = self.locate(args["selector"], args.get("by", "css"))
            if args.get("clear_first", True):
                element.clear()
            element.send_keys(args["text"])
            return "Text entered."

        if name == "browser_select":
            dropdown = Select(self.locate(args["selector"], args.get("by", "css")))
            if args.get("match_by", "text") == "value":
                dropdown.select_by_value(args["value"])
            else:
                dropdown.select_by_visible_text(args["value"])
            return "Selected the option."

        if name == "browser_scroll":
            delta_y = max(-10000, min(int(args["delta_y"]), 10000))
            self.driver.execute_script("window.scrollBy(0, arguments[0]);", delta_y)
            return "Scrolled the page."

        if name == "browser_wait":
            seconds = max(0.0, min(float(args["seconds"]), 30.0))
            time.sleep(seconds)
            return f"Waited {seconds:g} seconds."

        if name == "browser_back":
            self.driver.back()
            return "Navigated back."

        raise ValueError(f"Unknown browser tool: {name}")

    def close(self):
        self.driver.quit()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome-path", required=True)
    parser.add_argument("--profile-dir", required=True)
    parser.add_argument("--proxy", default="")
    args = parser.parse_args()

    browser = None
    relay = None
    try:
        try:
            proxy = args.proxy
            username = os.environ.get(PROXY_USERNAME_ENV, "")
            if proxy and username:
                parsed = urlparse(proxy)
                if parsed.scheme != "socks5" or not parsed.hostname or not parsed.port:
                    raise ValueError("Proxy credentials require a socks5:// proxy with a host and port.")
                relay = Socks5AuthRelay(
                    parsed.hostname,
                    parsed.port,
                    username,
                    os.environ.get(PROXY_PASSWORD_ENV, ""),
                )
                proxy = f"socks5://127.0.0.1:{relay.port}"
                logging.info("Routing Chrome through local authenticated relay on port %s", relay.port)
            browser = SeleniumBrowser(args.chrome_path, args.profile_dir, proxy)
        except Exception as error:
            logging.exception("Could not start Selenium Chrome")
            first_request = sys.stdin.readline()
            if first_request:
                request = json.loads(first_request)
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": request.get("id"),
                        "error": {"code": -32000, "message": str(error)},
                    }
                )
            return 1

        for line in sys.stdin:
            request_id = None
            try:
                request = json.loads(line)
                method = request.get("method")
                request_id = request.get("id")
                if method == "notifications/initialized":
                    continue
                if method == "notifications/exit":
                    break
                if method == "initialize":
                    send(
                        {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "result": {
                                "protocolVersion": PROTOCOL_VERSION,
                                "capabilities": {"tools": {"listChanged": False}},
                                "serverInfo": {
                                    "name": "ghostfox-selenium",
                                    "version": "0.1.0",
                                },
                            },
                        }
                    )
                elif method == "ping":
                    send({"jsonrpc": "2.0", "id": request_id, "result": {}})
                elif method == "tools/list":
                    send(
                        {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "result": {"tools": TOOLS},
                        }
                    )
                elif method == "tools/call":
                    params = request.get("params", {})
                    try:
                        result = browser.call(
                            params.get("name", ""), params.get("arguments", {})
                        )
                        result = text_result(result)
                    except Exception as error:
                        logging.exception("Browser tool failed")
                        result = text_result(error, is_error=True)
                    send({"jsonrpc": "2.0", "id": request_id, "result": result})
                elif request_id is not None:
                    send(
                        {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "error": {
                                "code": -32601,
                                "message": f"Unknown MCP method: {method}",
                            },
                        }
                    )
            except Exception as error:
                logging.exception("MCP request failed")
                if request_id is not None:
                    send(
                        {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "error": {"code": -32603, "message": str(error)},
                        }
                    )
    finally:
        if browser is not None:
            browser.close()


if __name__ == "__main__":
    main()
