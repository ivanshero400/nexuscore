# Export a project function to Flask

Use this target when an application needs to keep running a pricing rule, fee calculation or other bounded integer function after NexusCore stops. The exporter writes a complete Flask function service to a new directory. Choose each function explicitly with `--function`. The generated application has its own credentials and requires Python and Flask at runtime.

From a source checkout, use Python 3.11+ on Linux and an editor key for the frozen project. Configure `NEXUS_PROJECT_KEY` in your terminal's private environment. The command reads the project's schema over HTTPS or local loopback.

```sh
python3 sdk/standalone/export_flask.py --url "$NEXUS_URL" \
  --project-id "$NEXUS_PROJECT_ID" --function quote --out ./book-pricing
```

To export several expressions, repeat `--function`. To work offline from a trusted copy of the complete `GET /v1/projects/{id}/schema` response, replace `--url "$NEXUS_URL"` with `--schema ./frozen-schema.json`. In offline mode the operator vouches for that file and its project ID. The manifest carries the digest declared by the source API. Authenticating a saved file or a delivered package requires a signature or checksum obtained through your deployment process. Keep the full source schema private. The Flask output contains the selected formulas, their arities and their source revision.

1. Open the generated directory and follow its README to install dependencies and generate separate function keys.
2. Start Flask locally. Call the generated URL using its new function credential and compare results with a normal NexusCore call.
3. Exercise boundary conditions and expected errors for your specific formula. Deploy the generated WSGI application using the instructions in its README. A subsequent signed update in NexusCore requires a fresh export to change this service.

The target covers declarative `expression` functions with zero to eight signed 64-bit arguments. A selected raw WebAssembly module causes export to fail. Database tables, users, role policies, operational quotas, workflows and third-party integrations stay in the source system. A whole marketplace export to Laravel, PHP or Flask needs implementations and parity tests for those features. Project transfer remains available for moving a complete backend between NexusCore installations.

[Generated project's operating instructions](../sdk/standalone/flask/README.md) · [Project functions](worker.md) · [Project transfer](transfer.md)
