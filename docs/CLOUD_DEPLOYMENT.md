# Cloud deployment and operations

## Current deployment boundary

The repository now builds a non-root Python 3.12.16 image and supplies separate Compose services for the read-only dashboard and a one-shot daily research job. SQLite lives in a named Docker volume, outside the image. The default dashboard port is bound to `127.0.0.1`; the dashboard has no broker controls. The job invokes the existing daily runner with `--wait-for-session`, which waits for today's XNYS session close plus the configured feed delay and skips a holiday invocation. The XNYS calendar supplies daylight-saving transitions and early closes. `ALPACA_SIP_DELAY_MINUTES` must remain at least 15.

Cloudflare Containers are **not yet a supported production target for this SQLite application**. Container local disk starts fresh after sleep/restart and may move between hosts. The SQLite file contains dataset-feed metadata, immutable scan and backtest records, run claims, risk records, and Telegram notification deduplication; losing or splitting it can cause data loss or duplicate work. Containers' Durable Object SQLite storage is a Workers/DO SQL API, not a POSIX-mounted database file for Python's `sqlite3`. D1 has the same adapter/API mismatch. R2 FUSE is documented by Cloudflare, but a shared SQLite database with WAL, locking, atomic rename and simultaneous dashboard/runner access has not been validated over that mount. Do not point this Compose volume at ephemeral Container disk or run concurrent SQLite writers against an unvalidated FUSE mount.

Cloudflare deployment is blocked pending one of these implementations and tests:

1. A transactionally correct repository adapter and migration for Durable Object SQLite or D1, including a single writer/serialization model and preserved uniqueness/claim semantics; or
2. A supported external persistent database service and a compatible repository implementation; or
3. An independently validated persistent POSIX-volume service with correct SQLite locking and crash guarantees.

R2 is suitable for versioned offline backup objects after using SQLite's backup API. It is not a live shared database. A practical first remote deployment is a small VM with a persistent block volume, Docker Compose, and Cloudflare Tunnel plus Access in front of the dashboard. The Compose port is loopback-bound, so do not expose port 8501 directly. The user must authenticate through an allow-list Access policy. Another managed container host is suitable only if it documents durable mounted volumes, private ingress, backups, and one-shot scheduled jobs.

## Local Docker / VM deployment

Requirements: Docker Engine/Desktop with Compose v2 and a host with a persistent filesystem. The Docker daemon and Compose deployment are not included in source control. Never put `.env` into the image. Compose reads variables from the project `.env` file for local operation; a cloud secret manager should inject the variables directly at runtime.

1. Copy `.env.example` to `.env`; fill only credentials already configured for the research providers. Keep `ALPACA_PAPER=true`. Set `ALPACA_DATA_FEED=sip` only when SIP retrieval is intended and available. `SEC_USER_AGENT` must be a valid identifying contact string. Do not put secrets in `daily-research.json`.

   | Variable | Use / default |
   |---|---|
   | `ALPACA_API_KEY`, `ALPACA_API_SECRET` | Provider credentials, injected at runtime |
   | `ALPACA_DATA_FEED` | Compose defaults to `sip`; explicit `iex` stays separate |
   | `ALPACA_SIP_DELAY_MINUTES` | Defaults to `15`; configuration rejects values below 15 |
   | `ALPACA_PAPER` | Runner forces `true`; no order service is started |
   | `FINNHUB_API_KEY` | Optional provider credential |
   | `FINNHUB_REQUESTS_PER_MINUTE` | Defaults to `60`, maximum 60 |
   | `SEC_USER_AGENT` | Required identifying SEC contact string for SEC requests |
   | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Optional; notifications stay disabled unless both are set |
   | `RESEARCH_MAX_SYMBOLS` | Defaults to `250`, maximum 1,000 |
   | `DASHBOARD_PORT` | Optional host loopback port, default `8501` |
   | `SWINGTRADER_VOLUME_NAME` | Optional Docker volume name, default `swingtrader-data` |

   For cloud hosting, inject provider/Telegram values through the host or cloud secret manager. Do not bake them into build arguments, image labels or deployment manifests.
