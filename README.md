# MedHub Daily Incremental Ingestion

This pipeline loads MedHub mirror views from `DWPRDSQL.MedHubMirror` into the `dbo` schema of `RADClinicalDev` on `AZMSFACACTDB02.swmed.org`.

## Files

- `config/medhub_tables.json` - table/view mappings, load type, primary key, cursor column, filters, and initial watermarks.
- `run_medhub_pipeline.py` - dry-run validator and live ingestion runner.
- `sql/create_pipeline_watermark.sql` - control table DDL for delta cursors.
- `sql/create_medhub_pc_tables.sql` - creates the seven procedure and case log destination tables.
- `requirements.txt` - Python dependency list.

## Credentials

The source SQL login password must come from the environment:

```bash
export MEDHUB_SVC_PASSWORD='...'
```

The source defaults are:

- Server: `DWPRDSQL`
- Database: `MedHubMirror`
- User: `swmed\SVC_RADSSAS`

The local `.env` can override the source user:

```bash
MEDHUB_SOURCE_USER=swmed\SVC_RADSSAS
```

If the account must use integrated/Kerberos auth instead of SQL-style `UID`/`PWD`, set `MEDHUB_SOURCE_AUTH=trusted` after Kerberos is configured on the host.

The target defaults are:

- Server: `AZMSFACACTDB02.swmed.org`
- Database: `RADClinicalDev`
- Auth: trusted/integrated authentication

If the warehouse uses SQL authentication instead, set:

```bash
export MEDHUB_TARGET_AUTH=sql
export MEDHUB_TARGET_USER='...'
export MEDHUB_TARGET_PASSWORD='...'
```

You can also put these values in a local `.env` file. `.env` is ignored by git and must not be committed.

For a fully custom connection string, set `MEDHUB_SOURCE_CONNECTION_STRING` or `MEDHUB_TARGET_CONNECTION_STRING`.

## Setup

Install the Microsoft ODBC Driver 17 or 18 for SQL Server on the host, then install Python dependencies:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

The config defaults to `ODBC Driver 18 for SQL Server`. Override if needed:

```bash
export MEDHUB_SOURCE_DRIVER='ODBC Driver 17 for SQL Server'
export MEDHUB_TARGET_DRIVER='ODBC Driver 17 for SQL Server'
```

## Dry Run

Dry-run mode connects to both servers, verifies each source view and target table, checks required primary key/cursor columns, and logs row counts without writing.

```bash
source .venv/bin/activate
python run_medhub_pipeline.py --dry-run
```

To test one table:

```bash
python run_medhub_pipeline.py --dry-run --table Medhub_sh_requests
```

## Live Run

The live run creates `dbo.pipeline_watermark` if it does not already exist and registers any missing delta-table watermarks from the config. Existing watermark values are preserved.

```bash
source .venv/bin/activate
python run_medhub_pipeline.py
```

Full-load tables are truncated and reloaded each run. Delta tables read rows where the cursor column is greater than the stored watermark, merge by primary key, and update the watermark only after that table commits successfully.

### Procedure and case log tables

Run [the PC table setup script](sql/create_medhub_pc_tables.sql) in the destination database
before running the loader. The script uses the `SWMSDWDBPRD11` linked server and preserves
existing destination tables. The loader account needs permission to truncate and insert
into the four lookup tables and permission to insert, update, and delete rows in the
three log tables.

| Load method | Destination tables |
| --- | --- |
| Snapshot delta over the rolling five-year window | `Medhub_pc_logs` (`logID`), `Medhub_pc_logs_procedures` (`procedureID`), `Medhub_pc_logs_diagnosis` (`diagnosisID`) |
| Full reload of the entire lookup | `Medhub_pc_lists_procedures`, `Medhub_pc_lists_locations`, `Medhub_pc_lists_roles`, `Medhub_pc_lists_diagnosis` |

The window includes procedure dates from five years before the source server's run date
through that date. Both child views use the same set of retained parent IDs. The join
strips the leading double quote from the parent `logID` for numeric comparison and
preserves source values when copying rows.

Each snapshot delta stages the full five-year source selection, matches rows by key,
and applies inserts, changed rows, and removals to the destination. Rows that age out
of the window are removed automatically. The first run fills an empty destination.

