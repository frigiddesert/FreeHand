"""Sign in with ChatGPT against a fake OpenAI auth server; the browser is simulated by following the redirect."""
from __future__ import annotations

import os
import base64
import hashlib
import json
import stat
import sys
import urllib.parse
import urllib.request

import pytest

from fakes import FakeAuth, FakeClaudeAuth, signed_in_store
from freehand.runtime import auth


@pytest.fixture()
def fake_auth(monkeypatch):
    srv = FakeAuth()
    monkeypatch.setenv("FREEHAND_AUTH_BASE", srv.url)
    yield srv
    srv.close()


@pytest.fixture()
def fake_claude_auth(monkeypatch):
    srv = FakeClaudeAuth()
    monkeypatch.setenv("FREEHAND_CLAUDE_AUTHORIZE_URL", srv.url + "/oauth/authorize")
    monkeypatch.setenv("FREEHAND_CLAUDE_TOKEN_URL", srv.url + "/oauth/token")
    yield srv
    srv.close()


def browser(srv, *, client_id="oaiapp_test", state=None, seen=None):
    """Plays the user's browser: records the authorize URL, then lands on the redirect URI."""
    def open_browser(url):
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}
        if seen is not None:
            seen.update(q)
        srv.nonce = q["nonce"]
        params = {"code": "code-1", "state": state or q["state"],
                  "scope": "chatgpt.tokens.use.direct email offline_access openid profile resource.invoke"}
        if client_id:
            params["client_id"] = client_id
        try:
            urllib.request.urlopen(f"{q['redirect_uri']}?{urllib.parse.urlencode(params)}").read()
        except urllib.error.HTTPError:
            pass
    return open_browser


def test_first_sign_in_registers_and_stores_credentials_privately(fake_auth, isolated_home):
    store = auth.Store()
    seen: dict = {}
    acct, first = auth.login(store, port=0, open_browser=browser(fake_auth, seen=seen), notify=lambda s: None)

    assert first and acct["client_id"] == "oaiapp_test" and acct["email"] == "dev@example.com"
    assert acct["plan_usage"] is True and store.has_login()
    assert seen["client_id"] == "dynamic_agent_client" and seen["agent_name_hint"] == "Freehand"
    assert seen["ext_agent_host_id"].startswith("urn:uuid:") and seen["ext_agent_host_id"] == store.host_id()
    assert seen["scope"].split() == ["openid", "profile", "email", "offline_access", "resource.invoke",
                                     "chatgpt.tokens.use.direct"]
    assert seen["resource"] == "https://api.openai.com/v1" and seen["code_challenge_method"] == "S256"
    assert seen["redirect_uri"].startswith("http://127.0.0.1:") and seen["redirect_uri"].endswith("/auth/callback")

    form = fake_auth.forms[0]
    assert form["grant_type"] == "authorization_code" and form["client_id"] == "oaiapp_test"
    assert form["redirect_uri"] == seen["redirect_uri"] and form["resource"] == "https://api.openai.com/v1"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
    assert challenge == seen["code_challenge"]

    if os.name != "nt":  # no mode bits on Windows: the profile directory keeps it private
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    saved = json.loads(store.path.read_text())
    assert saved["active"] == "user-1" and saved["accounts"]["user-1"]["refresh_token"] == "refresh-1"


def test_wrong_state_is_ignored_and_the_real_callback_still_completes(fake_auth):
    store = auth.Store()
    real = browser(fake_auth)

    def open_browser(url):
        browser(fake_auth, state="forged")(url)     # rejected with 400, sign-in keeps waiting
        real(url)
    acct, _ = auth.login(store, port=0, open_browser=open_browser, notify=lambda s: None)
    assert acct["client_id"] == "oaiapp_test" and len(fake_auth.forms) == 1


def test_registration_without_issued_client_id_is_incomplete(fake_auth):
    with pytest.raises(auth.AuthError, match="registration incomplete"):
        auth.login(auth.Store(), port=0, open_browser=browser(fake_auth, client_id=None), notify=lambda s: None)
    assert not fake_auth.forms


def test_later_sign_in_reuses_the_issued_client_id(fake_auth):
    store = auth.Store()
    auth.login(store, port=0, open_browser=browser(fake_auth), notify=lambda s: None)
    auth.logout(store)
    seen: dict = {}
    acct, first = auth.login(store, port=0, open_browser=browser(fake_auth, client_id=None, seen=seen),
                             notify=lambda s: None)
    assert not first and acct["client_id"] == "oaiapp_test"
    assert seen["client_id"] == "oaiapp_test" and "agent_name_hint" not in seen
    assert seen["login_hint"] == "dev@example.com" and seen["ext_agent_host_id"] == store.host_id()


