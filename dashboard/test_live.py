"""Optional Chromium acceptance test. Uses a newly created local project, archived on exit."""
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from contextlib import closing
from urllib.request import Request, urlopen
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright

from server import Console, NexusClient


def main():
    origin = os.environ.get("NEXUS_URL", "http://127.0.0.1:8080")
    if urlsplit(origin).hostname != "127.0.0.1":
        sys.exit("This test requires a loopback core.")
    root = os.environ["NEXUS_ADMIN_TOKEN"]
    repo = Path(__file__).resolve().parents[1]

    def root_request(method, path, body):
        request = Request(origin + path, method=method, data=json.dumps(body).encode(),
                          headers={"Authorization": "Bearer " + root, "Content-Type": "application/json"})
        with urlopen(request, timeout=10) as r:
            return json.load(r)

    with tempfile.TemporaryDirectory() as credential_dir:
        provision_frames = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "clientInfo": {"name": "test", "version": "1"}, "capabilities": {}}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
            {"id": 3, "method": "tools/call", "params": {"name": "create_project", "arguments": {"name": "Console acceptance"}}},
        ]
        result = subprocess.run([sys.executable, "mcp/server.py", "--provision"], cwd=repo,
                                env={**os.environ, "NEXUS_CREDENTIALS_DIR": credential_dir}, text=True, capture_output=True,
                                input="".join(json.dumps({"jsonrpc": "2.0", **f}) + "\n" for f in provision_frames), timeout=15, check=True)
        lines = [json.loads(s) for s in result.stdout.splitlines()]
        assert {t["name"] for t in lines[1]["result"]["tools"]} == {"list_projects", "create_project"}
        receipt = json.loads(lines[2]["result"]["content"][0]["text"])
        saved = Path(receipt["credential_file"])
        assert (saved.stat().st_mode & 0o777) == 0o600
        project = json.loads(saved.read_text())
        assert project["key"] not in result.stdout and project["deploy_key"] not in result.stdout
    project_id = project["id"]
    try:
        env = {**os.environ, "NEXUS_PROJECT_ID": project_id, "NEXUS_PROJECT_KEY": project["key"]}
        env.pop("NEXUS_ADMIN_TOKEN", None)
        client = NexusClient(origin, project_id, project["key"])
        with redirect_stderr(io.StringIO()):
            console = Console(("127.0.0.1", 0), client)
        loop = threading.Thread(target=console.serve_forever, daemon=True)
        loop.start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM", "/usr/bin/chromium"),
                                             args=["--no-sandbox"], headless=True)
                page = browser.new_page(viewport={"width": 1180, "height": 820})
                page.set_default_timeout(5000)
                page.goto(console.origin)
                page.get_by_label("Single-use console code").fill(console.code)
                page.get_by_role("button", name="Open project").click()
                page.get_by_role("button", name="Edit definition").click()
                spec = {"resources": [{"name": "products", "fields": [{"name": "name", "type": "text", "required": True},
                                  {"name": "price", "type": "decimal", "required": True}, {"name": "supplier", "type": "text", "private": True}]}]}
                page.get_by_label("Complete project definition").fill(json.dumps(spec))
                page.get_by_role("button", name="Review changes").click()
                page.get_by_role("button", name="Apply reviewed changes").click()
                page.get_by_role("heading", name="products", exact=True).wait_for()
                if os.getenv("NEXUS_TEST_SERVICES"):
                    page.get_by_role("link", name="Files",exact=True).click()
                    page.get_by_label("File (up to 1 MiB)").set_input_files({"name":"example.txt","mimeType":"text/plain","buffer":b"console upload"})
                    page.get_by_role("button",name="Upload",exact=True).click()
                    page.get_by_role("link",name="example.txt",exact=True).wait_for()
                    page.get_by_role("link",name="API",exact=True).click()
                    page.get_by_label("Topic").select_option("permissions")
                    page.get_by_role("button",name="Read guide").click()
                    page.locator("pre").filter(has_text="Issue project grants").wait_for()
                    page.get_by_role("link",name="Connections",exact=True).click()
                    page.get_by_role("heading",name="Identity providers").wait_for()
                    page.get_by_label("Sign-in method").select_option("passkeys")
                    page.get_by_role("button",name="Read setup instructions").click()
                    page.locator("pre").filter(has_text="passkey_register_start").wait_for()
                    page.get_by_role("link",name="Performance",exact=True).click()
                    page.get_by_role("heading",name="Request latency").wait_for()
                    page.get_by_role("link",name="Schema",exact=True).click()
                    page.get_by_role("heading",name="products",exact=True).wait_for()
                screenshot = os.getenv("NEXUS_CONSOLE_SCREENSHOT")
                if screenshot:
                    page.screenshot(path=screenshot)
                page.get_by_role("button", name="View records").click()
                page.get_by_label("Fields (JSON object)").fill(json.dumps({"name": "Notebook", "price": "14.99"}))
                page.get_by_role("button", name="Submit").click()
                page.get_by_role("cell", name="Notebook", exact=True).wait_for()
                page.get_by_role("link", name="Access keys").click()
                page.get_by_role("heading", name="Project credentials").wait_for()
                page.get_by_role("link", name="Integrations").click()
                page.locator("pre").filter(has_text="PayPal").wait_for()
                page.get_by_role("link", name="Activity").click()
                page.get_by_role("cell", name="schema.applied", exact=True).wait_for()
                page.set_viewport_size({"width": 390, "height": 844})
                page.get_by_role("link", name="Versions").click()
                page.get_by_role("heading", name="Schema history").wait_for()
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                assert project["key"] not in page.content()
                browser.close()
        finally:
            console.shutdown()
            loop.join()
            console.server_close()

        assert client.records("products", query={"fields": "name,price"}) == [{"name": "Notebook", "price": "14.99"}]
        script = """
          import { NexusClient } from './sdk/typescript/index.ts';
          const e = process.env;
          const client = new NexusClient(e.NEXUS_URL, e.NEXUS_PROJECT_ID, e.NEXUS_PROJECT_KEY);
          const items = await client.list('products', {fields:'name,price'});
          if (items.length !== 1 || items[0].price !== '14.99') process.exit(1);
        """
        subprocess.run(["node", "--input-type=module", "-e", script], env=env, cwd=repo, check=True, timeout=15)
        frames = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25",
             "capabilities": {}, "clientInfo": {"name": "live-acceptance", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read_records", "arguments": {
                "resource": "products", "query": {"fields": "name,price"}}}},
        ]
        result = subprocess.run([sys.executable, "mcp/server.py"], cwd=repo, env=env, text=True, capture_output=True,
                                input="".join(json.dumps(f) + "\n" for f in frames), timeout=15, check=True)
        assert json.loads(json.loads(result.stdout.splitlines()[-1])["result"]["content"][0]["text"]) == [{"name": "Notebook", "price": "14.99"}]
        if os.getenv("NEXUS_TEST_SERVICES"):
            extended_checks(client, env, repo)
        print("Passed separate MCP provisioning, Chromium desktop/mobile console, Python and TypeScript SDK reads, and MCP stdio read against the same live project.")
    finally:
        root_request("PATCH", "/v1/projects/" + project_id, {"status": "archived"})


