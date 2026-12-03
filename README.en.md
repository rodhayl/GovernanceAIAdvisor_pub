# GovernanceAIAdvisor

[Leer en español](README.md)

**Attribute observed coding-assistant cost to the work that generated it and decide what to do before the next session.**

I designed GovernanceAIAdvisor for teams using Claude Code and Codex that want to answer three questions: **What did we spend on AI? What did we deliver? Should we expand, adjust or pause?** The launcher tries to identify the ticket from the Git branch. The application reads telemetry and observed cost from Langfuse and reports by ticket, project and period with attribution coverage. Unidentified tickets stay unattributed. An unavailable source is not zero spend.

[Synthetic decision example](#synthetic-decision-example) · [Run locally](#run-locally) · [Validation scope](#what-was-and-was-not-validated)

## Synthetic decision example

Assume two periods of equal length and equivalent capacity, with comparable work mix, acceptance criteria and coverage. The costs are fictitious.

| | Baseline | Next period |
| --- | ---: | ---: |
| Observed AI cost | €1,000 | €1,500 (+50%) |
| Comparable accepted tickets | 100 | 120 (+20% approximate delivery rate) |
| Observed AI cost per ticket | €10 | €12.50 (+25%) |

![Fictitious example of observed cost and comparable accepted output.](docs/media/coste-productividad.en.svg)

Delivery rises, but observed AI cost per item rises too: `1.50 ÷ 1.20 = 1.25`. If output stays at 100 tickets, the cost is €15 per item; if output drops to 80 during adjustment, it is €18.75. Subsequent improvement would have to be measured. Review delivered value, review time, defects, reopenings, work mix and capacity before making a decision. This is not a measure of total cost, savings, ROI or a causal AI effect.

## What it connects and what it cannot replace

| Part | What you can expect |
| --- | --- |
| **Spend and coverage** | Claude Code or Codex runs through the supported launcher. Langfuse supplies the cost data. Coverage is measured over observed traces, not all work. Missing attribution, missing pricing and a failed source read are different states. |
| **Optional delivery outcomes** | Jira and Trello can supply status and history when configured and mapped. Joining by ticket supports comparisons of completions, elapsed times, reopenings and linked defects, with coverage. A Done ticket does not by itself verify acceptance, value or deployment. |
| **Pre-launch policy** | Enabled rules can warn, require confirmation, select a configured model or block. They do not cap a session already running or govern other launch paths. |

Do not treat the dashboard as an invoice. Assessing business value requires the team's acceptance criteria, quality and capacity data, and costs outside the telemetry.

## Run locally

Requirements: Linux, Python 3.11 or later, Bash and Git. Docker and external service credentials are not required to open and configure a local installation. From the root of your authorised copy:

```bash
bash installers/linux/install.sh install --component ui --component server --no-service --no-start
export PATH="$HOME/.local/bin:$PATH"
read -rsp "Initial administrator password: " GOVAI_ADMIN_PASSWORD; echo
export GOVAI_ADMIN_PASSWORD
govai server serve
```

The server listens on `127.0.0.1:4490`. On first startup it creates `admin@local` using that password. Sign in and open **Configuration**. Environment overrides take precedence and fixed values are marked in the interface.

In another terminal, start the local panel:

```bash
export PATH="$HOME/.local/bin:$PATH"
govai ui serve
```

The local panel opens on `127.0.0.1:4390`. Until Langfuse is configured, cost figures are unavailable. Connect your own Langfuse project only if cost reporting is needed; configure Jira or Trello only if you need their data. Keep credentials in your private profile. To add a supported agent, review the installer's profile changes before using `--component agent --client codex` or `--client claude`. To review a proposed ticket update, use `govai sync --dry-run` once the connector is configured.

Diagnostics: `govai doctor --json`. To remove the local components while keeping user configuration by default:

```bash
bash installers/linux/uninstall.sh --component ui --component server --no-service
```

## What was and was not validated

Reported validation used synthetic data on isolated Linux. It does not establish live SaaS use, savings, invoice reconciliation or production adoption. The presence of other adapters does not establish that they were tested. The [separate TLS pilot](docs/PQC_PILOT.md) does not establish post-quantum security for certificates, storage, SaaS or production. The final application hop remained HTTP on loopback.

[Security](SECURITY.md) · [Synthetic examples](examples/) · [MIT license](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)

