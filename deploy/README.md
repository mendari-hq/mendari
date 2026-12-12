# Deploying Mendari at your organization

**Start with [`site/`](site): one machine, one command.** `./mendari-site install` asks the few
things only you can answer, generates every secret, and starts the engine, its database, its
scheduled jobs and backups, and a front that serves https. The one-page guide is
[`docs/guides/install-at-your-site.md`](../docs/guides/install-at-your-site.md).

The other templates run the engine on infrastructure you already operate, with Postgres, your
identity provider, PHI mode and the scheduled jobs. Read
[`docs/deploying-with-phi.md`](../docs/deploying-with-phi.md) first: it explains every setting
below and the checks to run before go-live.

| Template | For |
|---|---|
| [`site/`](site) | One machine with Docker and nothing else to bring: `./mendari-site install` |
| [`onprem/`](onprem) | One server with Docker where you bring the proxy, the certificate and the backups: `docker compose --env-file .env up -d` |
| [`kubernetes/`](kubernetes) | A cluster: `kubectl apply -f kubernetes/mendari.yaml` after creating the secret |
| [`onprem/nginx-limits.conf`](onprem/nginx-limits.conf) | A reverse proxy in front of either, with per-address limits on sign-in |
| [`vercel/`](vercel) | The project's own Vercel deployment: its firewall rule and runbook |

A release publishes one image to GitHub Container Registry (workflow `release`, started by a
maintainer, never by a tag push alone), for linux/amd64 and linux/arm64: `mendari-engine`, which
serves every bundled agent. To build your own instead: `docker build .`, or, for an image that
serves only one agent, `docker build --build-arg AGENT=mendari/portal-message-agent .`.

The image installs exactly the dependencies in `uv.lock`, on a base image pinned by digest.
**Deploy by digest, not by tag**: `ghcr.io/mendari-hq/mendari-engine:v0.5.1@sha256:<digest>`
(a release's tag is `v` and the package version; `docker buildx
imagetools inspect <image>:<tag>` shows the digest), in `MENDARI_IMAGE` for docker
compose, with `./mendari-site install --image` for `site/`, and in both `image:` fields for
Kubernetes. A tag can be pushed again; a digest always names the same image you tested.
[`docs/operations/verifying-a-release.md`](../docs/operations/verifying-a-release.md) shows how
to check a release before you run it: the image's signature and the commit it was built from
(for releases after 0.2.1), the list of what is in it, and the Python package's provenance.

## Upgrading

A release that raises the database's mark migrates it, and its notes say so
([`docs/operations/upgrades.md`](../docs/operations/upgrades.md)). Once it is migrated, the
database refuses what an older release writes, and an older release cannot open it again; until
it is migrated, the new release reads it and writes nothing. So such an upgrade is never a
rolling one. On `site/`, `./mendari-site upgrade` does all of it. Elsewhere, in this order:

1. **Stop every engine of the older release**, and the daily jobs.
2. **Back the database up.** Going back across the migration is its restore.
3. **Migrate it by name**, with the new release, and read what it did.
4. **Start the new release.**

| Template | 1. Stop | 2. Back up | 3. Migrate | 4. Start |
|---|---|---|---|---|
| [`kubernetes/`](kubernetes) | `kubectl scale deployment/mendari --replicas=0`, then `kubectl patch cronjob mendari-daily -p '{"spec":{"suspend":true}}'` | `pg_dump --format=custom --file mendari-before-upgrade.dump "$DATABASE_URL"` | the Job in [`kubernetes/migrate.yaml`](kubernetes/migrate.yaml), with the new image: `kubectl apply -f migrate.yaml`, then `kubectl wait --for=condition=complete job/mendari-migrate` | both `image:` fields of `mendari.yaml` set to the new release: `kubectl apply -f mendari.yaml`, and the CronJob resumed |
| [`onprem/`](onprem) | `docker compose stop engine jobs` | `docker compose exec -T postgres pg_dump -U mendari --format=custom mendari > mendari-before-upgrade.dump` | `MENDARI_IMAGE` set to the new release in `.env`: `docker compose --env-file .env run --rm migrate` | `docker compose --env-file .env up -d` |

Each template's header gives the same steps in full. **A failed migration may have committed
one or both stores.** Keep writers stopped until you have checked both marks. On `site/`,
follow the [interrupted upgrade procedure](../docs/guides/install-at-your-site.md#upgrades).
A release that does not migrate (its notes say so, and
`mendari migrate --check` with it says each store is up to date) is started in place of the
older one, as any other change of image.
