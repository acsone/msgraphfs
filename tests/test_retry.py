"""Tests of the retry policy, without credentials: the HTTP client is mocked."""

import datetime
import email.utils
import time
from datetime import timezone
from unittest.mock import AsyncMock, patch

import pytest
from fsspec.asyn import sync

from msgraphfs import MSGDriveFS, MSGraphBufferedFile, core, retry
from msgraphfs._httpx import httpx

URL = "https://graph.microsoft.com/v1.0/drives/test-drive-id/items/item-id"
UPLOAD_URL = "https://upload.example.com/session"


def _make_fs(client_id="test-client-id", tenant_id="test-tenant-id", **kwargs):
    fs = MSGDriveFS(
        drive_id="test-drive-id",
        client_id=client_id,
        tenant_id=tenant_id,
        client_secret="test-client-secret",
        skip_instance_cache=True,
        **kwargs,
    )
    fs.client.token = {"access_token": "test-token", "expires_at": 9999999999}
    return fs


@pytest.fixture(autouse=True)
def sleep():
    """Don't wait, but record the delays."""
    retry._THROTTLED_UNTIL.clear()
    with patch.object(retry, "_sleep", new_callable=AsyncMock) as mock:
        yield mock
    retry._THROTTLED_UNTIL.clear()


@pytest.fixture
def fs():
    fs = _make_fs()
    with patch.object(fs.client, "request"):
        yield fs


def _response(status_code, method="GET", url=URL, json=None, headers=None):
    request = httpx.Request(method, url)
    return httpx.Response(
        status_code, json=json or {}, headers=headers, request=request
    )


def _ok(method="GET"):
    return _response(200, method=method, json={"id": "item-id"})


def _delays(sleep):
    return [call.args[0] for call in sleep.call_args_list]


def _throttling_wait(expected):
    """Wait at the end of a throttling: the delay plus a random jitter."""
    jitter = max(retry.THROTTLING_JITTER_MIN, expected * retry.THROTTLING_JITTER)
    return pytest.approx(expected + jitter / 2, abs=jitter / 2 + 0.1)


# Throttling


@pytest.mark.parametrize("method", ["GET", "POST", "PATCH"])
@pytest.mark.parametrize("status_code", [429, 503])
def test_throttling_retried_after_retry_after(fs, sleep, method, status_code):
    fs.client.request.side_effect = [
        _response(status_code, method, headers={"Retry-After": "10"}),
        _ok(method),
    ]
    response = fs.call_msgraph(method, URL)
    assert response.status_code == 200
    assert fs.client.request.call_count == 2
    assert _delays(sleep) == [_throttling_wait(10)]


def test_throttling_without_retry_after_uses_backoff(fs, sleep):
    fs.client.request.side_effect = [_response(429), _response(429), _ok()]
    fs.msgraph_get(URL)
    assert fs.client.request.call_count == 3
    first, second = _delays(sleep)
    assert 0.5 <= first <= 1.0 + retry.THROTTLING_JITTER_MIN
    assert 1.0 <= second <= 2.0 + retry.THROTTLING_JITTER_MIN


def test_throttling_retry_after_too_long_raises_immediately(sleep):
    fs = _make_fs(max_retry_wait=30)
    with patch.object(fs.client, "request") as request:
        request.return_value = _response(429, headers={"Retry-After": "120"})
        with pytest.raises(httpx.HTTPStatusError):
            fs.msgraph_get(URL)
        assert request.call_count == 1
    sleep.assert_not_called()


def test_throttling_shared_by_the_application(fs, sleep):
    fs.client.request.side_effect = [
        _response(429, headers={"Retry-After": "5"}),
        _ok(),
    ]
    fs.msgraph_get(URL)
    sleep.reset_mock()

    # another filesystem of the same application waits for the end of the
    # throttling (time doesn't pass since sleep is mocked)
    other = _make_fs()
    with patch.object(other.client, "request", return_value=_ok()):
        other.msgraph_get(URL)
    assert _delays(sleep) == [_throttling_wait(5)]

    # filesystems of another application, or of the same application on
    # another tenant, don't wait
    for other_kwargs in (
        {"client_id": "other-client-id"},
        {"tenant_id": "other-tenant-id"},
    ):
        sleep.reset_mock()
        unrelated = _make_fs(**other_kwargs)
        with patch.object(unrelated.client, "request", return_value=_ok()):
            unrelated.msgraph_get(URL)
        sleep.assert_not_called()


