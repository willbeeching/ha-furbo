# Agents

Instructions for coding agents and the humans pairing with them. ha-furbo is a Home
Assistant custom integration for Furbo dog cameras (`custom_components/furbo/`, HACS)
plus the Furbo Bridge add-on (`furbo-bridge/`), which carries live video, audio and
camera controls. Python 3.13 or later, tested on a minimum and a latest Home Assistant lane.

## Commands

| Need | Command |
|------|---------|
| Install | `uv venv`, then `uv pip install -r requirements-lint.txt -r requirements-test-latest.txt` (`requirements-test-min.txt` is the minimum lane) |
| Lint | `uv run ruff check custom_components/furbo tests scripts` |
| Format check | `uv run ruff format --check custom_components/furbo tests scripts` |
| Typecheck | `uv run mypy --strict custom_components/furbo` |
| Tests | `uv run pytest tests -p no:cacheprovider --cov=custom_components.furbo --cov-report=xml --cov-report=term` |
| Coverage gate | `uv run python scripts/check_coverage.py coverage.xml` |
| Quality scale | `uv run python scripts/check_quality_scale.py` |
| Release notes | `python scripts/release_notes.py` (fails if the manifest version has no changelog entry) |
| Release archive | `python scripts/build_release.py` |
| Add-on | In `furbo-bridge/`: `ruff check src tests`, `ruff format --check src tests`, `python -m pytest --cov=furbo_audio --cov=furbo_bridge --cov=furbo_cloud --cov=furbo_p2p --cov-fail-under=50` (own venv; needs `ffmpeg`) |

All of these are what `.github/workflows/ci.yml` runs; CI also checks the add-on
version (`scripts/check_addon_version.py`), builds the add-on image and runs hassfest.
Tool config is in `pyproject.toml` (ruff, mypy, pytest, coverage). `release.yml`
publishes a release when a `vX.Y.Z` tag is pushed.

## Where the detail lives

- `README.md`: features, requirements, installation, live video, supported devices.
- `HARDWARE_VERIFICATION.md`: what has been proven on real hardware and the live Furbo cloud, negative results included, and what is still to verify.
- `CHANGELOG.md`: integration release notes, shown by HACS on update.
- `furbo-bridge/CHANGELOG.md`, `furbo-bridge/DOCS.md`: the add-on's notes and docs; its version numbers are independent of the integration's.
- `custom_components/furbo/quality_scale.yaml`: Home Assistant quality scale rule statuses.
- `.github/pull_request_template.md`: what every PR must state.
- `SECURITY.md`, `CODEOWNERS`.

## Repo rules

Each of these is stated in the file named.

- A PR states the invariants it preserves (ownership, teardown, read-after-write, availability) (`.github/pull_request_template.md`).
- Per-module coverage must be at least 95%, config flow 100%, on both the minimum (HA 2025.2) and latest lanes (`.github/pull_request_template.md`).
- Say which hardware or live-service verification was done (model, firmware, what), and what was not tested and why (`.github/pull_request_template.md`).
- Update `quality_scale.yaml` statuses with evidence when they change; the manifest must claim no official tier (`pull_request_template.md`; `scripts/check_quality_scale.py`).
- Every version that reaches users needs an entry in `CHANGELOG.md`; changed add-on files need a version bump and a heading in `furbo-bridge/CHANGELOG.md` (`scripts/release_notes.py`, `scripts/check_addon_version.py`).
- Record new hardware findings, including negative ones, in `HARDWARE_VERIFICATION.md` (its own header).

## Model choice: Opus orchestrates, cheaper models do the work

Subagent tokens are most of what an agent session costs. Opus (the main session) owns
the task; Sonnet and Haiku do the hands-on work it hands out. Pass `model` explicitly on
every subagent spawn: an omitted model inherits the parent's, which is Opus.

| Model | Owns |
|-------|------|
| **Opus** (the main session) | Planning and splitting the work, all design (below), writing briefs, reviewing every subagent's diff before it is pushed, root-causing hard bugs, and anything said to a person or posted on a PR or issue |
| **Sonnet** | Implementation once the design is settled, bug fixes with a known cause, writing tests, fixing CI or review findings once Opus has said what to change, and focused reviews of a bounded diff |
| **Haiku** | Read-only recon (where is X, who calls Y), reading CI logs to pull out the failure, mechanical edits (renames, regenerating files, applying lint fixes), and summarising long files or transcripts |

- **Design is always Opus.** That covers architecture, how the integration talks to the
  device or cloud API (polling or push, the coordinator, auth and token refresh), the
  entity and data model, and everything a person sees: config and options flows, entity
  names, translations and error messages. Sonnet can build what Opus has specified, but
  doesn't decide what it looks like or how it behaves.
- **Start at the cheapest model that can do the job.** Haiku for finding and reading,
  Sonnet for writing code. Move up a tier only when the cheaper one has failed or the
  brief can't be written down. Hand a hard problem back to Opus; don't hand it to Sonnet
  and hope.
- **Don't spawn for small work.** A lookup whose target you already know, or a fix of a
  few tool calls, is cheaper done inline than briefed.
- **Brief like a peer.** A subagent knows only its prompt. Give it the goal, the files,
  what has been ruled out, the rules in this file it must follow, the checks to run and
  what to report. A vague brief costs a second run.
- **One owner per file.** Don't edit or push while a subagent is working on the same
  files. Send follow-ups to the running agent rather than spawning a second one.
- **Run independent work in parallel**, in one message, and keep scopes from overlapping.
- **Opus verifies; it doesn't trust.** A subagent's report is a claim. Read the diff,
  check the commands it says it ran and their exit codes, then push or report.
