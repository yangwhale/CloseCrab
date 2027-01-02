# Dependency Management

CloseCrab pins all Python dependencies (top-level + transitive) for supply-chain safety.

## Files

| File | Maintained by | Purpose |
|------|---------------|---------|
| `base.in` | humans | Top-level base deps (what we import directly) |
| `voice.in` | humans | Voice-only top-level deps (LiveKit, ~200MB) |
| `base.lock` | `scripts/lock-deps.sh` | Full transitive closure, **EXACT pinned** |
| `voice.lock` | `scripts/lock-deps.sh` | Voice-only delta (excludes base) |
| `dev.txt` | humans | Test / lint tools for CI and local runs (pytest, ruff). **Not** installed by `deploy.sh` |
| `test.in` | humans | Test-only deps (pytest + plugins); not installed by `deploy.sh` |
| `test.lock` | `scripts/lock-deps.sh` | Test-only delta (excludes base). Install: `pip install --user -r requirements/test.lock`; see `docs/testing.md` |

`deploy.sh` installs from `.lock` files. The `.in` files are human-readable manifests for "what we depend on at the top".

Who installs what:

| Step | Command (inside `install_bot`) | When |
|------|--------------------------------|------|
| base | `pip install --break-system-packages -r requirements/base.lock` | `./deploy.sh` (full) and `./deploy.sh --bot` |
| voice | `pip install --break-system-packages --no-deps -r requirements/voice.lock` | only with `--voice` |
| CI | base + voice (same flags) + `dev.txt` | `.github/workflows/ci.yml`, see `docs/ci.md` |

## Known, intentional `pip check` conflicts

`pip check` on a voice machine reports two conflicts. Both are deliberate; `voice.lock` is installed with `--no-deps` so pip does not refuse them.

| Conflict | Why we keep it | Real fix |
|----------|----------------|----------|
| `livekit-agents 1.5.16` pins `livekit==1.1.8`, lock has `livekit==1.3.0` | 1.1.8 leaks native memory when receiving byte streams (App attachments); the rtc APIs agents uses were checked against 1.3.0 and regression-tested in a real room. `livekit-agents` is used for real (`closecrab/speech/*_stt.py`, `gemini_tts.py`; `livekit_io.py` and `avatar_link.py` were archived on 2027-01-02) | The first agents release that pins `livekit==1.3.0` is **1.9.7** (checked on PyPI 2027-01-01). That is a four-minor jump that also moves `livekit-api` / `livekit-protocol` to 2.x — needs its own real-room regression, not a lock bump |
| `a2ui-agent-sdk 0.15.0` wants `antlr4-python3-runtime>=4.13,<4.14`, lock leaves it out | Only the builder and `a2ui-core` are used (`closecrab/ui/a2ui.py`); antlr is needed only by the SDK's Express parser, which we never import. Machines that also run funasr have `omegaconf`, which needs antlr 4.9 — installing 4.13 would break that | None needed. On a clean machine you *could* install 4.13, but nothing in CloseCrab would use it. `voice.in` carries `# lock-exclude: antlr4-python3-runtime` so regeneration keeps it out |

## Why pin transitives (not just top-level)

Shai-Hulud-class supply-chain attacks typically compromise a **transitive** dependency — some small package deep in the dep tree, not the top-level libs you import. Pinning only top-level packages gives false security: the next `pip install` still pulls whatever the transitive resolver decides.

Pinning the full closure freezes a known-good snapshot. Upgrades happen explicitly via the lock workflow below.

## Known vulnerabilities left in the lock (pip-audit, 2027-01-01)

Fixed in this round: anyio, certifi, pyjwt, pyasn1 / pyasn1-modules, idna, multidict, pygments. Still open, and why:

| Package (locked) | Fix needs | Why not bumped |
|------------------|-----------|----------------|
| `pillow` 12.3.0 (many critical / high) | 13.0.0 | Another tool on the bot host needs `pillow<13`. **This one matters**: Pillow decodes images users upload from the App (`closecrab/app/files.py`). Resolve the host conflict, then bump |
| `cryptography` 46.0.7 (high) | 50.0.0 | Another tool in the host's shared user site pins `cryptography==46.0.7` |
| `starlette` 1.0.0 (high) | 1.3.1 | Same tool pins `starlette==1.0.0` |
| `urllib3` 2.7.0 (high) | 2.8.0 | Same tool pins `urllib3==2.7.0` |
| `json-repair` 0.59.10 (high) | 0.60.1 | `livekit-agents 1.5.16` pins `==0.59.10`; goes away with the agents upgrade above |
| `opentelemetry-api` 1.39.1 (moderate) | 1.45.2 | `livekit-agents 1.5.16` pins `~=1.39.0` |
| `pyjwt` 2.15.0: GHSA-gvp8-978c-rx2q (moderate) | no fix released | — |

