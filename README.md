# 💰 Family Budget Bot

[![CI/CD Pipeline](https://github.com/shdrn2402/family-budget-bot/actions/workflows/deploy.yaml/badge.svg)](https://github.com/shdrn2402/family-budget-bot/actions/workflows/deploy.yaml)
[![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)](https://www.python.org/downloads/)
[![Package Manager: uv](https://img.shields.io/badge/package--manager-uv-brightgreen)](https://docs.astral.sh/uv/)
[![Database: PostgreSQL 18](https://img.shields.io/badge/database-postgresql--18-blue)](https://www.postgresql.org/)
[![Security: Hardened](https://img.shields.io/badge/DB_Access-Direct%20%2F%20SSH%20Tunnel-informational)](#-tech-stack--port-mapping)
[![Status: In Progress](https://img.shields.io/badge/Status-In%20Progress-yellow)](#-roadmap--backlog)

**Family Budget Bot** is a private, bilingual (English/Russian) Telegram bot designed for family finance tracking. It records expenses from short text messages and stores the bank, credit card and Bit statements it is sent in S3, from where they are loaded into PostgreSQL.

---

## ⚙️ System Architecture

```mermaid
graph TD
    TelegramUser[Telegram User] <--> |Commands / Text / Files| Telegram
    Telegram --> |Webhook| Bot[Lambda: bot]
    Bot --> |Replies| Telegram
    Bot <--> |Expenses| DB[(Neon: PostgreSQL 18)]
    Bot --> |Statement files| S3[(S3)]
    S3 --> |New file| Ingestion[Lambda: anonymize, load]
    Ingestion --> DB
    Schedule[Every night] --> Backup[Lambda: backup]
    DB --> Backup
    Backup --> |Dump| S3
    Backup -.-> |Failed or missing| Alert[Lambda: alert]
    Alert --> |Message| Telegram
```

Nothing runs all the time: Telegram wakes the bot up, and the database sleeps when nobody uses it.

> [!IMPORTANT]
> Until the [switch](#6-switching-the-bot-to-lambda-once) the working bot is the one on the server, with its own PostgreSQL.

---

## ✨ Core Features

*   💬 **Quick Text Entry:** One message can log several expenses in the format `item account amount [comment]`, separated by commas (e.g. *"coffee cash 15, bus card 6 yesterday"*). Account words are aliases from `account_aliases`; *"yesterday"/"today"* set the date. If any part can't be read, nothing is saved and the bot replies with the expected format.
*   📄 **Statement Upload:** Send a bank, credit card or Bit statement (`.xls`, `.xlsx`, `.csv`). The bot asks with buttons for what the file name does not say (bank, card, month) and stores the file in S3 under the same name as `scripts/upload_statements.py` does. A file for the same period replaces the stored one. The bot does not read the file.
*   🔁 **No Double Expenses:** Telegram may deliver the same message twice, even at the same moment. It is saved once.
*   🗃 **Alias Learning:** Changing a transaction's category from the bot's menu asks for the scope. "This purchase only" is kept as a manual category of that transaction and wins over the automatic one. "The whole shop" also changes the shop's rule in `app.merchant_rules`, so future statements are categorized automatically, and fills in the shop's uncategorized transactions. For typed entries and Bit transfers the rule is the description plus the comment.
*   🤖 **Bilingual Interface:** Supports dynamic runtime localization (English/Russian) through a centralized translation system (`bot/texts.py`).
*   🔒 **Access Control Whitelist:** Restricts access to predefined Telegram User IDs with granular admin flags (`is_admin`).

---

## 🛠 Tech Stack & Port Mapping

| Service | Technology | Port (Host:Container) | Description |
| :--- | :--- | :--- | :--- |
| **Bot** | Python 3.12 + `uv`, AWS Lambda | *N/A (Stateless)* | Telegram webhook; polling when run locally |
| **Database** | PostgreSQL 18, Neon | `5433:5432` in Docker | Primary transactional storage |
| **DB Administration** | DBeaver / CLI | *Via SSH Tunnel / Host Port* | Direct administration without exposed web GUIs |

---

## 🔄 CI/CD & Production Deployment

The project features a fully automated CI/CD pipeline configured via GitHub Actions (`deploy.yaml`).

### When It Runs
*   **Pull requests to `main`:** only **Run Tests**. The result is shown on the PR, and a PR must pass it before merging. No image is built and nothing is deployed.
*   **Pushes to `main`** (i.e. merged PRs): all three stages below. If the push changes only docs (`docs/` or Markdown files), the tests still run but build and deploy are skipped.
*   A newer commit on the same PR cancels that PR's outdated run. Runs on `main` are never cancelled, so a deploy is never interrupted.

### Pipeline Stages
1.  **Run Tests:** Automatically provisions a runner, restores dependencies using cached Astral `uv`, and executes unit tests via `pytest`.
2.  **Build and Push:** Compiles the Docker image and pushes it to the GitHub Container Registry (`ghcr.io/shdrn2402/my_family_budget/budget_bot:latest`).
3.  **VPS Deploy:** Connects to the DigitalOcean VPS via SSH:
    *   Creates an automatic pre-deployment database dump inside `./backups/` to prevent data loss.
    *   Regenerates the local `.env` configuration file from GitHub Secrets.
    *   Copies `compose.yaml` to the server and pulls the new bot image.
    *   Launches services using `docker compose` in detached mode.

### Lambda Functions
A separate workflow, `deploy_lambda.yaml`, runs on pushes to `develop` that change the code of the functions. When the bot moves to the new code, change the branch to `main` in the workflow and in the role's trust policy (`terraform/main.tf`). It has two jobs:
*   **Statement functions:** tests the package code, builds the package with `ingestion/build_lambda.sh`, puts it into the landing bucket and updates both functions.
*   **Bot:** builds `bot/build_lambda.sh` and `maintenance/build_lambda.sh`, then runs `.github/scripts/deploy_bot.sh`. It copies the `TELEGRAM_TOKEN` and `ALLOWED_USER_IDS` secrets to the AWS Parameter Store, applies the migrations and updates the bot last. If a migration fails, the bot keeps its old code. For a moment the old code works with the new schema, so a migration must allow that: remove a column only after the code that uses it is gone. Until Terraform creates the functions, the job deploys nothing and shows a warning.

The workflow signs in to AWS through an IAM role (OIDC), so the repository holds no AWS keys; the role ARN is in the `AWS_LAMBDA_DEPLOY_ROLE_ARN` secret. Without that secret the package is only built. After the first upload Terraform leaves the package alone.

### dbt Container
The dbt models (`dbt/`) run in AWS Batch on Fargate, one job at a time. The workflow `deploy_dbt.yaml` runs on pushes to `main` that change `dbt/` or the dependencies. It builds `dbt/Dockerfile`, checks that dbt can read the project, and pushes the image to a private ECR repository. It does not run dbt.

Start `dbt build --target prod` by hand:

```bash
aws batch submit-job --region eu-central-1 --job-name dbt-build --job-queue family-budget-dbt-prod --job-definition family-budget-dbt-prod
```

The output is in CloudWatch: `aws logs tail /aws/batch/family-budget-dbt-prod --region eu-central-1 --follow`. The job gets the database password from the AWS Parameter Store, where Terraform puts it from `neon_database_url`.

> [!NOTE]
> Don't put `[skip ci]` in commit messages or PR titles. It skips the whole pipeline, including **Run Tests**, which branch protection requires, so the PR can't be merged. Docs-only changes are detected automatically and don't deploy.

---

## 🚀 Setup & Local Development

### 1. Configure Environment Variables
Create a `.env` file in the root directory (based on `env.example`):
```env
TELEGRAM_TOKEN="your_telegram_bot_token"
ALLOWED_USER_IDS="your_allowed_telegram_user_ids"
AWS_S3_LANDING_BUCKET_NAME="your_s3_landing_bucket_name"
DB_HOST="pgdatabase"
DB_PORT=5432
DB_NAME="your_db_name"
DB_USER="your_db_user"
DB_PASSWORD="your_db_password"
```
To use Neon, set `NEON_DATABASE_URL` instead of the `DB_*` parts. A local bot gets messages by polling and refuses to start with a token whose webhook is set, because polling would switch the webhook off. Use a test bot's token.


### 2. Running Locally with Docker
Ensure Docker and Compose are installed, then run:
```bash
docker compose up -d --build
```
On startup, the bot brings the database schema up to date with [Alembic](https://alembic.sqlalchemy.org/) migrations (`migrations/`):
*   **Empty database:** creates the schema, then loads the public reference data (the category tree) from `scripts/seed_data.sql`.
*   **Existing database created before migrations were introduced:** marks it as the baseline revision without changing it, then applies newer migrations.
*   **Already migrated:** applies any new migrations.
*   **Incomplete schema:** refuses to start. Nothing is ever dropped automatically.

To change the schema, add a new revision (`uv run alembic revision -m "describe the change"`) instead of editing existing ones.

**Household data.** Accounts (with their roles and card digits), account aliases, merchant rules and merchant-name normalization describe one real household, so they are not in the repo. They live in a private YAML file, in the format of `tests/fixtures/household.example.yaml`, and are loaded into the database with:
```bash
docker compose exec -T budget_bot python scripts/load_household.py --dry-run - < household.yaml  # check first
docker compose exec -T budget_bot python scripts/load_household.py - < household.yaml
```
Loading is idempotent and never removes learned rules; it prints counts only.

### 3. Running Locally without Docker (for debugging)
Install Astral `uv` and run:
```bash
uv sync
uv run pytest     # Run tests
uv run main.py    # Start the bot
```

Integration tests (`tests/integration/`) run against a real PostgreSQL and are skipped unless `TEST_DATABASE_URL` is set:
```bash
docker run --rm -d --name budget-test-pg -p 127.0.0.1:55432:5432 -e POSTGRES_PASSWORD=postgres postgres:18
TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:55432/postgres uv run pytest
```

Statement parsing lives in `budget_core/parsers/`: pure functions from file bytes to typed records, with no Telegram or database code. `bot/services/importer.py` books those records into the bot's transactions; the bot itself no longer calls it, only the scenario tests do. Parser tests run on fake statement files in `tests/fixtures/statements/` (made-up values, real layouts). Each one has a `.core.json` with the parsed statement and an `.expected.json` with what the bot imports from it. The files are generated by `tests/fixtures/statements/build_fixtures.py`, which needs LibreOffice for the `.xls` file. After changing a parser or a fixture on purpose, refresh the expected outputs with `UPDATE_GOLDENS=1 uv run pytest tests/core/test_core_parsers.py tests/test_statement_fixtures.py` and review the diff.

`ingestion/` is the code of two AWS Lambda functions. The first one makes the copies: for every new or replaced statement under `source=<bank>/` in the landing bucket it writes a Parquet copy to `anonymized/source=<bank>/`, with the card owner's name instead of the card number. The raw file stays as it is. Build the package with `ingestion/build_lambda.sh`; the handler is `ingestion.handler.handler`. The zip is over 50 MB, so it is deployed through S3. The function needs one environment variable:
```
CARD_OWNERS={"Anna": ["1111", "2222"], "Boris": ["3333"]}
```
List every card that appears in the statements, closed ones too: a statement with an unknown card is refused. The second card of an owner is shown as `Anna-2`, by its place in the list, so add new cards at the end.

The same package has a second function, `ingestion.load.handler`. For every new or replaced copy under `anonymized/` it loads the rows into PostgreSQL: `raw_isracard`, `raw_leumi` or `raw_bit`. The rows of a replaced file are replaced too, in one transaction. It creates the tables itself (`ingestion/create_tables.sql`) and needs one environment variable, the connection string:
```
NEON_DATABASE_URL=postgresql://user:password@host/dbname?sslmode=require
```

The bot is four more functions, all created in `terraform/`:

| Function | Handler | What it does |
| :--- | :--- | :--- |
| `family-budget-bot-prod` | `bot.webhook.handler` | One Telegram message per call. Its address is public, so it answers 403 to everyone without Telegram's secret token. |
| `family-budget-migrate-bot-prod` | `maintenance.migrate.handler` | Applies new migrations. The deploy calls it; the bot never does it at start. |
| `family-budget-backup-bot-prod` | `maintenance.backup.handler` | Copies the bot's data to S3 every night and when an admin sends `/backup`. |
| `family-budget-alert-bot-prod` | `maintenance.alert.handler` | Tells the admin in Telegram that a nightly copy failed or that there has been none for 26 hours. CloudWatch alarms call it. |

A direct call of the bot's function (by someone with rights in AWS) manages the webhook: `{"task": "webhook_info"}`, `{"task": "set_webhook", "url": "https://..."}` or `{"task": "delete_webhook"}`.

Reconciliation is described as data in `tests/fixtures/scenarios/`: short stories about a fake household (manual entries, statement imports) and the ledger they must produce. `tests/integration/test_scenarios.py` replays them through the bot. The format is in that folder's `README.md`.

### 4. Secret Scanning
[gitleaks](https://github.com/gitleaks/gitleaks) blocks secrets (API keys, tokens, passwords) and real household values (names, card digits, user IDs) from being committed. The same script, `.github/scripts/secret_scan.sh`, runs in two places:
*   **Locally,** as a pre-commit hook on staged changes. It is fast feedback, but it can be skipped, so CI is the real check.
*   **In CI,** inside **Run Tests**, on the commits of each pull request and each push to `main`. Older history predates the check and isn't scanned.

Findings are always redacted, because the CI logs of a public repo are public.

**Rules:**
*   `.gitleaks.toml` (committed) extends gitleaks' default rules.
*   `.gitleaks.private.toml` (gitignored) extends it with patterns for the real household values. When the file is missing, only the public rules apply, and the scan prints a notice. In CI, the same content comes from the `GITLEAKS_PRIVATE_CONFIG` repository secret.

**Setup (once per clone):**
1. Install gitleaks 8.30.1 or later (a release binary from GitHub on your `PATH`, or `brew install gitleaks`).
2. Enable the hook: `uv run pre-commit install`.
3. Copy `.gitleaks.private.example.toml` to `.gitleaks.private.toml` and replace the fake values with the real ones. Keep the patterns specific: card digits only next to card-related words, so dates and amounts don't match.
4. To update the CI copy, paste the same file into the `GITLEAKS_PRIVATE_CONFIG` repository secret (**Settings → Secrets and variables → Actions**).

GitHub push protection is also enabled for the repo. It refuses pushes that contain known token formats (for example AWS keys or Telegram bot tokens).

### 5. Backups
Every night the bot's data (schemas `app` and `budget`) is copied to `backups/bot_daily.sql.gz` in the landing bucket, on Sundays also to `backups/bot_weekly.sql.gz`. `/backup` makes the same copy at once, as `backups/bot_manual.sql.gz`, and says whether it worked. S3 keeps 5 copies: the last 2 daily, 2 weekly and 1 manual, as versions of these objects. The statement tables `raw_*` are not copied: they can be loaded again from the files.

To restore a copy, download it and run:
```bash
aws s3 cp s3://<landing bucket>/backups/bot_daily.sql.gz .
NEON_DATABASE_URL=... uv run python scripts/restore_db.py bot_daily.sql.gz --replace
```
For an older copy, list the versions with `aws s3api list-object-versions --prefix backups/` and download one with `aws s3api get-object --version-id`.

The script shows what is in the file, asks you to type the database name, replaces the bot's data and applies missing migrations. The tables `raw_*` are not touched. It compares the row counts of every table and the sum of the operations with the file. Everything is one transaction, so after any error the database is as it was. Without `--replace` it refuses to run if the bot's data is already there. It also reads plain dumps (`.sql`) and, with `pg_restore` installed, custom-format ones (`.dump`, such as `backup_before_deploy_*.dump` on the server).

### 6. Switching the Bot to Lambda (once)
1. Build the packages: `ingestion/build_lambda.sh`, `bot/build_lambda.sh`, `maintenance/build_lambda.sh` (the last one needs docker).
2. Run `terraform apply`.
3. Run the **Deploy Lambda** workflow again: it stores the bot's token and user IDs in AWS.
4. Stop the bot on the server and make a dump of its database.
5. Load the dump into Neon: `NEON_DATABASE_URL=... uv run python scripts/restore_db.py dump.sql`.
6. Call `family-budget-backup-bot-prod` once and check that the copy is in S3.
7. Call the bot's function with `{"task": "set_webhook", "url": "<terraform output bot_webhook_url>"}`. Messages sent in the meantime are delivered now.
8. Remove the server deploy from `deploy.yaml`. Otherwise the next push to `main` starts the old bot again, and it switches the webhook off.

To go back: call the function with `{"task": "delete_webhook"}` and start the bot on the server. Expenses entered after the switch are then only in Neon.

---

## 📅 Roadmap, Known Issues & Ideas
*   [ROADMAP.md](./docs/ROADMAP.md): the staged plan from the bot to the data platform.
*   [Known issues](https://github.com/shdrn2402/family-budget-bot/issues?q=is%3Aissue+is%3Aopen+label%3Aknown-issue): problems pinned by a test or scenario, each with the stage that fixes it.
*   [Ideas](https://github.com/shdrn2402/family-budget-bot/issues?q=is%3Aissue+is%3Aopen+label%3Aidea): not on the roadmap yet.
