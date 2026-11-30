# Assign a project role to a user account

A project editor can assign one named data role to a verified account. The user's existing session then uses that role for ordinary records, relationship queries, projected schema and OpenAPI. Fetch the same recipe through `GET /v1/guides/account-roles` or the MCP `guide` tool with `{"topic":"account-roles"}`.

## Define the policy

Upgrade every API replica serving the project before enabling `session_access`. Once enabled, the versioned definition makes older replicas fail closed on definition-backed requests to the project. Upgrading the fleet first keeps those requests available. On a new development project, send the following body to `POST /v1/projects/{id}/schema/plan`. Review the changes, then send the same body to `POST /v1/projects/{id}/schema` using the project editor key. For an existing project, read its current version and full definition first, and include the existing resources and policies in the desired definition. A frozen project accepts definition changes through its signed release procedure. [Signed releases](releases.md)

```json
{
  "base_version": 0,
  "spec": {
    "session_access": "assigned_role",
    "resources": [
      {
        "name": "listings",
        "owner_field": "seller_id",
        "fields": [
          {"name": "seller_id", "type": "uuid", "private": true, "required": true},
          {"name": "title", "type": "text", "required": true},
          {"name": "stage", "type": "text", "private": true, "required": true}
        ]
      }
    ],
    "policies": {
      "seller": {
        "listings": {
          "methods": ["GET", "POST", "PATCH"],
          "fields": ["title"],
          "match": {"stage": "draft"}
        }
      }
    }
  }
}
```

In this example a seller creates a listing with `{"title":"Selected Poems"}`. Read and update access requires both ownership and the draft stage. The core sets `seller_id` from the verified session and `stage` from the policy on creation. The default projection includes the record ID and title. A resource without an `owner_field` uses the named role's methods, permitted fields and row match across the resource. Use an owner field wherever a seller should only access their own records. Relationship queries apply the grants to each selected resource. [Query API](query.md)

Projects with `session_access: "assigned_role"` require an assignment for session data access. A verified user can still read their profile and personal notifications without an assignment. Omitting the setting keeps the existing owner-only session behavior. When the mode or a role removal affects existing sessions, examine `session_access_review` in the plan. Enabling returns `mode_change: "require_assignment"`. Disabling returns `clear_all_assignments: true` and restores legacy owner access. Removing aliases while keeping the mode returns their names in `revoked_roles`. Arrange the first assignments with a trusted editor before directing users to the newly enabled project.

## Approve, inspect and revoke an assignment

Python and TypeScript clients expose typed or project-scoped methods for these operations. A project MCP session exposes `get_account_role`, `list_role_reviews`, `set_account_role` and `revoke_account_role`. With an editor credential, the lookup and pending review list are available in read-only mode. [SDK calls](../sdk/README.md#account-roles) · [MCP calls](../mcp/README.md#assign-a-role-to-an-account)

The application backend verifies the signed-in applicant with `GET /v1/projects/{id}/auth/me` and reads the returned `id`. After an authorized operator approves the seller, use that project-local user UUID in the editor request. The operator chooses the alias from the installed policy. Keep the editor key on the trusted server. A browser sends its ordinary bearer session.

```sh
curl --fail-with-body -X PUT "$NEXUS_URL/v1/projects/$PROJECT_ID/users/$USER_ID/role" \
  -H "Authorization: Bearer $EDITOR_KEY" -H 'Content-Type: application/json' \
  --data '{"role":"seller"}'

curl --fail-with-body "$NEXUS_URL/v1/projects/$PROJECT_ID/data/listings" \
  -H "Authorization: Bearer $USER_SESSION"

curl --fail-with-body -X DELETE "$NEXUS_URL/v1/projects/$PROJECT_ID/users/$USER_ID/role" \
  -H "Authorization: Bearer $EDITOR_KEY"
```

`GET`, `PUT` and `DELETE` on the membership path return HTTP 200 with `{"user_id":"<uuid>","role":"seller"}` or `"role":null` for an unassigned account. PUT replaces the previous assignment. Repeating the same assignment or removal is idempotent. GET and DELETE also work in legacy mode. An unknown account returns HTTP 404, an undeclared alias returns HTTP 400 with `unknown_role`, and a PUT before enabling the mode returns HTTP 409 with `session_role_mode_required`.

Membership changes take effect on the next request made with an existing session, including after freeze. The editor can inspect actual changes through `GET /v1/projects/{id}/audit`. Removing an alias from the installed definition clears its assignments. Disabling assigned-role mode clears all assignments. Reintroducing an alias or re-enabling the mode requires fresh assignments.

An account retrying a POST or PATCH with the original `Idempotency-Key` gets the saved projection only while the row still belongs to the account where ownership is declared and still satisfies the role’s row predicate. After a role change, discard outstanding query cursors and request a new page with the current session.

A portable project export carries the role definitions but omits identity accounts and assignments. [Project transfer](transfer.md)

## Review roles after a logical restore

The current `ops/restore.sh` moves snapshot assignments from active and archived projects into review and invalidates saved sessions. An editor inspecting one such account sees `{"user_id":"<uuid>","role":null,"pending_restore_role":"seller"}`. The core checks the active `role` against the installed policy and applicable ownership rules. A pending role grants no data access.

A logical restore with the default settings clears the saved editor key. First establish a current editor for the recovered project. [Recover project service keys](backup.md#project-service-keys-after-logical-restore)

Use that editor on `GET /v1/projects/{id}/role-reviews?limit=25`. The response contains `items` with `user_id` and historical `role`, plus `next_cursor`. Pass each non-null cursor as `after` in the next request. The default page size is 25 and the maximum is 100.

For each account, confirm its current entitlement through an independent record such as the marketplace owner’s up-to-date seller approvals. Send a membership PUT with the approved alias, or DELETE to clear both the grant and review entry. Leave unresolved entries pending. A buyer who formerly sold books can receive `buyer` even when the pending entry says `seller`. Bulk approval from the queue would reinstate revoked grants. Include archived projects in the private recovery inventory and use the current API on every replica before performing reviews. [Private recovery procedure](backup.md#end-user-access-after-logical-restore)