def test_nonce_mismatch_is_rejected(fake_auth, monkeypatch):
    real_post = auth.post_form

    def post_form(url, fields, timeout=60):
        fake_auth.nonce = "another-sign-in"             # the ID token now answers a different sign-in
        return real_post(url, fields, timeout)
    monkeypatch.setattr(auth, "post_form", post_form)
    with pytest.raises(auth.AuthError, match="nonce"):
        auth.login(auth.Store(), port=0, open_browser=browser(fake_auth), notify=lambda s: None)
    assert not auth.Store().active()


def test_grant_without_plan_scope_disables_plan_usage(monkeypatch):
    srv = FakeAuth(scope="openid profile email offline_access")
    monkeypatch.setenv("FREEHAND_AUTH_BASE", srv.url)
    try:
        acct, _ = auth.login(auth.Store(), port=0, open_browser=browser(srv), notify=lambda s: None)
    finally:
        srv.close()
    assert acct["plan_usage"] is False and not auth.Store().has_login()


def test_refresh_rotates_tokens_without_sending_scope(fake_auth, isolated_home):
    signed_in_store(isolated_home, expires_in=10)       # inside the refresh margin
    store = auth.Store()
    assert store.access_token() == "access-1"
    form = fake_auth.forms[0]
    assert form == {"grant_type": "refresh_token", "client_id": "oaiapp_test", "refresh_token": "refresh-0",
                    "resource": "https://api.openai.com/v1"}
    assert store.active()["refresh_token"] == "refresh-1"
    assert store.access_token() == "access-1" and len(fake_auth.forms) == 1      # still valid: no second refresh


def test_terminal_refresh_error_clears_tokens_but_keeps_the_registration(fake_auth, isolated_home):
    signed_in_store(isolated_home, expires_in=10)
    fake_auth.refresh_error = "refresh_token_reused"
    store = auth.Store()
    with pytest.raises(auth.NeedLogin):
        store.access_token()
    acct = store.active()
    assert "refresh_token" not in acct and "access_token" not in acct and acct["client_id"] == "oaiapp_test"


def test_logout_revokes_the_refresh_token(fake_auth, isolated_home):
    signed_in_store(isolated_home)
    store = auth.Store()
    host = store.host_id()
    assert auth.logout(store) is True
    assert fake_auth.revoked == [{"token": "refresh-0", "token_type_hint": "refresh_token", "client_id": "oaiapp_test"}]
    acct = store.active()
    assert "refresh_token" not in acct and acct["client_id"] == "oaiapp_test" and store.host_id() == host


def test_list_models_shows_only_listed_plan_models_and_reads_api_key_lists(fake_auth, monkeypatch):
    assert auth.list_models("t", fake_auth.url + "/v1") == [{"slug": "gpt-6.1-sol", "name": "GPT-6.1 Sol"}]
    monkeypatch.setattr(auth, "get_json",
                        lambda url, token=None, timeout=5: {"data": [{"id": "gpt-x"}, {"object": "model"}]})
    assert auth.list_models("sk-test") == [{"slug": "gpt-x", "name": "gpt-x"}]


def test_a_chatgpt_sign_in_is_never_sent_to_another_address_or_over_a_named_key(monkeypatch):
    from freehand.runtime import agent as agent_mod
    monkeypatch.setattr(auth.Store, "has_login", lambda self: True)
    monkeypatch.setenv("FAKEKEY", "k")
    resp = {"provider": "openai-responses", "auth": "auto"}
    assert agent_mod.plan_signs(resp)                                               # OpenAI's own address
    assert agent_mod.plan_signs({**resp, "api_base": "https://api.openai.com/v1/"})
    assert not agent_mod.plan_signs({**resp, "api_base": "http://127.0.0.1:18990/v1"})   # a gateway, a local server
    assert not agent_mod.plan_signs({**resp, "api_key_env": "FAKEKEY"})                # a key of its own, named
    assert not agent_mod.plan_signs({**resp, "auth": "api_key"})
    assert agent_mod.plan_signs({**resp, "auth": "chatgpt", "api_base": "http://127.0.0.1:1/v1"})   # asked for
    assert not agent_mod.plan_signs({"provider": "anthropic", "auth": "auto"})


def claude_browser(srv, *, code="code-1", state=None, seen=None):
    def open_browser(url):
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}
        if seen is not None:
            seen.update(q)
        srv.pasted = f"{code}#{state or q['state']}"
    return open_browser


