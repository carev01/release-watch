import asyncio

import httpx
import respx

from release_watch.config import CHROME_USER_AGENT, Settings
from release_watch.fetch import DEFAULT_HOST_POLICIES, Fetcher, HostPolicy, classify_response, policy_for


def settings():
    return Settings(database_url="postgresql+psycopg://x@y/z", docextractor_api_key="k")


def fast_policies():
    fast = {host: HostPolicy(**{**p.__dict__, "min_delay_ms": 0}) for host, p in DEFAULT_HOST_POLICIES.items()}
    for host in ("example.com", "a.com", "slow.com", "down.com"):
        fast[host] = HostPolicy(min_delay_ms=0)
    return fast


def test_cohesity_soft_404():
    policy = policy_for("docs.cohesity.com", DEFAULT_HOST_POLICIES)
    body = "<html><script>window.x='ERROR_FALLBACK;404'</script>" + "x" * 5000 + "</html>"
    assert classify_response(200, "https://docs.cohesity.com/x", "https://docs.cohesity.com/x", body,
                             policy) == ("gone", "soft_404")


def test_login_redirect():
    assert classify_response(200, "https://learn.avepoint.com/x", "https://login.avepoint.com/?r=x",
                             "<html>" + "x" * 5000 + "</html>", HostPolicy()) == ("blocked", "login_redirect")


def test_short_redirecting_page():
    body = "<html><body>Redirecting…</body></html>".ljust(400)
    assert classify_response(200, "https://learn.avepoint.com/x", "https://learn.avepoint.com/x", body,
                             HostPolicy()) == ("blocked", "session_redirect")


def test_status_outcomes():
    long = "x" * 5000
    assert classify_response(404, "https://a.com/x", "https://a.com/x", "", HostPolicy())[0] == "gone"
    assert classify_response(403, "https://a.com/x", "https://a.com/x", "", HostPolicy()) == ("blocked", "forbidden")
    assert classify_response(200, "https://a.com/x", "https://a.com/x", long, HostPolicy()) == ("ok", "")
    assert classify_response(500, "https://a.com/x", "https://a.com/x", long, HostPolicy())[0] == "error"


def test_login_in_original_url_not_flagged():
    assert classify_response(200, "https://a.com/auth/notes", "https://a.com/auth/notes", "x" * 5000,
                             HostPolicy()) == ("ok", "")


@respx.mock
async def test_n_able_status_feed_is_read_as_curl():
    """WordPress.com challenges a client that claims to be Chrome and doesn't run its script; curl gets the feed."""
    url = "https://status.n-able.com/category/cove-data-protection/cove-data-protection-release-notes/feed/"
    feed = respx.get(url).mock(return_value=httpx.Response(200, text="x" * 5000))
    async with Fetcher(settings(), policies=fast_policies()) as f:
        await f.fetch(url)
    assert feed.calls[0].request.headers["User-Agent"] == "curl/8.5.0"


@respx.mock
async def test_ibm_uses_curl_ua():
    ibm = respx.get("https://www.ibm.com/docs/x").mock(return_value=httpx.Response(200, text="x" * 5000))
    other = respx.get("https://example.com/").mock(return_value=httpx.Response(200, text="x" * 5000))
    async with Fetcher(settings(), policies=fast_policies()) as f:
        await f.fetch("https://www.ibm.com/docs/x")
        await f.fetch("https://example.com/")
    assert ibm.calls[0].request.headers["User-Agent"] == "curl/8.5.0"
    assert other.calls[0].request.headers["User-Agent"] == CHROME_USER_AGENT


@respx.mock
async def test_429_retry_after_honoured(monkeypatch):
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr("release_watch.fetch.asyncio.sleep", fake_sleep)
    route = respx.get("https://a.com/rn").mock(side_effect=[
        httpx.Response(429, headers={"Retry-After": "1"}), httpx.Response(200, text="x" * 5000)])
    async with Fetcher(settings(), policies=fast_policies()) as f:
        result = await f.fetch("https://a.com/rn")
    assert result.outcome == "ok"
    assert route.call_count == 2
    assert max(sleeps) >= 1