Also: `lark-oapi==1.6.0` is a **yanked** release (webhook signature regression; fix is 1.6.4). CloseCrab uses the WebSocket connection with empty encrypt key / verification token, so the regression path is not hit; bump when convenient.

## Regenerating locks without touching the live bots (preferred)

`lock-deps.sh` reads versions from whatever Python it introspects (`$PYTHON`, default `python3`). On a bot machine the system Python *is* the live bots' environment, so do upgrades in a throwaway venv and point the script at it:

```bash
V=/tmp/cc-lock-venv
python3 -m venv $V
$V/bin/pip install -r requirements/base.lock
$V/bin/pip install --no-deps -r requirements/voice.lock
$V/bin/pip install --no-deps '<pkg>==<new version>'   # the bump(s) you want
$V/bin/pip check            # only the two known conflicts above may remain
PYTHON=$V/bin/python scripts/lock-deps.sh
git diff requirements/      # review
rm -rf $V
```

Then verify in a fresh venv exactly as `deploy.sh` installs (see `docs/ci.md`) and run the tests there. Security check: `pip install pip-audit` into a *separate* venv and run `pip-audit --path $V/lib/python3.12/site-packages`.

There is no pip-compile / uv lock workflow in this repo; locks are snapshots of a real install, computed by `lock-deps.sh`.

## Adding a new top-level dependency

```bash
# 1. Edit base.in (or voice.in) — add the package name on its own line
vim requirements/base.in

# 2. Install it locally first to make sure it works
pip install --break-system-packages <pkg>

# 3. Regenerate the lock from current install
./scripts/lock-deps.sh

# 4. Test deploy locally
./deploy.sh --bot

# 5. Review the diff (transitive deps may have been added)
git diff requirements/

# 6. Commit
git commit -am "deps: add <pkg> for <reason>"
```

## Upgrading an existing dependency

```bash
# 1. Bump locally
pip install --break-system-packages --upgrade <pkg>

# 2. Regenerate lock
./scripts/lock-deps.sh

# 3. Test
./deploy.sh --bot

# 4. Review diff (often pulls in new transitive versions)
git diff requirements/

# 5. Commit with reason
git commit -am "deps: bump <pkg> <old>→<new> (security/feature/...)"
```

## CI / drift check

```bash
# Verify installed packages match the lock — non-zero exit if drift detected
./scripts/lock-deps.sh --check
PYTHON=/path/to/venv/bin/python ./scripts/lock-deps.sh --check   # check a venv instead
```

`--check` compares the sorted package lines only (the header's date stamp is ignored).

Run this periodically to catch silent drift (e.g. someone `pip install`d a dep without updating the lock).

## Caveats

- `.lock` is computed from `importlib.metadata` reflection of the **currently installed** packages, NOT from a clean resolver run. This means: if you install with `--no-deps` or have broken installs, the lock may be incomplete. Always run `lock-deps.sh` immediately after a clean `pip install`.
- We do NOT pin hashes (yet). Adding `--hash=sha256:...` would catch tampering of the artifact itself, but requires `pip-tools` or `uv pip compile`. Future enhancement when we move to a venv-based deployment.
- **Shared user site on cc-tw.** `deploy.sh` installs into the same `~/.local` site as other tools on that machine. Some of them pin exact versions of packages in our lock (e.g. the serena MCP pins `cryptography`, `starlette`, `urllib3`; rembg needs `pillow<13`). Bumping those in the lock will break or conflict with them there — check `pip check` on the target machine before bumping.
- Packages that the host had from apt (e.g. `pyasn1-modules`) may ship without dependency metadata, so a lock generated from the system Python can silently miss their deps (this is how `pyasn1` was missing until 2027-01-01). Generating from a venv avoids it.
- System packages (Ubuntu apt installs that happen to be Python) are deliberately excluded — `lock-deps.sh` walks only the dep closure of `*.in` packages, not the entire `pip freeze`.

## Migrating an old bot machine

Old machines (deployed before lock files existed) can be upgraded by:

```bash
git pull
./deploy.sh --bot
```

`deploy.sh` will detect `requirements/base.lock`, install pinned versions on top of existing ones. `pip` will silently upgrade/downgrade as needed.
