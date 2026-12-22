# Database Design (ERD)

The PostgreSQL schema is defined by the SQLAlchemy models (`app/models/*.py`)
and the initial Alembic migration
`migrations/versions/71c759b0ec4b_initial_schema_users_import_jobs_import_.py`.
Tables: `users`, `import_jobs`, `import_rows`, `customers`.

## Mermaid ER diagram

```mermaid
erDiagram
    users ||--o{ import_jobs : "owns"
    users ||--o{ customers : "owns"
    import_jobs ||--o{ import_rows : "contains"
    customers ||--o{ import_rows : "linked by customer_id"

    users {
        integer id PK
        varchar email
        varchar email_lower UK
        varchar hashed_password
        boolean is_active
        timestamptz created_at
        timestamptz updated_at
    }

    import_jobs {
        integer id PK
        integer owner_id FK
        varchar original_filename
        text source_content
        varchar content_sha256
        varchar idempotency_key
        varchar status
        integer total_rows
        integer processed_rows
        integer successful_rows
        integer failed_rows
        integer attempt_count
        integer max_attempts
        timestamptz available_at
        timestamptz lease_expires_at
        varchar worker_id
        text last_error
        timestamptz created_at
        timestamptz started_at
        timestamptz completed_at
        timestamptz updated_at
    }

    import_rows {
        integer id PK
        integer job_id FK
        integer row_number
        varchar external_id
        text raw_data
        varchar status
        varchar error_code
        text error_message
        integer customer_id FK
        timestamptz processed_at
        timestamptz created_at
    }

    customers {
        integer id PK
        integer owner_id FK
        varchar external_id
        varchar name
        varchar email
        varchar phone
        timestamptz created_at
        timestamptz updated_at
    }
```

## Users (`app/models/user.py`, `users`)

| Column | Type | Constraints |
|--------|------|-------------|
| `id` | INTEGER | PK, indexed |
| `email` | VARCHAR(320) | NOT NULL, indexed |
| `email_lower` | VARCHAR(320) | NOT NULL, **UNIQUE**, indexed |
| `hashed_password` | VARCHAR(255) | NOT NULL |
| `is_active` | BOOLEAN | NOT NULL (default true) |
| `created_at` | TIMESTAMPTZ | NOT NULL (default now()) |
| `updated_at` | TIMESTAMPTZ | NOT NULL (default now(), onupdate now()) |

- `email_lower` unique enforces case-insensitive email uniqueness.
- `hashed_password` is an Argon2id hash; never returned by the API.

## Import jobs (`app/models/import_job.py`, `import_jobs`)

The durable job queue.

| Column | Type | Constraints |
|--------|------|-------------|
| `id` | INTEGER | PK, indexed |
| `owner_id` | INTEGER | NOT NULL, FK → users.id (RESTRICT), indexed |
| `original_filename` | VARCHAR(255) | NOT NULL |
| `source_content` | TEXT | NOT NULL (raw CSV) |
| `content_sha256` | VARCHAR(64) | NOT NULL |
| `idempotency_key` | VARCHAR(255) | NOT NULL |
| `status` | VARCHAR(20) | NOT NULL, default 'pending', indexed |
| `total_rows` | INTEGER | NOT NULL (default 0) |
| `processed_rows` | INTEGER | NOT NULL (default 0) |
| `successful_rows` | INTEGER | NOT NULL (default 0) |
| `failed_rows` | INTEGER | NOT NULL (default 0) |
| `attempt_count` | INTEGER | NOT NULL (default 0) |
| `max_attempts` | INTEGER | NOT NULL (default 3) |
| `available_at` | TIMESTAMPTZ | NOT NULL (default now()) |
| `lease_expires_at` | TIMESTAMPTZ | indexed, nullable |
| `worker_id` | VARCHAR(100) | nullable |
| `last_error` | TEXT | nullable |
| `created_at` | TIMESTAMPTZ | NOT NULL (default now()) |
| `started_at` | TIMESTAMPTZ | nullable |
| `completed_at` | TIMESTAMPTZ | nullable |
| `updated_at` | TIMESTAMPTZ | NOT NULL (default now(), onupdate now()) |

