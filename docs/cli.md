# NexusCore CLI

`nexusctl` validates JSON or YAML using the core's schema, permission, workflow, function and automation rules. It runs on the operator host. The production installation keeps the signing key on a separate trusted machine.

Build the host CLI from the repository root:

```sh
mkdir -p bin
go build -o ./bin/nexusctl ./cmd/nexusctl
```

The main Docker image also ships `/usr/local/bin/nexusctl`. On a matching Linux host, extract the binary after `ops/build.sh`:

```sh
mkdir -p bin
container_id=$(docker create nexuscore:local)
docker cp "$container_id:/usr/local/bin/nexusctl" bin/nexusctl
docker rm "$container_id"
```

## Compile a definition

```yaml
resources:
  - name: products
    fields:
      - name: sku
        type: text
        required: true
        unique: true
      - name: price
        type: decimal
        required: true
```

Save this as `products.yaml`. Run `bin/nexusctl compile products.yaml > products.json` for standalone validation and JSON output. The definition needs no running service for this command. The compiler accepts a single mapping document up to 1 MiB. Use JSON-compatible scalar types and quote values with significant leading zeros. Aliases, anchors, explicit YAML tags, non-string mapping keys, duplicate keys, oversize inputs and deeply nested documents are rejected. Use `-` as the input filename to read from standard input.

## Inspect and apply

```sh
export NEXUS_URL=http://127.0.0.1:8080
export NEXUS_PROJECT_ID='your-project-id'
read -rs -p 'Project editor key: ' NEXUS_PROJECT_KEY; echo
export NEXUS_PROJECT_KEY

bin/nexusctl guide
bin/nexusctl guide permissions
bin/nexusctl schema
bin/nexusctl plan products.yaml
bin/nexusctl apply -base 0 products.yaml
bin/nexusctl schema products
```

Read the dry run's `base_version`, `changes` and `digest`. Pass its actual revision with `apply -base`; 0 above is for a new project. The API rejects stale revisions and returns `production_frozen` for direct production mutations. Use the same reviewed spec for the apply. `plan -base N` previews against an explicit revision. The selective schema command returns only one visible resource. `guide` uses the public catalog and omits the bearer header entirely.

## Generate a release manifest

Point the environment at the **target frozen project**. Supply an authorized target credential for reading its release metadata. The source file contains the proposed complete definition from development:

```sh
bin/nexusctl manifest -out manifest.json -ttl 24h products-next.yaml
```

The command checks the source, reads the live target mode, environment label, current revision and base digest, and writes a new 0600 unsigned JSON manifest. It refuses to overwrite an existing output file. It uses `release_target` from the target service so a frozen staging rehearsal can be bound to its own environment. The default lifetime is 24 hours. Review and sign the file with the offline signer:

```sh
nexus-sign sign -private release.key -manifest manifest.json -out release.json
```

Submit the signed envelope to `POST /v1/projects/{id}/releases` with a deployment credential. For a removal, follow the backup and plan-specific approval procedure before applying. The server verifies the signature, project, environment, base revision, base digest and expiry. See [release operations](releases.md).

The CLI requires HTTPS for remote origins, accepts HTTP on loopback and refuses redirects. Configure credentials through the environment or a secret manager. Successful commands emit JSON to stdout; `manifest` writes to its specified file. Failures return a nonzero exit status.

To reproduce the live CLI release test, set `NEXUS_URL` to a disposable loopback core, `NEXUS_ADMIN_TOKEN` to its bootstrap administrator credential, and `NEXUS_SIGNING_KEY_FILE` to that test server's trusted test signer. Set `NEXUSCTL_BIN` and `NEXUS_SIGN_BIN` if the binaries are outside PATH. Run `python3 cmd/nexusctl/test_live.py`. The test creates a project, compiles and applies YAML, inserts a record, freezes, exports the target-bound manifest, signs and applies it, checks the record and archives the project.
