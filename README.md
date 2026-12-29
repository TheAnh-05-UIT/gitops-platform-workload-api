# Services of the GitOps Platform

The applications that the [GitOps Platform](https://github.com/TheAnh-05-UIT/gitops-platform) builds, scans, publishes and deploys. A commit on `main` publishes an image and a receipt. The [config repository](https://github.com/TheAnh-05-UIT/gitops-platform-config) decides what runs in the cluster.

| Path | Holds |
| --- | --- |
| `workload_api/` | A small Flask API without dependencies |
| `services/orders-api/` | A Node.js API with PostgreSQL and versioned migrations |
| `.github/workflows/release-service.yml` | The shared build, scan and publish steps |
| `scripts/publication_receipt.py` | Checks the registry and writes the receipt |

Both services listen on port 8080 and have the same routes for the platform:

| Route | Meaning |
| --- | --- |
| `GET /` | Name and version |
| `GET /healthz` | Ready for traffic. The orders API also checks its database. |
| `GET /metrics` | Request count and duration, by route and status class |

`GET /livez` exists only in the orders API. It answers even when the database is down, so a database problem does not restart every Pod.

## Run the tests

You need Python 3.12 or later, and Docker for the orders API.

```sh
pip install -r requirements.txt PyYAML==6.0.3
python -B -m unittest discover -s tests
bash services/orders-api/test.sh
```

## Add a service

1. Put the code and a `Dockerfile` in `services/<name>/`, with a script that tests the running image.
2. Copy `.github/workflows/orders-api.yml` and change the paths and the four inputs. Keep the job name `release`, because the promotion guard checks it.
3. Add one entry to `catalog/services.yaml` in the config repository and run `python -m scripts.service_catalog sync` there.

A service in another repository pins the shared workflow by a full commit SHA and needs its own copy of `scripts/publication_receipt.py`.

## Change the database schema

During a canary the old and the new version use the same database. Migrations may only add to the schema. To rename or remove a column, add the new one, release, move the data, release again, and only then remove the old column in a later release. The tests reject a migration that breaks this rule.
