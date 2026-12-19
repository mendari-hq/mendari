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
**Deploy by digest, not by tag**: `ghcr.io/mendari-hq/mendari-engine:v0.5.2@sha256:<digest>`
(a release's tag is `v` and the package version; `docker buildx
imagetools inspect <image>:<tag>` shows the digest), in `MENDARI_IMAGE` for docker
compose, with `./mendari-site install --image` for `site/`, and in both `image:` fields for
Kubernetes. A tag can be pushed again; a digest always names the same image you tested.
[`docs/operations/verifying-a-release.md`](../docs/operations/verifying-a-release.md) shows how
to check a release before you run it: the image's signature and the commit it was built from
(for releases after 0.2.1), the list of what is in it, and the Python package's provenance.

## Upgrading

[Check the release notes and upgrade requirements](../docs/operations/upgrades.md).
Drain every writer when moving between 0.5.0 and 0.5.1, including engine-only
deployments that stay at engine `/5`. An older engine can still change a retry
reservation under that mark. Pause incoming work and reconcile outstanding
requests and uploads. On `site/`, use the site upgrade procedure. From 0.5.2 to 0.6.0
the engine's mark rises to `/6`: 0.5.2 cannot open the database afterwards, and
[going back](../docs/operations/upgrades.md#going-back) is a restore.

1. **Stop every engine of the older release**, and the daily jobs.
2. **Back the database up.** Verify the backup and final signed checkpoint.
3. **Migrate it by name** if required and verify each store independently.
4. **Start the new release.**

| Template | 1. Stop | 2. Back up | 3. Migrate | 4. Start |
|---|---|---|---|---|
| [`kubernetes/`](kubernetes) | `kubectl patch cronjob mendari-daily -p '{"spec":{"suspend":true}}'`, `kubectl scale deployment/mendari --replicas=0`, then inspect `kubectl get jobs` and `kubectl get pods` by `ownerReferences` as in the [migration template](kubernetes/migrate.yaml). Wait for existing jobs and their pods to finish. | `pg_dump --format=custom --file mendari-before-upgrade.dump "$DATABASE_URL"` | With the verified direct target and new image, run `kubectl apply -f migrate.yaml`, then `kubectl wait --for=condition=complete job/mendari-migrate` | Keep schedules suspended and use the release digest in both images. Run `kubectl apply -f mendari.yaml`. Verify the rollout and signed history before resuming. |
| [`onprem/`](onprem) | `docker compose stop engine jobs` | `docker compose exec -T postgres pg_dump -U mendari --format=custom mendari > mendari-before-upgrade.dump` | `MENDARI_IMAGE` set to the new release in `.env`: `docker compose --env-file .env run --rm migrate` | `docker compose --env-file .env up -d` |

Each template's header gives the same steps in full. **A failed migration may have committed
one or both stores.** Keep writers stopped until you have checked both marks. On `site/`,
follow the [interrupted upgrade procedure](../docs/guides/install-at-your-site.md#upgrades).
If registry signing has occurred or its status is uncertain, preserve signed
history and repair forward. Follow the [Kubernetes schedule suspension
rules](https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/#schedule-suspension).
Suspension leaves existing Jobs running. Check older Jobs without the new
labels too. Reconcile missed schedules before enabling them again.