2. Build and start the private dashboard:

   ```sh
   docker compose build
   docker compose up -d dashboard
   docker compose ps
   ```

   Open `http://127.0.0.1:8501`. The health check uses Streamlit's `/_stcore/health` endpoint. The dashboard reads `/var/lib/swingtrader/research.sqlite` from the named `swingtrader-data` volume. To choose another local port, set `DASHBOARD_PORT` in the invoking shell or ignored `.env`.

3. Schedule one-shot jobs from the host's cron/systemd timer or cloud job scheduler. The trigger may run daily; holiday/weekend invocations exit without scanning. On a session date the job waits across the actual exchange close and configured SIP delay, then returns after one run:

   ```sh
   docker compose run --rm research-runner
   ```

   Do not enable the continuous `--schedule` mode in this service. The durable unique XNYS-date claim prevents overlapping invocations from both completing the same session; notification event claims in the same SQLite file prevent repeated Telegram sends after restart. A prior `IN_PROGRESS` or failed session remains blocked until inspected and explicitly recovered. Recovery is deliberate:

   ```sh
   docker compose run --rm --entrypoint swing-trader-research research-runner \
     daily-research.json --database /var/lib/swingtrader/research.sqlite \
     --feed sip --recover
   ```

   Use this only after verifying provider/run state. The explicit recovery command does not change feed metadata.

4. Existing research DB migration: stop both services first, then copy the source database into the named volume. From the repository root, for a source `datasets/daily-sip.sqlite`:

   ```sh
   docker compose stop dashboard
   docker compose run --rm -v "$PWD/datasets:/import:ro" --entrypoint python dashboard \
     -c "import shutil; shutil.copyfile('/import/daily-sip.sqlite', '/var/lib/swingtrader/research.sqlite')"
   docker compose up -d dashboard
   ```

   Check that the copied file's `historical_dataset_metadata` remains intact and that the selected feed agrees with it. Never merge IEX and SIP candles by renaming metadata. Take a backup before migration.

5. Back up while the application is online using SQLite's online backup API:

   ```sh
   docker compose run --rm --entrypoint swing-trader-db dashboard backup \
     /var/lib/swingtrader/research.sqlite /var/lib/swingtrader/backup-$(date -u +%Y%m%dT%H%M%SZ).sqlite
   ```

   Copy completed backup files off the VM to encrypted object storage with restricted access and a retention policy. Do not upload raw `.sqlite` files from an active database using ordinary filesystem copy; WAL contents may be missing. A backup destination in the volume is convenient for local restore but is not an independent disaster-recovery copy.

6. Restore only while runner and dashboard are stopped. The source is validated with `PRAGMA integrity_check`; replacing an existing target requires `--replace` and first creates a timestamped safety copy:

   ```sh
   docker compose stop dashboard
   docker compose run --rm --entrypoint swing-trader-db dashboard restore \
     /var/lib/swingtrader/backup-20261222T000000Z.sqlite \
     /var/lib/swingtrader/research.sqlite --replace
   docker compose up -d dashboard
   ```

   Replace the example backup timestamp with the actual object path. After restart inspect dashboard coverage/health and the stored feed metadata before enabling any scheduled job. Keep the pre-restore copy until verification is complete.

7. Monitor `docker compose ps`, `docker compose logs --since=24h dashboard`, host disk space, backup age, SQLite integrity, and `daily_research_runs` status. Logs contain operational status and provider error categories; never enable shell tracing or print environment values. Alert on unhealthy dashboard, failed jobs, stale backups, and un-recovered run claims. `docker compose down` preserves the named volume; `docker compose down -v` **deletes it** and must not be used for routine updates.

## Cloudflare Tunnel and Access for a VM

1. Provision a VM and a persistent block volume sized for the SQLite history and backup staging. Restrict SSH and patch the host. Install Docker Engine/Compose v2 and copy the application release and `.env` through a secrets-safe channel.
2. Run the Compose dashboard as above. Keep `8501` bound to loopback.
3. Install `cloudflared` as a service and create a named Tunnel with ingress to `http://127.0.0.1:8501`; deny unmatched ingress. Do not configure public origin bypass.
4. Create a Cloudflare Access self-hosted application for the dashboard hostname. Add an explicit identity allow-list, short session lifetime and MFA/identity-provider controls appropriate to the account. Test that an unauthenticated browser is denied and an authorized account is allowed. Keep the origin firewall closed to direct public traffic.
5. Schedule the Compose one-shot job with a host timer or managed scheduler, retaining one invocation per expected XNYS session. The runner's own calendar readiness and database claim remain authoritative.
6. Configure encrypted, versioned off-host backups and periodically perform a restore drill to a separate volume. Roll back by stopping the job/dashboard, restoring the last verified backup, reverting the application image/release, then checking schema/data health before resuming.

