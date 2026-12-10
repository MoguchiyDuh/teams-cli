import hashlib
import json

import pytest

from teams_cli import storage
from teams_cli.models import DriveRef, ItemRef

DRIVE = DriveRef(
    "drive-1", "Documents", "documentLibrary", "https://contoso.sharepoint.com/sites/x", ""
)
PERSONAL_DRIVE = {
    "id": "drive-1",
    "name": "OneDrive",
    "driveType": "personal",
    "webUrl": "https://contoso-my.sharepoint.com/personal/student",
}


def file_raw(id: str = "item-1", name: str = "a.txt", **extra: object) -> dict[str, object]:
    raw: dict[str, object] = {
        "id": id,
        "name": name,
        "size": 5,
        "file": {},
        "parentReference": {"path": "/drive/root:"},
        "lastModifiedDateTime": "2026-12-10T10:00:00Z",
        "webUrl": f"https://contoso.sharepoint.com/{name}",
    }
    raw.update(extra)
    return raw


def folder_raw(id: str = "folder-1", name: str = "Docs") -> dict[str, object]:
    return {
        "id": id,
        "name": name,
        "folder": {},
        "parentReference": {"path": "/drive/root:"},
    }


def itemref(path: str = "Docs", id: str = "folder-1", name: str = "Docs") -> ItemRef:
    return ItemRef(id, name, "drive-1", path, "folder", 0, "", "", "", False)


def route_personal_drive(api) -> None:
    api.route("GET", "/me/drive", payload=PERSONAL_DRIVE)


def route_team(api) -> None:
    api.route(
        "GET",
        "/me/joinedTeams",
        payload={"value": [{"id": "team-1", "displayName": "Class A"}]},
    )
    api.route("GET", "/groups/team-1/sites/root", payload={"id": "site-1"})
    api.route(
        "GET",
        "/sites/site-1/drives",
        payload={
            "value": [
                {"id": "drive-1", "name": "Documents", "driveType": "documentLibrary"}
            ]
        },
    )


def test_clean_remote_path_normalizes() -> None:
    assert storage.clean_remote_path("/Docs//Sub/./a.txt") == "Docs/Sub/a.txt"
    assert storage.clean_remote_path("") == ""
    assert storage.clean_remote_path("/") == ""


def test_clean_remote_path_rejects_unsafe() -> None:
    for raw in ["../etc/passwd", "a/../../b", "a\x00b", "a\\b", "//server/share", "a/\x01b"]:
        with pytest.raises(SystemExit):
            storage.clean_remote_path(raw)


def test_remote_name_rejects_unsafe() -> None:
    for name in ["", ".", "..", "a/b", "a\\b", "a\x00b", "a\tb"]:
        with pytest.raises(SystemExit):
            storage.remote_name(name)
    assert storage.remote_name("report.docx") == "report.docx"


def test_item_kind_parent_path_and_item_path() -> None:
    assert storage.item_kind({"folder": {}, "file": {}}) == "folder"
    assert storage.item_kind({"file": {}}) == "file"
    assert storage.item_kind({"package": {}}) == "package"
    assert storage.item_kind({}) == "item"

    assert storage.parent_path({"parentReference": {"path": "/drive/root:/Docs/Sub"}}) == "Docs/Sub"
    assert storage.parent_path({"parentReference": {"path": "/drive/root"}}) == ""
    assert storage.parent_path({}) is None
    assert storage.parent_path({"parentReference": {"path": "https://x/y"}}) is None

    assert storage.item_path({"parentReference": {"path": "/drive/root:/Docs"}}, "a") == "Docs/a"
    assert storage.item_path({"parentReference": {"path": "/drive/root"}}, "a") == "a"
    assert storage.item_path({}, "a") == "a"


