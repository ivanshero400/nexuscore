# Design references

| Project | Pattern reviewed | Decision for NexusCore |
|---|---|---|
| [Directus](https://directus.com/docs/api/schema) | Snapshots, diffs and apply | Bind each production release to the exact installed digest and target. |
| [Supabase](https://supabase.com/docs/guides/ai-tools/mcp) | Project-scoped MCP and read-only access | Use project-specific credentials for MCP and server-side authorization for every tool. |
| [Firebase](https://firebase.google.com/docs/ai-assistance/mcp-server) | Discovery and actions using CLI identity | Separate provisioning from the normal project MCP process. |
| [PocketBase](https://pocketbase.io/docs/) | Small self-hosted service and simple local startup | Offer a local-first launch, with separate PostgreSQL databases and migration identities. |
| [Convex](https://docs.convex.dev/ai/convex-mcp-server) | Explicit access to production deployments | Freeze the definition and validate offline signatures at the target. |
| [Appwrite](https://appwrite.io/docs/tooling/ai/mcp-servers) | API and documentation available to agents | Serve selective instructions directly from the installed release. |
| [Butterbase](https://github.com/butterbase-ai/butterbase) | Postgres BaaS, MCP and modular services | Test each self-hosted capability through independent clients. |

The evidence of differentiation comes from protocol tests, isolated deployment and the promotion/recovery drills. The comparison above describes engineering choices and contains no comparative performance claims.
