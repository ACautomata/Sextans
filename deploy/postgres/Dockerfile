FROM pgvector/pgvector:pg16

# pgBackRest provides WAL archiving and PITR backups for the single primary database.
RUN apt-get update \
    && apt-get install -y --no-install-recommends pgbackrest \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -o postgres -g postgres /var/lib/pgbackrest /var/lib/pgbackrest/log
