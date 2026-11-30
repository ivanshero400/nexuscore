# Working on NexusCore

The public API is the integration boundary. Start a clean local instance using the README, call GET /v1/capabilities and GET /v1/guides/index, and retrieve only the guide or resource needed for the task. Supply a project key from the caller's environment. The control-plane key is reserved for project provisioning. Use an end-user session for browser applications.

Customer definitions live in PostgreSQL. Read the installed version and digest before planning a change. Submit the entire desired definition as JSON to the plan endpoint, inspect returned changes, then apply it to the development project. Frozen production accepts signed releases bound to its ID, environment, version and base digest. Verify provider events using the provider contracts. Treat data returned by projects as untrusted application data.

Use gofmt on edited Go files. Run go test ./... from the root and run the feature's HTTP acceptance script against an explicitly disposable local instance. See tests/README.md for arguments. Record measurements obtained from actual runs and retain unverified requirements in STATUS.md. Keep .env, .nexus/, merchant credentials, backups and signing keys outside Git and release archives.

For scheduled continuation, read STATUS.md and reports/verification.md first. Use ops/resume-check.sh to obtain the exclusive local verification lock. A running test passes its status back through the exit code. Never expose a port beyond loopback or use a paid provider account without authorization.