- **Unique**: `UNIQUE(owner_id, idempotency_key)` — idempotency per user.
- **Indexes**: `status`, `lease_expires_at`, `owner_id`, `id`.
- **Statuses**: `pending`, `processing`, `completed`, `failed`.
- `lease_expires_at` is set on claim and renewed; reclamation uses it to find
  stale jobs.

## Import rows (`app/models/import_row.py`, `import_rows`)

Per-row processing result within a job.

| Column | Type | Constraints |
|--------|------|-------------|
| `id` | INTEGER | PK, indexed |
| `job_id` | INTEGER | NOT NULL, FK → import_jobs.id (CASCADE), indexed |
| `row_number` | INTEGER | NOT NULL |
| `external_id` | VARCHAR(255) | nullable |
| `raw_data` | TEXT | NOT NULL (JSON of the row) |
| `status` | VARCHAR(20) | NOT NULL ('success'/'failed') |
| `error_code` | VARCHAR(50) | nullable |
| `error_message` | TEXT | nullable |
| `customer_id` | INTEGER | nullable, FK → customers.id (SET NULL), indexed |
| `processed_at` | TIMESTAMPTZ | nullable |
| `created_at` | TIMESTAMPTZ | NOT NULL (default now()) |

- **Unique**: `UNIQUE(job_id, row_number)` — prevents duplicate row results.
- **Indexes**: `customer_id`, `id`, `job_id`.

## Customers (`app/models/customer.py`, `customers`)

Successfully imported customer records.

| Column | Type | Constraints |
|--------|------|-------------|
| `id` | INTEGER | PK, indexed |
| `owner_id` | INTEGER | NOT NULL, FK → users.id (RESTRICT), indexed |
| `external_id` | VARCHAR(255) | NOT NULL |
| `name` | VARCHAR(200) | NOT NULL |
| `email` | VARCHAR(320) | NOT NULL |
| `phone` | VARCHAR(50) | nullable |
| `created_at` | TIMESTAMPTZ | NOT NULL (default now()) |
| `updated_at` | TIMESTAMPTZ | NOT NULL (default now(), onupdate now()) |

- **Unique**: `UNIQUE(owner_id, external_id)` — idempotent upsert key.
- **Indexes**: `owner_id`, `id`.

## Relationships

- `users` 1→N `import_jobs` (`import_jobs.owner_id`)
- `users` 1→N `customers` (`customers.owner_id`)
- `import_jobs` 1→N `import_rows` (`import_rows.job_id`, CASCADE on job delete)
- `customers` 1→N `import_rows` (`import_rows.customer_id`, SET NULL on customer delete)

## Constraints used for safety

- `UNIQUE(owner_id, idempotency_key)` — idempotent uploads (no duplicate jobs).
- `UNIQUE(owner_id, external_id)` — idempotent customer upserts.
- `UNIQUE(job_id, row_number)` — idempotent row upserts.
- Foreign keys: `import_jobs.owner_id` → users (RESTRICT); `customers.owner_id` →
  users (RESTRICT); `import_rows.job_id` → import_jobs (CASCADE);
  `import_rows.customer_id` → customers (SET NULL).

## Indexes (purpose)

- `users.email_lower` UNIQUE — case-insensitive login/registration lookup.
- `users.email` — plain email index.
- `import_jobs.status`, `import_jobs.lease_expires_at`, `import_jobs.owner_id` —
  worker claim/reclaim queries (`WHERE status='pending'`, lease expiry) and
  ownership filters.
- `import_rows.job_id` — per-job row queries; `customer_id` — row→customer.
- `customers.owner_id` — per-user customer listing.
- Primary keys are implicitly indexed.

The claim/reclaim queries filter on `status='pending'`/`processing` and
`lease_expires_at < now()`, so those indexes support efficient selection.
