"""Offline tests: number of requests sent to Microsoft Graph by each operation.

Each request is a round trip to the server: these tests prevent an
operation from silently becoming slower.
"""

import asyncio
import json
from urllib.parse import unquote

import httpx
import pytest

from msgraphfs import MSGDriveFS

DRIVE = "/v1.0/drives/D"
UPLOAD_URL = "https://graph.microsoft.com/upload"
CONTENT = b"0123456789"
MB = 2**20


class FakeGraph:
    """A drive with the files /dir/file and /dir/empty, and the directory /dir/sub."""

    def __init__(self):
        self.requests = []
        self.items = {
            "": {"id": "ROOT", "folder": {}},
            "/dir": {"id": "DIR", "folder": {}},
            "/dir/sub": {"id": "SUB", "folder": {}},
            "/dir/file": {"id": "FILE", "file": {}, "size": len(CONTENT)},
        }
        self.status = None

    def __call__(self, request):
        path = unquote(request.url.raw_path.decode().split("?")[0])
        self.requests.append(f"{request.method} {path.removeprefix(DRIVE)}")
        if self.status:
            return httpx.Response(self.status, json={"error": {}})
        if path == "/upload":
            if request.method == "POST":
                return httpx.Response(201, json={"id": "NEW"})
            return httpx.Response(
                202, json={"expirationDateTime": "2099-01-01T00:00:00Z"}
            )
        if request.method == "GET":
            return self._get(request, path)
        if path.endswith("/createUploadSession"):
            return httpx.Response(
                200,
                json={
                    "uploadUrl": UPLOAD_URL,
                    "expirationDateTime": "2099-01-01T00:00:00Z",
                },
            )
        if path.endswith("/permanentDelete"):
            return httpx.Response(204)
        if path.endswith("/children"):
            name = json.loads(request.content)["name"]
            return httpx.Response(201, json={"id": f"NEW-{name}"})
        return httpx.Response(201, json={"id": "NEW"})

    def _get(self, request, path):
        if path.endswith("/content"):
            return self._get_content(request.headers.get("Range"))
        if path.endswith("/children"):
            children = {f"{DRIVE}/items/DIR/children": [{"id": "FILE"}, {"id": "SUB"}]}
            return httpx.Response(200, json={"value": children.get(path, [])})
        item = self.items.get(path.removeprefix(f"{DRIVE}/root").strip(":"))
        return httpx.Response(200 if item else 404, json=item or {})

    def _get_content(self, range):
        if not range:
            return httpx.Response(200, content=CONTENT)
        start, end = range.removeprefix("bytes=").split("-")
        if not start:
            return httpx.Response(206, content=CONTENT[-int(end) :])
        if int(start) >= len(CONTENT):
            return httpx.Response(416)
        stop = int(end) + 1 if end else None
        return httpx.Response(206, content=CONTENT[int(start) : stop])


@pytest.fixture
def graph():
    return FakeGraph()


def make_fs(graph, **kwargs):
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
            "transport": httpx.MockTransport(graph),
        },
        **kwargs,
    )


@pytest.fixture
def fs(graph):
    return make_fs(graph)


@pytest.fixture(params=["sync", "async"])
def open_and_run(request, graph):
    """Open a file, read it or write the given data, and return the data read and the
    item ID of the file."""

    def run_sync(path, mode, data=None):
        with make_fs(graph).open(path, mode, block_size=320 * 1024) as f:
            result = f.read() if data is None else f.write(data)
        return result, f.get_item_id()

    def run_async(path, mode, data=None):
        async def run():
            fs = make_fs(graph, asynchronous=True)
            async with await fs.open_async(path, mode, block_size=320 * 1024) as f:
                result = await (f.read() if data is None else f.write(data))
            return result, await f._get_item_id()

        return asyncio.run(run())

    return run_sync if request.param == "sync" else run_async


def test_open_read(graph, open_and_run):
    assert open_and_run("/dir/file", "rb") == (CONTENT, "FILE")
    assert graph.requests == ["GET /root:/dir/file:", "GET /items/FILE/content"]


@pytest.mark.parametrize("path", ["/dir", "/dir/unknown"])
@pytest.mark.parametrize("mode", ["rb", "ab"])
def test_open_not_a_file(graph, open_and_run, path, mode):
    with pytest.raises(FileNotFoundError):
        open_and_run(path, mode)
    assert len(graph.requests) == 1