def test_item_ref_unwraps_remote_item_and_flags() -> None:
    raw = {
        "id": "local-1",
        "name": "link",
        "remoteItem": {
            "id": "remote-1",
            "name": "shared.docx",
            "size": 7,
            "file": {},
            "parentReference": {"driveId": "drive-9", "path": "/drive/root:/Shared"},
            "webUrl": "https://contoso.sharepoint.com/shared.docx",
            "currentUserRole": {"blocksDownload": True},
        },
        "@microsoft.graph.downloadUrl": "https://contoso.sharepoint.com/dl/local",
    }

    ref = storage.item_ref(raw, "drive-1")

    assert ref.id == "remote-1"
    assert ref.drive_id == "drive-9"
    assert ref.kind == "file"
    assert ref.size == 7
    assert ref.path == "Shared/shared.docx"
    assert ref.remote is True
    assert ref.blocked is True
    assert ref.download_url == "https://contoso.sharepoint.com/dl/local"
    assert storage.drive_ref({"id": "d", "name": "Docs", "driveType": "documentLibrary"},
                             team="Class A").team == "Class A"


def test_looks_like_ids() -> None:
    assert storage.looks_like_item_id("A" * 20)
    assert not storage.looks_like_item_id("short")
    assert not storage.looks_like_item_id("A" * 21 + "/x")
    assert storage.looks_like_drive_id("b!abc123")
    assert not storage.looks_like_drive_id("b!")
    assert not storage.looks_like_drive_id("docs")


def test_select_drive_precedence() -> None:
    refs = [
        DriveRef("d1", "Site Assets", "documentLibrary", "", ""),
        DriveRef("d2", "Site Pages", "documentLibrary", "", ""),
    ]
    assert storage.select_drive(refs, None) is refs[0]
    assert storage.select_drive(refs, "d2") is refs[1]
    assert storage.select_drive(refs, "site assets") is refs[0]
    assert storage.select_drive(refs, "pages") is refs[1]
    with pytest.raises(SystemExit):
        storage.select_drive([], None)
    with pytest.raises(SystemExit):
        storage.select_drive(refs, "missing")


def test_select_drive_ambiguous_lists_candidates(capsys) -> None:
    refs = [
        DriveRef("d1", "Site Assets", "documentLibrary", "", ""),
        DriveRef("d2", "Site Pages", "documentLibrary", "", ""),
    ]
    with pytest.raises(SystemExit):
        storage.select_drive(refs, "site")
    err = capsys.readouterr().err
    assert "amb: d1" in err
    assert "amb: d2" in err


def test_personal_drive_and_origin(api, run, auth) -> None:
    route_personal_drive(api)

    ref = run(storage.personal_drive(auth))
    assert ref == DriveRef("drive-1", "OneDrive", "personal", PERSONAL_DRIVE["webUrl"], "")
    assert run(storage.personal_origin(auth)) == "https://contoso-my.sharepoint.com"

    api.routes.clear()
    api.route("GET", "/me/drive", payload={"webUrl": "ftp://host/personal/x"})
    with pytest.raises(SystemExit):
        run(storage.personal_origin(auth))


def test_user_and_team_drives(api, run, auth) -> None:
    api.route("GET", "/me/drives", payload={
        "value": [{"id": "pd", "name": "OneDrive", "driveType": "personal"}],
    })
    route_team(api)

    assert [d.id for d in run(storage.user_drives(auth))] == ["pd"]
    team, refs = run(storage.team_drives(auth, "class a"))
    assert team["id"] == "team-1"
    assert refs[0].team == "Class A"
    assert refs[0].id == "drive-1"


def test_resolve_drive_accepts_external_drive_id(api, run, auth) -> None:
    api.route("GET", "/me/drives", payload={"value": []})
    drive = run(storage.resolve_drive(auth, None, "b!externaldrive123"))
    assert drive == DriveRef(
        "b!externaldrive123", "b!externaldrive123", "", "", ""
    )


