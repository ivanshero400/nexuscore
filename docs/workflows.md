# Project workflows

A project definition accepts a `workflows` object beside `resources`. Each key declares a named operation. The compiler checks the resources, operand types, required insert fields and dependencies before it accepts a definition. An operation runs in one PostgreSQL transaction. A failure in any step rolls back the preceding mutations.

This example reserves stock and records an order. It assumes a `products` resource with an integer `stock` field and an `orders` resource with a UUID `product_id` reference and an integer `quantity` field.

```json
{
  "workflows": {
    "buy": {
      "inputs": {"product": "uuid", "qty": "positive_integer"},
      "steps": [
        {"name": "reserve", "op": "update", "resource": "products",
         "id": "$in.product", "take": {"stock": "$in.qty"}},
        {"name": "order", "op": "insert", "resource": "orders",
         "set": {"product_id": "$step.reserve", "quantity": "$in.qty"}}
      ]
    }
  }
}
```

Pass an input object such as `{"product":"642b86ea-54ce-40ed-b7c8-c7316c529007","qty":1}`. A successful result contains `steps.reserve` and `steps.order`, the UUIDs of the affected rows. If stock runs out, the API returns HTTP 409 with `condition_failed`. PostgreSQL evaluates the stock predicate while updating the row, including when several transactions attempt the final reservation.

## Operations and expressions

| Construct | Meaning |
|---|---|
| `insert` + `set` | Creates one record using the same typed field validation and constraints as the data API. |
| `update` + `id` | Targets one row by UUID. At least one field in `set` or `take` is required. |
| `set` | Assigns the declared scalar values. |
| `take` | Subtracts a positive integer from an integer field if its current value covers the amount. |
| `when` | Requires equality on all listed fields as part of the update. For example, `"when":{"state":"open"},"set":{"state":"assigned"}` claims an open ride. A missing row and an unmet predicate return the same conflict. |
| `if` | Runs a step when all listed **input arguments** equal their expected values. Skipped steps have no entry in the response. |
| `$in.name` | References a declared, typed input argument. |
| `$step.name` | References the ID returned by a previous unconditional step. |
| Literals | Strings, booleans and integers can be used directly. Pass a string beginning with a dollar sign through an input argument. |

All declared inputs are required. Accepted types are `text`, `boolean`, `uuid`, `integer`, `positive_integer`, `decimal`, `date` and `timestamp`. Use a decimal string for money, an ISO date or an RFC 3339 timestamp with a timezone. Operand fields must share the declared type. A positive integer can also be assigned to an integer field.

## Authorization and retries

Treat the ability to invoke a workflow as permission to perform its entire declared operation. Workflow steps can access private fields. Keep workflow credentials in a trusted server, limit callers to the operations they need, and review the definition before promoting it. A caller-supplied record UUID identifies a target and does not prove ownership. For user-specific actions, establish ownership in the calling service until the project has a trusted identity binding for row-level checks.

For business requests that must execute once, include a caller-supplied business identifier with a unique index in the same transaction. A duplicate insert rolls back all earlier changes. Clients can resolve the original result by that identifier when authorized. A second successful invocation without such a constraint can repeat the operation.

The DSL supports up to 128 named operations per project, 32 inputs per operation and 32 ordered steps per operation. HTTP, filesystem calls, arbitrary SQL, external payments and user-supplied code are outside this transaction language.
