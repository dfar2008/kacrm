<p align="center">
  <img src="assets/readme/logo.svg" alt="KaCRM Logo" width="88" />
</p>

<h1 align="center">KaCRM</h1>

<p align="center"><a href="https://github.com/dfar2008/kacrm/actions/workflows/ci.yml"><img src="https://github.com/dfar2008/kacrm/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI" /></a></p>

<p align="center"><strong>English</strong> · <a href="README.zh-CN.md">简体中文</a></p>

**Customer management, team collaboration, and AI agents in one workspace.**

KaCRM is a conversational AI CRM powered by [Hermes Agent](https://github.com/NousResearch/hermes-agent). Manage customers and sales processes through configurable business views, use natural language to find information and work with CRM tools, and govern operations with permissions, approvals, and audit trails.

[User Guide](docs/user-guide.en.md) · [Deployment Guide](docs/deployment.en.md) · [Hermes Upgrade Notes](docs/2026-12-20-hermes-v1.0.4-upgrade.en.md) · [Script Reference](scripts/README.en.md) · [Report an Issue](https://github.com/dfar2008/kacrm/issues)

## Product Architecture

![KaCRM product architecture](assets/readme/en/architecture-99ebbb9e.png)

*Capability overview: channel integrations, agents, customer data, sales insights, and business customization. Availability depends on the version and deployment configuration.*

![KaCRM business dashboard with an AI assistant](assets/readme/en/dashboard-68e85689.png)

*Sales metrics, the opportunity funnel, and an AI assistant on one dashboard.*

## Product Tour

These screenshots were captured from the current KaCRM interface with the Codex in-app browser on October 15, 2026. Chinese and English interfaces were captured separately. Record content, configured chart titles, and agent-generated text retain their stored language. Screen data illustrates the interface rather than business results; features and models depend on deployment configuration. See the [screenshot sources](assets/user-guide/en/SOURCES.md).

### Organize your day around customers

The CRM overview brings sales progress, follow-up priorities, and AI activity together. Record details combine business summaries, related records, an interaction timeline, and Copilot.

![Current KaCRM CRM overview](assets/user-guide/en/22-crm-overview-6dc7c2be.png)

![Current KaCRM account list, details, and Copilot](assets/user-guide/en/03-crm-records-73186278.png)

Grouped creation forms support relationship selection and decimal amounts. Appearance can follow the operating system or stay in light or dark mode.

![Current KaCRM account creation drawer](assets/user-guide/en/23-create-record-f7f669e5.png)

### Shape your customer records around your business

Organize fields, layouts, and options in the module builder, and configure AI-assisted field filling to match your team's workflow.

![KaCRM module builder and field configuration](assets/readme/en/schema-builder-e1ee4eb2.png)

### Give agents the skills your team needs

Organize customer research, meeting preparation, email drafting, and sales analysis as skills that can be enabled or disabled for each agent.

![KaCRM agent skill management](assets/readme/en/agent-skills-c71c17da.png)

### Schedule recurring work

Create agent tasks, inspect their schedules and execution status, and manage daily reminders and periodic summaries.

![KaCRM agent scheduled tasks](assets/readme/en/agent-scheduling-55bb5004.png)

## Why KaCRM

Sales work spans customer profiles, business documents, conversation history, and team messages. KaCRM connects this information so teams can use CRM views and AI assistants with the same business data.

- **Keep customer context together.** Connect leads, accounts, contacts, opportunities, and sales documents with related records and interaction history.
- **Work through conversation.** Configure agent models and skills, access CRM tools in chat, and retain conversation history.
- **Adapt to your workflow.** Configure modules, fields, views, and workflows, with roles, departments, and approvals for collaboration.
- **Run on your infrastructure.** Store business data in PostgreSQL and configure your own model providers and messaging channels.

## Features

| Capability | What it provides |
| --- | --- |
| Customer and sales management | Leads, accounts, contacts, opportunities, products, quotes, and orders, with related records and interaction history. |
| Configurable business views | Custom fields, filters, display columns, and views, including lists, kanban boards, and calendars. |
| AI agent workspace | Model, channel, skill, workspace, and scheduled-task settings, with web chat and conversation history. The agent plans multi-step work, calls CRM tools on its own, reads images and spreadsheets, and shows each tool call as it runs. |
| Model integrations | Multiple providers, compatible APIs, and local models, with default and auxiliary models and multi-model collaboration. |
| Messaging channels | Feishu/Lark, Weixin, DingTalk, and WeCom, as channel plugins. Capabilities depend on platform credentials and runtime dependencies. |
| Permissions and approvals | Users, roles, departments, data access scopes, approval flows, and operation auditing. When the agent wants to run a command or script that needs approval, web chat shows an approval card and waits for you to allow it once, for the session, or deny it. |
| Workflows and background jobs | Business workflows, asynchronous processing, and periodic jobs using Celery workers and beat. |
| Memory and analytics | Memory and entity relationships, business dashboards, usage statistics, and audit information. |
| Chinese and English UI | Interface language and theme settings. |

## User Guide

The illustrated [KaCRM User Guide](docs/user-guide.en.md) covers initial setup, chat, CRM, dashboards, agents, tasks, and administration, and can be read directly on GitHub. Markdown is the primary maintained version. The [Chinese HTML print edition](docs/user-guide.html) preserves a layout snapshot for browser printing or PDF export after cloning the repository.

## Single-container installation

Docker is the only prerequisite. One container includes KaCRM Web, Hermes, PostgreSQL 15/pgvector, Redis and background workers. First startup initializes the database and generates administrator credentials. No model API keys or customer data are embedded.

### 1. Choose a registry

Both public registries provide the same **v0.1.1 image for linux/amd64**, with no login required.

| Registry | Image |
| --- | --- |
| Mainland China · Tencent Cloud Guangzhou | `ccr.ccs.tencentyun.com/kacrm/kacrm:v0.1.1` |
| International · GitHub GHCR | `ghcr.io/dfar2008/kacrm:v0.1.1` |

### 2. Pull and start

GitHub GHCR:

```bash
docker pull ghcr.io/dfar2008/kacrm:v0.1.1
docker run -d --name kacrm --restart unless-stopped --stop-timeout 120 \
  -p 127.0.0.1:8765:8765 -v kacrm-data:/var/lib/kacrm \
  ghcr.io/dfar2008/kacrm:v0.1.1
```

Tencent Cloud (choose one registry; do not start both):

```bash
docker pull ccr.ccs.tencentyun.com/kacrm/kacrm:v0.1.1
docker run -d --name kacrm --restart unless-stopped --stop-timeout 120 \
  -p 127.0.0.1:8765:8765 -v kacrm-data:/var/lib/kacrm \
  ccr.ccs.tencentyun.com/kacrm/kacrm:v0.1.1
```

### 3. Sign in and configure a model

Initialization takes some time. Wait for `healthy`, then retrieve the generated administrator email and initial password:

```bash
docker inspect --format '{{.State.Health.Status}}' kacrm
docker exec kacrm python -m deploy.container.kacrm_all_in_one credentials
```

Open `http://127.0.0.1:8765/app/` and sign in. In **Models**, select your provider, enter your API key, required Base URL and model, test the connection, and set a default model. Feishu requires separate app and channel configuration. See the [user guide](docs/user-guide.en.md).

Keep the `kacrm-data` volume when recreating or upgrading the container: it contains the database and user configuration. The commands bind only to localhost; use SSH forwarding or an HTTPS reverse proxy for a remote server. Both registries also offer `latest`; use `v0.1.1` to pin the version. ARM64 is not yet verified.

See the [container guide](deploy/container/README.md) for Compose, logs, backups, upgrades and source builds, or use the [offline release assets](https://github.com/dfar2008/kacrm/releases/tag/v0.1.1).

## Getting Started

### Requirements

| Component | Requirement or purpose |
| --- | --- |
| Git | Clone the repository and the Hermes submodule. |
| Python / uv | Python 3.11; create a virtual environment and install dependencies with uv. |
| Node.js / npm | Node.js 20.19+ or 22.12+ to build the web interface. |
| PostgreSQL / pgvector | Business data, identities, conversations, and vector storage. |
| Redis | Message broker and result backend for Celery tasks. |
| PgBouncer | Database connection pool used by the full supervisor deployment. |

Agent conversations require an available model service. Messaging integrations require credentials for the corresponding platforms.

### 1. Clone the repository

```bash
git clone --recurse-submodules https://github.com/dfar2008/kacrm.git
cd kacrm
```

Hermes Agent is pinned to **v1.0.4**, commit `3158e0779add50282a6fa69e16e4eb2a26a9a623`. CRM extensions and cloud integration live in `hermes-patches/`; the Feishu, Weixin, DingTalk and WeCom channel plugins are pinned in `hermes-plugins/` with KaCRM's changes in `hermes-plugin-patches/`. Upgrades must validate the submodule, its patches and the plugins.

### 2. Initialize the environment

Follow [sections 2–4 of the Deployment Guide](docs/deployment.en.md#2-clone-and-install-dependencies):

1. Create a Python virtual environment and install the main project, Hermes, and agent runtime dependencies.
2. Copy `.env.example` to `.env` and configure the database, administrator account, session secret, and profile directories.
3. Apply the Hermes patches, run Alembic migrations, and initialize the database with the seed command.
4. Install frontend dependencies and build the interface.

The current database migration head is **0118**. The Deployment Guide includes complete commands, configuration examples, and verification steps. Source deployment remains available. A public **all-in-one image** and Compose example are now provided; model API keys and runtime data are not included in the image. See the [container instructions](deploy/container/README.md).

### 3. Start the web interface

After initialization, run from the repository root:

```bash
set -a
. ./.env
set +a
export PYTHONPATH="$PWD:$PWD/hermes"
.venv/bin/python -m uvicorn hermes_cloud.app.dev_server:app \
  --host 127.0.0.1 --port 8765
```

Open [http://127.0.0.1:8765/app/](http://127.0.0.1:8765/app/) and sign in with the administrator account configured during initialization.

This command starts the web/API service. For background jobs and scheduled workflows, configure Redis and PgBouncer as described in the [Deployment Guide](docs/deployment.en.md#5-start-and-verify), then start the full supervisor:

```bash
bash scripts/run_cloud_supervised.sh
```

### 4. Configure your workspace

1. Open the agent's **Model** page, configure a provider and credentials, select a default model, and test the connection.
2. Send a message in chat and verify the agent's status and actual response.
3. Create a test CRM record and check reading, editing, and related information.
4. Configure roles, departments, approvals, messaging channels, and scheduled tasks for your team.

See the [Deployment Guide](docs/deployment.en.md) for production deployment, health checks, backups, rollback, and upgrade validation.

## Technology Stack

| Layer | Technologies and responsibilities |
| --- | --- |
| Web interface | React, TypeScript, and Vite for chat, CRM, agent management, and administration. |
| Backend | Python, FastAPI, and SQLAlchemy for authentication, business APIs, and profile management. |
| Agent runtime | Hermes Agent and local patches for model calls, skills, tools, and the messaging gateway. |
| Data | PostgreSQL, pgvector, and Alembic for business storage and database migrations. |
| Background jobs | Redis, Celery workers, and Celery beat for asynchronous processing and periodic scheduling. |

### Repository Layout

```text
kacrm/
├── frontend/       # Web interface
├── hermes_cloud/   # APIs, business services, and cloud integration
├── hermes/         # Pinned upstream agent submodule
├── hermes-patches/ # CRM extensions and upstream compatibility patches
├── hermes-plugins/ # Pinned channel plugins (Feishu, Weixin, DingTalk, WeCom)
├── hermes-plugin-patches/ # KaCRM changes to the channel plugins
├── alembic/        # Database migrations
├── tests/          # Business and integration tests
├── scripts/        # Development, verification, and operations scripts
├── deploy/         # Deployment templates
└── docs/           # Deployment, upgrade, and user documentation
```

## Development and Verification

After installing development dependencies, applying patches, and configuring an isolated test environment:

```bash
# Backend: exclude legacy dev-server wiring tests and live model evaluations
PYTHONPATH="$PWD/hermes:$PWD" .venv/bin/python -m pytest tests/hermes_cloud/ \
  --import-mode=importlib --ignore=tests/hermes_cloud/test_dev_server.py \
  -m 'not llm_eval' -q

# Frontend tests and build; tests require Bun
cd frontend
bun test
npm run build
```

Real PostgreSQL tests require a separate test database and `HERMES_TESTS_REAL_PG=1`. Some historical tests still need to be aligned with the current schema and removed features; these commands do not imply that the entire regression suite passes. `make test-backend`, `make test-frontend`, `make lint`, and `make build-frontend` provide the corresponding development checks. `make ci` runs tests, configuration checks, and the frontend build, and propagates failures.

GitHub Actions ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs on every pull request and on `main`: the backend job replays the patches on the pinned Hermes and runs `scripts/upgrade-acceptance.sh` and the PostgreSQL agent-store tests; the frontend job typechecks and builds. `main` is protected: changes land through a pull request with both checks green, and `scripts/deploy-to-server.sh --apply` deploys only a `main` commit whose CI passed.

Capture Hermes extension changes in `hermes-patches/` so they can be replayed on fresh checkouts and future upgrades. See the [Script Reference](scripts/README.en.md) for script purposes and execution requirements.

## Contributing

Report bugs and suggest improvements through [Issues](https://github.com/dfar2008/kacrm/issues), or submit changes through [Pull Requests](https://github.com/dfar2008/kacrm/pulls).

- Include reproduction steps, expected behavior, actual results, and your environment. Remove credentials and customer data from logs.
- Explain the problem, scope, and verification results for each change.
- Include migrations for schema changes and replayable patches for agent extensions.
- Follow the naming conventions in [AGENTS.md](AGENTS.md).

## License and Acknowledgments

KaCRM's original code is licensed under **[AGPL-3.0](LICENSE)** (`AGPL-3.0-only`), with **separate commercial licensing** available by agreement with the relevant rights holders. AGPL allows commercial use subject to its terms; alternative rights, such as proprietary distribution or hosting a modified version without AGPL source-offer obligations for the covered code, require a separate written agreement. See [Licensing](LICENSING.md) for scope, third-party notices, contribution rights, and inquiries.

Thanks to [Hermes Agent](https://github.com/NousResearch/hermes-agent) and its contributors for the agent runtime. The upstream license is available in [hermes/LICENSE](hermes/LICENSE); it does not automatically cover KaCRM's own code.
