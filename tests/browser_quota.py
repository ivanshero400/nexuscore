#!/usr/bin/env python3
"""Read a throttled project's retry delay from a separate, allowlisted browser origin."""
import argparse
from contextlib import closing, contextmanager, redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
from pathlib import Path
import sys
from threading import Thread

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
from server import Console, NexusClient

from local_client import Api, Project
from run_database_recovery import executable, private_database_core


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<!doctype html><title>Quota test</title>")

    def log_message(self, *_):
        pass


@contextmanager
def origin():
    with ThreadingHTTPServer(("127.0.0.1", 0), Page) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


FETCH = """async ({url, key}) => {
    try {
        const response = await fetch(url, {headers: {Authorization: 'Bearer ' + key}});
        const body = await response.json();
        return [response.status, response.headers.get('Retry-After'), body.error?.code ?? null];
    } catch (error) {
        return [error.name];
    }
}"""


def run(core, chromium):
    with origin() as allowed, origin() as unlisted, private_database_core(core, cors_origin=allowed) as fixture:
        project = Project(fixture.base, fixture.admin, "browser-quota")
        with closing(project.editor), closing(project.deploy), closing(Api(fixture.base, fixture.admin)) as root:
            project.provision({"resources":[{"name":"items", "fields":[{"name":"label","type":"text"}]}]})
            with closing(project.issue("reader")) as reader, sync_playwright() as playwright:
                browser = playwright.chromium.launch(executable_path=chromium, headless=True)
                try:
                    page = browser.new_page()
                    details = {"url":fixture.base + project.data("items"), "key":reader.token}
                    page.goto(allowed)
                    assert page.evaluate(FETCH, details) == [200, None, None]
                    before = project.editor.call("GET", project.path + "/metrics")
                    root.call("PATCH", project.path, {"rate_limit_per_minute":1})
                    assert page.evaluate(FETCH, details) == [429, "60", "rate_limited"]
                    page.goto(unlisted)
                    assert page.evaluate(FETCH, details) == ["TypeError"]
                    root.call("PATCH", project.path, {"rate_limit_per_minute":before["rate_limit_per_minute"]})
                    after = project.editor.call("GET", project.path + "/metrics")
                    assert after["rate_limited_since_start"] == before["rate_limited_since_start"] + 1
                    project_id = project.path.rsplit("/", 1)[1]
                    with redirect_stderr(StringIO()):
                        console = Console(("127.0.0.1", 0), NexusClient(fixture.base, project_id, project.editor.token))
                    with console:
                        thread = Thread(target=console.serve_forever)
                        thread.start()
                        try:
                            page.goto(console.origin)
                            page.get_by_label("Single-use console code").fill(console.code)
                            page.get_by_role("button", name="Open project").click()
                            page.get_by_role("link", name="Performance", exact=True).click()
                            row = page.get_by_role("row").filter(has_text="Project quota rejections")
                            row.get_by_role("cell", name="1", exact=True).wait_for(timeout=5000)
                        finally:
                            console.shutdown()
                            thread.join()
                    return {"console_displayed_denials":1, "chromium":browser.version, "allowed_cross_origin_status":429,
                            "readable_retry_after_seconds":60, "unlisted_fetch":"TypeError",
                            "project_quota_denials":1}
                finally:
                    browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=executable, required=True)
    parser.add_argument("--chromium", type=executable, required=True)
    args = parser.parse_args()
    print(json.dumps(run(args.core, args.chromium), indent=2))
