# Postgres 18 + pgvector 1.0.0 (base image) + Apache AGE 1.8.0 (built from the PG18 release tag).
FROM pgvector/pgvector:1.0.0-pg18-trixie
ARG AGE_REF=PG18/v1.8.0-rc0
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential bison flex git ca-certificates postgresql-server-dev-18 \
 && git clone --depth 1 --branch "$AGE_REF" https://github.com/apache/age.git /tmp/age \
 && make -C /tmp/age -j"$(nproc)" && make -C /tmp/age install \
 && rm -rf /tmp/age && apt-get purge -y build-essential bison flex git postgresql-server-dev-18 && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/*