def test_open_async_text_mode_not_supported(graph):
    fs = make_fs(graph, asynchronous=True)
    with pytest.raises(FileNotFoundError):
        asyncio.run(fs.open_async("/dir/unknown", "r"))
    fs = make_fs(graph, asynchronous=True)
    with pytest.raises(ValueError):
        asyncio.run(fs.open_async("/dir/file", "r"))


def test_open_write_new_file(graph, open_and_run):
    assert open_and_run("/dir/new", "wb", b"data")[1] == "NEW"
    assert graph.requests == [
        "GET /root:/dir/new:",
        "GET /root:/dir:",
        "PUT /items/DIR:/new:/content",
    ]


def test_open_write_existing_file(graph, open_and_run):
    open_and_run("/dir/file", "wb", b"data")
    assert graph.requests == ["GET /root:/dir/file:", "PUT /items/FILE/content"]


def test_open_write_new_large_file(graph, open_and_run):
    assert open_and_run("/dir/new", "wb", b"0" * MB)[1] == "NEW"
    assert graph.requests == [
        "GET /root:/dir/new:",
        "GET /root:/dir:",
        "POST /items/DIR:/new:/createUploadSession",
        *["PUT /upload"] * 4,
        "POST /upload",
    ]


def test_open_append(graph, open_and_run):
    open_and_run("/dir/file", "ab", b"data")
    assert graph.requests == [
        "GET /root:/dir/file:",
        "GET /items/FILE/content",
        "PUT /items/FILE/content",
    ]


def test_item_id_of_new_empty_file(graph, fs):
    with fs.open("/dir/new", "wb") as f:
        assert f.get_item_id() is None
    graph.items["/dir/new"] = {"id": "NEW", "file": {}}
    # touch doesn't return the item: it's looked up again
    assert f.get_item_id() == "NEW"


@pytest.mark.parametrize(
    "start, end, count",
    [
        (None, None, 1),
        (2, None, 1),
        (None, 5, 1),
        (2, 5, 1),
        (2, 50, 1),
        (-3, None, 1),
        (-50, None, 1),
        # after the end of the file
        (10, None, 1),
        (10, 20, 1),
        (50, 60, 1),
        # empty range
        (5, 5, 0),
        (7, 3, 0),
        (None, 0, 0),
        # the size is needed to compute the limits
        (1, -1, 2),
        (-5, -2, 2),
    ],
)
def test_cat_file(graph, fs, start, end, count):
    graph.items["/dir/file"].update(name="file", parentReference={})
    assert fs.cat_file("/dir/file", start=start, end=end) == CONTENT[start:end]
    assert len(graph.requests) == count


@pytest.mark.parametrize("method", ["rm", "rm_file"])
def test_rm_file(graph, fs, method):
    getattr(fs, method)("/dir/file")
    assert graph.requests == [
        "GET /root:/dir/file:",
        "POST /items/FILE/permanentDelete",
    ]


@pytest.mark.parametrize("method", ["rm", "rmdir"])
def test_rm_empty_directory(graph, fs, method):
    getattr(fs, method)("/dir/sub")
    assert graph.requests == [
        "GET /root:/dir/sub:",
        "GET /items/SUB/children",
        "POST /items/SUB/permanentDelete",
    ]


def test_rm_recursive(graph, fs):
    fs.rm("/dir", recursive=True)
    assert graph.requests == ["GET /root:/dir:", "POST /items/DIR/permanentDelete"]


@pytest.mark.parametrize(
    "method, path, error",
    [
        ("rm", "/dir", OSError),
        ("rmdir", "/dir", OSError),
        ("rmdir", "/dir/file", FileNotFoundError),
        ("rm_file", "/dir/sub", FileNotFoundError),
        ("rm", "/unknown", FileNotFoundError),
        ("rmdir", "/unknown", FileNotFoundError),
        ("rm_file", "/unknown", FileNotFoundError),
    ],
)
def test_rm_refused(graph, fs, method, path, error):
    with pytest.raises(error):
        getattr(fs, method)(path)
    assert not [r for r in graph.requests if r.endswith("permanentDelete")]


def test_makedirs(graph, fs):
    fs.makedirs("/a/b/c")
    assert graph.requests == [
        "GET /root:/a/b:",
        "GET /root:/a:",
        "GET /root",
        "POST /items/ROOT/children",
        "POST /items/NEW-a/children",
        "POST /items/NEW-b/children",
    ]


def test_ls_error_is_not_hidden(graph, fs):
    graph.status = 403
    with pytest.raises(httpx.HTTPStatusError, match="403"):
        fs.ls("/dir")