def test_throttling_wait_capped_by_max_retry_wait(sleep):
    fs = _make_fs(max_retry_wait=10)
    retry._THROTTLED_UNTIL[fs._throttling_key] = time.monotonic() + 3600
    with patch.object(fs.client, "request", return_value=_ok()):
        fs.msgraph_get(URL)
    assert _delays(sleep) == [_throttling_wait(10)]


def test_throttling_extended_while_waiting(fs, sleep):
    policy = fs.retry_policy
    policy.register_throttling(5)

    async def extend_once(delay):
        if sleep.call_count == 1:
            policy.register_throttling(20)

    sleep.side_effect = extend_once
    with patch.object(fs.client, "request", return_value=_ok()):
        fs.msgraph_get(URL)
    # time doesn't pass since sleep is mocked
    assert _delays(sleep) == [_throttling_wait(5), _throttling_wait(20)]


def test_throttling_jitter(fs, sleep):
    retry_after = {"Retry-After": "5"}
    fs.client.request.side_effect = [
        _response(429, headers=retry_after),
        _response(429, headers=retry_after),
        _ok(),
    ]
    fs.msgraph_get(URL)
    first, second = _delays(sleep)
    assert first == _throttling_wait(5)
    assert second == _throttling_wait(5)
    assert first != second


def test_jitter_proportional_to_delay():
    policy = retry.RetryPolicy()
    for _ in range(100):
        assert 0 <= policy.throttling_jitter(1) <= retry.THROTTLING_JITTER_MIN
        assert 0 <= policy.throttling_jitter(60) <= 60 * retry.THROTTLING_JITTER
    assert max(policy.throttling_jitter(60) for _ in range(100)) > 1


def test_throttling_registry_keeps_latest_and_drops_expired():
    first = retry.RetryPolicy(throttling_key="a")
    first.register_throttling(10)
    until = retry._THROTTLED_UNTIL["a"]
    first.register_throttling(5)
    assert retry._THROTTLED_UNTIL["a"] == until
    retry._THROTTLED_UNTIL["expired"] = time.monotonic() - 1
    retry.RetryPolicy(throttling_key="b").register_throttling(1)
    assert "expired" not in retry._THROTTLED_UNTIL
    assert set(retry._THROTTLED_UNTIL) == {"a", "b"}


def test_retries_exhausted(sleep):
    fs = _make_fs(retries=3)
    with patch.object(fs.client, "request") as request:
        request.return_value = _response(503, headers={"Retry-After": "1"})
        with pytest.raises(httpx.HTTPStatusError):
            fs.msgraph_get(URL)
        assert request.call_count == 3


@pytest.mark.parametrize(
    "value, expected",
    [
        ("10", 10),
        ("0", 0),
        ("1.5", 1.5),
        ("-3", 0),
        (None, None),
        ("", None),
        ("invalid", None),
    ],
)
def test_parse_retry_after(value, expected):
    assert retry.parse_retry_after(value) == expected


def test_parse_retry_after_http_date():
    retry_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
        seconds=30
    )
    value = email.utils.format_datetime(retry_at, usegmt=True)
    assert retry.parse_retry_after(value) == pytest.approx(30, abs=2)


# Server errors and network errors


@pytest.mark.parametrize("status_code", [500, 502, 504])
def test_uncertain_status_retried_for_idempotent_method(fs, status_code):
    fs.client.request.side_effect = [_response(status_code), _ok()]
    fs.msgraph_get(URL)
    assert fs.client.request.call_count == 2


@pytest.mark.parametrize("status_code", [500, 502, 504])
def test_uncertain_status_not_retried_for_post(fs, status_code):
    fs.client.request.return_value = _response(status_code, "POST")
    with pytest.raises(httpx.HTTPStatusError):
        fs.msgraph_post(URL)
    assert fs.client.request.call_count == 1


@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadTimeout("timeout"),
        httpx.ReadError("read error"),
        httpx.RemoteProtocolError("disconnected"),
    ],
)
def test_uncertain_error_retried_for_idempotent_method(fs, error):
    fs.client.request.side_effect = [error, _ok()]
    fs.msgraph_get(URL)
    assert fs.client.request.call_count == 2


def test_uncertain_error_not_retried_for_post(fs):
    fs.client.request.side_effect = [httpx.ReadTimeout("timeout"), _ok("POST")]
    with pytest.raises(httpx.ReadTimeout):
        fs.msgraph_post(URL)
    assert fs.client.request.call_count == 1


