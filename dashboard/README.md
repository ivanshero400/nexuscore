# Local project console

From the repository root, set the project ID and project credential in the server process environment, then start the console. The Python service uses the public NexusCore HTTP contract.

```sh
export NEXUS_URL=http://127.0.0.1:8080
export NEXUS_PROJECT_ID='your-project-id'
read -rs -p 'Project editor key: ' NEXUS_PROJECT_KEY; echo
export NEXUS_PROJECT_KEY
python3 dashboard/server.py
```

Open the printed loopback URL and enter the single-use code printed in the terminal. The default port is 7878. Use `--port 7879` for a second independent project console. For a remote operator, use an SSH local port forward with the same port on both ends and open the printed loopback URL. Remote core connections require HTTPS.

The console shows resource definitions and relationships, submits schema plans, applies reviewed drafts, freezes production definitions, browses and writes records, runs declared workflows, issues application keys, revokes keys, shows OpenAPI, reads provider instructions, and inspects revision history and activity. The Connections page gives the settings for a separate MCP client. Every action inherits the configured project credential's permissions. Give read-only operators a reader credential.

The server binds to IPv4 loopback, validates the Host and Origin, requires an operator session and checks a custom header on every action. The session cookie is HttpOnly and SameSite=Strict. The browser never receives the configured project credential. Issued reader/writer credentials are written to mode-0600 files inside a new private directory on the console host; the operator sees the path. Transfer the credential into its intended service's secret store and remove the file once provisioned.

This console serves a single trusted operator per process. A shared internet-facing dashboard should implement its own user authentication and map each user to explicit project grants through the documented HTTP API.

Run `python3 dashboard/test_server.py` to verify session, login replay, Host and Origin handling. For the live browser test, start the core, set `NEXUS_URL` and `NEXUS_ADMIN_TOKEN`, and run `python3 dashboard/test_live.py`. This optional test needs Python Playwright, Chromium and Node 24, creates a local project and archives it afterward.

The Files page uploads, lists, downloads and deletes project-wide attachments. The Services page enqueues delayed jobs, checks job status, listens for one resource invalidation and exchanges portable archives through the configured private `NEXUS_ARCHIVE_DIR`. The workflow page also invokes declared isolated functions. The Connections page reads public identity provider status. The API page retrieves individual typed guides directly from the core. The full definition editor supports policies, functions and workflows. The access-key input accepts named operation, function, policy and queue roles and shows grants discovered from the definition. Set `NEXUS_TEST_SERVICES=1` when running the live browser test with the worker-enabled stack to exercise these additional transports and generated client checks.

The Performance page reports per-process admitted requests, handler errors, project quota rejections, sampled latency percentiles and project database pool usage. The interpretation and limits of the measurements are available from the core's metrics guide. In Connections, select one sign-in method to retrieve its setup contract and security requirements directly from the project.
