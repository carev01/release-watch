import json

import httpx
import pytest
import respx

from release_watch.config import Settings
from release_watch.watch.login import AVEPOINT, LoginResult, SessionFetcher, browser_login

BL = "http://browserless.browserless.svc.cluster.local:3000/function"
PASSWORD = 'p"\\${x}'  # quotes, a backslash and a template marker: must reach the form unchanged
PAGE = "<html><body><main><h2>October 2026</h2><p>New things.</p></main></body></html>"
AVE = "https://learn.avepoint.com/m365/whats-new.html"
COOKIES = [{"name": "s", "value": "v", "domain": "learn.avepoint.com"}]


def settings(**kw):
    values = dict(database_url="postgresql+psycopg://x@y/z", docextractor_api_key="k", browserless_token="tok",
                  avepoint_user="u@x", avepoint_password=PASSWORD)
    return Settings(**(values | kw))


def reply(**data):
    return httpx.Response(200, json={"data": data})


async def login(s=None):
    async with httpx.AsyncClient() as client:
        return await browser_login(client, s or settings(), AVEPOINT)


@respx.mock
async def test_login_without_credentials_makes_no_request():
    route = respx.post(BL).mock(return_value=reply(ok=True, step="done", cookies=COOKIES))
    assert await login(settings(avepoint_user="")) == LoginResult(False, "no_credentials", [])
    assert not route.called


@respx.mock
async def test_login_sends_credentials_only_in_context():
    route = respx.post(BL).mock(return_value=reply(ok=True, step="done", cookies=COOKIES))
    await login()
    req = route.calls[0].request
    body = json.loads(req.content)
    assert body["context"]["user"] == "u@x" and body["context"]["pw"] == PASSWORD
    assert PASSWORD not in body["code"] and "u@x" not in body["code"]
    assert req.headers["Authorization"] == "Bearer tok" and "tok" not in str(req.url)


@respx.mock
async def test_login_success_returns_cookies():
    respx.post(BL).mock(return_value=reply(ok=True, step="done", cookies=COOKIES))
    result = await login()
    assert result.ok and result.cookies == COOKIES and result.reason == ""
    assert "v" not in repr(result).replace("cookies", "")


@respx.mock
async def test_login_stopped_step_is_the_reason():
    respx.post(BL).mock(return_value=reply(ok=False, step="password field"))
    assert await login() == LoginResult(False, "stopped at password field", [])


@respx.mock
async def test_login_error_reply_is_never_echoed():
    route = respx.post(BL).mock(return_value=httpx.Response(500, text=f"boom {PASSWORD}"))
    result = await login()
    assert result == LoginResult(False, "browserless_http_500", []) and PASSWORD not in repr(result)
    route.mock(return_value=httpx.Response(429, text="busy"))
    assert (await login()).reason == "browserless_http_429"
    assert route.call_count == 2  # one request per login, no retry


@respx.mock
async def test_login_transport_error_is_a_reason():
    respx.post(BL).mock(side_effect=httpx.ConnectError("refused"))
    assert (await login()).reason == "browserless_ConnectError"


@respx.mock
async def test_session_fetcher_reads_page_with_cookies():
    route = respx.post(BL).mock(return_value=reply(html=PAGE, finalUrl=AVE, status=200, contentType="text/html"))
    async with httpx.AsyncClient() as client:
        result = await SessionFetcher(client, settings(), COOKIES, hosts=("learn.avepoint.com",), pause=0).fetch(AVE)
    assert json.loads(route.calls[0].request.content)["context"]["cookies"] == COOKIES
    assert (result.outcome, result.text, result.status) == ("ok", PAGE, 200)


@respx.mock
async def test_session_fetcher_signed_out_page_is_blocked():
    respx.post(BL).mock(return_value=reply(html="<html>Sign in</html>" + "x" * 2000, status=200,
                                           finalUrl="https://learn.avepoint.com/login?returnUrl=%2Fm365"))
    async with httpx.AsyncClient() as client:
        result = await SessionFetcher(client, settings(), COOKIES, hosts=("learn.avepoint.com",), pause=0).fetch(AVE)
    assert result.outcome == "blocked"


@respx.mock
async def test_session_fetcher_browserless_error_is_an_error_result():
    respx.post(BL).mock(return_value=httpx.Response(503, text="queue full"))
    async with httpx.AsyncClient() as client:
        result = await SessionFetcher(client, settings(), COOKIES, hosts=("learn.avepoint.com",), pause=0).fetch(AVE)
    assert (result.outcome, result.reason) == ("error", "browserless_http_503")