def test_resolve_target_by_item_id(api, run, auth) -> None:
    api.route("GET", "/drives/drive-1/items/item-9", payload=file_raw(id="item-9"))

    by_flag = run(storage.resolve_target(auth, DRIVE, "", "item-9"))
    assert by_flag.id == "item-9"
    assert api.last("/drives/drive-1/items/item-9").method == "GET"

    shaped = "Aa1!" * 6
    api.route("GET", f"/drives/drive-1/items/{shaped}", payload=file_raw(id=shaped))
    by_shape = run(storage.resolve_target(auth, DRIVE, shaped))
    assert by_shape.id == shaped
    assert not [r for r in api.requests if "/root:/" in r.url.path]

    with pytest.raises(SystemExit):
        run(storage.resolve_target(auth, DRIVE, "", "missing-id"))


def test_resolve_target_by_path_and_root(api, run, auth) -> None:
    api.route("GET", "/drives/drive-1/root:/Docs/a.txt", payload=file_raw())

    ref = run(storage.resolve_target(auth, DRIVE, "Docs/a.txt"))
    assert ref.path == "Docs/a.txt"
    assert ref.name == "a.txt"

    api.route("GET", "/drives/drive-1/root", payload={"id": "root", "folder": {}})
    root = run(storage.resolve_target(auth, DRIVE, "/"))
    assert root.id == "root"
    assert root.path == ""


def test_resolve_target_search_ambiguity(api, run, auth, capsys) -> None:
    api.route("GET", "/drives/drive-1/root/search", payload={
        "value": [
            file_raw(id="r1", name="report"),
            file_raw(id="r2", name="report"),
        ],
    })

    with pytest.raises(SystemExit):
        run(storage.resolve_target(auth, DRIVE, "report"))
    assert "amb: r1" in capsys.readouterr().err


def test_resolve_child_exact_wins_over_partial(api, run, auth, capsys) -> None:
    api.route("GET", "/drives/drive-1/items/folder-1/children", payload={
        "value": [
            {"id": "c1", "name": "Report.docx", "file": {},
             "parentReference": {"path": "/drive/root:/Docs"}},
            {"id": "c2", "name": "Report Final.docx", "file": {},
             "parentReference": {"path": "/drive/root:/Docs"}},
        ],
    })
    api.route("GET", "/drives/drive-1/items/c1", payload=file_raw(id="c1", name="Report.docx"))
    folder = itemref()

    exact = run(storage.resolve_child(auth, DRIVE, folder, "Report.docx", "Report.docx"))
    assert exact.id == "c1"

    with pytest.raises(SystemExit):
        run(storage.resolve_child(auth, DRIVE, folder, "Report", "Report"))
    assert "amb: c1" in capsys.readouterr().err


def test_resolve_full_path_walks_parent_chain(api, run, auth) -> None:
    api.route("GET", "/drives/drive-1/items/wp1", payload={
        "id": "wp1",
        "name": "Docs",
        "folder": {},
        "parentReference": {"id": "wp0"},
    })
    api.route("GET", "/drives/drive-1/items/wp0", payload={"id": "wp0", "name": "root"})

    raw = {"id": "wf1", "name": "a.txt", "file": {}, "parentReference": {"id": "wp1"}}
    assert run(storage.resolve_full_path(auth, raw, "drive-1", "a.txt")) == "Docs/a.txt"
    assert run(storage.resolve_full_path(auth, raw, "drive-1", "a.txt", "given")) == "given"


