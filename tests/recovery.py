#!/usr/bin/env python3
"""Recover a frozen NexusCore project with the shipped scripts on private Docker networks."""
import argparse
import hashlib
import base64
from datetime import datetime, timezone
import json
import os
import re
import secrets
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from recovery_vault_events import prepare_vault_events, verify_vault_events
from recovery_vault_keys import recovery_vault_keys
from recovery_trust import TrustRecovery


ROOT = Path(__file__).resolve().parents[1]


def cmd(args, *, env=None, data=None, checked=True):
    return subprocess.run(args, cwd=ROOT, env=env, input=data,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=checked)


# The test client runs inside the core's isolated network namespace. Requests,
# including credentials and fixture bytes, enter via stdin of docker exec.
CLIENT = r"""
package main
import ("bytes";"encoding/json";"fmt";"io";"net/http";"os";"time")
func main() {
  var in struct{Method,Path,Key,Type string; Data []byte; Headers map[string]string}
  if err:=json.NewDecoder(os.Stdin).Decode(&in); err!=nil{panic(err)}
  req,err:=http.NewRequest(in.Method,"http://127.0.0.1:8080"+in.Path,bytes.NewReader(in.Data));if err!=nil{panic(err)}
  if in.Key!=""{req.Header.Set("Authorization","Bearer "+in.Key)}
  req.Header.Set("Content-Type",in.Type)
  for name,value:=range in.Headers{req.Header.Set(name,value)}
  client:=&http.Client{Timeout:20*time.Second}
  res,err:=client.Do(req);if err!=nil{panic(err)}
  defer res.Body.Close()
  fmt.Println(res.StatusCode)
  if _,err=io.Copy(os.Stdout,res.Body);err!=nil{panic(err)}
}
"""


class Client:
    def __init__(self, container):
        self.container = container

    def raw(self, method, path, key=None, data=b"", content_type="application/json", *, headers=None):
        request = {"method": method, "path": path, "key": key or "", "type": content_type,
                   "headers": headers or {}, "data": base64.b64encode(data).decode()}
        proc = cmd(["docker", "exec", "-i", self.container, "/run/test-client"], data=json.dumps(request).encode())
        status, _, raw = proc.stdout.partition(b"\n")
        return int(status), raw

    def call(self, method, path, key=None, data=None, expected=200):
        body = b"" if data is None else json.dumps(data).encode()
        status, raw = self.raw(method, path, key, body)
        if status != expected:
            raise AssertionError(f"{method} {path} returned {status}, expected {expected}")
        return json.loads(raw)


def approved_source_keys(api, path, editor, *roles):
    """Select one current key per intended role from this controlled source fixture."""
    project_id = path.rsplit("/", 1)[1]
    keys = api.call("GET", path + "/keys", editor)
    approved = []
    for role in roles:
        matches = [row for row in keys if row["role"] == role]
        if len(matches) != 1:
            raise AssertionError("Expected one explicitly approved fixture key for each requested role")
        approved.append({"project_id": project_id, "id": matches[0]["id"], "role": role})
    return approved


def restore_environment(env, folder, inventory):
    """Supply only the key decision made by this scenario to the restore subprocess."""
    settings = env.copy()
    settings.pop("NEXUS_RESTORE_KEY_INVENTORY", None)
    if inventory is not None:
        with tempfile.NamedTemporaryFile(mode="w", dir=folder, encoding="utf-8", delete=False) as out:
            json.dump({"version": 1, "keys": inventory}, out)
        settings["NEXUS_RESTORE_KEY_INVENTORY"] = out.name
    return settings