@respx.mock
async def test_session_fetcher_page_that_leaves_the_vendor_sites_is_blocked():
    # Document360's sign-in, or docs.securiti.ai bouncing into the app: not the page asked for.
    respx.post(BL).mock(return_value=reply(html=PAGE + "x" * 2000, status=200,
                                           finalUrl="https://identity.us.document360.io/connect/authorize?x=1"))
    async with httpx.AsyncClient() as client:
        result = await SessionFetcher(client, settings(), COOKIES, hosts=("learn.avepoint.com",), pause=0).fetch(AVE)
    assert (result.outcome, result.reason) == ("blocked", "left_site")


def test_login_timeout_leaves_room_for_the_slowest_login_but_stays_under_browserless_limit():
    from release_watch.watch.login import LOGIN_TIMEOUT
    assert 240 <= LOGIN_TIMEOUT < 300  # Browserless TIMEOUT=300000 ms


def test_securiti_help_pane_retries_with_a_fresh_button():
    """The app re-renders its toolbar while loading: a click on an old button handle is lost (2026-11-23), so each
    of the three attempts looks the button up again."""
    from release_watch.watch.login import SECURITI_LOGIN
    loop = SECURITI_LOGIN.split("for (let attempt = 0; attempt < 3", 1)
    assert len(loop) == 2
    assert "page.$('button.c-contextual-help-link')" in loop[1].split("if (!openNew)", 1)[0]


FAKE_PAGE = r"""
// A page where every element is found but typing throws, as a detached node does mid-render.
const el = { click: async () => {}, type: async () => { throw new TypeError('detached'); } };
const page = {
  setUserAgent: async () => {}, setViewport: async () => {}, goto: async () => {}, url: () => 'https://x/#/login',
  browser: () => ({ userAgent: async () => 'HeadlessChrome' }), $: async () => el,
  type: async () => { throw new TypeError('detached'); }, keyboard: { press: async () => {} },
  evaluateHandle: async () => ({ asElement: () => el }), frames: () => [],
};
globalThis.setTimeout = (f) => f();  // no real waiting
const mod = await import(process.argv[2]);
console.log(JSON.stringify(await mod.default({ page, context: { user: 'u', pw: 'p' } })));
"""


@pytest.mark.parametrize("site", ["AVEPOINT", "SECURITI"])
def test_a_script_error_names_the_step_instead_of_failing_the_call(site, tmp_path):
    """Browserless answers a thrown error with HTTP 400 and no step (Securiti, 2026-12-14): the script catches it."""
    import shutil
    import subprocess

    from release_watch.watch import login as login_mod
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    script, runner = tmp_path / "login.mjs", tmp_path / "run.mjs"
    script.write_text(getattr(login_mod, f"{site}_LOGIN"))
    runner.write_text(FAKE_PAGE)
    out = subprocess.run([node, str(runner), str(script)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr[-500:]
    data = json.loads(out.stdout)["data"]
    assert data["ok"] is False and data["step"].startswith("error at ") and data["step"].endswith("(TypeError)")
    assert "detached" not in data["step"]  # the error's name only, never its message


COVERED_PAGE = r"""
// Securiti 2026-12-14: a <div> covers the "Select Domain" label and the options; the combobox itself takes clicks.
const covered = () => { throw new Error('Node is covered by <div> at the click point'); };
const label = { click: async () => covered(), evaluate: async (f) => { label.domClicked = true; } };
const combo = { click: async () => { combo.clicked = true; } };
const field = { click: async () => {}, type: async () => {} };
const page = {
  setUserAgent: async () => {}, setViewport: async () => {}, goto: async () => {}, url: () => 'https://x/#/login',
  browser: () => ({ userAgent: async () => 'HeadlessChrome' }), type: async () => {},
  $: async (sel) => sel === '[role=combobox]' ? combo : field, keyboard: { press: async () => {} },
  evaluateHandle: async () => ({ asElement: () => label }), frames: () => [],
};
globalThis.setTimeout = (f) => f();
const mod = await import(process.argv[2]);
const res = await mod.default({ page, context: { user: 'u', pw: 'p' } });
console.log(JSON.stringify({ step: res.data.step, combo: !!combo.clicked, option: !!label.domClicked }));
"""


def test_securiti_gets_past_a_covered_domain_drop_down(tmp_path):
    import shutil
    import subprocess

    from release_watch.watch.login import SECURITI_LOGIN
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    (tmp_path / "login.mjs").write_text(SECURITI_LOGIN)
    (tmp_path / "run.mjs").write_text(COVERED_PAGE)
    out = subprocess.run([node, str(tmp_path / "run.mjs"), str(tmp_path / "login.mjs")], capture_output=True,
                         text=True, timeout=30)
    assert out.returncode == 0, out.stderr[-500:]
    # the fake never leaves #/login, so a script that got through the domain and password steps stops at "signed in"
    assert json.loads(out.stdout) == {"step": "signed in", "combo": True, "option": True}
