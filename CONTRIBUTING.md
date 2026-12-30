# Contributing to Canasta CLI

This document covers the local development workflow for the Canasta CLI repository. For ecosystem-wide contributing guidance (the `canasta-base` and `canasta` images, building a custom Canasta-like distribution), see the [Contributing guide on canasta.wiki](https://canasta.wiki/wiki/Help:Contributing).

## Setting up a development environment

```bash
git clone https://github.com/CanastaWiki/Canasta-CLI.git
cd Canasta-CLI

python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Run `make help` to see the available targets.

## Tests, lint, and validation

```bash
make test-unit            # Unit tests
make test-integration     # Integration tests (requires Docker or Podman)
make lint                 # ansible-lint + yamllint
make validate             # Validate command_definitions.yml structure
make docs                 # Regenerate docs/commands/*.md
```

### Container runtimes in CI

The integration suite runs against whichever runtime the host provides.
The `Integration: Podman` job runs the create/start/stop, upgrade, and
rebuild legs under rootless `podman` with `podman-compose` 1.3.0 and
Docker removed from the runner; every other integration job runs on
Docker. A few tests reach past the CLI with Docker-specific invocations
and report SKIPPED under Podman.

`podman-compose` 1.6.0 is not covered yet. It differs from 1.3.0 in ways
the CLI depends on — notably whether `pull` skips services with a
`build:` section by default.

Integration jobs are skipped on pull requests (cost, secrets); run the
workflow manually against a branch to exercise them before merging.

## Architecture

```
canasta wrapper → canasta.py (argparse) ─┬─ direct_commands/<command>.py   (fast path, no Ansible)
                                         └─ ansible-playbook canasta.yml → roles/<role>/tasks/<action>.yml
```

`canasta.py` tries `direct_commands/` first and runs the Ansible playbook when a command returns `FALLBACK` or has no fast path.

`meta/command_definitions.yml` is the single source of truth for all commands, parameters, and documentation. Both the CLI's argparse subcommands and the auto-generated `docs/commands/*.md` files are derived from it.

Roles (`roles/`):

- `common` — shared modules and library (registry, env, wikis.yaml, etc.)
- `compose` — Docker Compose and Podman operations
- `create`, `delete`, `instance_lifecycle` — instance lifecycle
- `config`, `extensions_skins`, `maintenance`, `mediawiki` — instance contents
- `backup`, `gitops`, `devmode`, `sitemap`, `upgrade` — operations
- `imagebuild` — local image builds (`--build-from`)

Custom Python modules live in `roles/common/library/` and `roles/extensions_skins/library/`:

- `canasta_registry` — read/write `conf.json`
- `canasta_env` — read/write `.env` files (preserves comments and ordering)
- `canasta_wikis_yaml` — read/write `wikis.yaml`
- `canasta_settings_yaml` — read/write `settings.yaml`
- `canasta_farmsettings` — wiki-farm setting helpers

## Wiki publishing

CLI reference pages on canasta.wiki are auto-generated from `meta/command_definitions.yml`:

```bash
make docs                                       # local Markdown in docs/commands/
python scripts/wiki_publish.py --dry-run        # preview wikitext output
python scripts/wiki_publish.py \                # publish to a wiki
  --api https://canasta.wiki/w/api.php \
  --user User@BotName --pass botpassword
```

The publisher writes pages under the `CLI:` namespace plus `MediaWiki:Menu-cli-reference` for the sidebar. Pages in the `Help:` namespace are hand-curated and not managed by this script.

## Pull requests

- Every PR should reference at least one GitHub issue.
- Use feature branches (never push directly to `main`).
- Run `make test-unit && make validate` before opening a PR.
- Follow the existing commit-message style (`git log` for examples).

## Documentation

Narrative documentation — user-facing guides and conceptual pages — lives on canasta.wiki, not in this repository. See [Help:About the user guide](https://canasta.wiki/wiki/Help:About_the_user_guide) for the structure.

The `design/` directory states what an area of the CLI guarantees and why, for example [design/backup.md](design/backup.md). Read the file for the area you are changing. If your change affects a guarantee, update the file in the same PR and say so in the description.

The `docs/` directory holds only the auto-generated CLI command reference (`docs/commands/*.md`, produced by `make docs` from `meta/command_definitions.yml` and git-ignored). Do not add hand-written Markdown there — see [docs/README.md](docs/README.md).
