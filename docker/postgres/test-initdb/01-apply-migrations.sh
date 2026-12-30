#!/usr/bin/env bash
# Apply every migration, in order, to the throwaway test database.

set -euo pipefail

for migration in 0001_init.sql 0002_api_key_sha256.sql 0003_api_key_expires_at.sql; do
    psql -v ON_ERROR_STOP=1 \
        --username "$POSTGRES_USER" \
        --dbname "$POSTGRES_DB" \
        -f "/migrations/$migration"
done