The default run stages the seven tables in session-local temporary tables, validates
the staged rows, and publishes all seven in one transaction. The final tables show
the new data after the log reports `Published 7 MedHub PC table(s) in one transaction`.
With `--table`, the transaction covers the selected PC tables. Select all seven when
testing a coordinated live refresh. The seven tables need no watermarks.

### Existing incremental tables

`Medhub_users` uses `filtered_upsert`: every run reads rows matching `ISNULL(password_changed,'1970-01-01') > '2000-01-01'` and MERGEs them by `userID` without truncating the target. This is intentional because `vw_Users` has no reliable modification timestamp, and `password_changed` includes future values through 2037, which makes it unsafe as a high-watermark cursor.

Because the warehouse already has a snapshot, seed delta watermarks from the current target tables before the first live load:

```bash
python run_medhub_pipeline.py --seed-watermarks-from-target --dry-run
python run_medhub_pipeline.py --seed-watermarks-from-target
```

The dry-run form only reports the proposed watermark values. The live form writes only `dbo.pipeline_watermark`; it does not load source rows into target tables.

The delta tables without a reliable timestamp cursor use their primary key as the cursor:

- `Medhub_users_residents_education.educationID`
- `Medhub_users_residents_pg.pgID`
- `Medhub_users_residents_pg_appt.apptID`
- `Medhub_sh_timesheets.tsID`
- `Medhub_users_students.studentId`
- `Medhub_users_students_enrollment.enrollmentID`

That captures new higher-ID rows idempotently. If these source views expose a reliable modification timestamp, switch `cursor_column` in the config to that timestamp to capture updates to existing IDs.

`Medhub_users_students` and `Medhub_users_students_enrollment` are explicitly insert-only loads. Because their source views have no modification timestamp, edits to already-loaded rows are not captured; only rows with a primary key above the stored watermark are extracted. Capturing updates later will require the source views to expose a reliable modification column.

Every `Medhub_users_students_enrollment` extract also applies the permanent `start_date > '2021-07-01'` source filter. This fixed scope filter is applied in addition to the `enrollmentID` watermark predicate and does not advance or replace that watermark.

These source ID columns are `nvarchar`; the config uses a numeric `cursor_expression` so quoted text ID values can still be compared as numeric watermarks.

For `Medhub_sh_timesheets`, the required `tsdate > '2026-07-01'` filter is still applied. The cursor uses `tsID` because `tsdate` contains future dates through 2032 in the current snapshot; advancing a date watermark that far would skip later-arriving rows dated before 2032.

## Logging and Failures

Logs go to both the console and `logs/medhub_pipeline_YYYYMMDD_HHMMSS.log`.

If one table fails, the script rolls back that table, logs the error, and continues. The process exits non-zero if any table failed.

The runner avoids `pyodbc` fast batch binding for temp staging tables and legacy LOB columns because those combinations can mis-size variable-length text parameters.

## Suggested Cron

After a successful dry run and live test, schedule the pipeline daily. Example for 2:15 AM server local time:

```cron
15 2 * * * /home/S197939/Proj/medhubPipeline/scripts/run_daily_medhub_pipeline.sh >> /home/S197939/Proj/medhubPipeline/logs/cron_medhub_pipeline.log 2>&1
```

The wrapper uses `flock` so a delayed run cannot overlap with the next scheduled run.

Current source authentication uses `MEDHUB_SOURCE_AUTH=trusted`, which depends on Kerberos credentials. Interactive runs work because the shell has a Kerberos credential cache. Before enabling cron, confirm the scheduled environment also has credentials, or configure a service-account keytab/SQL login. A stripped-environment test without Kerberos credentials fails with `No Kerberos credentials available`, so do not assume cron will work just because the interactive shell works.

Test cron authentication with the dry-run smoke-test wrapper before enabling the live schedule:

```bash
CRON_TIME="$(date -d '+2 minutes' '+%M %H %d %m *')"
CRON_LINE="$CRON_TIME /home/S197939/Proj/medhubPipeline/scripts/run_cron_smoke_test.sh # medhub-cron-smoke-test"
(crontab -l 2>/dev/null; echo "$CRON_LINE") | crontab -
```

After it runs, inspect:

```bash
tail -120 /home/S197939/Proj/medhubPipeline/logs/cron_smoke_test.log
```

Then remove the temporary smoke-test entry:

```bash
crontab -l | grep -v 'medhub-cron-smoke-test' | crontab -
```

