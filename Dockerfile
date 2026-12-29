FROM python:3.12-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc

# Take security fixes released after the base image. Alpine deletes old packages, so do not pin exact versions.
RUN apk upgrade --no-cache
WORKDIR /app

COPY requirements-linux.lock .
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements-linux.lock

COPY workload_api/ ./workload_api/

USER 10001:10001
EXPOSE 8080

CMD ["gunicorn", "--workers", "1", "--bind", "0.0.0.0:8080", "workload_api.app:app"]