async def test_per_host_concurrency():
    in_flight = 0
    peak = 0

    async def handler(request):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.05)
        in_flight -= 1
        return httpx.Response(200, text="x" * 5000)

    transport = httpx.MockTransport(handler)
    async with Fetcher(settings(), policies=fast_policies(), transport=transport) as f:
        results = await asyncio.gather(*(f.fetch(f"https://slow.com/{i}") for i in range(6)))
    assert all(r.outcome == "ok" for r in results)
    assert peak == 2


@respx.mock
async def test_transport_error_is_error_outcome(monkeypatch):
    async def fake_sleep(s):
        return None

    monkeypatch.setattr("release_watch.fetch.asyncio.sleep", fake_sleep)
    respx.get("https://down.com/").mock(side_effect=httpx.ConnectError("nope"))
    async with Fetcher(settings(), policies=fast_policies()) as f:
        result = await f.fetch("https://down.com/")
    assert (result.outcome, result.reason) == ("error", "ConnectError")


async def test_min_delay_between_requests_to_same_host():
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text="x" * 5000))
    policies = {"paced.com": HostPolicy(min_delay_ms=200)}
    async with Fetcher(settings(), policies=policies, transport=transport) as f:
        start = asyncio.get_running_loop().time()
        await asyncio.gather(f.fetch("https://paced.com/1"), f.fetch("https://paced.com/2"),
                             f.fetch("https://paced.com/3"))
        elapsed = asyncio.get_running_loop().time() - start
    assert elapsed >= 0.4


@respx.mock
async def test_browser_headers_sent_with_default_ua():
    route = respx.get("https://example.com/").mock(return_value=httpx.Response(200, text="x" * 5000))
    ibm = respx.get("https://www.ibm.com/docs/x").mock(return_value=httpx.Response(200, text="x" * 5000))
    async with Fetcher(settings(), policies=fast_policies()) as f:
        await f.fetch("https://example.com/")
        await f.fetch("https://www.ibm.com/docs/x")
    headers = route.calls[0].request.headers
    assert headers["Sec-Fetch-Mode"] == "navigate"
    assert headers["Accept-Language"].startswith("en")
    assert "Sec-Fetch-Mode" not in ibm.calls[0].request.headers


@respx.mock
async def test_cookies_kept_across_redirects():
    respx.get("https://docs.cw.com/page").mock(side_effect=lambda req: (
        httpx.Response(200, text="x" * 5000) if "guest=1" in req.headers.get("cookie", "")
        else httpx.Response(302, headers={"location": "https://docs.cw.com/auth?u=guest"})))
    respx.get("https://docs.cw.com/auth").mock(return_value=httpx.Response(
        302, headers={"location": "https://docs.cw.com/page", "set-cookie": "guest=1; Path=/"}))
    async with Fetcher(settings(), policies={}, default_policy=HostPolicy(min_delay_ms=0)) as f:
        r = await f.fetch("https://docs.cw.com/page")
    assert r.status == 200 and r.outcome == "ok"


@respx.mock
async def test_retry_after_capped(monkeypatch):
    slept = []

    async def fake_sleep(s):
        slept.append(s)

    monkeypatch.setattr("release_watch.fetch.asyncio.sleep", fake_sleep)
    respx.get("https://a.com/x").mock(side_effect=[httpx.Response(429, headers={"Retry-After": "99999"}),
                                                    httpx.Response(200, text="x" * 5000)])
    async with Fetcher(settings(), policies=fast_policies()) as f:
        r = await f.fetch("https://a.com/x")
    assert r.status == 200
    assert max(slept) <= 120


