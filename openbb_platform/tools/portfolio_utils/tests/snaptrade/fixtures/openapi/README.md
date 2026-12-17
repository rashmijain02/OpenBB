# Vendored SnapTrade OpenAPI snapshot

`api.yaml` is an unmodified copy of SnapTrade's public OpenAPI specification.
It is the contract the fixture conformance test validates against. Do not edit
it by hand; refresh it deliberately and re-run the conformance test.

| Field | Value |
| --- | --- |
| Source repository | https://github.com/passiv/snaptrade-sdks (public, MIT) |
| Source file | `api.yaml` at the repository root |
| Source commit | `444878fc3e4b93630720a6d8427c3a4c4f09116c` ("Update OpenAPI Specification (#1176)", 2026-12-02T18:42:43Z) |
| Raw URL | https://raw.githubusercontent.com/passiv/snaptrade-sdks/444878fc3e4b93630720a6d8427c3a4c4f09116c/api.yaml |
| Retrieved | 2026-12-17 (download only; the SnapTrade API was never called) |
| Matching SDK release | `snaptrade-python-sdk` 13.4.18, uploaded to PyPI 2026-12-02T19:00Z (18 minutes after this spec commit) |
| SHA-256 (LF line endings) | `aff0b68b1f5692f6bb54711e53f6a9fadc14ea9a0077cfdf69b9b8a9eeee5e3b` |
| OpenAPI version | 3.0.0 (`info.version` 1.0.0) |

`LICENSE` in this folder is the upstream MIT licence (copyright Konfig, Inc.)
that covers `api.yaml`.

The SDK pin and hashes live in
`portfolio_utils/snaptrade/requirements-snaptrade-sdk.txt`.

Notes for implementers:

- `GET /accounts/{accountId}/positions/all` returns `results` and
  `data_freshness`; `GET /accounts/{accountId}/transactions` returns `data` and
  `pagination`; balances v2 uses decimal strings and nullable `buying_power`
  and `margin`.
- `GET /accounts` and `GET /accounts/{accountId}/orders/v2` are marked
  deprecated in this snapshot, but Personal API key mode still uses
  `/accounts`. `/accounts/{accountId}/orders/all` is the non-billable order
  read. `/accounts/{accountId}/orders/recent` is billable and must never be
  called (owner decision D8).
