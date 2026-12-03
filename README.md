# GovernanceAIAdvisor

Attribute Claude Code and Codex usage costs to Git branch tickets. Langfuse is
the telemetry source; Jira and Trello provide optional ticket visibility. The
application uses Python, SQLite for server control data, and server-rendered HTML.

## Linux quick start

Requirements: Python 3.11+, Bash and Git. No Docker or private package registry is
required. Install into your own profile from this source snapshot:

```bash
git clone https://github.com/rodhayl/GovernanceAIAdvisor_pub.git
cd GovernanceAIAdvisor_pub
bash installers/linux/install.sh install --component ui --component server --no-service --no-start
export PATH="$HOME/.local/bin:$PATH"
read -rsp "Initial admin password: " GOVAI_ADMIN_PASSWORD; echo
export GOVAI_ADMIN_PASSWORD
govai server serve
```

The server binds to `127.0.0.1:4490`. On the first start it creates `admin@local`
with the password you entered. Open the server, sign in, and use **Configuration**
to save operational settings. If no initial password is supplied, the server prints
a generated password on first start; keep that console output private. Environment overrides take precedence and are displayed as fixed.
Store secrets in your private profile, never in the checkout. The default profile
configuration path is `~/.config/governance-ai/env` on Linux.

In a second terminal, `govai ui serve` opens the local panel on
`http://127.0.0.1:4390`. No credentials are needed to install, sign in to a new local
server, or configure it. Cost views require your own Langfuse project; missing
credentials show an unavailable state, not synthetic cost data. Ticket write-back
additionally requires your own Jira or Trello credentials. Review changes with
`govai sync --dry-run` before requesting writes.

For Agent integration, install with `--component agent --client codex` or
`--client claude`. Review the changes to your CLI profile. Examples in
[`examples/`](examples/) are synthetic and contain no working credentials.

The runtime is copied outside this checkout. `govai doctor --json` diagnoses the
installation. `bash installers/linux/uninstall.sh --component ui --component server
--no-service` removes those components while retaining user configuration by default.

## TLS pilot and scope

[`docs/PQC_PILOT.md`](docs/PQC_PILOT.md) describes the isolated Linux TLS 1.3
X25519MLKEM768 pilot, certificate verification, client compatibility and rollback.
It does not change an installed service. The included test uses real Nginx,
OpenSSL and the application with temporary accounts and certificates.

This publication contains a clean source snapshot and no previous repository
history. No automatic GitHub Actions, deployment, package publication or Pages
workflow is included. Linux is the validated runtime; the presence of adapters for
other systems is not evidence that those systems were tested for this snapshot.
The pilot does not establish a production migration or post-quantum certificates,
storage, SaaS connections or confidentiality for the final loopback HTTP hop.

## License

Project code is available under the [MIT License](LICENSE). See
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for bundled components.
