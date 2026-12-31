"""Offline tests: number of requests sent to Microsoft Graph by each operation.

Each request is a round trip to the server: these tests prevent an
operation from silently becoming slower.
"""

import asyncio
import json
from urllib.parse import unquote

import pytest
from fsspec.asyn import AsyncFileSystem, sync

from msgraphfs import MSGDriveFS
from msgraphfs._httpx import httpx
from msgraphfs.core import DEFAULT_CONCURRENCY

DRIVE = "/v1.0/drives/D"
UPLOAD_URL = "https://graph.microsoft.com/upload"
CONTENT = b"0123456789"
MB = 2**20
FOLDER = {"childCount": 0}
FILE = {"mimeType": "text/plain"}


class FakeGraph:
    """A drive with the files /dir/file and /dir/empty, and the directory /dir/sub."""

    def __init__(self):
        self.requests = []
        self.items = {
            "": {"id": "ROOT", "folder": FOLDER},
            "/dir": self.item("DIR", "", "dir", folder=FOLDER),
            "/dir/sub": self.item("SUB", "/dir", "sub", folder=FOLDER),
            "/dir/file": self.item(
                "FILE", "/dir", "file", file=FILE, size=len(CONTENT)
            ),
        }
        self.children = [self.items["/dir/file"], self.items["/dir/sub"]]
        self.status = None
        self.create_parents = True

    @staticmethod
    def item(item_id, parent, name, **facets):
        parent_reference = {"path": f"/drives/D/root:{parent}"}
        return {
            "id": item_id,
            "name": name,
            "parentReference": parent_reference,
            **facets,
        }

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
            item_id = path.split("/")[-2]
            self.children = [c for c in self.children if c["id"] != item_id]
            return httpx.Response(204)
        if path.endswith("/children"):
            parent = path.removeprefix(f"{DRIVE}/root:").removesuffix(":/children")
            if (
                "/root:" in path
                and not self.create_parents
                and parent not in self.items
            ):
                return httpx.Response(404, json={})
            name = json.loads(request.content)["name"]
            return httpx.Response(201, json={"id": f"NEW-{name}"})
        return httpx.Response(201, json={"id": "NEW"})

    def _get(self, request, path):
        if path.endswith("/content"):
            return self._get_content(request.headers.get("Range"))
        if path.endswith("/children"):
            is_dir = path.removeprefix(DRIVE) in (
                "/items/DIR/children",
                "/root:/dir:/children",
            )
            return httpx.Response(200, json={"value": self.children if is_dir else []})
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
    graph.items["/dir/new"] = {"id": "NEW", "file": FILE}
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


class ConcurrentGraph(FakeGraph):
    """Record the greatest number of requests processed at the same time."""

    def __init__(self):
        super().__init__()
        self.running = self.max_running = 0

    async def handle(self, request):
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        await asyncio.sleep(0.01)
        self.running -= 1
        return self(request)


@pytest.fixture
def concurrent_graph():
    return ConcurrentGraph()


@pytest.fixture
def concurrent_fs(concurrent_graph):
    return make_fs(concurrent_graph.handle)


def deleted(graph):
    return [r for r in graph.requests if r.endswith("/permanentDelete")]


def add_files(graph, count):
    paths = [f"/dir/f{i}" for i in range(count)]
    graph.items.update({p: {"id": p[5:], "file": FILE} for p in paths})
    return paths


def test_rm_many_files(concurrent_graph, concurrent_fs):
    paths = add_files(concurrent_graph, 20)
    concurrent_fs.rm(paths)
    assert len(concurrent_graph.requests) == 40
    assert len(deleted(concurrent_graph)) == 20
    assert concurrent_graph.max_running == DEFAULT_CONCURRENCY


def test_rm_many_files_batch_size(concurrent_graph, concurrent_fs):
    concurrent_fs.rm(add_files(concurrent_graph, 6), batch_size=2)
    assert concurrent_graph.max_running == 2


