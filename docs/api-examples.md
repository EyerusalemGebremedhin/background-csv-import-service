# API Examples

All endpoints are prefixed `/api/v1`. The API server defaults to
`http://127.0.0.1:8000` (docs at `/docs`).

Base URL used in examples: `http://127.0.0.1:8000`

Private endpoints require `Authorization: Bearer <access_token>`.

## Conventions

- `Idempotency-Key` header (for uploads) is required.
- Pagination: `limit` (1–100, default 20), `offset` (≥ 0, default 0). Invalid
  values return `422`.
- Missing/other-owned resources return `404` (not `403`) to avoid leaking
  existence.
- `401` = missing/invalid/expired token or inactive user.
- `409` = conflict (idempotency mismatch, or retry ineligible).
- `413` = upload exceeds 5 MB.
- `422` = validation error (missing header, malformed CSV, bad pagination).

---

## 1. Register — `POST /api/v1/auth/register`

Request (JSON):
```json
{ "email": "user@example.com", "password": "SecurePass123" }
```

Success `201`:
```json
{
  "id": 1,
  "email": "user@example.com",
  "is_active": true,
  "created_at": "2026-12-22T10:00:00Z"
}
```

Errors:
- `409` email already registered.
- `422` invalid email or password policy (8+ chars, upper, lower, digit).

---

## 2. Login — `POST /api/v1/auth/login`

Request (JSON):
```json
{ "email": "user@example.com", "password": "SecurePass123" }
```

Success `200`:
```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "token_type": "bearer"
}
```

Errors:
- `401` for unknown email, wrong password, or inactive account (identical
  response in all three cases).

---

## 3. Current user — `GET /api/v1/auth/me`

Headers: `Authorization: Bearer <token>`

Success `200`:
```json
{
  "id": 1,
  "email": "user@example.com",
  "is_active": true,
  "created_at": "2026-12-22T10:00:00Z"
}
```

Errors: `401` missing/invalid/expired token, inactive user, or nonexistent user.

---

## 4. Import a CSV — `POST /api/v1/imports`

Headers:
- `Authorization: Bearer <token>`
- `Idempotency-Key: <key>` (required, ≤ 255 chars)

Body: `multipart/form-data` with a `file` part (CSV, ≤ 5 MB).

```bash
curl -X POST http://127.0.0.1:8000/api/v1/imports \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: batch-001" \
  -F "file=@customers.csv;type=text/csv"
```

Success `202` (immediately, without waiting for processing):
```json
{
  "id": 7,
  "owner_id": 1,
  "status": "pending",
  "original_filename": "customers.csv",
  "content_sha256": "06e162c81e510ce7279a39c8d8456dd8e4226d3cbedf36b2f41a6f846390ea71",
  "idempotency_key": "batch-001",
  "total_rows": 3,
  "created_at": "2026-12-22T10:01:00Z",
  "reused": false
}
```

Errors:
- `401` missing/invalid token.
- `422` missing/invalid `Idempotency-Key`, missing file, or structurally invalid
  CSV (empty, missing required columns `external_id`/`name`/`email`, duplicate
  headers, ragged rows, no data rows, invalid UTF-8).
- `413` file exceeds 5 MB.
- `409` same key + different file.

**Same key + same file re-sent** returns `202` with the same `id` and
`"reused": true`, and no new job is created.

---

## 5. List imports — `GET /api/v1/imports`

Headers: `Authorization: Bearer <token>`
Query: `limit` (1–100, default 20), `offset` (≥ 0, default 0).

Success `200` (`ImportJobPage`):
```json
{
  "items": [
    {
      "id": 7,
      "owner_id": 1,
      "status": "completed",
      "original_filename": "customers.csv",
      "content_sha256": "06e162c81e510ce7279a39c8d8456dd8e4226d3cbedf36b2f41a6f846390ea71",
      "idempotency_key": "batch-001",
      "total_rows": 3,
      "processed_rows": 3,
      "successful_rows": 2,
      "failed_rows": 1,
      "attempt_count": 1,
      "max_attempts": 3,
      "last_error": null,
      "created_at": "2026-12-22T10:01:00Z",
      "started_at": "2026-12-22T10:01:01Z",
      "completed_at": "2026-12-22T10:01:05Z",
      "available_at": "2026-12-22T10:01:00Z",
      "lease_expires_at": null
    }
  ],
  "total": 1,
  "limit": 20,
  "offset": 0
}
```

Errors: `401`; `422` invalid pagination (e.g. `limit=0`, `limit=101`, `offset=-1`).

The list is newest-first and scoped to the authenticated user; other users'
jobs never appear.

---

## 6. Job status — `GET /api/v1/imports/{job_id}`

Headers: `Authorization: Bearer <token>`

Success `200` (`ImportJobDetail`): same fields as a list item, e.g.
```json
{
  "id": 7,
  "owner_id": 1,
  "status": "processing",
  "total_rows": 1000,
  "processed_rows": 600,
  "successful_rows": 570,
  "failed_rows": 30,
  "attempt_count": 1,
  "max_attempts": 3,
  "last_error": null,
  "created_at": "...",
  "started_at": "...",
  "completed_at": null,
  "available_at": null,
  "lease_expires_at": "2026-12-22T10:05:30Z"
}
```

