# Verify a published release

Use the GitHub tag or full commit of the version you are reviewing. Advisory databases change over time, so record the audit date alongside the revision and the toolchain. This procedure covers source and dependency checks and behavioral tests against a local test instance.

[بالعربية](#فحص-إصدار-منشور) · [Private vulnerability reporting](../SECURITY.md) · [Verification reports](../reports/verification.md)

## Select a tag and scan dependencies

For a maintainer or collaborator with Actions access, open **Actions → Release audit → Run workflow** on `main` and enter an existing version tag in `release_tag`. The workflow records the resolved commit, checks the Go packages for known advisories, and audits the Laravel catalog lockfile when the tag contains it. A separate job scans the Git history for secrets with redacted output. The workflow also runs on pushes to `main`, version tags, pull requests and a weekly schedule.

Run the same dependency checks locally from a fresh clone. Replace the example tag with the release in use. Install the Go toolchain declared in that tag's `go.mod`, plus Composer if the tag contains a lockfile.

```sh
git clone https://github.com/ivanshero400/nexuscore.git nexuscore-audit
cd nexuscore-audit
git switch --detach v0.1.0-rc.2
git rev-parse HEAD

go mod verify
tools=$(mktemp -d)
GOBIN="$tools" go install golang.org/x/vuln/cmd/govulncheck@v1.10.0
"$tools/govulncheck" ./...

if [ -f sdk/standalone/laravel_catalog/composer.lock ]; then
  composer audit --locked --no-plugins --no-scripts --no-interaction \
    --working-dir sdk/standalone/laravel_catalog
fi
```

With [Gitleaks](https://github.com/gitleaks/gitleaks) installed, scan the clone's history using the current reviewed fingerprints. This also applies when your selected tag predates the ignore file.

```sh
git show origin/main:.gitleaksignore > "$tools/gitleaksignore"
gitleaks git --redact=100 --log-opts='--all' --gitleaks-ignore-path "$tools/gitleaksignore" .
```

Each fingerprint in [`.gitleaksignore`](../.gitleaksignore) is a reviewed fixture or checksum. Check a new alert's source privately before creating an exception.

[Govulncheck](https://go.dev/doc/tutorial/govulncheck) reports known Go vulnerabilities and reachable call paths when available. [Composer audit](https://getcomposer.org/doc/03-cli.md#audit) checks locked packages against advisories. Record each advisory ID, affected version, dependency path or reachability, and fixed version. An unavailable advisory service leaves the check pending.

## Test behavior on a disposable instance

Build and run the checked-out tag in an isolated Linux test environment with no production volumes or provider credentials. If the tag predates an acceptance script, use the equivalent checks shipped at that tag. The current [tests guide](../tests/README.md) maps broader recovery and integration checks.

```sh
./ops/init.sh
docker compose up -d --no-build --wait

set -a
. ./.env
set +a
base=http://127.0.0.1:8080
curl --fail "$base/v1/capabilities"
curl --fail "$base/v1/guides/index"
python3 tests/access.py --base "$base"
python3 tests/policies.py --base "$base"
python3 tests/files_batch.py --base "$base"
python3 tests/examples.py --base "$base" --freeze
python3 mcp/test_protocol.py

bin_dir=$(mktemp -d)
container=$(docker compose ps -q core)
docker cp "$container:/usr/local/bin/nexus-sign" "$bin_dir/nexus-sign"
python3 tests/releases.py --base "$base" \
  --signer "$bin_dir/nexus-sign" --private-key .nexus/offline/release.key
docker compose stop
```

The acceptance checks verify tenant separation, row and field permissions, file access, frozen schema admission and target binding for signed releases. The MCP protocol test covers restricted tool discovery and tool-like content in records.

## Audit the image you will deploy

Identify the exact image digest used in deployment and scan that image with your container scanner. For a locally built checkout with [Trivy](https://trivy.dev/latest/docs/target/container_image/), record the image ID alongside the result.

```sh
docker image inspect nexuscore:local --format '{{.Id}}'
trivy image --scanners vuln --severity HIGH,CRITICAL --exit-code 1 nexuscore:local
```

Run this separately for the database and any worker or ingress images in your deployment. For an older source tag rebuilt from mutable base-image tags, the image scan describes that rebuild. Capture the original image digest for an audit of the previously deployed image.

## Publish the evidence

Record the tag and commit, image digest when applicable, Go and PostgreSQL versions, checks completed and any outstanding findings. A model can assist with patch review. Use tool output and independently reviewed tests as evidence for release decisions.

Report a suspected vulnerability through [private disclosure](../SECURITY.md). After a fix, repeat the affected check on a new tag and record the versions that contain the fix.

## فحص إصدار منشور

اختر وسم الإصدار نفسه، ثم شغّل **Release audit** من تبويب **Actions** واكتب الوسم في `release_tag`. يسجّل الفحص رقم الالتزام ويفحص اعتماديات Go وملف Composer المقفَل عند وجوده. يوجد أيضًا فحص منفصل للأسرار في سجل Git. قواعد بيانات التنبيهات تتغير، لذلك احفظ تاريخ كل تشغيل مع نتيجته.

للتأكد من سلوك الصلاحيات والتحديث الموقّع، شغّل اختبارات HTTP على نسخة محلية مؤقتة وبيانات اصطناعية. إذا كنت ستنشر حاوية، افحص بصمة الصورة نفسها. بلّغ عن أية ثغرة محتملة عبر [القناة الخاصة](../SECURITY.md).