def test_rm_deletes_nothing_if_an_item_is_missing(concurrent_graph, concurrent_fs):
    paths = add_files(concurrent_graph, 3)
    with pytest.raises(FileNotFoundError):
        concurrent_fs.rm([*paths, "/dir/unknown"])
    assert not deleted(concurrent_graph)


def test_rm_duplicates(graph, fs):
    fs.rm(["/dir/file", "/dir/file", "/dir/FILE/"])
    assert deleted(graph) == ["POST /items/FILE/permanentDelete"]


NESTED = ["/dir", "/dir/file", "/dir/sub"]


@pytest.mark.parametrize("paths", [NESTED, NESTED[::-1]])
def test_rm_nested_paths(graph, fs, paths):
    fs.rm(paths)
    assert sorted(deleted(graph)[:2]) == [
        "POST /items/FILE/permanentDelete",
        "POST /items/SUB/permanentDelete",
    ]
    assert deleted(graph)[2:] == ["POST /items/DIR/permanentDelete"]


def test_rm_nested_paths_recursive(graph, fs):
    fs.rm(NESTED, recursive=True)
    assert deleted(graph) == ["POST /items/DIR/permanentDelete"]


def test_rm_nested_paths_with_other_content(graph, fs):
    # /dir/sub is not given
    with pytest.raises(OSError, match="Directory not empty: /dir"):
        fs.rm(["/dir", "/dir/file"])
    assert "POST /items/DIR/permanentDelete" not in graph.requests


def test_rm_nested_missing_path(graph, fs):
    with pytest.raises(FileNotFoundError):
        fs.rm(["/dir", "/dir/unknown"], recursive=True)
    assert not deleted(graph)


def test_rm_maxdepth_not_supported(graph, fs):
    with pytest.raises(NotImplementedError):
        fs.rm("/dir", recursive=True, maxdepth=1)
    assert not graph.requests


@pytest.mark.parametrize(
    "path, expected",
    [("/dir/*", ["FILE", "SUB"]), ("/dir/f*", ["FILE"]), ("/dir/fil?", ["FILE"])],
)
def test_rm_pattern(graph, fs, path, expected):
    fs.rm(path)
    assert sorted(deleted(graph)) == [
        f"POST /items/{item_id}/permanentDelete" for item_id in expected
    ]


def test_rm_pattern_without_match(graph, fs):
    with pytest.raises(FileNotFoundError):
        fs.rm("/dir/*.txt")
    assert not deleted(graph)


def test_rm_brackets_are_literal(graph, fs):
    # as a pattern, it would match /dir/file
    with pytest.raises(FileNotFoundError):
        fs.rm("/dir/fil[e]")
    graph.items["/dir/fil[e]"] = {"id": "BRACKETS", "file": FILE}
    fs.rm("/dir/fil[e]")
    assert deleted(graph) == ["POST /items/BRACKETS/permanentDelete"]


def test_mv(concurrent_graph, concurrent_fs):
    concurrent_fs.mv("/dir/file", "/dir/new")
    assert len(concurrent_graph.requests) == 4
    assert concurrent_graph.requests[-1] == "PATCH /items/FILE"
    assert concurrent_graph.max_running == 3


def test_mv_error_of_the_source_first(concurrent_fs):
    with pytest.raises(FileNotFoundError, match="/dir/unknown"):
        concurrent_fs.mv("/dir/unknown", "/missing/new")


def tree(directory, name, **facets):
    return FakeGraph.item(name, directory, name, **facets)


