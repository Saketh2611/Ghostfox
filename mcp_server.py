import argparse
import json
import logging
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import Select

logging.basicConfig(stream=sys.stderr, level=logging.INFO)

PROTOCOL_VERSION = "2024-11-05"
MAX_TEXT_LENGTH = 20000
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
        self.driver = webdriver.Chrome(options=options)
        self.driver.set_page_load_timeout(60)

    def locate(self, selector, by):
        locator = LOCATORS.get(by or "css")
        if locator is None:
            raise ValueError(f"Unsupported locator type: {by}")
        return self.driver.find_element(locator, selector)

    def call(self, name, args):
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
    try:
        try:
            browser = SeleniumBrowser(args.chrome_path, args.profile_dir, args.proxy)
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
