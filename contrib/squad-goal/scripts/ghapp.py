#!/usr/bin/env python3
"""The GitHub App seam: one App, one key, one installation token per profile (#3148).

Every profile of the loop, the hub and the runs spend one user's hourly REST and GraphQL budgets when they authenticate
as the owner. An App installation spends its own budget, and its calls show the App as the author. One App serves every
profile: the owner creates it, installs it, and stores its private key in the macOS Keychain. Each profile mints its own
installation token from that key, so every token is distinct per profile while one key is rotated and one installation
is granted.

The seam answers one binding, and a caller layers it over the environment it already has:

    ghapp.gh_env()   ->  {"GH_TOKEN": "<installation token>"}   # the App is configured
    ghapp.gh_env()   ->  {}                                     # no App: the owner's login stays

The App is configured by the profile, not by this file: `SG_GH_APP_ID`, `SG_GH_APP_INSTALLATION_ID`, and either the
Keychain service `SG_GH_APP_KEY_SERVICE` (`agent-squad-gh-app-key` by default) or a key file `SG_GH_APP_KEY_FILE`. No
setting leaves the seam off. A setting half named, a key the Keychain does not hold, a signing failure or a refused
mint is `GhAppError`: the seam never falls back to the owner's token, because a silent fallback spends the shared
budget again without saying so.

The token is minted for the repositories the profile works (`SG_REPOS`), so two profiles get two tokens even of one
installation. It is cached per profile under `$SG_STATE` in a file only the owner can read, and reused until its own
`expires_at` is near. A token or a key never reaches a stream: the process door execs `gh` with the token in its
environment (`ghapp.py --exec -- gh api <route>`), so the loop's shell door sets nothing and prints nothing.

`ghread.py` runs every `gh` it starts in `gh_env()`, so every GitHub call the loop makes spends the profile's own
budget once the owner arms the App. The transport stays reachable as a process, which is how a shell script reaches it.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

APP_ID_ENV = "SG_GH_APP_ID"
INSTALLATION_ENV = "SG_GH_APP_INSTALLATION_ID"
SERVICE_ENV = "SG_GH_APP_KEY_SERVICE"
KEY_FILE_ENV = "SG_GH_APP_KEY_FILE"
PROFILE_ENV = "SG_PROFILE"
REPOS_ENV = "SG_REPOS"
STATE_ENV = "SG_STATE"

DEFAULT_SERVICE = "agent-squad-gh-app-key"
CACHE_PREFIX = "gh-app-token-"
# A token is reused while it has more than this many seconds left, so a call never starts on a token that expires in it.
EXPIRE_MARGIN = 60
API = "https://api.github.com"


class GhAppError(RuntimeError):
    """The App seam cannot mint a token, and the caller must stop: no call falls back to the owner's budget."""


KeyReader = Callable[[str], str | None]
Signer = Callable[[str, Mapping[str, Any]], str]
Http = Callable[[str, dict[str, str], dict[str, Any]], dict[str, Any]]


def _state_dir(env: Mapping[str, str]) -> Path:
    return Path(env.get(STATE_ENV) or Path.home() / ".cache" / "squad-goal")


def _repos(env: Mapping[str, str]) -> list[str]:
    """The repositories one profile works, as the names the installation-token API takes: the part after the owner."""
    names = [entry.split("/", 1)[1] for entry in (env.get(REPOS_ENV) or "").split() if "/" in entry]
    return list(dict.fromkeys(names))