def extended_checks(client, env, repo):
    from nexus_contract import generate_checks
    from nexus_codegen import generate
    assert "permissions" in client.guide()["topics"]
    assert isinstance(client.providers()["oauth"],list)
    files = client.files()
    assert client.download(files[0]["id"]) == b"console upload"
    attached = client.upload("contract.txt", b"contract attachment")
    assert client.download(attached["id"]) == b"contract attachment"
    client.delete_file(attached["id"])
    assert len(client.batch([{"method":"GET","resource":"products","query":{"fields":["id"],"limit":["1"]}}])) == 1
    job = client.enqueue("acceptance", {"ref":"one"}, "acceptance-job")
    assert client.job(job["id"])["id"] == job["id"]
    delivery = client.claim("acceptance")["job"]
    client.finish_job(job["id"],"acceptance",delivery["lease"],success=True)
    source = generate_checks(client.openapi(),"products")
    python_env = {**env,"PYTHONPATH":str(repo/"sdk"/"python")}
    subprocess.run([sys.executable, "-"],input=source,text=True,env=python_env,check=True,timeout=10)
    generated = generate(client.schema(),"python")
    subprocess.run([sys.executable,"-"],input=generated+"\nassert ProjectClient.from_env().list_products({'fields':'id'})\n",text=True,env=python_env,check=True,timeout=10)
    current = client.schema()
    definition = current["spec"]
    definition["resources"][0]["realtime"] = True
    definition["functions"] = {"double":{"arity":1,"module":"AGFzbQEAAAABBgFgAX4BfgMCAQAHBwEDcnVuAAAKCQEHACAAQgJ+Cw==","sha256":"78f8927fa9b304bc2c57e8d6eb10d5a6e310dc69e7953d0013ea5fbf90a87bb0"}}
    client.change_schema(current["version"],definition,plan=False)
    client.records("products",method="POST", data={"name":"Realtime","price":"1.00"})
    with closing(client.events("products",0)) as stream:
        assert next(stream) > 0
    assert client.function("double",["21"])["result"] == "42"
    assert json.loads(client.export_archive())["format"] == "nexuscore.project.v1"
    print("Passed guides/provider catalog, browser upload/download, queues, batch, generated Python contract and SDK, SSE, isolated function and portable export.")


if __name__ == "__main__":
    main()
