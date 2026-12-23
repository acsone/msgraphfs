from unittest.mock import patch

import pytest

from msgraphfs import MSGDriveFS


@pytest.fixture(params=["httpx", "httpx2"])
def http(request):
    # httpx2 is not available for python 3.10
    return pytest.importorskip(request.param)


@pytest.fixture
def mock_fs():
    fs = MSGDriveFS(
        drive_id="test-drive-id",
        client_id="test-client-id",
        tenant_id="test-tenant-id",
        client_secret="test-client-secret",
        skip_instance_cache=True,
    )
    fs.client.token = {"access_token": "test-token", "expires_at": 9999999999}
    with patch.object(fs.client, "request"):
        yield fs


def _response(http, status_code, json=None):
    request = http.Request("GET", "https://graph.microsoft.com/v1.0/test")
    return http.Response(status_code, json=json or {}, request=request)


def test_get_item_id_not_found(mock_fs, http):
    mock_fs.client.request.return_value = _response(http, 404)
    assert mock_fs.get_item_id("/newfile") is None
    assert not mock_fs.exists("/newfile")


def test_pipe_new_file(mock_fs, http):
    mock_fs.client.request.side_effect = [
        # the file is looked up on open and on close
        _response(http, 404),
        _response(http, 404),
        _response(http, 200, {"id": "parent-id"}),
        _response(http, 201, {"id": "file-id"}),
    ]
    mock_fs.pipe("/dir/newfile", b"hello world")
    method, url = mock_fs.client.request.call_args.args
    assert method == "PUT"
    assert url.endswith("/items/parent-id:/newfile:/content")


def test_makedirs_already_exists(mock_fs, http):
    mock_fs.client.request.side_effect = [
        _response(http, 200, {"id": "root-id"}),
        _response(http, 409),
    ] * 2
    mock_fs.makedirs("/dir", exist_ok=True)
    with pytest.raises(FileExistsError):
        mock_fs.makedirs("/dir", exist_ok=False)


def test_ls_forbidden(mock_fs, http):
    # used to raise a TypeError: the content of the response is in bytes
    mock_fs.client.request.return_value = _response(http, 403)
    with pytest.raises(http.HTTPStatusError):
        mock_fs.ls("/dir")


def test_retry_on_server_error(mock_fs, http):
    mock_fs.client.request.side_effect = [
        _response(http, 503),
        _response(http, 200, {"id": "file-id"}),
    ]
    assert mock_fs.get_item_id("/file") == "file-id"


def test_retry_on_network_error(mock_fs, http):
    mock_fs.client.request.side_effect = [
        http.ConnectError("connection failed"),
        _response(http, 200, {"id": "file-id"}),
    ]
    assert mock_fs.get_item_id("/file") == "file-id"