def read_key(service: str) -> str | None:
    """The App's private key: the file `SG_GH_APP_KEY_FILE` when one is named, else the macOS Keychain entry.

    The key is the owner's, and it never enters this repository. A host without the Keychain and with no key file
    answers None, so the seam fails loudly with the entry to add.
    """
    path = os.environ.get(KEY_FILE_ENV, "")
    if path:
        try:
            text = Path(path).read_text()
        except OSError:
            return None
        return text if text.strip() else None
    if sys.platform != "darwin":
        return None
    try:
        p = subprocess.run(["security", "find-generic-password", "-s", service, "-w"],
                           capture_output=True, text=True, check=False, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    text = p.stdout.strip()
    return text if p.returncode == 0 and text else None


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def sign_rs256(key: str, claims: Mapping[str, Any]) -> str:
    """A JWT for one App request, RS256-signed by `openssl` with the owner's key. The key lives in a private temp file
    for the length of one signature and is removed whatever the outcome."""
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64url(json.dumps(dict(claims), separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}"
    fd, path = tempfile.mkstemp(prefix="ghapp-key-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(key)
        p = subprocess.run(["openssl", "dgst", "-sha256", "-sign", path],
                           input=signing_input.encode(), capture_output=True, check=False, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        raise GhAppError(f"the GitHub App key could not sign a request: {exc}") from exc
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    if p.returncode != 0:
        raise GhAppError("the GitHub App key did not sign the request: check that it is an RSA private key")
    return f"{signing_input}.{_b64url(p.stdout)}"


def post_json(url: str, headers: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
    """One POST with a JSON answer. GitHub's own message rides the error, so a refusal names itself."""
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            answer = json.loads(res.read().decode())
    except urllib.error.HTTPError as exc:
        message = ""
        try:
            message = json.loads(exc.read().decode()).get("message", "")
        except (ValueError, OSError):
            pass
        raise GhAppError(f"GitHub refused the installation token ({exc.code}): {message or exc.reason}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise GhAppError(f"no answer from GitHub for the installation token: {exc}") from exc
    if not isinstance(answer, dict) or not answer.get("token"):
        raise GhAppError("GitHub answered the installation token request with no token")
    return answer


def _expiry(answer: Mapping[str, Any]) -> float:
    stamp = str(answer.get("expires_at") or "")
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError as exc:
        raise GhAppError("GitHub answered the installation token with no readable expiry") from exc


def _cache_path(env: Mapping[str, str], profile: str) -> Path:
    key = hashlib.sha256(profile.encode()).hexdigest()[:12]
    return _state_dir(env) / f"{CACHE_PREFIX}{key}"


def _cached(path: Path, identity: dict[str, Any], now: float) -> str | None:
    try:
        record = json.loads(path.read_text())
        token, expires = record["token"], float(record["expires_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(token, str) or not token:
        return None
    if any(record.get(k) != v for k, v in identity.items()):
        return None
    return token if expires - now > EXPIRE_MARGIN else None


def _store(path: Path, record: dict[str, Any]) -> None:
    """Write the cache atomically, readable by its owner alone. A cache that cannot be written costs the reuse and never
    the call: the next call mints again."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(record, f)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def gh_env(env: Mapping[str, str] | None = None, *, now: float | None = None, key_reader: KeyReader | None = None,
           signer: Signer | None = None, http: Http | None = None) -> dict[str, str]:
    """The environment binding that puts `gh` on this profile's App installation: `{"GH_TOKEN": <token>}`.

    `{}` when no App is configured, so the caller keeps the login it had. Anything half configured, any missing key and
    any refused mint is `GhAppError`, never a silent return to the owner's budget.
    """
    env = os.environ if env is None else env
    now = time.time() if now is None else now
    app_id = (env.get(APP_ID_ENV) or "").strip()
    installation = (env.get(INSTALLATION_ENV) or "").strip()
    if not app_id and not installation:
        return {}
    if not app_id:
        raise GhAppError(f"the GitHub App is half configured: name {APP_ID_ENV}")
    if not installation:
        raise GhAppError(f"the GitHub App is half configured: name {INSTALLATION_ENV}")
    profile = (env.get(PROFILE_ENV) or "").strip()
    if not profile:
        raise GhAppError(f"no profile to mint an installation token for: name {PROFILE_ENV}")
    repos = _repos(env)
    if not repos:
        raise GhAppError(f"no repositories to scope the installation token to: name {REPOS_ENV}")
    service = (env.get(SERVICE_ENV) or "").strip() or DEFAULT_SERVICE
    identity = {"profile": profile, "app_id": app_id, "installation_id": installation, "repositories": repos}
    path = _cache_path(env, profile)
    cached = _cached(path, identity, now)
    if cached:
        return {"GH_TOKEN": cached}
    key = (key_reader or read_key)(service)
    if not key:
        raise GhAppError(
            f"no GitHub App private key: add it to the Keychain service {service} "
            f"(security add-generic-password -s {service} -a {profile} -w) or name a key file in {KEY_FILE_ENV}"
        )
    jwt = (signer or sign_rs256)(key, {"iat": int(now) - 60, "exp": int(now) + 540, "iss": app_id})
    answer = (http or post_json)(
        f"{API}/app/installations/{installation}/access_tokens",
        {
            "Authorization": f"Bearer {jwt}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "agent-squad",
        },
        {"repositories": repos},
    )
    token = str(answer.get("token") or "")
    if not token:
        raise GhAppError("GitHub answered the installation token request with no token")
    _store(path, {**identity, "token": token, "expires_at": _expiry(answer)})
    return {"GH_TOKEN": token}


def main(argv: list[str], env: Mapping[str, str] | None = None) -> int:
    """The process door a shell script uses: `ghapp.py --exec -- gh api <route>`.

    The token enters the exec'd process's environment and no stream. A seam that cannot mint says why on stderr and
    exits 1 before `gh` runs, so no call falls back to the owner's budget without a word.
    """
    name = argv[0] if argv else "ghapp.py"
    args = list(argv[1:])
    if args and args[0] == "--exec":
        command = args[1:]
        if command[:1] == ["--"]:
            command = command[1:]
        if not command:
            sys.stderr.write(f"usage: {name} --exec -- <command> [args...]\n")
            return 2
        environ = dict(os.environ if env is None else env)
        try:
            environ.update(gh_env(environ))
        except GhAppError as exc:
            sys.stderr.write(f"failed: {exc}\n")
            return 1
        exe: Callable[[str, list[str], dict[str, str]], Any] = os.execvpe
        exe(command[0], command, environ)
        return 0   # a stub replaces execvpe in a test; the real one never returns
    sys.stderr.write(f"usage: {name} --exec -- <command> [args...]\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