def test_idempotent_override(fs):
    fs.client.request.side_effect = [httpx.ReadTimeout("timeout"), _ok("POST")]
    fs.msgraph_post(URL, idempotent=True)
    assert fs.client.request.call_count == 2

    fs.client.request.reset_mock()
    fs.client.request.side_effect = [httpx.ReadTimeout("timeout"), _ok("PUT")]
    with pytest.raises(httpx.ReadTimeout):
        fs.msgraph_put(URL, idempotent=False)
    assert fs.client.request.call_count == 1


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("connection refused"),
        httpx.ConnectTimeout("connect timeout"),
        httpx.PoolTimeout("pool timeout"),
    ],
)
def test_not_sent_error_retried_for_post(fs, error):
    fs.client.request.side_effect = [error, _ok("POST")]
    fs.msgraph_post(URL)
    assert fs.client.request.call_count == 2


def test_client_error_not_retried(fs):
    fs.client.request.return_value = _response(400)
    with pytest.raises(httpx.HTTPStatusError):
        fs.msgraph_get(URL)
    assert fs.client.request.call_count == 1


def test_not_found_raises_file_not_found(fs):
    fs.client.request.return_value = _response(404)
    with pytest.raises(FileNotFoundError):
        fs.msgraph_get(URL)


def test_delete_already_done_by_previous_attempt(fs):
    fs.client.request.side_effect = [
        httpx.ReadTimeout("timeout"),
        _response(404, "DELETE"),
    ]
    response = fs.msgraph_delete(URL)
    assert response.status_code == 404
    assert fs.client.request.call_count == 2


def test_delete_not_found_without_previous_attempt(fs):
    fs.client.request.return_value = _response(404, "DELETE")
    with pytest.raises(FileNotFoundError):
        fs.msgraph_delete(URL)


# Upload sessions


@pytest.fixture
def upload_file(fs):
    f = MSGraphBufferedFile(fs, "/file.bin", mode="wb", item_id="item-id")
    f._upload_session_url = UPLOAD_URL
    f._chunk_start_pos = 320 * 1024
    yield f
    # don't flush the file on garbage collection, the client is no longer mocked
    f.closed = True


FRAGMENT = b"x" * 320 * 1024
FRAGMENT_END = 2 * 320 * 1024 - 1
EXPIRATION = {"expirationDateTime": "2030-01-01T00:00:00Z"}


def _session_status(next_expected):
    return _response(
        200,
        url=UPLOAD_URL,
        json={"nextExpectedRanges": next_expected, **EXPIRATION},
    )


def _upload_fragment(f):
    return sync(f.fs.loop, f._upload_fragment, FRAGMENT)


def test_upload_fragment_received_despite_timeout(fs, upload_file):
    fs.client.request.side_effect = [
        httpx.ReadTimeout("timeout"),
        _session_status([f"{FRAGMENT_END + 1}-"]),
    ]
    response = _upload_fragment(upload_file)
    assert response.json()["expirationDateTime"]
    methods = [call.args[0] for call in fs.client.request.call_args_list]
    assert methods == ["PUT", "GET"]


def test_upload_fragment_not_received_is_sent_again(fs, upload_file):
    fs.client.request.side_effect = [
        _response(504, "PUT", url=UPLOAD_URL),
        _session_status([f"{320 * 1024}-"]),
        _response(202, "PUT", url=UPLOAD_URL, json=EXPIRATION),
    ]
    response = _upload_fragment(upload_file)
    assert response.status_code == 202
    methods = [call.args[0] for call in fs.client.request.call_args_list]
    assert methods == ["PUT", "GET", "PUT"]
    headers = fs.client.request.call_args.kwargs["headers"]
    assert headers["Content-Range"] == f"bytes {320 * 1024}-{FRAGMENT_END}/*"


def test_upload_fragment_partially_received(fs, upload_file):
    fs.client.request.side_effect = [
        httpx.ReadTimeout("timeout"),
        _session_status([f"{320 * 1024 + 10}-"]),
    ]
    with pytest.raises(RuntimeError, match="partially received"):
        _upload_fragment(upload_file)


def test_upload_fragment_throttled(fs, upload_file, sleep):
    fs.client.request.side_effect = [
        _response(429, "PUT", url=UPLOAD_URL, headers={"Retry-After": "2"}),
        _response(202, "PUT", url=UPLOAD_URL, json=EXPIRATION),
    ]
    _upload_fragment(upload_file)
    methods = [call.args[0] for call in fs.client.request.call_args_list]
    assert methods == ["PUT", "PUT"]
    assert _delays(sleep) == [_throttling_wait(2)]