def test_collect_children_recursive_and_limit(api, run, auth) -> None:
    api.route("GET", "/drives/drive-1/root/children", payload={
        "value": [
            {"id": "sub-1", "name": "Docs", "folder": {},
             "parentReference": {"path": "/drive/root:"}},
            {"id": "f1", "name": "a.txt", "file": {}, "size": 1,
             "parentReference": {"path": "/drive/root:"}},
            {"id": "f2", "name": "b.txt", "file": {}, "size": 1,
             "parentReference": {"path": "/drive/root:"}},
        ],
    })
    api.route("GET", "/drives/drive-1/items/sub-1/children", payload={
        "value": [{"id": "f3", "name": "c.txt", "file": {}, "size": 1,
                   "parentReference": {"path": "/drive/root:/Docs"}}],
    })
    root = itemref(path="", id="root", name="root")

    rows = run(storage.collect_children(auth, root, True, None))
    assert [ref.name for ref, _ in rows] == ["Docs", "a.txt", "b.txt", "c.txt"]
    assert rows[-1][0].path == "Docs/c.txt"

    before = len(api.calls("/items/sub-1/children"))
    limited = run(storage.collect_children(auth, root, True, 2))
    assert [ref.name for ref, _ in limited] == ["Docs", "a.txt"]
    assert len(api.calls("/items/sub-1/children")) == before


def test_collect_children_folder_limit(api, run, auth, monkeypatch) -> None:
    monkeypatch.setattr(storage, "MAX_TRAVERSE_FOLDERS", 1)
    api.route("GET", "/drives/drive-1/root/children", payload={
        "value": [{"id": "sub-1", "name": "Docs", "folder": {},
                   "parentReference": {"path": "/drive/root:"}}],
    })
    api.route("GET", "/drives/drive-1/items/sub-1/children", payload={"value": []})
    root = itemref(path="", id="root", name="root")

    with pytest.raises(SystemExit):
        run(storage.collect_children(auth, root, True, None))


def test_search_storage_escapes_query_and_dedupes(api, run, auth) -> None:
    api.route("GET", "/drives/drive-1/root/search", payload={
        "value": [
            file_raw(id="dup", name="A.txt"),
            file_raw(id="dup", name="A.txt"),
            file_raw(id="other", name="o''Brien.txt"),
        ],
    })
    api.route("GET", "/drives/drive-1/items/folder-1/search", payload={
        "value": [folder_raw(id="folder-1"), file_raw(id="inside", name="x.txt",
                                                      parentReference={"path": "/drive/root:/Docs"})],
    })
    folder = itemref()

    refs = run(storage.search_storage(auth, "drive-1", "o'Brien"))
    assert [r.id for r in refs] == ["dup", "other"]
    request = api.last("/root/search")
    assert "'o''Brien'" in request.url.path

    inside = run(storage.search_storage(auth, "drive-1", "x", folder=folder))
    assert [r.id for r in inside] == ["inside"]
    assert inside[0].path == "Docs/x.txt"
    assert "/drives/drive-1/items/folder-1/search" in api.last("/items/folder-1/search").url.path


def test_storage_rows_mints_sharepoint_token(api, run, auth, monkeypatch) -> None:
    route_personal_drive(api)
    api.route("GET", "/_api/v2.0/drive/oneDrive.recent", payload={
        "value": [{"id": "x"}, {"id": "y"}],
    })
    scopes: list[str] = []

    async def fake_mint(a, scope):
        scopes.append(scope)
        return {"token": "sp-token"}

    monkeypatch.setattr(storage, "mint", fake_mint)

    rows = run(storage.storage_rows(auth, "oneDrive.recent", 1))

    assert rows == [{"id": "x"}]
    assert scopes == ["https://contoso-my.sharepoint.com/.default offline_access"]
    request = api.last("/_api/v2.0/drive/oneDrive.recent")
    assert str(request.url) == (
        "https://contoso-my.sharepoint.com/_api/v2.0/drive/oneDrive.recent"
    )
    assert request.headers["Authorization"] == "Bearer sp-token"


def test_cmd_drives_json(api, run, auth, ns, capsys) -> None:
    api.route("GET", "/me/drives", payload={
        "value": [{"id": "pd", "name": "OneDrive", "driveType": "personal"}],
    })

    run(storage.cmd_drives(auth, ns(team=None, json=True)))

    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["id"] == "pd"
    assert rows[0]["personal"] is True


