# API contract fuzzing

[Schemathesis](https://github.com/schemathesis/schemathesis) reads Meterwork's own OpenAPI document (`/openapi.json`) and generates valid and invalid requests for every operation. They run against PostgreSQL through the restricted runtime login, the same path production uses. Each response must be one the document promises:

- no server error
- a documented status code, content type and body schema
- `405` with an exact `Allow` header for a method the route does not support
- an invalid request refused, and a valid one accepted

Test: [tests/test_api_fuzz.py](../tests/test_api_fuzz.py). It runs in CI on every push with 40 examples per operation (about 30 s).

```sh
TEST_DATABASE_URL=postgresql://...:5432/meterline_test METER_FUZZ_EXAMPLES=300 pytest tests/test_api_fuzz.py
```

## What it found (30 December 2026)

The first run failed on 11 of 19 operations. Each failure below was a real mismatch between the API and its document. All are fixed, and the 9 regression tests named here fail on the old code and pass on the new one.

| Finding | Fix | Regression test |
|---|---|---|
| A wrong method on an API route, such as `GET /api/sandbox`, got `404 Not Found` from the static site mounted at `/`. `OPTIONS` advertised `Allow: GET, HEAD`, the site's methods, on POST-only routes | API paths that match no route answer `405` with the route's real methods in `Allow`, or a JSON `404` | `test_wrong_method_on_an_api_route_is_405_with_the_routes_methods` (5 cases) |
| `404` answers on 4 webhook operations were not documented | Every route documents what it can answer: 400, 401, 404, 409, 413, 422, 429 and 503 where they apply | `test_openapi_documents_every_error_the_api_answers` |
| Error bodies broke the documented `422` schema. Business-rule errors return `{"detail": "one sentence"}`, but the document only allowed FastAPI's list of field errors | One documented `Problem` body: a sentence or a list of field errors. `503` documents its `outcome: unknown` field | same |
| A webhook host with an unbalanced `[`, such as `https://[abc/hook`, leaked Python's own `Invalid IPv6 URL` error instead of the URL rules | `check_url` turns any parse failure into its own refusal | 2 new cases in `test_unsafe_urls_are_refused_before_any_lookup` |
| The schema allowed what the server refuses: `units: 0`, negative units without `correction_of`, a webhook with neither a URL nor the test inbox, a non-https URL, and U+0000 in any string (PostgreSQL cannot store it) | The document now states each rule (`not: 0`, `anyOf`, `pattern: ^https://`, and the API description) | covered by the fuzz run |

The same pass made one limit consistent: registering a fourth webhook endpoint in a sandbox now returns `429`, like the sandbox's event limits, instead of `422` (`test_endpoint_rules`).

## Rules OpenAPI cannot state

These depend on the clock, on stored state or on storage, so valid generated cases are adjusted to follow them before they are sent. Invalid cases are sent exactly as generated.

- Event times fall between 1 January 2026 and now (plus 5 minutes).
- An `exposure` event uses the variant the server assigned for that actor.
- A webhook URL names a public host on port 443 (no private, local or reserved addresses).
- Units are integer literals. JSON Schema counts `1.0` as an integer; the ledger refuses it, like `true` or `"1"`.
- A correction names an original already in the ledger, so valid usage is sent as originals here. The workload, ledger and recovery checks cover corrections.

Request rate limits are also out of scope here, because the run would throttle itself. `test_rate_limits` and `verify_multiworker` cover them.

## Result

After the fixes, 300 examples per operation across all 19 operations, valid and invalid, pass with 0 failures (115 s on one machine). The batch endpoint added on 1 January 2027 makes 20 operations; a rerun at 300 examples each also passed with 0 failures (115 s). The full suite is 353 Python tests.
