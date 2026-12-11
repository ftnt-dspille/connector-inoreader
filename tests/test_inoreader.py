"""Unit tests for the Inoreader connector.

Every HTTP call is faked -- these tests assert on the wire shape the connector
produces (paths, query params, pagination, auth, retry), not on Inoreader's
behaviour. The FortiSOAR-only platform modules are stubbed in conftest.py.

    pytest -q
"""

import json

import pytest
from connectors.core.connector import ConnectorError

from inoreader import operations as ops

CONFIG = {
    "server_url": "https://www.inoreader.com",
    "app_id": "app-id",
    "app_key": "app-key",
    "client_id": "client-id",
    "client_secret": "client-secret",
    "refresh_token": "refresh-token",
    "verify_ssl": True,
    # Pre-seeded so the tests do not have to fake a token refresh every time.
    "access_token": "cached-token",
    "access_token_expiry": 4102444800,  # year 2100
}


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=None, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else json.dumps(payload or {})
        self.headers = headers or {}
        self.content = self.text.encode()

    @property
    def ok(self):
        return 200 <= self.status_code < 300

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class Recorder:
    """Stands in for requests.request; replays a queue of responses."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return self.responses.pop(0)


@pytest.fixture
def recorder(monkeypatch):
    def _install(*responses):
        rec = Recorder(responses)
        monkeypatch.setattr(ops.requests, "request", rec)
        return rec

    return _install


def _config():
    return dict(CONFIG)


# ----------------------------------------------------------------- auth ----


def test_headers_carry_app_credentials_and_bearer_token(recorder):
    rec = recorder(FakeResponse(payload={"userId": "1005921515", "userName": "lab"}))
    ops.get_user_info(_config(), {})
    headers = rec.calls[0]["headers"]
    assert headers["AppId"] == "app-id"
    assert headers["AppKey"] == "app-key"
    assert headers["Authorization"] == "Bearer cached-token"


def test_expired_token_is_refreshed_before_the_call(monkeypatch, recorder):
    rec = recorder(FakeResponse(payload={"userId": "1"}))
    posted = {}

    def fake_post(url, data=None, **kwargs):
        posted["url"] = url
        posted["data"] = data
        return FakeResponse(payload={"access_token": "fresh", "expires_in": 3600})

    monkeypatch.setattr(ops.requests, "post", fake_post)
    config = _config()
    config["access_token_expiry"] = 0  # stale

    ops.get_user_info(config, {})

    assert posted["url"] == "https://www.inoreader.com/oauth2/token"
    assert posted["data"]["grant_type"] == "refresh_token"
    assert rec.calls[0]["headers"]["Authorization"] == "Bearer fresh"
    # The new token is cached back onto the config so the next call is free.
    assert config["access_token"] == "fresh"


def test_rotated_refresh_token_is_written_back(monkeypatch, recorder):
    recorder(FakeResponse(payload={"userId": "1"}))
    monkeypatch.setattr(
        ops.requests,
        "post",
        lambda url, data=None, **kw: FakeResponse(
            payload={"access_token": "fresh", "expires_in": 3600, "refresh_token": "rotated"}
        ),
    )
    config = _config()
    config["access_token_expiry"] = 0

    ops.get_user_info(config, {})

    assert config["refresh_token"] == "rotated"


def test_401_triggers_exactly_one_retry(monkeypatch, recorder):
    rec = recorder(FakeResponse(status_code=401, text="Unauthorized"), FakeResponse(payload={"userId": "1"}))
    monkeypatch.setattr(
        ops.requests,
        "post",
        lambda url, data=None, **kw: FakeResponse(payload={"access_token": "fresh", "expires_in": 3600}),
    )

    assert ops.get_user_info(_config(), {})["userId"] == "1"
    assert len(rec.calls) == 2


def test_token_refresh_failure_is_not_rewrapped(monkeypatch, recorder):
    """The token endpoint's own message must survive to the operator.

    The refresh happens inside make_request's try block, so a generic
    `except Exception` there turned "The client credentials are invalid" into
    "Request to Inoreader failed", which names nothing.
    """
    recorder(FakeResponse(payload={"userId": "1"}))
    monkeypatch.setattr(
        ops.requests,
        "post",
        lambda url, data=None, **kw: FakeResponse(status_code=400, text='{"error":"invalid_client"}'),
    )
    config = _config()
    config["access_token_expiry"] = 0

    with pytest.raises(ConnectorError) as excinfo:
        ops.get_user_info(config, {})

    assert "Token refresh failed" in str(excinfo.value)
    assert "invalid_client" in str(excinfo.value)
    assert "Request to Inoreader failed" not in str(excinfo.value)


def test_missing_oauth_config_is_a_clear_error(monkeypatch):
    config = _config()
    config.pop("access_token")
    config["refresh_token"] = ""
    with pytest.raises(ConnectorError, match="OAuth is not fully configured"):
        ops.get_user_info(config, {})


# ------------------------------------------------------------ requests ----


def test_stream_id_defaults_to_the_reading_list(recorder):
    rec = recorder(FakeResponse(payload={"items": []}))
    ops.get_stream_contents(_config(), {})
    assert "reading-list" in rec.calls[0]["url"]


def test_bare_feed_url_is_prefixed_and_url_encoded(recorder):
    rec = recorder(FakeResponse(payload={"items": []}))
    ops.get_stream_contents(_config(), {"stream_id": "https://example.com/releases.atom"})
    # The slashes inside the stream ID must be escaped or Inoreader reads the
    # path as extra segments and 404s.
    assert rec.calls[0]["url"].endswith("feed%2Fhttps%3A%2F%2Fexample.com%2Freleases.atom")


def test_system_stream_type_is_used_when_stream_id_is_blank(recorder):
    rec = recorder(FakeResponse(payload={"items": []}))
    ops.get_stream_contents(_config(), {"stream_type": "Starred"})
    assert "starred" in rec.calls[0]["url"]


def test_unread_only_sets_the_exclude_target(recorder):
    rec = recorder(FakeResponse(payload={"items": []}))
    ops.get_stream_contents(_config(), {"unread_only": True})
    assert rec.calls[0]["params"]["xt"] == ops.STATE_READ


def test_pagination_follows_continuation_and_honours_max_records(recorder):
    rec = recorder(
        FakeResponse(payload={"items": [{"id": str(i)} for i in range(100)], "continuation": "c1"}),
        FakeResponse(payload={"items": [{"id": str(i)} for i in range(100, 150)]}),
    )
    result = ops.get_stream_contents(_config(), {"max_records": 150})
    assert result["count"] == 150
    assert len(rec.calls) == 2
    assert rec.calls[0]["params"]["n"] == 100  # clamped to the server page cap
    assert rec.calls[1]["params"]["c"] == "c1"


def test_pagination_stops_at_max_records_mid_page(recorder):
    rec = recorder(FakeResponse(payload={"items": [{"id": str(i)} for i in range(20)], "continuation": "c1"}))
    result = ops.get_stream_contents(_config(), {"max_records": 20})
    assert result["count"] == 20
    assert len(rec.calls) == 1  # continuation present, but the budget is spent


def test_item_ids_page_size_uses_the_larger_cap(recorder):
    rec = recorder(FakeResponse(payload={"itemRefs": []}))
    ops.get_item_ids(_config(), {"max_records": 5000})
    assert rec.calls[0]["params"]["n"] == 1000


# ------------------------------------------------------------- writes ----


def test_add_subscription_prefixes_the_feed(recorder):
    rec = recorder(FakeResponse(payload={"numResults": 1, "streamId": "feed/x"}))
    ops.add_subscription(_config(), {"feed_url": "https://example.com/releases.atom"})
    assert rec.calls[0]["method"] == "POST"
    assert rec.calls[0]["params"]["quickadd"] == "feed/https://example.com/releases.atom"


def test_add_subscription_requires_a_url():
    with pytest.raises(ConnectorError, match="Feed URL is required"):
        ops.add_subscription(_config(), {})


def test_edit_tag_sends_every_id_in_one_request(recorder):
    rec = recorder(FakeResponse(text="OK"))
    result = ops.edit_tag(_config(), {"item_ids": "a,b,c", "add_tag": "Read"})
    assert rec.calls[0]["params"]["i"] == ["a", "b", "c"]
    assert rec.calls[0]["params"]["a"] == ops.STATE_READ
    assert result["status"] == "OK"


def test_edit_tag_accepts_a_custom_label(recorder):
    rec = recorder(FakeResponse(text="OK"))
    ops.edit_tag(_config(), {"item_ids": ["a"], "add_custom_tag": "Patch Intel"})
    assert rec.calls[0]["params"]["a"] == "user/-/label/Patch Intel"


def test_edit_tag_requires_a_tag():
    with pytest.raises(ConnectorError, match="tag to add"):
        ops.edit_tag(_config(), {"item_ids": ["a"]})


def test_mark_all_as_read_converts_the_cutoff_to_microseconds(recorder):
    rec = recorder(FakeResponse(text="OK"))
    ops.mark_all_as_read(_config(), {"older_than": "2026-01-01T00:00:00Z"})
    assert rec.calls[0]["params"]["ts"] == 1767225600 * 1000000


# ---------------------------------------------------------- ingestion ----

ARTICLE = {
    "id": "tag:google.com,2005:reader/item/00000000abcdef01",
    "title": "Notepad++ 8.9.2 released",
    "author": "don ho",
    "published": 1767225600,
    "canonical": [{"href": "https://example.com/release/8.9.2"}],
    "summary": {"content": "<p>Fixes CVE-2026-0001</p>"},
    "origin": {
        "streamId": "feed/https://example.com/releases.atom",
        "title": "Notepad++ Releases",
        "htmlUrl": "https://example.com",
    },
    "categories": ["user/-/state/com.google/reading-list", "user/-/label/Patch Intel"],
}


def test_fetch_articles_normalizes_the_nested_shape(recorder):
    recorder(FakeResponse(payload={"items": [ARTICLE]}))
    article = ops.fetch_articles(_config(), {})["articles"][0]
    assert article["source_id"] == ARTICLE["id"]
    assert article["url"] == "https://example.com/release/8.9.2"
    assert article["content"] == "<p>Fixes CVE-2026-0001</p>"
    assert article["feed_title"] == "Notepad++ Releases"
    assert article["labels"] == ["Patch Intel"]
    assert article["is_read"] is False
    assert article["published_iso"].startswith("2026-01-01")
    assert article["raw"] == ARTICLE


def test_fetch_articles_pulls_oldest_first_from_the_cursor(recorder):
    rec = recorder(FakeResponse(payload={"items": []}))
    ops.fetch_articles(_config(), {"last_pull_datetime": "2026-01-01T00:00:00Z", "unread_only": True})
    params = rec.calls[0]["params"]
    assert params["r"] == "o"
    assert params["ot"] == 1767225600
    assert params["xt"] == ops.STATE_READ


def test_fetch_articles_marks_read_when_asked(recorder):
    rec = recorder(FakeResponse(payload={"items": [ARTICLE]}), FakeResponse(text="OK"))
    ops.fetch_articles(_config(), {"mark_as_read": True})
    assert rec.calls[1]["url"].endswith("/edit-tag")
    assert rec.calls[1]["params"]["i"] == [ARTICLE["id"]]


def test_fetch_articles_does_not_mark_read_by_default(recorder):
    rec = recorder(FakeResponse(payload={"items": [ARTICLE]}))
    ops.fetch_articles(_config(), {})
    assert len(rec.calls) == 1


def test_millisecond_timestamps_are_tolerated():
    assert ops._to_epoch_seconds(1767225600000) == 1767225600


# -------------------------------------------------------------- health ----


def test_health_check_passes_on_a_user_identity(recorder):
    recorder(FakeResponse(payload={"userId": "1005921515", "userName": "lab"}))
    assert ops._check_health(_config()) is True


def test_health_check_fails_without_an_identity(recorder):
    recorder(FakeResponse(payload={}))
    with pytest.raises(ConnectorError, match="no user identity"):
        ops._check_health(_config())


def test_rate_limit_error_names_the_daily_quota(recorder):
    recorder(FakeResponse(status_code=429, text="Rate limit exceeded"))
    with pytest.raises(ConnectorError, match="DAILY per-zone quota"):
        ops.get_user_info(_config(), {})


# ------------------------------------------------- local credential handling ----


def test_rotated_token_is_persisted_only_when_it_actually_rotated(tmp_path, monkeypatch):
    """Regression: a differing file value is NOT evidence of a rotation.

    An env-var override once supplied a dummy token while the file still held the
    real one; "they differ" was read as "it rotated" and the real token was
    overwritten with the dummy. The comparison must be against the value the run
    STARTED with, not against whatever the file happens to say.
    """
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
    import env as env_helper

    env_file = tmp_path / ".env.inoreader"
    env_file.write_text("INOREADER_REFRESH_TOKEN=the-real-token\n")

    config = {"refresh_token": "dummy-from-env", "server_url": "https://www.inoreader.com"}
    wrote = env_helper.persist_refresh_token(config, started_with="dummy-from-env", path=env_file)

    assert wrote is False
    assert "the-real-token" in env_file.read_text()

    config["refresh_token"] = "genuinely-rotated"
    assert env_helper.persist_refresh_token(config, started_with="dummy-from-env", path=env_file) is True
    assert "genuinely-rotated" in env_file.read_text()


def test_mock_server_never_persists_a_token(tmp_path):
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
    import env as env_helper

    env_file = tmp_path / ".env.inoreader"
    env_file.write_text("INOREADER_REFRESH_TOKEN=the-real-token\n")
    config = {"refresh_token": "mock-token", "server_url": "http://127.0.0.1:8099"}

    assert env_helper.persist_refresh_token(config, started_with="started", path=env_file) is False
    assert "the-real-token" in env_file.read_text()


# --------------------------------------------- appliance config persistence ----


def test_refreshed_token_is_written_back_to_the_connector_configuration(monkeypatch, recorder):
    """The appliance-side half of token maintenance.

    Matches the shape every Fortinet OAuth connector uses: the WHOLE config dict
    (config_id included) plus the name and version, passed positionally.
    """
    recorder(FakeResponse(payload={"userId": "1"}))
    monkeypatch.setattr(
        ops.requests,
        "post",
        lambda url, data=None, **kw: FakeResponse(
            payload={"access_token": "fresh", "expires_in": 3600, "refresh_token": "rotated"}
        ),
    )
    calls = []
    monkeypatch.setattr(ops, "update_connnector_config", lambda *a, **kw: calls.append((a, kw)))

    config = _config()
    config["access_token_expiry"] = 0
    config["config_id"] = "cfg-uuid-1"

    ops.get_user_info(
        config, {}, connector_info={"connector_name": "inoreader", "connector_version": "9.9.9"}
    )

    assert len(calls) == 1
    args, _ = calls[0]
    assert args[0] == "inoreader"
    # The version comes from info.json via connector.py, NOT from constants.py --
    # a constant drifts from the manifest on the next bump and the update then
    # targets a version that does not exist.
    assert args[1] == "9.9.9"
    assert args[2]["refresh_token"] == "rotated"
    assert args[2]["access_token"] == "fresh"
    assert args[2]["config_id"] == "cfg-uuid-1"
    assert args[3] == "cfg-uuid-1"


def test_no_config_id_means_no_persistence_attempt(monkeypatch, recorder):
    # Off-box, or invoked without a stored configuration. Persisting would be
    # meaningless and update_connnector_config would raise on a null id.
    recorder(FakeResponse(payload={"userId": "1"}))
    monkeypatch.setattr(
        ops.requests,
        "post",
        lambda url, data=None, **kw: FakeResponse(payload={"access_token": "fresh", "expires_in": 3600}),
    )
    calls = []
    monkeypatch.setattr(ops, "update_connnector_config", lambda *a, **kw: calls.append(a))

    config = _config()
    config["access_token_expiry"] = 0
    config.pop("config_id", None)

    ops.get_user_info(config, {})
    assert calls == []


def test_a_failed_write_back_does_not_fail_the_operation(monkeypatch, recorder):
    # The token in hand still works. Losing the operation over a bookkeeping
    # failure would turn a warning into an outage.
    recorder(FakeResponse(payload={"userId": "1"}))
    monkeypatch.setattr(
        ops.requests,
        "post",
        lambda url, data=None, **kw: FakeResponse(payload={"access_token": "fresh", "expires_in": 3600}),
    )

    def boom(*a, **kw):
        raise RuntimeError("crudhub unreachable")

    monkeypatch.setattr(ops, "update_connnector_config", boom)

    config = _config()
    config["access_token_expiry"] = 0
    config["config_id"] = "cfg-uuid-1"

    assert ops.get_user_info(config, {})["userId"] == "1"


def test_connector_info_version_falls_back_to_the_constant(monkeypatch, recorder):
    # An operation invoked without connector_info (a direct call, an older
    # platform) still persists, using the packaged version.
    recorder(FakeResponse(payload={"userId": "1"}))
    monkeypatch.setattr(
        ops.requests,
        "post",
        lambda url, data=None, **kw: FakeResponse(payload={"access_token": "fresh", "expires_in": 3600}),
    )
    calls = []
    monkeypatch.setattr(ops, "update_connnector_config", lambda *a, **kw: calls.append(a))

    config = _config()
    config["access_token_expiry"] = 0
    config["config_id"] = "cfg-uuid-1"

    ops.get_user_info(config, {})
    assert calls[0][1] == ops.CONNECTOR_VERSION


def test_numeric_app_id_from_the_appliance_does_not_crash(recorder):
    """FortiSOAR stores a digits-only 'text' field as an int.

    An Inoreader App ID is all digits, so the appliance handed the connector
    `999984443` rather than "999984443" and the health check failed with
    "'int' object has no attribute 'strip'". Off-box this never happens -- the
    values come from JSON as strings -- so only a live install caught it.
    """
    rec = recorder(FakeResponse(payload={"userId": "1"}))
    config = _config()
    config["app_id"] = 999984443
    config["client_id"] = 999984443
    config["verify_ssl"] = True

    ops.get_user_info(config, {})

    assert rec.calls[0]["headers"]["AppId"] == "999984443"


# ------------------------------------------------- execute_api_request ----


def test_execute_api_request_get_sends_the_token_to_the_configured_server(recorder):
    rec = recorder(FakeResponse(payload={"userId": "1"}))
    out = ops.execute_api_request(
        _config(), {"endpoint": "/reader/api/0/user-info", "query_params": '{"x": "1"}'}
    )
    assert out == {"userId": "1"}
    call = rec.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://www.inoreader.com/reader/api/0/user-info"
    assert call["headers"]["Authorization"] == "Bearer cached-token"
    assert call["headers"]["AppId"] == "app-id"
    assert call["params"]["x"] == "1"


def test_execute_api_request_post_sends_a_form_encoded_body(recorder):
    rec = recorder(FakeResponse(text="OK"))
    out = ops.execute_api_request(
        _config(),
        {
            "endpoint": "reader/api/0/edit-tag",
            "method": "post",
            "request_body": {"i": "tag:1", "a": "user/-/state/com.google/starred"},
        },
    )
    assert out == {"status": "OK"}
    call = rec.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://www.inoreader.com/reader/api/0/edit-tag"
    assert call["data"] == {"i": "tag:1", "a": "user/-/state/com.google/starred"}
    assert call["headers"]["Authorization"] == "Bearer cached-token"


def test_execute_api_request_surfaces_an_auth_failure(recorder):
    recorder(FakeResponse(status_code=403, payload={"error": "nope"}))
    with pytest.raises(ConnectorError, match="403"):
        ops.execute_api_request(_config(), {"endpoint": "/reader/api/0/user-info"})


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://evil.example.com/x",
        "//evil.example.com/x",
        "ftp://x/y",
        "/reader/../etc",
        "/reader/%2e%2e/etc",
        "/reader/%252e%252e/etc",
        "/reader/..%5cetc",
        "/reader\\x",
    ],
)
def test_execute_api_request_refuses_anything_that_could_send_the_token_elsewhere(recorder, endpoint):
    rec = recorder()
    with pytest.raises(ConnectorError, match="path on the configured server"):
        ops.execute_api_request(_config(), {"endpoint": endpoint})
    assert rec.calls == []


def test_execute_api_request_validates_input(recorder):
    recorder()
    with pytest.raises(ConnectorError, match="Endpoint is required"):
        ops.execute_api_request(_config(), {})
    with pytest.raises(ConnectorError, match="Method must be"):
        ops.execute_api_request(_config(), {"endpoint": "/a", "method": "TRACE"})
    with pytest.raises(ConnectorError, match="valid JSON"):
        ops.execute_api_request(_config(), {"endpoint": "/a", "request_body": "{nope"})
    with pytest.raises(ConnectorError, match="JSON object"):
        ops.execute_api_request(_config(), {"endpoint": "/a", "query_params": "[1]"})


def test_execute_api_request_is_dispatched():
    assert ops.operations["execute_api_request"] is ops.execute_api_request


def test_execute_api_request_does_not_follow_redirects(recorder):
    rec = recorder(FakeResponse(status_code=302, payload={}))
    with pytest.raises(ConnectorError, match="redirect"):
        ops.execute_api_request(_config(), {"endpoint": "/reader/api/0/user-info"})
    assert rec.calls[0]["allow_redirects"] is False