def test_cmd_recent_files_json(api, run, auth, ns, capsys, monkeypatch) -> None:
    async def fake_rows(a, action, limit=None):
        return [{
            "id": "r1",
            "name": "recent.docx",
            "size": 3,
            "file": {},
            "parentReference": {"path": "/drive/root:/Docs"},
            "lastModifiedDateTime": "2026-12-10T10:00:00Z",
            "shared": {"sharedBy": {"user": {"displayName": "Ada"}}},
        }]

    monkeypatch.setattr(storage, "storage_rows", fake_rows)

    run(storage.cmd_recent_files(auth, ns(limit=50, json=True)))

    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["name"] == "recent.docx"
    assert rows[0]["path"] == "Docs/recent.docx"
    assert rows[0]["source"] == "recent"
    assert rows[0]["sharedBy"] == "Ada"
    assert rows[0]["downloadable"] is True


def test_cmd_shared_files_json(api, run, auth, ns, capsys, monkeypatch) -> None:
    async def fake_rows(a, action, limit=None):
        return [{
            "id": "s1",
            "remoteItem": {
                "id": "s2",
                "name": "Shared.docx",
                "size": 7,
                "file": {},
                "parentReference": {"path": "/drive/root:/Team"},
                "shared": {"sharedBy": {"user": {"email": "b@example.com"}}},
            },
        }]

    monkeypatch.setattr(storage, "storage_rows", fake_rows)

    run(storage.cmd_shared_files(auth, ns(limit=50, json=True)))

    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["id"] == "s2"
    assert rows[0]["path"] == "Team/Shared.docx"
    assert rows[0]["source"] == "shared"
    assert rows[0]["sharedBy"] == "b@example.com"
    assert rows[0]["remote"] is True


def test_cmd_file_info_validation_and_json(api, run, auth, ns, capsys) -> None:
    with pytest.raises(SystemExit):
        run(storage.cmd_file_info(auth, ns(item="x", target="y", team=None, drive=None,
                                          json=True)))
    with pytest.raises(SystemExit):
        run(storage.cmd_file_info(auth, ns(item=None, target="", team=None, drive=None,
                                          json=True)))

    route_personal_drive(api)
    api.route("GET", "/drives/drive-1/root:/Docs/a.txt", payload=file_raw())

    run(storage.cmd_file_info(auth, ns(item=None, target="Docs/a.txt", team=None,
                                       drive=None, json=True)))

    row = json.loads(capsys.readouterr().out)
    assert row["name"] == "a.txt"
    assert row["path"] == "Docs/a.txt"
    assert row["drive"] == "OneDrive"
    assert row["type"] == "file"
    assert row["downloadable"] is True


def test_cmd_download_streams_download_url(api, run, auth, ns, capsys, tmp_path) -> None:
    route_personal_drive(api)
    api.route("GET", "/drives/drive-1/root:/a.txt", payload=file_raw(
        **{"@microsoft.graph.downloadUrl": "https://contoso.sharepoint.com/dl/a"}))
    api.route("GET", "/dl/a", text="hello")
    api.route("GET", "/drives/drive-1/root:/blocked.txt", payload=file_raw(
        name="blocked.txt", currentUserRole={"blocksDownload": True}))

    run(storage.cmd_download(auth, ns(item=None, target="a.txt", team=None, drive=None,
                                      out=str(tmp_path), json=True)))

    row = json.loads(capsys.readouterr().out)
    assert row["file"] == str(tmp_path / "a.txt")
    assert row["bytes"] == 5
    assert row["sha256"] == hashlib.sha256(b"hello").hexdigest()
    assert row["status"] == 200
    assert row["driveId"] == "drive-1"
    assert (tmp_path / "a.txt").read_bytes() == b"hello"

    with pytest.raises(SystemExit):
        run(storage.cmd_download(auth, ns(item=None, target="blocked.txt", team=None,
                                          drive=None, out=str(tmp_path), json=True)))