# User-Agent


def test_default_user_agent():
    fs = _make_fs()
    assert fs.client.headers["User-Agent"] == core.DEFAULT_USER_AGENT
    assert core.DEFAULT_USER_AGENT.startswith("ISV|ACSONE|msgraphfs/")


def test_custom_user_agent():
    fs = _make_fs(user_agent="NONISV|Contoso|MyApp/1.0")
    assert fs.client.headers["User-Agent"] == "NONISV|Contoso|MyApp/1.0"


def test_user_agent_from_oauth2_client_params():
    fs = MSGDriveFS(
        drive_id="test-drive-id",
        oauth2_client_params={
            "client_id": "test-client-id",
            "client_secret": "test-client-secret",
            "token_endpoint": "https://login.microsoftonline.com/t/oauth2/v2.0/token",
            "headers": {"user-agent": "NONISV|Contoso|MyApp/2.0"},
        },
        skip_instance_cache=True,
    )
    assert fs.client.headers["User-Agent"] == "NONISV|Contoso|MyApp/2.0"


# Non-idempotent methods declared idempotent


def _patch_fs(fs, **mocks):
    return patch.multiple(
        fs, **{name: AsyncMock(return_value=value) for name, value in mocks.items()}
    )


def test_mv_retried_on_timeout(fs):
    fs.client.request.side_effect = [httpx.ReadTimeout("timeout"), _ok("PATCH")]
    with _patch_fs(
        fs,
        _get_item_id=None,
        _get_item_reference={"driveId": "test-drive-id", "id": "parent-id"},
    ):
        fs._get_item_id.side_effect = ["item-id", None]
        fs.mv("/a.txt", "/dir/b.txt")
    assert [c.args[0] for c in fs.client.request.call_args_list] == ["PATCH"] * 2


def test_preview_retried_on_timeout(fs):
    fs.client.request.side_effect = [
        httpx.ReadTimeout("timeout"),
        _response(200, "POST", json={"getUrl": "https://preview"}),
    ]
    with _patch_fs(fs, _isfile=True):
        assert fs.preview("/a.txt", item_id="item-id") == "https://preview"
    assert fs.client.request.call_count == 2


def test_set_properties_retried_on_timeout(fs):
    fs.client.request.side_effect = [httpx.ReadTimeout("timeout"), _ok("PATCH")]
    ids = {"listItemId": "1", "siteId": "site", "listId": "list"}
    with _patch_fs(fs, _get_sharepoint_ids=ids):
        fs.set_properties("/a.txt", {"Title": "A"}, item_id="item-id")
    assert fs.client.request.call_count == 2


def test_create_upload_session_retried_on_timeout(fs, upload_file):
    fs.client.request.side_effect = [
        httpx.ReadTimeout("timeout"),
        _response(
            200,
            "POST",
            json={
                "uploadUrl": UPLOAD_URL,
                "expirationDateTime": "2030-01-01T00:00:00Z",
            },
        ),
    ]
    url, _expiration = sync(fs.loop, upload_file._create_upload_session)
    assert url == UPLOAD_URL
    assert fs.client.request.call_count == 2


def test_copy_not_retried_on_timeout(fs):
    fs.client.request.side_effect = [httpx.ReadTimeout("timeout"), _ok("POST")]
    with _patch_fs(fs, _get_item_id="item-id", _get_item_reference={"id": "p"}):
        with pytest.raises(httpx.ReadTimeout):
            sync(fs.loop, fs._cp_file, "/a.txt", "/b.txt")
    assert fs.client.request.call_count == 1


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2030-01-01T00:00:00Z", datetime.datetime(2030, 1, 1, tzinfo=timezone.utc)),
        (
            "2030-01-01T00:00:00.123Z",
            datetime.datetime(2030, 1, 1, 0, 0, 0, 123000, tzinfo=timezone.utc),
        ),
        (
            "2030-01-01T00:00:00.1234567Z",
            datetime.datetime(2030, 1, 1, 0, 0, 0, 123456, tzinfo=timezone.utc),
        ),
        (
            "2030-01-01T00:00:00.5+00:00",
            datetime.datetime(2030, 1, 1, 0, 0, 0, 500000, tzinfo=timezone.utc),
        ),
    ],
)
def test_parse_graph_datetime(value, expected):
    assert core.parse_graph_datetime(value) == expected
