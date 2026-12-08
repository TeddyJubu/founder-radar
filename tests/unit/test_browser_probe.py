from types import SimpleNamespace

import pytest

from radar.fetch.browser_probe import MAX_REQUESTS, RequestPolicy, classify


def client(allowed=True):
    return SimpleNamespace(
        robots=SimpleNamespace(allowed=lambda *a: allowed, crawl_delay=lambda *a: 1),
        limiter=SimpleNamespace(set_delay=lambda *a: None, acquire=lambda *a: None),
    )


@pytest.mark.parametrize("title", ["Just a moment...", "Bot Verification"])
def test_a_200_challenge_is_not_article_evidence(title):
    result = classify(200, f"<title>{title}</title><main>Wait</main>")
    assert result["state"] == "challenge"


def test_cloudflare_server_does_not_imply_a_challenge():
    result = classify(200, "<title>Portfolio - Mercia</title><main>Companies</main>", {"server": "cloudflare"})
    assert result["state"] == "content_review_required"
    assert classify(403, "<title>ERROR: The request could not be satisfied</title>")["state"] == "http_error"
    assert classify(200, '<meta name="robots" content="noindex"><main>Body</main>')["state"] == "noindex"


def test_probe_does_not_override_robots():
    policy = RequestPolicy("https://bdaily.co.uk/articles/example", client(False), resolve=False)
    assert not policy.allow("https://bdaily.co.uk/articles/example")
    assert policy.blocked["robots_denied"] == 1


@pytest.mark.parametrize("url,method,resource", [
    ("http://127.0.0.1/", "GET", "document"),
    ("https://example.org/", "GET", "script"),
    ("https://bdaily.co.uk/", "POST", "fetch"),
    ("file:///etc/passwd", "GET", "document"),
    ("https://bdaily.co.uk/x.png", "GET", "image"),
])
def test_probe_rejects_private_redirects_other_hosts_and_writes(url, method, resource):
    policy = RequestPolicy("https://bdaily.co.uk/", client(), resolve=False)
    assert not policy.allow(url, method, resource)


def test_probe_is_bounded_and_accepts_public_same_host_gets():
    policy = RequestPolicy("https://bdaily.co.uk/", client(), resolve=False)
    for _ in range(MAX_REQUESTS):
        assert policy.allow("https://bdaily.co.uk/article")
    assert not policy.allow("https://bdaily.co.uk/article")
    assert policy.blocked["request_budget"] == 1


def test_probe_has_an_explicit_source_allowlist():
    with pytest.raises(ValueError):
        RequestPolicy("https://example.org/", client(), resolve=False)
