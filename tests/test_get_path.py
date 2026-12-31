"""Offline tests: the given paths and the returned names must have the same form.

fsspec compares them in glob(), find() and DirFileSystem. A path must
give the same result with or without a leading "/".
"""

from pathlib import PurePosixPath
from urllib.parse import unquote

import httpx
import pytest
from fsspec.implementations.dirfs import DirFileSystem

from msgraphfs import MSGDriveFS

CHILDREN = {
    "": ["Odoo", "top.txt"],
    "/Odoo": ["Sub", "file.txt"],
    "/Odoo/Sub": ["nested.txt"],
}


def get_item(path):
    if not path:
        return {"id": "ROOT", "name": "root", "folder": {"childCount": 2}}
    parent, name = path.rsplit("/", 1)
    if name not in CHILDREN.get(parent, []):
        return None
    facet = {"folder": {"childCount": 1}} if path in CHILDREN else {"file": {"x": 1}}
    return {
        "id": path,
        "name": name,
        "size": 1,
        "parentReference": {"path": f"/drives/D/root:{parent}"},
        **facet,
    }


def handler(request):
    target = unquote(request.url.raw_path.decode().split("?")[0])
    target = target.removeprefix("/v1.0/drives/D/root")
    path = target.removesuffix("/children").strip(":")
    item = get_item(path)
    if item is None:
        return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
    if not target.endswith("/children"):
        return httpx.Response(200, json={"parentReference": {}, **item})
    if path not in CHILDREN:
        return httpx.Response(422, json={"error": "getChildrenOnNonFolder"})
    children = [get_item(f"{path}/{name}") for name in CHILDREN[path]]
    return httpx.Response(200, json={"value": children})


@pytest.fixture
def fs():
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


@pytest.mark.parametrize(
    "path, expected",
    [
        ("", ""),
        ("/", ""),
        ("Odoo", "/Odoo"),
        ("/Odoo/", "/Odoo"),
        ("//Odoo", "/Odoo"),
        (PurePosixPath("Odoo/Sub"), "/Odoo/Sub"),
        ("msgd://Site/Drive/f", "/Site/Drive/f"),
        ("sharepoint://Site/Drive/f", "/Site/Drive/f"),
        ("onedrive://Drive/f", "/Drive/f"),
        (["Odoo", "/top.txt"], ["/Odoo", "/top.txt"]),
    ],
)
def test_strip_protocol(path, expected):
    assert MSGDriveFS._strip_protocol(path) == expected
    assert MSGDriveFS._strip_protocol(expected) == expected


@pytest.mark.parametrize("root", ["Odoo", "/Odoo", "/Odoo/"])
def test_same_result_with_or_without_leading_slash(fs, root):
    file, sub, nested = "/Odoo/file.txt", "/Odoo/Sub", "/Odoo/Sub/nested.txt"
    prefix = root.rstrip("/")
    assert fs.info(f"{prefix}/file.txt")["name"] == file
    assert fs.ls(root, detail=False) == [sub, file]
    assert fs.find(root) == [nested, file]
    assert fs.find(root, withdirs=True) == ["/Odoo", sub, nested, file]
    assert fs.glob(f"{prefix}/*") == [sub, file]
    assert fs.glob(f"{prefix}/**/*.txt") == [nested, file]
    assert list(fs.walk(root)) == [
        ("/Odoo", ["Sub"], ["file.txt"]),
        (sub, [], ["nested.txt"]),
    ]
    assert fs.expand_path(root, recursive=True) == ["/Odoo", sub, nested, file]


@pytest.mark.parametrize("pattern", ["*", "/*"])
def test_glob_at_the_root(fs, pattern):
    assert fs.glob(pattern) == ["/Odoo", "/top.txt"]


@pytest.mark.parametrize("root", ["Odoo", "/Odoo", "/Odoo/"])
def test_dirfs(fs, root):
    dirfs = DirFileSystem(root, fs)
    assert dirfs.info("")["name"] == ""
    assert dirfs.info("file.txt")["name"] == "file.txt"
    assert dirfs.ls("", detail=False) == ["Sub", "file.txt"]
    assert dirfs.find("") == ["Sub/nested.txt", "file.txt"]
    assert dirfs.glob("*") == ["Sub", "file.txt"]
    assert dirfs.glob("Sub/*") == ["Sub/nested.txt"]