def test_download_graph_content_does_not_leak_bearer(api, run, auth, tmp_path) -> None:
    api.route("GET", "/drives/drive-1/items/item-1/content", status=302, headers={
        "location": "https://contoso.sharepoint.com/dl/x",
    })
    api.route("GET", "/dl/x", text="hello")
    ref = ItemRef("item-1", "a.txt", "drive-1", "a.txt", "file", 5, "", "", "", False)

    status, count, digest = run(storage.download_graph_content(auth, DRIVE, ref,
                                                               tmp_path / "a.txt"))

    assert (status, count) == (200, 5)
    assert digest == hashlib.sha256(b"hello").hexdigest()
    assert api.calls("/content")[0].headers["Authorization"].startswith("Bearer ")
    assert api.last("/dl/x").headers.get("Authorization") is None
    assert (tmp_path / "a.txt").read_bytes() == b"hello"


def test_stream_to_rejects_untrusted_redirect(api, run, tmp_path) -> None:
    api.route("GET", "/dl/bad", status=302, headers={
        "location": "https://evil.example.com/payload",
    })

    with pytest.raises(SystemExit):
        run(storage.stream_to("https://contoso.sharepoint.com/dl/bad",
                              tmp_path / "bad.bin", 5))

    assert not (tmp_path / "bad.bin").exists()
    assert not [r for r in api.requests if "evil.example.com" in str(r.url)]


def test_stream_to_size_mismatch_is_atomic(api, run, tmp_path) -> None:
    api.route("GET", "/dl/short", text="hi")

    with pytest.raises(SystemExit):
        run(storage.stream_to("https://contoso.sharepoint.com/dl/short",
                              tmp_path / "short.bin", 5))

    assert not (tmp_path / "short.bin").exists()
    assert list(tmp_path.glob(".*.part")) == []


def test_cmd_upload_small_put(api, run, auth, ns, capsys, tmp_path) -> None:
    local = tmp_path / "a.txt"
    local.write_bytes(b"hello")
    route_personal_drive(api)
    api.route("GET", "/drives/drive-1/root", payload={"id": "root-1", "folder": {}})
    api.route("PUT", "/root:/a.txt", status=201, payload={
        "id": "new-1", "name": "a.txt", "file": {},
    })

    run(storage.cmd_upload(auth, ns(local=str(local), destination="", name=None,
                                    team=None, drive=None, conflict="fail",
                                    chunk_size=None, json=True)))

    row = json.loads(capsys.readouterr().out)
    assert row == {"status": 201, "method": "simple", "chunks": 1, "id": "new-1",
                   "name": "a.txt", "size": 5, "path": "a.txt", "driveId": "drive-1"}
    put = api.last("/root:/a.txt")
    assert put.method == "PUT"
    assert put.content == b"hello"
    assert put.headers["Content-Type"] == "application/octet-stream"
    assert put.url.params["@microsoft.graph.conflictBehavior"] == "fail"


def test_upload_large_session_shapes_and_cancel(api, run, auth, tmp_path) -> None:
    good = tmp_path / "big.bin"
    good.write_bytes(b"0123456789")
    api.route("POST", "big.bin", payload={
        "uploadUrl": "https://contoso.sharepoint.com/session/good",
    })
    api.route("PUT", "/session/good", status=201, payload={
        "id": "big-1", "name": "big.bin", "file": {},
    })

    ref, status, chunks = run(storage.upload_large(auth, DRIVE, "Docs", "big.bin",
                                                   good, "replace", 10))

    assert (ref.id, ref.path, status, chunks) == ("big-1", "Docs/big.bin", 201, 1)
    create = api.last("big.bin")
    assert create.method == "POST"
    assert create.url.path.endswith("/root:/Docs/big.bin:/createUploadSession")
    assert json.loads(create.content) == {
        "item": {"name": "big.bin", "@microsoft.graph.conflictBehavior": "replace"},
    }
    put = api.last("/session/good")
    assert put.headers["Content-Range"] == "bytes 0-9/10"
    assert put.content == b"0123456789"

    bad = tmp_path / "bad.bin"
    bad.write_bytes(b"0123456789")
    api.route("POST", "bad.bin", payload={
        "uploadUrl": "https://contoso.sharepoint.com/session/bad",
    })
    api.route("PUT", "/session/bad", status=202, payload={"nextExpectedRanges": []})
    api.route("DELETE", "/session/bad", status=204)

    with pytest.raises(SystemExit):
        run(storage.upload_large(auth, DRIVE, "Docs", "bad.bin", bad, "fail", 10))
    assert next(r for r in api.requests if r.method == "DELETE").url.path == "/session/bad"


