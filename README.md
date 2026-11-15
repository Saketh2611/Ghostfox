# GhostFox

GhostFox is a small Rust command-line tool for creating and launching separate Chromium browser profiles. Each profile has its own browser data directory, so its cookies and other profile data are kept separate from other GhostFox profiles.

## What it does

- Creates, lists, and launches Chromium profiles.
- Sets Chromium's third-party-cookie blocking preference for a profile by default. An existing preference is preserved.
- Can pass an HTTP, HTTPS, or SOCKS5 proxy address to Chromium.

GhostFox does **not** run a proxy server, spoof browser fingerprints, or make browsing anonymous. Without a proxy, Chromium connects directly. With one, the proxy operator handles your connection, and websites can still observe normal browser and device signals.

## Requirements

- Windows
- Rust and Cargo
- Google Chrome or Chromium

GhostFox checks common Chrome and Chromium install locations. If the browser is installed elsewhere, set `CHROME_PATH` to its executable:

```powershell
$env:CHROME_PATH = "C:\path\to\chrome.exe"
```

## Build and start

Open PowerShell in the project directory, then build and create a profile:

```powershell
cargo build --release
cargo run --release -- create my-profile
```

Launch that profile:

```powershell
cargo run --release -- launch my-profile --url "https://example.com"
```

You can also launch the built executable directly:

```powershell
.\target\release\Ghostfox.exe create my-profile
.\target\release\Ghostfox.exe launch my-profile --url "https://example.com"
```

Profiles are stored under `%LOCALAPPDATA%\GhostFox\profiles`. Create a profile before launching it.

## Commands

```text
ghostfox create <name>
ghostfox list
ghostfox launch <name> [--url <url>] [--proxy <address>]
```

Profile names may contain ASCII letters, numbers, hyphens, and underscores, up to 40 characters. The launch URL defaults to `https://example.com`.

To use an already-running or remote proxy, pass its address:

```powershell
cargo run --release -- launch my-profile --proxy "socks5://127.0.0.1:9050"
```

Supported proxy schemes are `http://`, `https://`, and `socks5://`. GhostFox only configures Chromium to use the address; it does not start or verify a proxy server.
