# Deploy a Docker Project From GitHub to a Linux Server

This runbook captures the deployment pattern used for `medhubPipeline`. Use it for future Docker projects that are stored in GitHub and run on a Linux server with Docker.

## Assumptions

- The project has a `Dockerfile`.
- Preferably the project also has `compose.yaml` or `docker-compose.yml`.
- Runtime secrets are not committed to GitHub.
- The app will live under `/opt/<ProjectName>/app`.
- Cron should run a wrapper script instead of a long inline command.

## 1. Prepare the GitHub Repository

On the development machine:

```bash
cd /path/to/project
git status --short
```

Confirm secrets are ignored:

```bash
git check-ignore .env secrets/* logs/* || true
```

Typical files to ignore:

```gitignore
.env
.venv/
logs/
secrets/
__pycache__/
```

Commit and push:

```bash
git add .
git commit -m "Initial Docker deployment"
git branch -M main
git remote add origin git@github.com:<ORG_OR_USER>/<REPO>.git
git push -u origin main
```

If the remote already exists:

```bash
git remote set-url origin git@github.com:<ORG_OR_USER>/<REPO>.git
git push
```

## 2. Create a Server Deploy Key

On the production server:

```bash
ssh-keygen -t ed25519 -C "$(hostname)-<repo-name>-deploy" -f ~/.ssh/id_ed25519_<repo-name>_github -N ""
cat ~/.ssh/id_ed25519_<repo-name>_github.pub
```

In GitHub:

- Open the repository.
- Go to `Settings` -> `Deploy keys`.
- Add the public key.
- Keep write access disabled unless the server must push code back.

Add an SSH alias on the server:

```bash
cat >> ~/.ssh/config <<'EOF'
Host github.com-<repo-name>
  HostName github.com
  User git
  IdentityFile ~/.ssh/id_ed25519_<repo-name>_github
  IdentitiesOnly yes
EOF

chmod 600 ~/.ssh/config
```

Test:

```bash
ssh -T git@github.com-<repo-name>
```

GitHub may respond that shell access is not provided. That is expected if authentication succeeds.

## 3. Create the App Directory

Use the user's real primary group instead of assuming the group name matches the username:

```bash
sudo mkdir -p /opt/<ProjectName>
sudo chown -R "$(id -un):$(id -gn)" /opt/<ProjectName>
```

Clone the repo:

```bash
cd /opt/<ProjectName>
git clone git@github.com-<repo-name>:<ORG_OR_USER>/<REPO>.git app
cd app
```

Create runtime directories:

```bash
mkdir -p logs secrets
chmod 700 secrets
```

## 4. Configure Runtime Secrets

Copy the example env file if the project provides one:

```bash
cp .env.example .env
chmod 600 .env
```

Edit `.env` on the server:

```bash
vi .env
```

Rules:

- Put passwords, tokens, connection strings, and environment-specific values in `.env` or `secrets/`.
- Do not commit `.env`, keytabs, certificates, or private keys.
- If a value contains special shell characters, wrap it in single quotes in `.env`.

Example:

```bash
APP_ENV=production
DATABASE_HOST=db.example.org
DATABASE_PASSWORD='replace-with-real-password'
```

## 5. Optional: Kerberos Keytab

If the container needs Kerberos or integrated authentication, place the keytab under the app's `secrets/` folder:

```bash
cp /path/to/service.keytab secrets/service.keytab
chmod 600 secrets/service.keytab
klist -k -e secrets/service.keytab
```

Test it on the host:

```bash
kdestroy 2>/dev/null || true
kinit -kt secrets/service.keytab SERVICE_ACCOUNT@REALM
klist -e
kdestroy
```

If Docker needs the host Kerberos config, mount `/etc/krb5.conf` in `compose.yaml`:

```yaml
volumes:
  - ./secrets:/run/secrets:ro
  - /etc/krb5.conf:/etc/krb5.conf:ro
```

Some host Kerberos configs include extra directories. If the container reports:

```text
Included profile directory could not be read while initializing Kerberos 5 library
```

Create the referenced include directory in the image, or mount the directory from the host.

## 6. Build the Docker Image

Preferred Compose command:

```bash
cd /opt/<ProjectName>/app
sudo docker compose build
```

If the server uses older Compose:

```bash
sudo docker-compose build
```

Check images and containers:

```bash
sudo docker images | grep -i <project>
sudo docker ps
```

## 7. Run a Manual Smoke Test

Use the project's documented test command. Examples:

```bash
sudo docker compose run --rm app --dry-run
```

or:

```bash
USE_SUDO_DOCKER=1 ./scripts/run_docker_<project>.sh --dry-run
```

Then run one low-risk live command if the app supports it:

```bash
USE_SUDO_DOCKER=1 ./scripts/run_docker_<project>.sh --table SmallReferenceTable
```

Review logs:

```bash
ls -ltr logs | tail
tail -120 logs/<log-file>.log
```

## 8. Create a Daily Cron Wrapper

Avoid long cron commands. Put the real command in a short wrapper script:

```bash
cd /opt/<ProjectName>/app

cat > run_daily_docker.sh <<'EOF'
#!/usr/bin/env bash
cd /opt/<ProjectName>/app
USE_SUDO_DOCKER=1 ./scripts/run_docker_<project>.sh >> logs/docker_cron_<project>.log 2>&1
EOF

chmod +x run_daily_docker.sh
```

Edit the wrapper and replace placeholders:

```bash
vi run_daily_docker.sh
```

Test the wrapper manually:

```bash
./run_daily_docker.sh
tail -120 logs/docker_cron_<project>.log
```

Add cron:

```bash
(crontab -l 2>/dev/null; echo "15 4 * * * /opt/<ProjectName>/app/run_daily_docker.sh") | crontab -
```

Verify:

```bash
crontab -l
```

## 9. Verify the First Scheduled Run

After the scheduled time passes:

```bash
tail -120 /opt/<ProjectName>/app/logs/docker_cron_<project>.log
ls -ltr /opt/<ProjectName>/app/logs | tail
```

Confirm the app-level log says the job completed successfully.

## 10. Updating a Deployed App

On the development machine:

```bash
git status --short
git add .
git commit -m "Describe change"
git push
```

On the server:

```bash
cd /opt/<ProjectName>/app
git pull
sudo docker compose build
./run_daily_docker.sh
```

For dependency or base-image changes, rebuild without cache:

```bash
sudo docker compose build --no-cache
```

## 11. Rollback Pattern

Find recent commits:

```bash
git log --oneline -10
```

Temporarily roll back to a known-good commit:

```bash
git checkout <commit-sha>
sudo docker compose build
./run_daily_docker.sh
```

Return to the main branch later:

```bash
git checkout main
git pull
sudo docker compose build
```

## Troubleshooting

`git@github.com: Permission denied (publickey).`

The server does not have a GitHub key with access to the repo. Create a deploy key and clone using the SSH alias.

`chown: invalid group: 'user:user'`

The user's primary group is not the same as the username. Use:

```bash
sudo chown -R "$(id -un):$(id -gn)" /opt/<ProjectName>
```

`docker: command not found`

Install Docker or use a server where Docker is already available.

`sudo docker compose: command not found`

Try:

```bash
sudo docker-compose build
```

or install the Docker Compose plugin.

`No Kerberos credentials are available`

Cron and Docker do not inherit your interactive Kerberos ticket. Use a service-account keytab or switch the app to SQL/password authentication where appropriate.

`Included profile directory could not be read while initializing Kerberos 5 library`

The mounted `/etc/krb5.conf` references an include directory that does not exist inside the container. Create that directory in the image or mount it from the host.

