# Build from the Agent Manager root. Builds require no cluster credentials.
FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS build
COPY deploy/requirements.txt deploy/install_cli.py /build/
RUN python3 -I /build/install_cli.py && \
    python3 -m pip install --target /deps --no-compile --no-cache-dir --disable-pip-version-check \
      --only-binary=:all: --require-hashes --no-deps -r /build/requirements.txt

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
COPY --from=build /deps/ /usr/local/lib/python3.12/site-packages/
COPY --from=build /usr/local/bin/pachctl /usr/local/bin/pachctl
WORKDIR /app
COPY harness/pach_harness/*.py /app/pach_harness/
COPY harness/pach_harness/platform_web/* /app/pach_harness/platform_web/
RUN chmod 755 /app/pach_harness /app/pach_harness/platform_web && chmod 644 /app/pach_harness/*.py /app/pach_harness/platform_web/*
ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 1000:1000
RUN python3 -B -c 'import psycopg, pach_harness.platform_service, pach_harness.platform_worker; assert psycopg.pq.__impl__ == "binary"' && \
    pachctl version --client-only
CMD ["python3", "-B", "-m", "pach_harness.platform_service"]