def run(go):
    suffix = secrets.token_hex(8)
    source = "nexus-recovery-check-" + suffix
    pwd, admin = secrets.token_hex(32), secrets.token_hex(32)
    template = ROOT / "ops/restore.compose.yaml"
    env = {**os.environ, "NEXUS_RESTORE_USER": "postgres", "NEXUS_RESTORE_PASSWORD": pwd,
           "COMPOSE_FILE": str(template), "COMPOSE_PROJECT_NAME": source, "NEXUS_RESTORE_CONTROL_DB": "nexus"}
    env.pop("NEXUS_RESTORE_KEY_INVENTORY", None)
    compose = ["docker", "compose", "-p", source, "-f", str(template)]
    projects = [source]
    apps = []
    with tempfile.TemporaryDirectory() as tmp, recovery_vault_keys() as keys:
        folder = Path(tmp)
        signer = folder / "nexus-sign"
        build_env = {**os.environ, "CGO_ENABLED":"0", "GOOS":"linux", "GOPROXY":"off"}
        (folder/"client.go").write_text(CLIENT)
        cmd([go, "build", "-trimpath", "-o", folder/"client", folder/"client.go"], env=build_env)
        (folder/"client").chmod(0o555)
        cmd([go, "build", "-trimpath", "-o", signer, "./cmd/nexus-sign"], env=build_env)
        trust = TrustRecovery(folder, signer)

        def start_core(project, label, vault_args, *, expect_key_failure=False):
            core = f"nexus-recovery-{label}-{suffix}"
            binary = folder / ("source-core" if project == source else "restored-core")
            if not binary.exists():
                subprocess.run([go, "build", "-trimpath", "-o", binary, "./cmd/nexus"], env=build_env, cwd=ROOT, check=True)
                binary.chmod(0o555)
            net = project + "_isolated"
            assert cmd(["docker", "network", "inspect", "--format", "{{.Internal}}", net]).stdout.strip() == b"true"
            settings = {**env, "NEXUS_DATABASE_URL": f"postgres://postgres:{pwd}@db:5432/nexus?sslmode=disable",
                        "NEXUS_ADMIN_TOKEN": admin}
            cmd(["docker", "run", "--pull", "never", "--name", core, "--network", net, "-d", "--read-only",
                 "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "65532:65532",
                 "-e", "NEXUS_DATABASE_URL", "-e", "NEXUS_ADMIN_TOKEN", "-e", "NEXUS_LISTEN=127.0.0.1:8080",
                 *trust.core_args(restored=project != source), *vault_args,
                 "-v", str(folder/"client")+":/run/test-client:ro",
                 "-v", str(binary)+":/run/nexus:ro",
                 "alpine:3.23", "/run/nexus"], env=settings)
            apps.append(core)
            if expect_key_failure:
                result = subprocess.run(["docker", "wait", core], check=True, capture_output=True, timeout=20)
                log = cmd(["docker", "logs", core])
                output = log.stderr + log.stdout
                if (result.stdout.strip() != b"1" or b"vault initialization failed:" not in output
                        or b"restore the original NEXUS_VAULT_KEY_FILE" not in output
                        or b"NexusCore listening on" in output):
                    raise AssertionError("Core did not stop before listening with the pinned-key diagnostic")
                return int(result.stdout)
            api = Client(core)
            wait_core(api)
            return api

        def wait_core(api):
            for _ in range(80):
                try:
                    if api.raw("GET", "/healthz")[0] == 200:
                        return
                except (OSError, subprocess.CalledProcessError):
                    pass
                time.sleep(.25)
            raise AssertionError("NexusCore failed to become ready in the private recovery network")

        try:
            cmd(compose + ["up", "-d", "--pull", "never", "db"], env=env)
            for _ in range(80):
                if cmd(compose + ["exec","-T","--user","postgres","db","pg_isready","-q","-h","127.0.0.1","-U","postgres"],
                       env=env, checked=False).returncode == 0:
                    break
                time.sleep(.25)
            cmd(compose + ["exec","-T","--user","postgres","db","createdb","-U","postgres","nexus"], env=env)
            source_api = start_core(source, "source", keys.source_args)
            trust.install(source_api, admin, trust.first)
            project = source_api.call("POST", "/v1/projects", admin, {"name":"Recovery verification"})
            path, editor = "/v1/projects/"+project["id"], project["key"]
            spec = {"resources":[
                {"name":"inventory","fields":[{"name":"sku","type":"text","unique":True,"required":True},
                     {"name":"stock","type":"integer"},{"name":"cost","type":"decimal","private":True}]},
                {"name":"orders","fields":[{"name":"item","type":"uuid","references":"inventory","required":True},
                     {"name":"quantity","type":"integer"}]}]}
            source_api.call("POST", path+"/schema", editor, {"base_version":0,"spec":spec})
            item = source_api.call("POST", path+"/data/inventory", editor, {"sku":"reserve-42","stock":19,"cost":"125.7300"})
            order = source_api.call("POST", path+"/data/orders", editor, {"item":item["id"],"quantity":2})
            payload = bytes(range(256))*4096
            status, raw = source_api.raw("POST",path+"/files?name=recovery.bin",editor,payload,"application/octet-stream")
            assert status == 200
            attachment = json.loads(raw)
            source_api.call("POST", path+"/freeze", editor,{})
            original = trust.prepare_releases(source_api, project, source_api.call("GET",path+"/schema",editor))
            vault_state = prepare_vault_events(source_api, admin, project)
            reader = vault_state.tenants[0].reader
            public_item = source_api.call("GET",path+"/data/inventory/"+item["id"],reader)
            assert original["mode"] == "production" and "cost" not in public_item
            # Keep the control database and tenant dumps consistent across databases.
            cmd(["docker", "stop", source_api.container])
            dump = folder/"cluster.sql"
            cmd([ROOT/"ops/backup.sh",dump],env=env)
            assert stat.S_IMODE(dump.stat().st_mode) == 0o600
            dump_bytes = dump.read_bytes()
            vault_state.assert_no_plaintext(dump_bytes)
            digest = hashlib.sha256(dump_bytes).hexdigest()
            assert cmd([ROOT/"ops/backup.sh",dump],env=env,checked=False).returncode != 0
            assert digest == hashlib.sha256(dump.read_bytes()).hexdigest()
            cmd(["docker", "start", source_api.container])
            wait_core(source_api)
            trust.retire_after_dump(source_api, admin, project)
            inventory = []
            for tenant in vault_state.tenants:
                inventory.extend(approved_source_keys(source_api, tenant.path, tenant.editor, "deploy", "editor", "reader"))
            cmd(["docker", "stop", source_api.container])
            cmd(["docker", "rm", source_api.container])
            apps.remove(source_api.container)
            keys.retire_source()
            cmd(compose + ["stop","db"],env=env)
            restored = cmd([ROOT/"ops/restore.sh", dump], env=restore_environment(env, folder, inventory), checked=False)
            match = re.search(rb"Recovery project (nexus-restore-[0-9a-f]{24}),", restored.stderr)
            if match:
                projects.append(match.group(1).decode())
            if restored.returncode != 0 or not match:
                raise AssertionError("The isolated restore failed")
            project_name = projects[-1]
            missing_exit = start_core(project_name, "no-key", [], expect_key_failure=True)
            wrong_exit = start_core(project_name, "wrong-key", keys.wrong_args, expect_key_failure=True)
            restored_api = start_core(project_name, "restored", keys.recover_args())
            generation_query = ["docker", "exec", "--user", "postgres", project_name+"-db-1",
                                "psql", "-XqAt", "-U", "postgres", "-d", "nexus", "-c",
                                "SELECT generation FROM nexus_control.release_trust WHERE singleton"]
            if cmd(generation_query).stdout.strip() != b"1":
                raise AssertionError("Restored SQL backup did not contain the pre-revocation trust generation")
            recovered_id = project["id"]
            recovered_ids = {p["id"] for p in restored_api.call("GET", "/v1/projects", admin)}
            if recovered_ids != set(vault_state.project_ids):
                raise AssertionError("Restored project registry differs from the two source projects")
            vault_result = verify_vault_events(restored_api, vault_state)
            state = restored_api.call("GET",path+"/schema",editor)
            assert state == original and state["mode"] == "production"
            assert restored_api.call("GET",path+"/data/inventory/"+item["id"],reader) == public_item
            assert restored_api.call("GET",path+"/data/inventory/"+item["id"],editor) == item
            assert restored_api.call("GET",path+"/data/orders/"+order["id"],reader) == order
            status, restored_payload = restored_api.raw("GET",path+"/files/"+attachment["id"],reader)
            assert status == 200 and restored_payload == payload
            assert restored_api.call("GET",path+"/files",reader)[0] == attachment
            restored_api.call("POST",path+"/data/orders",reader,{"item":item["id"],"quantity":1},expected=403)
            failure = restored_api.call("POST",path+"/schema",editor,{"base_version":state["version"],"spec":spec},expected=409)
            assert failure["error"]["code"] == "production_frozen"
            def read_tenant_data():
                if (restored_api.call("GET",path+"/data/inventory/"+item["id"],reader) != public_item
                        or restored_api.call("GET",path+"/data/orders/"+order["id"],reader) != order):
                    raise AssertionError("Tenant reads did not preserve the original data")
            trust_result = trust.reconcile(restored_api, admin, project, original, read_tenant_data)
            if cmd(generation_query).stdout.strip() != b"3":
                raise AssertionError("Recovered cluster did not persist the forward trust generation")
            for name in [restored_api.container, project_name+"-db-1"]:
                ports = cmd(["docker","port",name]).stdout.strip()
                assert not ports, "Recovery services published an external port"
            return {"result":"pass","utc":datetime.now(timezone.utc).isoformat(),"project_id":recovered_id,"version":state["version"],
                    "schema_digest":state["digest"],"resources":len(spec["resources"]),"rows":2,
                    "file_bytes":len(payload),"file_sha256":hashlib.sha256(restored_payload).hexdigest(),
                    "dump_bytes":dump.stat().st_size,"backup_mode":"0600","reader_write_status":403,
                    "editor_schema_write_status":409,"editor_schema_error":failure["error"]["code"],
                    "recovery_published_ports":0, "vault":vault_result, "release_trust":trust_result,
                    "missing_master_key_exit":missing_exit, "wrong_master_key_exit":wrong_exit,
                    "rejected_before_listening":True, "source_key_volume_retired":True,
                    "provider_values_absent_from_sql_dump":True}
        finally:
            for core in reversed(apps):
                cmd(["docker","rm","-fv",core], checked=False)
            for project_name in reversed(projects):
                cmd(["docker","compose","-p",project_name,"-f",str(template),"down","-v"], env=env, checked=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--go", default="go", help="Path to Go, with the repository dependencies cached")
    parser.add_argument("--output", type=Path, help="Write the completed checks as JSON")
    args = parser.parse_args()
    result = json.dumps(run(args.go), indent=2) + "\n"
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")