@pytest.fixture
def tree_fs():
    """/top contains 10 directories of 2 files (5 bytes each) and an empty one."""
    requests = []
    listings = {
        "/top": [
            *[tree("/top", f"d{i}", folder=FOLDER) for i in range(10)],
            tree("/top", "empty", folder=FOLDER),
        ],
        "/top/empty": [],
        **{
            f"/top/d{i}": [tree(f"/top/d{i}", n, file=FILE, size=5) for n in "ab"]
            for i in range(10)
        },
    }

    running = []

    async def handler(request):
        path = unquote(request.url.raw_path.decode().split("?")[0])
        requests.append(path)
        running.append(1)
        fs.max_running = max(fs.max_running, len(running))
        await asyncio.sleep(0.01)
        running.pop()
        path, _, action = path.removeprefix(f"{DRIVE}/root:").partition(":")
        if path not in listings:
            return httpx.Response(404, json={})
        if action:
            return httpx.Response(200, json={"value": listings[path]})
        parent, _, name = path.rpartition("/")
        return httpx.Response(200, json=tree(parent, name, folder=FOLDER))

    fs = make_fs(handler)
    fs.requests = requests
    fs.max_running = 0
    return fs


FILES = [f"/top/d{i}/{name}" for i in range(10) for name in "ab"]


def test_find(tree_fs):
    assert tree_fs.find("/top") == FILES
    # one request per directory
    assert len(tree_fs.requests) == 12
    assert tree_fs.max_running == DEFAULT_CONCURRENCY


@pytest.mark.parametrize("path", ["/top", "/top/d1", "/top/empty", "/unknown"])
@pytest.mark.parametrize("maxdepth", [None, 1, 2])
@pytest.mark.parametrize("withdirs", [True, False])
@pytest.mark.parametrize("detail", [True, False])
def test_find_same_result_as_fsspec(tree_fs, path, maxdepth, withdirs, detail):
    kwargs = {"maxdepth": maxdepth, "withdirs": withdirs, "detail": detail}
    expected = sync(tree_fs.loop, AsyncFileSystem._find, tree_fs, path, **kwargs)
    result = tree_fs.find(path, **kwargs)
    assert result == expected
    assert list(result) == list(expected)


def test_find_error(tree_fs):
    with pytest.raises(FileNotFoundError):
        tree_fs.find("/unknown", on_error="raise")
    with pytest.raises(ValueError):
        tree_fs.find("/top", maxdepth=0)


def test_du(tree_fs):
    assert tree_fs.du("/top") == 100
    assert len(tree_fs.requests) == 12
    assert tree_fs.du("/top", total=False) == dict.fromkeys(FILES, 5)


def test_checksum_of_file(graph, fs):
    item = graph.items["/dir/file"]
    item.update(name="file", parentReference={}, cTag='"c:{1},1"', eTag='"{1},1"')
    checksum = fs.checksum("/dir/file")
    assert isinstance(checksum, int)
    item["eTag"] = '"{1},2"'  # only the metadata changed
    assert fs.checksum("/dir/file") == checksum
    item["cTag"] = '"c:{1},2"'
    assert fs.checksum("/dir/file") != checksum


@pytest.mark.parametrize("method", ["mkdir", "makedirs"])
def test_mkdir(graph, fs, method):
    getattr(fs, method)("/a/b/c")
    assert graph.requests == ["POST /root:/a/b:/children"]


def test_mkdir_at_the_root(graph, fs):
    fs.mkdir("/a")
    assert graph.requests == ["POST /root/children"]


def test_mkdir_without_parents(graph, fs):
    fs.mkdir("/dir/new", create_parents=False)
    assert graph.requests == ["GET /root:/dir:", "POST /items/DIR/children"]
    graph.requests.clear()
    with pytest.raises(FileNotFoundError, match="Parent directory does not exists"):
        fs.mkdir("/a/b", create_parents=False)
    assert graph.requests == ["GET /root:/a:"]


def test_mkdir_if_graph_does_not_create_the_parents(graph, fs):
    graph.create_parents = False
    fs.makedirs("/a/b/c")
    assert [r for r in graph.requests if r.startswith("POST")] == [
        "POST /root:/a/b:/children",
        "POST /root:/a:/children",
        "POST /root/children",
        "POST /items/NEW-a/children",
        "POST /items/NEW-b/children",
    ]


def test_ls_error_is_not_hidden(graph, fs):
    graph.status = 403
    with pytest.raises(httpx.HTTPStatusError, match="403"):
        fs.ls("/dir")
