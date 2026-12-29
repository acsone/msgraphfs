"""Offline tests: the name of an item must reach Microsoft Graph unchanged."""

from urllib.parse import unquote

import httpx
import pytest

from msgraphfs import MSGDriveFS
from msgraphfs.core import parse_msgraph_url

NAMES = [
    "plain.txt",
    "two words \u00e9.txt",
    "a.docx#.txt",
    "a%2Edocx",
    "100%.txt",
    "x%2Fy",
    "a?b",
    "a+b&c=d;e@f.txt",
]
ROOT = "/v1.0/drives/D/root:/F/"


def make_fs(handler):
    return MSGDriveFS(
        drive_id="D",
        skip_instance_cache=True,
        oauth2_client_params={
            "client_id": "c",
            "token": {
                "access_token": "t",
                "token_type": "Bearer",
                "expires_at": 4102444800,
            },
            "transport": httpx.MockTransport(handler),
        },
    )


def target_of(request):
    return request.url.raw_path.decode().split("?")[0]


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("exists", [True, False])
def test_name_is_sent_as_one_segment(name, exists):
    seen = []

    def handler(request):
        target = target_of(request)
        seen.append((request.method, target))
        if target.endswith("root:/F:"):
            return httpx.Response(200, json={"id": "PARENT", "folder": {}})
        if request.method == "GET" and not exists:
            return httpx.Response(404, json={})
        return httpx.Response(200, json={"id": "ITEM", "file": {}})

    fs = make_fs(handler)
    with fs.open(f"/F/{name}", "wb") as f:
        f.write(b"data")
    lookup = seen[0][1]
    assert lookup.startswith(ROOT) and lookup.endswith(":")
    segment = lookup[len(ROOT) : -1]
    assert "/" not in segment and unquote(segment) == name
    method, target = seen[-1]
    assert method == "PUT"
    if exists:
        assert target == "/v1.0/drives/D/items/ITEM/content"
    else:
        assert target == f"/v1.0/drives/D/items/PARENT:/{segment}:/content"


def test_ls_name_round_trip():
    seen = []

    def handler(request):
        seen.append(target_of(request))
        item = {
            "id": "1",
            "name": "a#b.txt",
            "file": {},
            # Graph sends this path as is, without percent encoding
            "parentReference": {"path": "/drives/D/root:/My Dir%20#1"},
        }
        return httpx.Response(200, json={"value": [item], **item})

    fs = make_fs(handler)
    (name,) = fs.ls("/My Dir%20#1", detail=False)
    assert name == "/My Dir%20#1/a#b.txt"
    fs.info(name)
    assert seen[0] == "/v1.0/drives/D/root:/My%20Dir%2520%231:/children"
    assert seen[-1] == "/v1.0/drives/D/root:/My%20Dir%2520%231/a%23b.txt:"


@pytest.mark.parametrize("scheme", ["msgd://S/", "sharepoint://S/", "onedrive://"])
def test_url_keeps_hash_and_question_mark(scheme):
    assert parse_msgraph_url(scheme + "D/F/a.docx#.txt")[1:] == ("D", "/F/a.docx#.txt")
    assert parse_msgraph_url(scheme + "D/F/a?b")[1:] == ("D", "/F/a?b")