def test_claude_sign_in_uses_pkce_and_stores_credentials_privately(fake_claude_auth, isolated_home):
    store = auth.Store()
    seen: dict = {}
    acct, first = auth.login_claude(store, open_browser=claude_browser(fake_claude_auth, seen=seen),
                                    read_code=lambda _prompt: fake_claude_auth.pasted,
                                    notify=lambda _text: None)
    assert first and auth.claude_email(acct) == "claude@example.com"
    assert store.has_claude_login() and store.claude_access_token() == "claude-access-1"
    assert seen["client_id"] == auth.CLAUDE_CLIENT_ID and seen["response_type"] == "code"
    assert seen["scope"] == "user:profile user:inference" and seen["code"] == "true"
    assert seen["redirect_uri"] == auth.CLAUDE_REDIRECT_URI and seen["code_challenge_method"] == "S256"
    body = fake_claude_auth.requests[0]
    assert body["grant_type"] == "authorization_code" and body["code"] == "code-1"
    assert body["state"] == seen["state"] and body["client_id"] == auth.CLAUDE_CLIENT_ID
    assert body["redirect_uri"] == auth.CLAUDE_REDIRECT_URI
    challenge = base64.urlsafe_b64encode(hashlib.sha256(body["code_verifier"].encode()).digest()).rstrip(b"=").decode()
    assert challenge == seen["code_challenge"]
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    saved = json.loads(store.path.read_text())
    assert saved["claude"]["refresh_token"] == "claude-refresh-1"


def test_claude_sign_in_accepts_a_pasted_callback_url(fake_claude_auth, isolated_home):
    seen: dict = {}

    def read_code(_prompt):
        return (f"https://platform.claude.com/oauth/code/callback?code=code-url&state={seen['state']}")

    auth.login_claude(auth.Store(), open_browser=claude_browser(fake_claude_auth, seen=seen),
                      read_code=read_code, notify=lambda _text: None)
    assert fake_claude_auth.requests[0]["code"] == "code-url"


def test_claude_sign_in_rejects_a_mismatched_state(fake_claude_auth, isolated_home):
    with pytest.raises(auth.AuthError, match="does not match"):
        auth.login_claude(auth.Store(), open_browser=claude_browser(fake_claude_auth, state="wrong"),
                          read_code=lambda _prompt: fake_claude_auth.pasted, notify=lambda _text: None)
    assert not fake_claude_auth.requests and not auth.Store().has_claude_login()


def test_claude_sign_in_survives_browser_launch_failure(fake_claude_auth, isolated_home, monkeypatch, capfd):
    import webbrowser
    notes: list[str] = []

    def broken(url):
        sys.stderr.write("gio: Operation not supported\n")
        sys.stderr.flush()
        raise webbrowser.Error("no browser")

    monkeypatch.setattr(webbrowser, "open", broken)
    acct, _ = auth.login_claude(auth.Store(), notify=notes.append, read_code=lambda _prompt: (
        "code-1#" + urllib.parse.parse_qs(urllib.parse.urlsplit(
            next(line for line in notes[0].splitlines()
                 if line.startswith(("http://", "https://")))).query)["state"][0]))
    assert acct["access_token"] == "claude-access-1"
    assert "gio" not in capfd.readouterr().err


def test_claude_code_exchange_error_names_the_code_not_the_tokens(fake_claude_auth, isolated_home):
    fake_claude_auth.error = "invalid_grant"
    with pytest.raises(auth.AuthError, match="invalid_grant") as error:
        auth.login_claude(auth.Store(), open_browser=claude_browser(fake_claude_auth),
                          read_code=lambda _prompt: fake_claude_auth.pasted, notify=lambda _text: None)
    assert "code-1" not in str(error.value) and not auth.Store().has_claude_login()


def test_claude_refresh_rotates_tokens(fake_claude_auth, isolated_home):
    store = auth.Store()
    auth.login_claude(store, open_browser=claude_browser(fake_claude_auth),
                      read_code=lambda _prompt: fake_claude_auth.pasted, notify=lambda _text: None)
    assert store.claude_access_token(force_refresh=True) == "claude-access-2"
    assert fake_claude_auth.requests[-1] == {"grant_type": "refresh_token", "refresh_token": "claude-refresh-1",
                                             "client_id": auth.CLAUDE_CLIENT_ID}
    assert fake_claude_auth.headers[-1]["anthropic-beta"] == "oauth-2025-04-20"
    assert store.claude()["refresh_token"] == "claude-refresh-2"
    assert store.claude_access_token() == "claude-access-2" and len(fake_claude_auth.requests) == 2


