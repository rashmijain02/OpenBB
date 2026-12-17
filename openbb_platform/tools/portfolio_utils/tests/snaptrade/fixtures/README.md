# Synthetic SnapTrade fixtures (FS-006, #1546)

Every value here is invented. There are no real account numbers, names,
symbols, balances or credentials, and no recording of any live call. The
corpus exists so adapters, normalizers, repositories and readers can be built
and tested offline against the pinned OpenAPI snapshot in `openapi/`.

`manifest.json` indexes each file: HTTP method, path, status, headers (error
bodies), the schema component it must satisfy, `conformance` (`valid` or
`invalid` on purpose), edge-case tags and the PRD section 18 test ids it
supports. `tests/snaptrade/test_fixture_conformance.py` validates every file
against `openapi/api.yaml`, and checks that each deliberately invalid file
really fails.

## Canary values

Tests that check logs, exceptions, AI-visible output or exports for leaks use
these. They are defined in `tests/snaptrade/isolation.py` and must never be
rendered anywhere a real value would be hidden.

| Canary | Value |
| --- | --- |
| Account number | `CANARY-ACCT-0000-9999` |
| Symbol | `CNRYX` |
| Amount | `987654.321` |
| Secret-shaped strings | `CANARY-CLIENT-ID-0000`, `CANARY-CONSUMER-KEY-0000`, `CANARY-SIGNATURE-0000` (never stored in a fixture; tests inject them) |

Other fake identifiers follow the patterns `CANARY-ACCT-NNNN-NNNN`,
`CANARY-INST-NNNN`, `CANARY-TX-NNNN`, `CANARY-ORD-NNNN`, `CANARY-LOT-NNNN` and
UUIDs of the form `00000000-0000-4000-8000-NNNNNNNNNNNN`.

## Layout

| Folder | Operation | Notes |
| --- | --- | --- |
| `accounts/` | `GET /accounts` | five accounts: normal, empty with initial sync incomplete, joint duplicate on a second connection, unrelated broker with a colliding last four, closed; plus an empty list |
| `positions/` | `GET /accounts/{id}/positions/all` | rich mixed account; complete empty account; stale response from a disabled connection (HTTP 200); missing `data_freshness` (invalid on purpose) |
| `tax_lots/` | positions with `tax_lots` | lots present (sum differs from aggregate basis, null lot dates), empty list, key omitted, feature disabled |
| `balances_v2/` | `GET /accounts/{id}/balances/v2` | multi-currency cash with negative margin cash and buying power; zero versus null; unknown currency; disabled-connection 200 |
| `transactions/` | `GET /accounts/{id}/transactions` | three consistent pages (11 records, limit 4); shifted page after a new activity; late activity; corrections and reversal; two genuine identical events with null ids; empty initial sync; disabled-connection 200; malformed page (invalid on purpose) |
| `orders/` | `GET /accounts/{id}/orders/all` | executed and partially executed orders; empty list (does not prove there are no open orders) |
| `errors/` | error bodies | 429 (with `Retry-After` in the manifest), 401, 401 clock skew, 403 feature not enabled, 500, 503 |

Meaning of absent values (kept distinct, never coerced): `"0"` is zero,
`null` is unknown/unavailable, and an omitted key is missing. Money is a
decimal string; the only JSON number is the spec-defined
`Account.balance.total.amount`, which the loader reads as `Decimal`.

Transaction `type` strings that the spec does not enumerate (`TRANSFER_OUT`,
`TRANSFER_IN`, `SPLIT`, `OPTION_EXPIRATION`, `REVERSAL`) are synthetic
stand-ins; confirm real values during the owner's live pilot (AT-27).

## Adding a fixture

1. Add the JSON file and a manifest entry (schema, edges, `at` ids).
2. Use only invented values with the canary patterns above.
3. Run `tests/snaptrade`. The conformance test fails on orphan files, unknown
   paths or schemas, and any operation the program forbids (`orders/recent`,
   refresh, trade, transfer).