def test_cmd_upload_rejects_invalid_conflict_and_chunk() -> None:
    with pytest.raises(SystemExit):
        storage.conflict_value("overwrite")
    assert storage.conflict_value("rename") == "rename"
    with pytest.raises(SystemExit):
        storage.chunk_value(1000)
    with pytest.raises(SystemExit):
        storage.chunk_value(storage.UPLOAD_CHUNK_MAX)
    assert storage.chunk_value(storage.UPLOAD_ALIGN) == storage.UPLOAD_ALIGN


def test_cmd_mkdir_posts_folder(api, run, auth, ns, capsys) -> None:
    route_personal_drive(api)
    api.route("GET", "/drives/drive-1/root:/Docs", payload=folder_raw())
    api.route("POST", "/drives/drive-1/items/folder-1/children", status=201,
              payload={"id": "new-folder", "name": "New"})

    run(storage.cmd_mkdir(auth, ns(path="Docs/New", team=None, drive=None,
                                   conflict="rename", json=True)))

    row = json.loads(capsys.readouterr().out)
    assert row == {"status": 201, "id": "new-folder", "name": "New",
                   "path": "Docs/New", "driveId": "drive-1"}
    post = api.last("/items/folder-1/children")
    assert post.method == "POST"
    assert json.loads(post.content) == {
        "name": "New", "folder": {},
        "@microsoft.graph.conflictBehavior": "rename",
    }


def test_cmd_rename_and_move_patch(api, run, auth, ns, capsys) -> None:
    route_personal_drive(api)
    api.route("GET", "/drives/drive-1/root:/a.txt", payload=file_raw(id="item-1"))
    api.route("PATCH", "/drives/drive-1/items/item-1", payload={
        "id": "item-1", "name": "b.txt", "file": {},
    })
    api.route("GET", "/drives/drive-1/root:/b.txt", payload=file_raw(id="item-2", name="b.txt"))
    api.route("GET", "/drives/drive-1/root:/Archive", payload=folder_raw(
        id="folder-arch", name="Archive"))
    api.route("PATCH", "/drives/drive-1/items/item-2", payload={
        "id": "item-2", "name": "b.txt",
        "parentReference": {"path": "/drive/root:/Archive"},
    })

    run(storage.cmd_rename_file(auth, ns(target="a.txt", new_name="b.txt", team=None,
                                         drive=None, json=True)))
    renamed = json.loads(capsys.readouterr().out)
    assert renamed == {"status": 200, "id": "item-1", "name": "b.txt",
                       "from": "a.txt", "driveId": "drive-1"}
    rename_patch = api.last("/items/item-1")
    assert rename_patch.method == "PATCH"
    assert json.loads(rename_patch.content) == {"name": "b.txt"}

    run(storage.cmd_move_file(auth, ns(target="b.txt", destination="Archive", name=None,
                                       team=None, drive=None, json=True)))
    moved = json.loads(capsys.readouterr().out)
    assert moved == {"status": 200, "id": "item-2", "name": "b.txt",
                     "path": "Archive/b.txt", "driveId": "drive-1"}
    move_patch = api.last("/items/item-2")
    assert json.loads(move_patch.content) == {"parentReference": {"id": "folder-arch"}}