Only add the live daily cron line after the smoke test succeeds from cron.

## Docker Deployment

Docker is the recommended deployment path on `swlxrcalcwbprd1` because the host Python is 3.6.8. The image builds with Python 3.12, Microsoft ODBC Driver 18, unixODBC, and Kerberos tools. The Docker build needs outbound access to Docker Hub, Debian package repositories, and `packages.microsoft.com`, or equivalent internal mirrors/proxy configuration.

For a reusable step-by-step process to deploy future Docker projects from GitHub, see [Deploy a Docker Project From GitHub to a Linux Server](docs/deploy_docker_project_from_github.md).

Production path on `swlxrcalcwbprd1`:

```text
/opt/medhubPipeline/app
```

Copy the project to the server, excluding local runtime files:

```bash
rsync -av \
  --exclude .venv \
  --exclude logs \
  --exclude .env \
  --exclude secrets \
  /home/S197939/Proj/medhubPipeline/ \
  swlxrcalcwbprd1:/tmp/medhubPipeline_upload/
```

On `swlxrcalcwbprd1`:

```bash
sudo mkdir -p /opt/medhubPipeline/app
sudo rsync -av --delete /tmp/medhubPipeline_upload/ /opt/medhubPipeline/app/
sudo chown -R root:root /opt/medhubPipeline/app
sudo mkdir -p /opt/medhubPipeline/app/logs /opt/medhubPipeline/app/secrets
sudo chown -R "$USER":"$USER" /opt/medhubPipeline/app/logs /opt/medhubPipeline/app/secrets

cd /opt/medhubPipeline/app
mkdir -p logs secrets
cp .env.example .env
```

For trusted/Kerberos auth in Docker, put the keytab at:

```text
/opt/medhubPipeline/app/secrets/medhub.keytab
```

Then set these in `.env`:

```bash
MEDHUB_SOURCE_AUTH=trusted
MEDHUB_TARGET_AUTH=trusted
KRB5CCNAME=FILE:/tmp/krb5cc_medhub
MEDHUB_KRB5_PRINCIPAL=SVC_RADSSAS@SWMED.ORG
MEDHUB_KRB5_KEYTAB=/run/secrets/medhub.keytab
```

Confirm the Kerberos principal with AD/IT. If the target also uses trusted auth, that same principal must have write permission in `RADClinicalDev`. If not, use SQL auth for the target by setting `MEDHUB_TARGET_AUTH=sql`, `MEDHUB_TARGET_USER`, and `MEDHUB_TARGET_PASSWORD`.

Build and test:

```bash
sudo docker compose build medhub-pipeline
USE_SUDO_DOCKER=1 scripts/run_docker_medhub_pipeline.sh --dry-run
```

If Docker reports `Included profile directory could not be read while initializing Kerberos 5 library`, rebuild the image after pulling the latest Dockerfile. The image creates the common Kerberos include directories referenced by RHEL/SSSD host configs mounted from `/etc/krb5.conf`.

If the dry-run succeeds, test the exact cron path with a temporary dry-run entry:

```bash
CRON_TIME="$(date -d '+2 minutes' '+%M %H %d %m *')"
PROJECT_DIR="/opt/medhubPipeline/app"
CRON_LINE="$CRON_TIME cd $PROJECT_DIR && USE_SUDO_DOCKER=1 scripts/run_docker_medhub_pipeline.sh --dry-run >> logs/docker_cron_smoke_test.log 2>&1 # medhub-docker-cron-smoke-test"
(crontab -l 2>/dev/null; echo "$CRON_LINE") | crontab -
```

Inspect and remove the smoke test:

```bash
tail -120 /opt/medhubPipeline/app/logs/docker_cron_smoke_test.log
crontab -l | grep -v 'medhub-docker-cron-smoke-test' | crontab -
```

Add the live daily Docker cron only after the Docker cron smoke test succeeds:

```bash
PROJECT_DIR="/opt/medhubPipeline/app"
(crontab -l 2>/dev/null; echo "15 4 * * * cd $PROJECT_DIR && USE_SUDO_DOCKER=1 scripts/run_docker_medhub_pipeline.sh >> logs/docker_cron_medhub_pipeline.log 2>&1") | crontab -
```

If your user is in the `docker` group and can run Docker without `sudo`, omit `USE_SUDO_DOCKER=1`.