@respx.mock
async def test_body_too_large(monkeypatch):
    monkeypatch.setattr("release_watch.fetch.MAX_BODY_BYTES", 1000)
    respx.get("https://a.com/big").mock(return_value=httpx.Response(200, text="x" * 5000))
    async with Fetcher(settings(), policies=fast_policies()) as f:
        r = await f.fetch("https://a.com/big")
    assert (r.outcome, r.reason) == ("error", "too_large")


def test_dell_is_fetched_one_at_a_time_and_slowly():
    p = policy_for("www.dell.com", DEFAULT_HOST_POLICIES)
    assert (p.max_concurrency, p.min_delay_ms) == (1, 3000)


BL = "http://bl:3000"
PAGE = "<html><body><main><h2>October 28, 2026</h2><p>Release text.</p></main></body></html>"


def bl_settings(token="tok-secret"):
    return Settings(database_url="postgresql+psycopg://x@y/z", docextractor_api_key="k",
                    browserless_url=BL, browserless_token=token)


BROWSER = {"docs.example.com": HostPolicy(browser=True, warmup_url="https://docs.example.com/en", min_delay_ms=0)}


@respx.mock
async def test_browser_host_is_read_through_browserless():
    import json
    route = respx.post(f"{BL}/function").mock(return_value=httpx.Response(200, json={"data": {
        "html": PAGE, "finalUrl": "https://docs.example.com/rn", "status": 200, "contentType": "text/html"}}))
    async with Fetcher(bl_settings(), BROWSER) as f:
        r = await f.fetch("https://docs.example.com/rn")
    assert (r.outcome, r.status, r.text, r.final_url) == ("ok", 200, PAGE, "https://docs.example.com/rn")
    req = route.calls[0].request
    assert req.headers["Authorization"] == "Bearer tok-secret" and "tok-secret" not in str(req.url)
    ctx = json.loads(req.content)["context"]
    assert ctx["url"] == "https://docs.example.com/rn" and ctx["warmupUrl"] == "https://docs.example.com/en"
    # No fixed user agent: the browser reports its own Chrome version, so the UA matches its client hints.
    assert ctx["userAgent"] == ""
    assert "replace('HeadlessChrome', 'Chrome')" in json.loads(req.content)["code"]


def test_login_scripts_use_the_browsers_own_user_agent():
    from release_watch.watch.login import SITES
    for site in SITES:
        assert "context.ua || (await page.browser().userAgent()).replace('HeadlessChrome', 'Chrome')" in site.script


@respx.mock
async def test_browser_host_without_token_uses_plain_http():
    respx.get("https://docs.example.com/rn").mock(return_value=httpx.Response(200, text=PAGE + "x" * 2000))
    async with Fetcher(bl_settings(token=""), BROWSER) as f:
        assert (await f.fetch("https://docs.example.com/rn")).outcome == "ok"


@respx.mock
async def test_browser_page_status_is_classified():
    respx.post(f"{BL}/function").mock(return_value=httpx.Response(200, json={
        "html": "<html>Access Denied</html>", "finalUrl": "https://docs.example.com/rn", "status": 403, "contentType": "text/html"}))
    async with Fetcher(bl_settings(), BROWSER) as f:
        r = await f.fetch("https://docs.example.com/rn")
    assert (r.outcome, r.reason) == ("blocked", "forbidden")


@respx.mock
async def test_browserless_failure_is_an_error_without_the_token():
    respx.post(f"{BL}/function").mock(return_value=httpx.Response(500, text="boom"))
    async with Fetcher(bl_settings(), BROWSER) as f:
        f._browser_retry_delay = 0
        r = await f.fetch("https://docs.example.com/rn")
    assert (r.outcome, r.reason) == ("error", "browserless_http_500") and "tok-secret" not in repr(r)


def test_red_hat_and_dell_pages_use_the_browser():
    assert policy_for("docs.redhat.com", DEFAULT_HOST_POLICIES).browser
    assert policy_for("www.dell.com", DEFAULT_HOST_POLICIES).browser
    assert not policy_for("dl.dell.com", DEFAULT_HOST_POLICIES).browser  # PDFs download over plain HTTP