def test_cmd_copy_and_delete(api, run, auth, ns, capsys) -> None:
    route_personal_drive(api)
    api.route("GET", "/drives/drive-1/root:/a.txt", payload=file_raw(id="item-1"))
    api.route("GET", "/drives/drive-1/root:/Archive", payload=folder_raw(
        id="folder-arch", name="Archive"))
    api.route("POST", "/drives/drive-1/items/item-1/copy", status=202, headers={
        "Location": "https://contoso.sharepoint.com/copy/1",
    })
    api.route("GET", "/copy/1", payload={
        "id": "copied-1", "status": "completed", "resourceId": "copied-1",
    })
    api.route("DELETE", "/drives/drive-1/items/item-1", status=204)

    run(storage.cmd_copy_file(auth, ns(target="a.txt", destination="Archive", name=None,
                                       team=None, drive=None, conflict="fail",
                                       json=True)))
    copied = json.loads(capsys.readouterr().out)
    assert copied == {"status": "completed", "code": 202, "id": "item-1",
                      "resourceId": "copied-1", "name": "a.txt", "driveId": "drive-1"}
    post = api.last("/items/item-1/copy")
    assert post.method == "POST"
    assert post.url.params["@microsoft.graph.conflictBehavior"] == "fail"
    assert json.loads(post.content) == {
        "parentReference": {"driveId": "drive-1", "id": "folder-arch"},
    }
    assert api.last("/copy/1").headers.get("Authorization") is None

    run(storage.cmd_delete_file(auth, ns(target="a.txt", team=None, drive=None,
                                         if_match="etag-7", json=True)))
    deleted = json.loads(capsys.readouterr().out)
    assert deleted == {"status": 204, "id": "item-1", "name": "a.txt",
                       "driveId": "drive-1"}
    delete = api.last("/items/item-1")
    assert delete.method == "DELETE"
    assert delete.headers["If-Match"] == "etag-7"


def test_cmd_files_list_search_download(api, run, auth, ns, capsys, tmp_path) -> None:
    route_team(api)
    api.route("GET", "/drives/drive-1/root/children", payload={
        "value": [file_raw(id="f1", name="a.txt"), folder_raw()],
    })
    api.route("GET", "/drives/drive-1/root:/Docs", payload=folder_raw())
    api.route("GET", "/drives/drive-1/items/folder-1/search", payload={
        "value": [file_raw(id="sr1", name="report.docx",
                           parentReference={"path": "/drive/root:/Docs"})],
    })
    api.route("GET", "/drives/drive-1/root:/a.txt", payload=file_raw(
        **{"@microsoft.graph.downloadUrl": "https://contoso.sharepoint.com/dl/a"}))
    api.route("GET", "/dl/a", text="hello")
    api.route("GET", "/drives/drive-1/root", payload={"id": "root", "folder": {}})

    run(storage.cmd_files(auth, ns(team="Class A", path="", drive=None, get=None,
                                   out=None, recursive=False, search=None,
                                   limit=None, json=True)))
    rows = json.loads(capsys.readouterr().out)
    assert [(row["name"], row["type"]) for row in rows] == [
        ("a.txt", "file"), ("Docs", "dir"),
    ]
    assert "path" not in rows[0]

    run(storage.cmd_files(auth, ns(team="Class A", path="Docs", drive=None, get=None,
                                   out=None, recursive=False, search="rep",
                                   limit=None, json=True)))
    found = json.loads(capsys.readouterr().out)
    assert found[0]["name"] == "report.docx"
    assert found[0]["path"] == "Docs/report.docx"

    dest = tmp_path / "got.bin"
    run(storage.cmd_files(auth, ns(team="Class A", path="", drive=None, get="a.txt",
                                   out=str(dest), recursive=False, search=None,
                                   limit=None, json=False)))
    assert f"{dest} (5 bytes)" in capsys.readouterr().out
    assert dest.read_bytes() == b"hello"
