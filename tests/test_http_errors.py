from unittest.mock import patch

import pytest

from msgraphfs import MSGDriveFS
from msgraphfs._httpx import httpx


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


def _response(status_code, json=None):
    request = httpx.Request("GET", "https://graph.microsoft.com/v1.0/test")
    return httpx.Response(status_code, json=json or {}, request=request)


def test_get_item_id_not_found(mock_fs):
    mock_fs.client.request.return_value = _response(404)
    assert mock_fs.get_item_id("/newfile") is None
    assert not mock_fs.exists("/newfile")


def test_pipe_new_file(mock_fs):
    mock_fs.client.request.side_effect = [
        _response(404),
        _response(200, {"id": "parent-id"}),
        _response(201, {"id": "file-id"}),
    ]
    mock_fs.pipe("/dir/newfile", b"hello world")
    method, url = mock_fs.client.request.call_args.args
    assert method == "PUT"
    assert url.endswith("/items/parent-id:/newfile:/content")


def test_makedirs_already_exists(mock_fs):
    mock_fs.client.request.side_effect = [
        _response(200, {"id": "root-id"}),
        _response(409),
    ] * 2
    mock_fs.makedirs("/dir", exist_ok=True)
    with pytest.raises(FileExistsError):
        mock_fs.makedirs("/dir", exist_ok=False)


def test_ls_forbidden(mock_fs):
    # used to raise a TypeError: the content of the response is in bytes
    mock_fs.client.request.return_value = _response(403)
    with pytest.raises(httpx.HTTPStatusError):
        mock_fs.ls("/dir")