Cloudflare Access has a [Free plan with a 50-user limit](https://www.cloudflare.com/plans/zero-trust-services/) as currently published. This deployment uses one owner; identity-provider or other account-specific costs can still apply. Cloudflare Tunnel and Access config are not deployed by this repository.

## Cloudflare Containers: future path and current cost estimate

Containers are billed by provisioned memory/disk while active and actual CPU time, and also use Workers and Durable Objects. Cloudflare's current published Workers Paid base is **$5/month**, including 25 GiB-hours memory, 375 vCPU-minutes, and 200 GB-hours disk; additional usage is charged by the published rates. A daily 10-minute `basic` runner for 30 days would use roughly 5 GiB-hours memory, at most 75 vCPU-minutes at full 0.25-vCPU utilization, and 20 GB-hours disk, all within those included allotments. This is an illustrative compute estimate, not a complete quote: Worker/DO usage, logs, networking, and account-specific charges may add cost. A continuously active basic dashboard for 30 days would provision roughly 720 GiB-hours and 2,880 GB-hours; at the currently listed overage rates, memory and disk alone add about $6.93/month above the included units, plus the base and other usage. Sleep behavior and actual execution time change this substantially. See [Containers pricing](https://developers.cloudflare.com/containers/platform/pricing/).

R2 currently includes 10 GB-month Standard storage, 1 million Class A operations, 10 million Class B operations, and free egress. Standard storage is listed at $0.015/GB-month through 2026-12-31 for subscriptions started before 2027-01-01 and $0.0185/GB-month for new subscriptions from 2027-01-01; verify the account invoice calculator before use. R2 Class A/B operations are separately priced. See [R2 pricing](https://developers.cloudflare.com/r2/pricing/).

Cloudflare's Container FAQ confirms that when an instance sleeps, the next start uses a fresh disk; snapshots preserve an immutable point-in-time image, while a FUSE R2 path is an option with non-SSD characteristics. Neither feature alone establishes safe mutable SQLite semantics for this application. See [Container FAQ](https://developers.cloudflare.com/containers/faq/). D1 and Durable Object SQLite are attractive durable stores but need an application storage adapter and migration. They are not a drop-in replacement for local Python `sqlite3`.

No Cloudflare resources were created and no cost was incurred for this work. The actual Cloudflare Container deployment is intentionally not declared ready until the persistence adaptation and cross-instance tests are complete.

## Security and safety

- Image build context excludes `.env`, databases, datasets, backups, virtual environments and generated files. `.gitignore` excludes the same runtime state, and `git ls-files` showed no real `.env`, database, dataset, venv or credential-named file tracked during this review.
- The runtime is non-root. Secrets are environment-injected and not copied into image layers. Use a cloud secrets service, not image build args or committed files.
- The dashboard is read-only and loopback-bound by default. Access authentication belongs in front of it; do not expose Streamlit directly to the public Internet.
- `ALPACA_PAPER` is forced true in the runner container. The application has no configured live-order workflow. No paper orders are submitted by these services.
- Provider requests happen only when the explicit one-shot job is run. Docker image construction and dashboard startup make no provider requests.
- Backup operations use SQLite's online backup API, validate integrity, avoid accidental overwrite, and preserve a pre-restore safety copy. Stop application processes before restore.

## Validation status

This repository has no Docker executable in the implementation environment, so `docker compose config`, image build, health-check behavior, named-volume restart persistence, signal behavior under container stop, Tunnel, Access, and remote restore were not executed here. Python unit tests cover backup/restore integrity and data preservation, as well as one-shot XNYS readiness wiring. Full pytest, compileall and `git diff --check` results are recorded in PROJECT_STATUS.md.
