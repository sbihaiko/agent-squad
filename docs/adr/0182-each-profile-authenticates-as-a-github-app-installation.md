# ADR-0182: Each profile authenticates as a GitHub App installation

## Status

Accepted.

## Context

Every profile of the loop, the hub, the run sessions and the owner authenticate as one GitHub user, so they share that user's hourly REST and GraphQL budgets. The budget fell to a few points of five thousand while the loop worked, and a spent budget stops every caller at once, whoever spent it. A GitHub App installation has its own budget, and its calls show the App as the author, so the loop's comments and issues stop wearing the owner's name.

## Decision

1. **One App, one key, one token per profile.** The owner creates one GitHub App, installs it, and stores its private key in the macOS Keychain. Each profile mints its own installation token from that key, scoped to the repositories it works, so every token is distinct per profile while one key is rotated and one installation is granted. Guard: `tests/test_ghapp.py`.
2. **One seam answers the binding.** `ghapp.gh_env()` answers `{"GH_TOKEN": "<installation token>"}` when the profile names an App, and `{}` when it names none, so a profile that has not armed the App keeps the owner's login. The profile names the App in `SG_GH_APP_ID` and `SG_GH_APP_INSTALLATION_ID`, the key in `SG_GH_APP_KEY_SERVICE` (`agent-squad-gh-app-key` by default) or `SG_GH_APP_KEY_FILE`, and the repositories in `SG_REPOS`. Guard: `tests/test_ghapp.py`.
3. **A missing key stops the call.** A half-configured App, a key the Keychain does not hold, a signing failure or a refused mint is an error that names the setting or the Keychain entry. The seam never returns the owner's token in its place, because a silent fallback spends the shared budget again with no word. Guard: `tests/test_ghapp.py`.
4. **`gh` runs on the token through the one door.** `ghread.py` starts every `gh` it runs in `gh_env()`, and the shell door (`ghcall.sh`) execs `gh` through `ghapp.py --exec`, so the token enters the process's environment and no stream. A token or a key is never printed or logged. Guard: `tests/test_ghapp.py`, `contrib/squad-goal/scripts/test-ghcall-refusal.sh`.
5. **The token is cached per profile.** The minted token waits in `$SG_STATE` in a file only the owner can read, keyed by profile, and it is reused until its own `expires_at` is near. A cache that does not read or write costs the reuse and never the call. Guard: `tests/test_ghapp.py`.

## Consequences

The owner's part — create the App, install it, store the key — comes when the owner is ready, and the code reads the key when it appears. Until then every profile keeps the login it has. The loop meets a missing key as a loud failure of each call, not as a quiet return to the shared budget, so the seam never hides the reason the budget moves. Measuring comes first: a second budget raises the ceiling and does not lower the use, so the call log's spend stays the reading that shows whether the loop's calls fell.
