"""The GitHub App seam: one App, one key, one installation token per profile (#3148).

Every profile of the loop authenticates as an App installation rather than as the owner's user, so no profile spends the
owner's hourly REST and GraphQL budgets. The key is the owner's, and it lives outside this module: the tests drive the
seam with a key reader, a signer and an HTTP transport they own, so no case reaches the Keychain or GitHub.
"""
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "contrib/squad-goal/scripts"

sys.path.insert(0, str(SCRIPTS))
import ghapp  # noqa: E402


def _env(tmp_path, profile="alpha", repos="o/alpha"):
    return {
        "SG_GH_APP_ID": "12345",
        "SG_GH_APP_INSTALLATION_ID": "67890",
        "SG_GH_APP_KEY_SERVICE": "agent-squad-gh-app-key",
        "SG_PROFILE": profile,
        "SG_REPOS": repos,
        "SG_STATE": str(tmp_path),
    }


class _Door:
    """A key reader, a signer and an HTTP transport that answer in the module's own shapes, and record what they saw."""

    def __init__(self, key="-----BEGIN RSA PRIVATE KEY-----\nfake\n-----END RSA PRIVATE KEY-----"):
        self.key = key
        self.key_reads = []
        self.signed = []
        self.requests = []
        self._n = 0

    def read_key(self, service):
        self.key_reads.append(service)
        if self.key is None:
            return None
        return self.key

    def sign(self, key, claims):
        self.signed.append((key, dict(claims)))
        return f"jwt-{claims['iss']}"

    def post(self, url, headers, body):
        self._n += 1
        self.requests.append({"url": url, "headers": dict(headers), "body": body})
        return {"token": f"ghs_{self._n}", "expires_at": "2099-01-01T00:00:00Z"}


def _seam(door):
    return dict(key_reader=door.read_key, signer=door.sign, http=door.post, now=1_900_000_000.0)


def test_each_profile_mints_its_own_token(tmp_path):
    door = _Door()
    alpha = ghapp.gh_env(_env(tmp_path), **_seam(door))
    beta = ghapp.gh_env(_env(tmp_path, profile="beta", repos="o/beta"), **_seam(door))
    assert alpha["GH_TOKEN"] != beta["GH_TOKEN"], "two profiles shared one installation token"
    assert len(door.requests) == 2, "a profile answered from another profile's token"
    assert door.requests[0]["body"]["repositories"] == ["alpha"]
    assert door.requests[1]["body"]["repositories"] == ["beta"]
    assert door.requests[0]["url"].endswith("/app/installations/67890/access_tokens")


def test_one_app_key_serves_every_profile(tmp_path):
    door = _Door()
    ghapp.gh_env(_env(tmp_path), **_seam(door))
    ghapp.gh_env(_env(tmp_path, profile="beta", repos="o/beta"), **_seam(door))
    assert set(door.key_reads) == {"agent-squad-gh-app-key"}, "a profile read its own key instead of the App's one key"
    assert door.signed[0][0] == door.signed[1][0], "the two profiles signed with different keys"
    assert door.requests[0]["headers"]["Authorization"] == door.requests[1]["headers"]["Authorization"]


def test_missing_key_fails_loudly_and_names_the_keychain_service(tmp_path):
    door = _Door(key=None)
    with pytest.raises(ghapp.GhAppError) as err:
        ghapp.gh_env(_env(tmp_path), **_seam(door))
    assert "agent-squad-gh-app-key" in str(err.value)
    assert "GH_TOKEN" not in str(err.value)
    assert door.requests == [], "a token was minted with no key"


def test_seam_is_off_without_an_app_config(tmp_path):
    door = _Door()
    assert ghapp.gh_env({"SG_PROFILE": "alpha", "SG_STATE": str(tmp_path)}, **_seam(door)) == {}
    assert door.key_reads == [] and door.requests == []


def test_a_partial_app_config_fails_loudly(tmp_path):
    door = _Door()
    incomplete = _env(tmp_path)
    del incomplete["SG_GH_APP_INSTALLATION_ID"]
    with pytest.raises(ghapp.GhAppError) as err:
        ghapp.gh_env(incomplete, **_seam(door))
    assert "SG_GH_APP_INSTALLATION_ID" in str(err.value)


def test_cached_token_is_reused_within_its_hour(tmp_path):
    door = _Door()
    first = ghapp.gh_env(_env(tmp_path), **_seam(door))
    second = ghapp.gh_env(_env(tmp_path), **_seam(door))
    assert first == second
    assert len(door.requests) == 1, "the second call minted a second token instead of reusing the cache"
    cache = Path(tmp_path) / "gh-app-token"
    assert not cache.exists(), "the cache is per profile, never one shared file"
    files = [p for p in Path(tmp_path).iterdir() if p.name.startswith("gh-app-token-")]
    assert len(files) == 1
    assert (files[0].stat().st_mode & 0o077) == 0, "the token file is readable by another user"


def test_gh_transport_runs_gh_with_the_minted_token(tmp_path, monkeypatch):
    import ghread

    monkeypatch.setenv("SG_GH_APP_ID", "12345")
    monkeypatch.setenv("SG_GH_APP_INSTALLATION_ID", "67890")
    monkeypatch.setenv("SG_GH_APP_KEY_SERVICE", "agent-squad-gh-app-key")
    monkeypatch.setenv("SG_PROFILE", "alpha")
    monkeypatch.setenv("SG_REPOS", "o/alpha")
    monkeypatch.setenv("SG_STATE", str(tmp_path))
    door = _Door()
    monkeypatch.setattr(ghapp, "read_key", door.read_key)
    monkeypatch.setattr(ghapp, "sign_rs256", door.sign)
    monkeypatch.setattr(ghapp, "post_json", door.post)
    seen = {}

    class _P:
        returncode = 0
        stdout = "[]"
        stderr = ""

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["env"] = kwargs.get("env")
        return _P()

    monkeypatch.setattr(ghread.subprocess, "run", fake_run)
    ghread.gh_transport("repos/o/alpha/labels")
    assert seen["env"]["GH_TOKEN"] == "ghs_1"
    assert seen["env"].get("SG_PROFILE") == "alpha", "gh lost the environment it ran in"


def test_exec_door_hands_gh_the_token_without_printing_it(tmp_path, monkeypatch, capsys):
    door = _Door()
    monkeypatch.setattr(ghapp, "read_key", door.read_key)
    monkeypatch.setattr(ghapp, "sign_rs256", door.sign)
    monkeypatch.setattr(ghapp, "post_json", door.post)
    seen = {}
    monkeypatch.setattr(os, "execvpe", lambda f, a, e: seen.update(file=f, argv=a, env=e))
    rc = ghapp.main(["ghapp.py", "--exec", "--", "gh", "api", "repos/o/alpha/labels"], _env(tmp_path))
    assert rc == 0
    assert seen["argv"][:3] == ["gh", "api", "repos/o/alpha/labels"]
    assert seen["env"]["GH_TOKEN"] == "ghs_1"
    printed = capsys.readouterr()
    assert "ghs_1" not in printed.out + printed.err, "the token reached a stream"
    assert "BEGIN RSA" not in printed.out + printed.err, "the key reached a stream"


def test_exec_door_leaves_gh_alone_with_no_app_config(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(os, "execvpe", lambda f, a, e: seen.update(argv=a, env=e))
    assert ghapp.main(["ghapp.py", "--exec", "--", "gh", "api", "x"], {"SG_STATE": str(tmp_path)}) == 0
    assert "GH_TOKEN" not in seen["env"], "the seam set an empty token and hid the owner's login"
