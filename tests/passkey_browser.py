"""Exercise native WebAuthn in a loopback-only Chromium fixture.

A Playwright route fulfills the HTTPS top-level document at PASSKEY_ORIGIN
before any DNS lookup or TLS connection. Chromium therefore uses its secure
origin checks with no certificate exemption. All other page requests are
aborted. A closed loopback proxy and disabled background networking constrain
the browser's own network traffic. Each device has its own off-the-record
context, page and CDP virtual platform authenticator; keys stay in Chromium.
"""

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import socket

from playwright.sync_api import BrowserContext, Page, sync_playwright


PASSKEY_ORIGIN = "https://localhost:9443"


@dataclass
class _Device:
    context: BrowserContext
    page: Page


class PasskeyBrowser:
    origin = PASSKEY_ORIGIN

    def __init__(self, browser):
        self._browser = browser
        self.version = browser.version
        self._devices = []
        self._created = 0
        self._assertions = 0

    def counts(self):
        return {"devices": len(self._devices), "created": self._created, "assertions": self._assertions}

    def new_device(self):
        if len(self._devices) >= 32:
            raise ValueError("too many passkey fixture devices")
        context = self._browser.new_context(service_workers="block")

        def intercept(route):
            request = route.request
            if request.method == "GET" and request.url == self.origin + "/" and request.resource_type == "document":
                route.fulfill(status=200, content_type="text/html; charset=utf-8",
                              headers={"Content-Security-Policy": "default-src 'none'"},
                              body="<!doctype html><meta charset=utf-8><title>Local passkey test</title>")
            else:
                route.abort("blockedbyclient")

        try:
            context.route("**/*", intercept)
            page = context.new_page()
            page.goto(self.origin + "/", wait_until="domcontentloaded", timeout=8000)
            if not page.evaluate("""origin => location.origin === origin && isSecureContext &&
                typeof PublicKeyCredential.parseCreationOptionsFromJSON === 'function' &&
                typeof PublicKeyCredential.parseRequestOptionsFromJSON === 'function' &&
                typeof PublicKeyCredential.prototype.toJSON === 'function'""", self.origin):
                raise RuntimeError("Chromium requires WebAuthn JSON APIs in a secure context")
            session = context.new_cdp_session(page)
            session.send("WebAuthn.enable", {"enableUI": False})
            session.send("WebAuthn.addVirtualAuthenticator", {"options": {
                "protocol": "ctap2", "ctap2Version": "ctap2_1", "transport": "internal",
                "hasResidentKey": True, "hasUserVerification": True,
                "isUserVerified": True, "automaticPresenceSimulation": True,
            }})
        except BaseException:
            context.close()
            raise
        device = len(self._devices)
        self._devices.append(_Device(context, page))
        return device

    def _perform(self, device, options, operation):
        if type(device) is not int or not 0 <= device < len(self._devices):
            raise ValueError("unknown passkey fixture device")
        if not isinstance(options, dict) or not isinstance(options.get("publicKey"), dict):
            raise ValueError("expected the backend WebAuthn options object")
        page = self._devices[device].page
        page.bring_to_front()
        return page.evaluate("""async ({operation, options}) => {
            const signal = AbortSignal.timeout(10000);
            const credential = operation === 'create'
                ? await navigator.credentials.create({
                    publicKey: PublicKeyCredential.parseCreationOptionsFromJSON(options), signal})
                : await navigator.credentials.get({
                    publicKey: PublicKeyCredential.parseRequestOptionsFromJSON(options), signal});
            return credential.toJSON();
        }""", {"operation": operation, "options": options["publicKey"]})

    def create(self, device, options):
        result = self._perform(device, options, "create")
        self._created += 1
        return result

    def get(self, device, options):
        result = self._perform(device, options, "get")
        self._assertions += 1
        return result


@contextmanager
def passkey_browser(chromium_path):
    binary = Path(chromium_path).resolve(strict=True)
    # Reserve a port without listening: background connections can only target
    # this closed loopback socket while the test owns it.
    with socket.socket() as blocked, sync_playwright() as playwright:
        blocked.bind(("127.0.0.1", 0))
        port = blocked.getsockname()[1]
        browser = playwright.chromium.launch(
            executable_path=str(binary), headless=True,
            args=["--disable-background-networking", "--disable-component-update", "--disable-quic",
                  "--host-resolver-rules=MAP * ~NOTFOUND",
                  f"--proxy-server=http://127.0.0.1:{port}", "--proxy-bypass-list=<-loopback>"],
        )
        try:
            yield PasskeyBrowser(browser)
        finally:
            browser.close()