def test_claude_terminal_refresh_error_clears_tokens(fake_claude_auth, isolated_home):
    store = auth.Store()
    auth.login_claude(store, open_browser=claude_browser(fake_claude_auth),
                      read_code=lambda _prompt: fake_claude_auth.pasted, notify=lambda _text: None)
    fake_claude_auth.refresh_error = "invalid_grant"
    with pytest.raises(auth.NeedLogin):
        store.claude_access_token(force_refresh=True)
    assert not store.has_claude_login() and "access_token" not in store.claude()


def test_claude_sign_in_only_signs_anthropic_own_address_by_default(fake_claude_auth, isolated_home):
    from freehand.runtime import agent as agent_mod
    store = auth.Store()
    auth.login_claude(store, open_browser=claude_browser(fake_claude_auth),
                      read_code=lambda _prompt: fake_claude_auth.pasted, notify=lambda _text: None)
    cfg = {"provider": "anthropic", "auth": "auto"}
    assert agent_mod.claude_signs(cfg)
    assert not agent_mod.claude_signs({**cfg, "api_base": "http://127.0.0.1:4000"})
    assert not agent_mod.claude_signs({**cfg, "auth": "api_key"})
    assert agent_mod.claude_signs({**cfg, "auth": "claude", "api_base": "http://127.0.0.1:4000"})
    assert not agent_mod.claude_signs({"provider": "openai-responses", "auth": "auto"})
    assert not agent_mod.plan_signs({"provider": "anthropic", "auth": "auto"})


def test_cli_claude_login_status_logout(fake_claude_auth, isolated_home, monkeypatch, capsys):
    import webbrowser

    seen: dict = {}

    def opened(url):
        claude_browser(fake_claude_auth, seen=seen)(url)

    monkeypatch.setattr(webbrowser, "open", opened)
    monkeypatch.setattr("builtins.input", lambda _prompt: fake_claude_auth.pasted)
    from freehand import cli, session
    assert cli.main(["login", "claude"]) == 0
    out = capsys.readouterr().out
    assert "Signed in with Claude as claude@example.com" in out
    assert "New sessions use Anthropic" in out
    assert "claude-access-1" not in out and "claude-refresh-1" not in out
    assert session.load_settings()["provider"] == "anthropic"
    assert session.load_settings().get("auth", "auto") == "auto"
    assert cli.main(["status"]) == 0
    status_out = capsys.readouterr().out
    assert "Signed in with Claude as claude@example.com" in status_out
    assert "claude-access-1" not in status_out and "claude-refresh-1" not in status_out
    assert cli.main(["logout", "claude"]) == 0
    assert not auth.Store().has_claude_login()
    for f in isolated_home.rglob("*"):
        if f.is_file() and f.name != "auth.json":
            assert "claude-access-1" not in f.read_text(errors="replace"), f


def test_missing_claude_signin_points_at_both_anthropic_logins(isolated_home):
    from freehand import session
    message = session.credentials_problem({"provider": "anthropic", "auth": "auto"})
    assert message and "freehand login claude" in message and "freehand login anthropic" in message


def test_anthropic_model_listing_uses_oauth_client(monkeypatch, isolated_home):
    from types import SimpleNamespace

    from freehand import session
    from freehand.runtime import providers
    seen: dict = {}

    class Client:
        def __enter__(self):
            self.models = self
            return self

        def __exit__(self, *args):
            return False

        def list(self, **kwargs):
            return SimpleNamespace(data=[SimpleNamespace(id="claude-x", display_name="Claude X", max_input_tokens=100)])

    def make_client(token, base, **kwargs):
        seen.update(token=token, base=base, **kwargs)
        return Client()

    monkeypatch.setattr(providers, "anthropic_client", make_client)
    models = session.refresh_models("tok", "https://api.anthropic.com", providers.ANTHROPIC, oauth=True)
    assert seen == {"token": "tok", "base": "https://api.anthropic.com", "max_retries": 0, "timeout": 60,
                    "oauth": True}
    assert models[0]["slug"] == "claude-x"


def test_the_home_is_private_to_its_owner_even_if_an_older_version_left_it_open(tmp_path, monkeypatch):
    fresh = tmp_path / "fresh"
    monkeypatch.setenv("FREEHAND_HOME", str(fresh))
    assert auth.home() == fresh
    if os.name != "nt":  # no mode bits on Windows: the profile directory keeps it private
        assert stat.S_IMODE(fresh.stat().st_mode) == 0o700
    old = tmp_path / "old"
    old.mkdir(mode=0o755)
    old.chmod(0o755)
    monkeypatch.setenv("FREEHAND_HOME", str(old))
    auth.home()
    if os.name != "nt":  # no mode bits on Windows: the profile directory keeps it private
        assert stat.S_IMODE(old.stat().st_mode) == 0o700
