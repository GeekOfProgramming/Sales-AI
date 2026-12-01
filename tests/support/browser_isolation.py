"""
tests/support/browser_isolation.py
Dedicated browser-isolation helper for QA-01D browser acceptance tests.

Controls provided:
1. Launches the installed Playwright Chromium binary using a fresh disposable
   browser context (never launch_persistent_context, never personal profiles,
   never inherited cookies or storage state).
2. Applies layered browser-level network restrictions:
   - --host-resolver-rules mapping all non-loopback hosts to ~NOTFOUND
   - --disable-background-networking, --disable-component-update, --disable-sync
   - service_workers="block"
   - Playwright context.route("**/*", ...) aborting any non-loopback request
     and recording blocked URLs for assertion.
3. Preserves Chromium security defaults (no --no-sandbox, no
   --ignore-certificate-errors, ignore_https_errors=False).
4. Guarantees browser context, browser process, and local loopback server cleanup.

Limitation notice:
Browser-level route interception and Chromium launch flags are layered
application/browser controls and do NOT constitute an OS-level network firewall
or kernel sandbox.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import socket
import threading
import time
from typing import Any, Iterator, Sequence
from urllib.parse import urlparse

import uvicorn


LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

SAFE_CHROMIUM_ISOLATION_ARGS: tuple[str, ...] = (
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-sync",
    "--disable-default-apps",
    "--metrics-recording-only",
    "--no-first-run",
    "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1 , EXCLUDE localhost , EXCLUDE ::1",
)


@dataclass
class IsolatedBrowserSession:
    browser: Any
    context: Any
    browser_version: str
    blocked_urls: list[str] = field(default_factory=list)
    allowed_urls: list[str] = field(default_factory=list)


def is_loopback_or_inline_url(
    url: str,
    *,
    allowed_origins: Sequence[str] = (),
) -> bool:
    """Return True only for inline browser schemes or explicitly allowed loopback HTTP origins."""
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme in {"about", "data", "blob"}:
        return True
    if scheme != "http":
        return False
    host = (parsed.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        return False
    if not allowed_origins:
        return False
    origin = f"{scheme}://{parsed.netloc}".lower()
    normalized_allowed = {o.rstrip("/").lower() for o in allowed_origins}
    return origin in normalized_allowed


@contextmanager
def open_isolated_chromium_context(
    playwright: Any,
    *,
    allowed_origins: Sequence[str] = (),
    headless: bool = True,
) -> Iterator[IsolatedBrowserSession]:
    """
    Launch a fresh disposable Chromium instance and browser context with
    chromium_sandbox=True, layered loopback-only request interception, and
    guaranteed cleanup.
    """
    browser = playwright.chromium.launch(
        headless=headless,
        chromium_sandbox=True,
        args=list(SAFE_CHROMIUM_ISOLATION_ARGS),
    )
    context = None
    blocked_urls: list[str] = []
    allowed_urls: list[str] = []
    try:
        context = browser.new_context(
            service_workers="block",
            ignore_https_errors=False,
        )

        def _intercept(route: Any) -> None:
            req_url = route.request.url
            if is_loopback_or_inline_url(req_url, allowed_origins=allowed_origins):
                allowed_urls.append(req_url)
                route.continue_()
            else:
                blocked_urls.append(req_url)
                route.abort("blockedbyclient")

        context.route("**/*", _intercept)
        yield IsolatedBrowserSession(
            browser=browser,
            context=context,
            browser_version=browser.version,
            blocked_urls=blocked_urls,
            allowed_urls=allowed_urls,
        )
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        try:
            browser.close()
        except Exception:
            pass


def _find_ephemeral_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def run_loopback_asgi_server(app: Any, *, startup_timeout: float = 10.0) -> Iterator[str]:
    """
    Run an ASGI app (e.g. FastAPI) on 127.0.0.1:<ephemeral_port> in a background
    thread and cleanly shut it down on exit.
    """
    port = _find_ephemeral_loopback_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        access_log=False,
        lifespan="on",
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + startup_timeout
    while not server.started:
        if not thread.is_alive():
            raise RuntimeError("Loopback QA ASGI server exited prematurely during startup.")
        if time.monotonic() > deadline:
            server.should_exit = True
            thread.join(timeout=3.0)
            raise TimeoutError("Timed out waiting for loopback QA ASGI server startup.")
        time.sleep(0.05)

    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