Errors:
- `401` missing/invalid token.
- `404` job not found or belongs to another user.

Note: `source_content` and `worker_id` are never exposed.

---

## 7. Row-level errors — `GET /api/v1/imports/{job_id}/errors`

Headers: `Authorization: Bearer <token>`
Query: `limit` (1–100, default 20), `offset` (≥ 0, default 0).

Success `200` (`ImportRowErrors`):
```json
{
  "job_id": 7,
  "total_errors": 50,
  "limit": 20,
  "offset": 0,
  "items": [
    {
      "row_number": 3,
      "external_id": "C002",
      "status": "failed",
      "error_code": "INVALID_EMAIL",
      "error_message": "email 'invalid-email' is not a valid address",
      "raw_data": "{\"external_id\":\"C002\",\"name\":\"Sara\",\"email\":\"invalid-email\",\"phone\":null}"
    }
  ]
}
```

Errors:
- `401`; `404` job not found/other-owned; `422` invalid pagination.

Only failed rows are returned, ordered by `row_number`. Valid rows are not
included here (they are reflected in `successful_rows`/`failed_rows` and in the
customer list).

---

## 8. Retry — `POST /api/v1/imports/{job_id}/retry`

Headers: `Authorization: Bearer <token>`

Only jobs in the terminal `failed` state are eligible.

Success `202` (`ImportJobDetail`, now `pending` with a fresh attempt cycle):
```json
{
  "id": 9,
  "owner_id": 1,
  "status": "pending",
  "total_rows": 100,
  "processed_rows": 0,
  "successful_rows": 0,
  "failed_rows": 0,
  "attempt_count": 0,
  "max_attempts": 3,
  "last_error": null,
  "created_at": "...",
  "started_at": null,
  "completed_at": null,
  "available_at": "2026-12-22T10:10:00Z",
  "lease_expires_at": null
}
```

The worker picks it up on its next poll and reprocesses idempotently (no duplicate
customers/rows).

Errors:
- `401`; `404` job not found/other-owned.
- `409` if the job is not `failed` (e.g. `pending`, `processing`, `completed`).

---

## 9. List customers — `GET /api/v1/customers`

Headers: `Authorization: Bearer <token>`
Query: `limit` (1–100, default 20), `offset` (≥ 0, default 0).

Success `200` (`CustomerPage`):
```json
{
  "items": [
    {
      "id": 101,
      "owner_id": 1,
      "external_id": "C001",
      "name": "Sara",
      "email": "sara@example.com",
      "phone": null,
      "created_at": "2026-12-22T10:05:01Z",
      "updated_at": "2026-12-22T10:05:01Z"
    }
  ],
  "total": 2,
  "limit": 20,
  "offset": 0
}
```

Errors: `401`; `422` invalid pagination. Scoped to the authenticated user.

---

## 10. Get one customer — `GET /api/v1/customers/{customer_id}`

Headers: `Authorization: Bearer <token>`

Success `200` (`CustomerDetail`):
```json
{
  "id": 101,
  "owner_id": 1,
  "external_id": "C001",
  "name": "Sara",
  "email": "sara@example.com",
  "phone": null,
  "created_at": "2026-12-22T10:05:01Z",
  "updated_at": "2026-12-22T10:05:01Z"
}
```

Errors: `401`; `404` not found or belongs to another user.

---

## 11. Health — `GET /health`

No auth required. Success `200`:
```json
{ "status": "ok" }
```

---

## Idempotency-Key usage (summary)

- Include an `Idempotency-Key` on every `POST /api/v1/imports`.
- Same key + same file → `202`, same job id, `"reused": true`.
- Same key + different file → `409`.
- Keys are scoped per user (`UNIQUE(owner_id, idempotency_key)`); different users
  may use the same key independently.

## Pagination examples

```bash
# first page
curl -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:8000/api/v1/imports?limit=20&offset=0"

# next page
curl -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:8000/api/v1/imports?limit=20&offset=20"
```

Responses include `items`, `total` (full count), `limit`, `offset`. Invalid
values (`limit=0`, `limit=101`, `offset=-1`) return `422`.

## Retry example (curl)

```bash
curl -X POST http://127.0.0.1:8000/api/v1/imports/9/retry \
  -H "Authorization: Bearer $TOKEN"
# → 202 (job requeued as pending, attempt_count=0)
# retrying a non-failed job → 409
```

## Error responses (generic)

- `401 { "detail": "Could not validate credentials" }` (with `WWW-Authenticate`)
- `404 { "detail": "Import job not found" }` or `"Customer not found"`
- `409 { "detail": "Only failed jobs can be retried; this job is 'pending'" }`
  or `"Idempotency-Key already used with a different file"`
- `413 { "detail": "File exceeds the maximum allowed size of 5 MB" }`
- `422` FastAPI validation errors with a structured `detail` array
