import argparse
import json
import sys
import urllib.parse
from pathlib import Path
from typing import Any

from .core import (
    EDU_BASE,
    GRAPH_BASE,
    RECURSIVE_LIMIT,
    SCOPE_EDU,
    SMALL_UPLOAD_LIMIT,
    UPLOAD_CHUNK,
    die,
    fold,
    get_json,
    graph_ok,
    http_full,
    limit_value,
    quote_segment,
    token,
    transfer_link,
    trusted_service_link,
)
from .storage import cancel_upload, conflict_value, remote_name, upload_chunk
from .teams import strip_html


async def edu_page(a: dict[str, Any], path: str, limit: int | None = None,
             scope: str | None = None) -> list[dict[str, Any]]:
    url = f"{EDU_BASE}{path}"
    headers = {"Authorization": f"Bearer {await token(a, 'edu', SCOPE_EDU)}",
               "Accept": "application/json"}
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    current: str | None = url
    while current:
        if current != url:
            current = trusted_service_link(current, url, "/api/v1.0/edu/")
        if current in seen:
            die("paging loop detected")
        seen.add(current)
        body = await get_json(current, headers, scope)
        page = body.get("value", [])
        if not isinstance(page, list):
            die("unexpected education collection shape")
        rows.extend(x for x in page if isinstance(x, dict))
        if limit is not None and len(rows) >= limit:
            return rows[:limit]
        link = body.get("@odata.nextLink")
        current = link if isinstance(link, str) and link else None
    return rows


async def edu_get(a: dict[str, Any], path: str, scope: str | None = None) -> dict[str, Any]:
    return await get_json(f"{EDU_BASE}{path}",
                    {"Authorization": f"Bearer {await token(a, 'edu', SCOPE_EDU)}",
                     "Accept": "application/json"}, scope)


async def edu_call(a: dict[str, Any], path: str, method: str = "GET", payload: Any = None,
             ok: tuple[int, ...] = (200, 201, 202, 204)) -> tuple[int, Any]:
    headers = {"Authorization": f"Bearer {await token(a, 'edu', SCOPE_EDU)}",
               "Accept": "application/json"}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode()
    st, _, body = await http_full(f"{EDU_BASE}{path}", headers, data, method)
    parsed: Any = None
    if body:
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = None
    if st not in ok:
        detail = ""
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict):
                detail = f" {err.get('code', '')}: {str(err.get('message', ''))[:200]}"
        die(f"education request failed: {st}{detail}")
    return st, parsed


async def edu_classes(a: dict[str, Any]) -> list[dict[str, Any]]:
    return await edu_page(a, "/me/classes?$top=100")


async def class_names(a: dict[str, Any]) -> dict[str, str]:
    return {str(c.get("id") or ""): str(c.get("name") or c.get("displayName") or "")
            for c in await edu_classes(a)}


async def resolve_assignment(a: dict[str, Any], sel: str) -> dict[str, Any]:
    rows = await edu_page(a, "/me/work?$top=100&$expand=submissions", RECURSIVE_LIMIT)
    target = fold(sel)
    exact = [w for w in rows if sel == str(w.get("id") or "")]
    if exact:
        return exact[0]
    folded = [w for w in rows if target == fold(str(w.get("displayName") or ""))]
    hits = folded or [w for w in rows if target in fold(str(w.get("displayName") or ""))]
    if not hits:
        die(f"assignment not found: {sel}")
    if len(hits) > 1:
        for w in hits:
            due = str(w.get("dueDateTime") or "")[:10]
            print(f"amb: {w.get('id')}  {due}  {w.get('displayName', '')}", file=sys.stderr)
        die("matches multiple assignments, be specific")
    return hits[0]


SUBMISSION_EXPAND = ("$expand=resources($expand=dependentResources),"
                     "submittedResources($expand=dependentResources),outcomes")


def submission_path(class_id: str, assignment_id: str) -> str:
    return (f"/classes/{quote_segment(class_id)}/assignments/"
            f"{quote_segment(assignment_id)}/submissions")


async def own_submission(a: dict[str, Any], class_id: str, assignment_id: str) -> dict[str, Any]:
    rows = await edu_page(a, f"{submission_path(class_id, assignment_id)}?$top=10&{SUBMISSION_EXPAND}",
                    10, f"class {class_id} assignment {assignment_id}")
    if not rows:
        die("this assignment has no submission")
    return rows[0]


async def assignment_detail(a: dict[str, Any], class_id: str, assignment_id: str) -> dict[str, Any]:
    return await edu_get(a, f"/classes/{quote_segment(class_id)}/assignments/"
                      f"{quote_segment(assignment_id)}?$expand=resources,categories,rubric",
                   f"class {class_id} assignment {assignment_id}")


def outcome_lines(submission: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for outcome in submission.get("outcomes") or []:
        if not isinstance(outcome, dict):
            continue
        points = outcome.get("points")
        if points is None:
            points = outcome.get("publishedPoints")
        feedback = outcome.get("feedback") or outcome.get("publishedFeedback")
        if isinstance(feedback, dict):
            text = strip_html(str((feedback.get("feedback") or {}).get("content")
                                  or feedback.get("content") or ""))
            if text:
                lines.append(text)
        if points is not None:
            lines.append(f"points: {points}")
    return lines


def resource_rows(work: dict[str, Any], key: str = "resources") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for entry in work.get(key) or []:
        if not isinstance(entry, dict):
            continue
        res = entry.get("resource") if isinstance(entry.get("resource"), dict) else {}
        rows.append({
            "id": str(entry.get("id") or res.get("id") or ""),
            "name": str(res.get("displayName") or ""),
            "fileUrl": str(res.get("fileUrl") or ""),
            "type": str(res.get("@odata.type") or ""),
            "status": str(entry.get("status") or ""),
        })
    return rows


async def cmd_classes(a: dict[str, Any], args: argparse.Namespace) -> None:
    rows = await edu_classes(a)
    out = [{"id": c.get("id"), "name": c.get("name") or c.get("displayName"),
            "role": c.get("role"), "status": c.get("status"), "isTeams": c.get("isTeams")}
           for c in rows]
    if args.json:
        print(json.dumps(out, indent=1))
        return
    for c in out:
        print(f"{c['id']!s:36}  {c['name'] or ''!s:40}  {c['role'] or ''!s}")


async def cmd_assignments(a: dict[str, Any], args: argparse.Namespace) -> None:
    limit = limit_value(args.limit)
    qs = urllib.parse.urlencode({"$top": str(min(limit or 100, 100)),
                                 "$orderby": "dueDateTime desc"})
    rows = await edu_page(a, f"/me/work?{qs}", limit)
    if args.classes:
        names = await class_names(a)
        for x in rows:
            x["_class"] = names.get(x.get("classId", "")) or "left class"
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for x in rows:
        due = str(x.get("dueDateTime", ""))[:10] or "----------"
        cls = f"  [{x.get('_class', '')[:32]}]" if args.classes else ""
        mark = "*" if x.get("isCompleted") else " "
        print(f"{due}  {mark}[{x.get('status', '?'):8}]  {x.get('displayName', '')[:60]}{cls}")


async def cmd_assignment(a: dict[str, Any], args: argparse.Namespace) -> None:
    work = await resolve_assignment(a, args.selector)
    class_id = str(work.get("classId") or "")
    assignment_id = str(work.get("id") or "")
    detail = await assignment_detail(a, class_id, assignment_id)
    submission = await own_submission(a, class_id, assignment_id)
    name = (await class_names(a)).get(class_id, class_id)
    resources = resource_rows(detail)
    submitted = resource_rows(submission, "submittedResources")
    instructions = strip_html(str(((detail.get("instructions") or {}).get("content")) or ""))
    rubric = detail.get("rubric") if isinstance(detail.get("rubric"), dict) else None
    out = {
        "id": assignment_id,
        "classId": class_id,
        "class": name,
        "displayName": detail.get("displayName"),
        "status": detail.get("status"),
        "instructions": instructions,
        "dueDateTime": detail.get("dueDateTime"),
        "closeDateTime": detail.get("closeDateTime"),
        "allowLateSubmissions": detail.get("allowLateSubmissions"),
        "allowStudentsToUndoTurnIn": detail.get("allowStudentsToUndoTurnIn"),
        "webUrl": detail.get("webUrl"),
        "resources": resources,
        "rubric": rubric,
        "submission": {
            "id": submission.get("id"),
            "status": submission.get("status"),
            "submittedDateTime": submission.get("submittedDateTime"),
            "returnedDateTime": submission.get("returnedDateTime"),
            "resources": resource_rows(submission),
            "submittedResources": submitted,
            "outcomes": submission.get("outcomes") or [],
            "webUrl": submission.get("webUrl"),
        },
    }
    if args.json:
        print(json.dumps(out, indent=1))
        return
    print(f"class:      {name}")
    print(f"assignment: {detail.get('displayName', '')} ({assignment_id})")
    print(f"due:        {str(detail.get('dueDateTime') or '')[:16].replace('T', ' ')}")
    print(f"status:     {detail.get('status', '')}")
    print(f"submission: {submission.get('status', '')}"
          f"{'  ' + str(submission.get('submittedDateTime'))[:16].replace('T', ' ') if submission.get('submittedDateTime') else ''}")
    if instructions:
        print()
        print(instructions)
    if resources:
        print()
        print("resources:")
        for r in resources:
            print(f"  {r['id']}  {r['name']}")
    if rubric:
        rubric_name = rubric.get("displayName") or "rubric"
        print()
        print(f"rubric: {rubric_name}")
        for level in rubric.get("levels") or []:
            if isinstance(level, dict):
                label = level.get("displayName") or ""
                desc = strip_html(str((level.get("description") or {}).get("content") or ""))
                print(f"  {label}" + (f": {desc}" if desc else ""))
    feedback = outcome_lines(submission)
    if feedback:
        print()
        print("feedback:")
        for line in feedback:
            print(f"  {line}")
    if submitted:
        print()
        print("turned in:")
        for r in submitted:
            print(f"  {r['id']}  {r['name']}")
    if detail.get("webUrl"):
        print()
        print(f"web: {detail['webUrl']}")


async def cmd_submission(a: dict[str, Any], args: argparse.Namespace) -> None:
    work = await resolve_assignment(a, args.selector)
    class_id = str(work.get("classId") or "")
    assignment_id = str(work.get("id") or "")
    submission = await own_submission(a, class_id, assignment_id)
    out = {
        "assignmentId": assignment_id,
        "classId": class_id,
        "displayName": work.get("displayName"),
        "id": submission.get("id"),
        "status": submission.get("status"),
        "submittedDateTime": submission.get("submittedDateTime"),
        "returnedDateTime": submission.get("returnedDateTime"),
        "resourcesFolderUrl": submission.get("resourcesFolderUrl"),
        "webUrl": submission.get("webUrl"),
        "resources": resource_rows(submission),
        "submittedResources": resource_rows(submission, "submittedResources"),
        "outcomes": submission.get("outcomes") or [],
    }
    if args.json:
        print(json.dumps(out, indent=1))
        return
    print(f"assignment: {work.get('displayName', '')} ({assignment_id})")
    print(f"submission: {submission.get('id', '')}")
    print(f"status:     {submission.get('status', '')}")
    print(f"turned in:  {str(submission.get('submittedDateTime') or '')[:16].replace('T', ' ')}")
    if submission.get("returnedDateTime"):
        print(f"returned:   {str(submission.get('returnedDateTime'))[:16].replace('T', ' ')}")
    for label, key in (("working", "resources"), ("turned in", "submittedResources")):
        rows = resource_rows(submission, key)
        if rows:
            print()
            print(f"{label}:")
            for r in rows:
                print(f"  {r['id']}  {r['name']}")
    for line in outcome_lines(submission):
        print(f"feedback:   {line}")


async def cmd_turn_in(a: dict[str, Any], args: argparse.Namespace) -> None:
    work = await resolve_assignment(a, args.selector)
    class_id = str(work.get("classId") or "")
    assignment_id = str(work.get("id") or "")
    submission = await own_submission(a, class_id, assignment_id)
    submission_id = str(submission.get("id") or "")
    if not submission_id:
        die("no submission for this assignment")
    st, raw = await edu_call(a, f"{submission_path(class_id, assignment_id)}/"
                          f"{quote_segment(submission_id)}/submit", "POST", ok=(200, 202, 204))
    status = str((raw or {}).get("status") or "") if isinstance(raw, dict) else ""
    if args.json:
        print(json.dumps({"status": st, "assignmentId": assignment_id,
                          "submissionId": submission_id, "state": status}, indent=1))
        return
    print(f"turned in {work.get('displayName', '')}")


async def cmd_undo_turn_in(a: dict[str, Any], args: argparse.Namespace) -> None:
    work = await resolve_assignment(a, args.selector)
    class_id = str(work.get("classId") or "")
    assignment_id = str(work.get("id") or "")
    submission = await own_submission(a, class_id, assignment_id)
    submission_id = str(submission.get("id") or "")
    if not submission_id:
        die("no submission for this assignment")
    st, raw = await edu_call(a, f"{submission_path(class_id, assignment_id)}/"
                          f"{quote_segment(submission_id)}/unsubmit", "POST", ok=(200, 202, 204))
    status = str((raw or {}).get("status") or "") if isinstance(raw, dict) else ""
    if args.json:
        print(json.dumps({"status": st, "assignmentId": assignment_id,
                          "submissionId": submission_id, "state": status}, indent=1))
        return
    print(f"undid turn-in for {work.get('displayName', '')}")


def edu_folder_ref(url: str) -> tuple[str, str]:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or (parts.hostname or "").lower() != "graph.microsoft.com":
        die("untrusted assignment folder link")
    if parts.query or parts.fragment:
        die("untrusted assignment folder link")
    segs = [urllib.parse.unquote(p) for p in parts.path.split("/") if p]
    if len(segs) != 5 or segs[0] != "v1.0" or segs[1] != "drives" or segs[3] != "items":
        die("untrusted assignment folder link")
    if any(s in (".", "..") for s in segs):
        die("untrusted assignment folder link")
    return segs[2], segs[4]


async def upload_into_folder(a: dict[str, Any], drive_id: str, folder_id: str, name: str,
                       local: Path, conflict: str) -> dict[str, Any]:
    endpoint = (f"/drives/{quote_segment(drive_id)}/items/{quote_segment(folder_id)}"
                f":/{quote_segment(name)}")
    total = local.stat().st_size
    if total <= SMALL_UPLOAD_LIMIT:
        st, _, raw = await graph_ok(a, f"{endpoint}:/content"
                                 f"?@microsoft.graph.conflictBehavior={conflict}",
                              "PUT", data=local.read_bytes(),
                              headers={"Content-Type": "application/octet-stream"},
                              ok=(200, 201))
        return raw if isinstance(raw, dict) else {}
    st, _, raw = await graph_ok(a, f"{endpoint}:/createUploadSession", "POST",
                          {"item": {"name": name,
                                    "@microsoft.graph.conflictBehavior": conflict}}, ok=(200,))
    upload_url = str((raw or {}).get("uploadUrl") or "") if isinstance(raw, dict) else ""
    if not upload_url:
        die("upload session returned no url")
    upload_url = transfer_link(upload_url)
    offset = 0
    try:
        with local.open("rb") as f:
            while offset < total:
                f.seek(offset)
                data = f.read(min(UPLOAD_CHUNK, total - offset))
                if not data:
                    die("local file ended before upload completed")
                st, parsed, _ = await upload_chunk(upload_url, data, offset, total)
                if st in (200, 201):
                    return parsed if isinstance(parsed, dict) else {}
                ranges = parsed.get("nextExpectedRanges") if isinstance(parsed, dict) else None
                first = str(ranges[0]).split("-")[0] if isinstance(ranges, list) and ranges else ""
                if not first.isdigit():
                    die("upload session returned no progress")
                nxt = int(first)
                if nxt <= offset or nxt > total:
                    die("upload session returned invalid progress")
                offset = nxt
        die("upload session ended without an item")
    except BaseException:
        await cancel_upload(upload_url)
        raise


async def cmd_attach_work(a: dict[str, Any], args: argparse.Namespace) -> None:
    work = await resolve_assignment(a, args.selector)
    class_id = str(work.get("classId") or "")
    assignment_id = str(work.get("id") or "")
    submission = await own_submission(a, class_id, assignment_id)
    submission_id = str(submission.get("id") or "")
    if not submission_id:
        die("no submission for this assignment")
    folder_url = str(submission.get("resourcesFolderUrl")
                     or submission.get("resourcesRootFolderUrl") or "")
    if not folder_url:
        die("submission resources folder unavailable")
    drive_id, folder_id = edu_folder_ref(folder_url)
    local = Path(args.file)
    if not local.is_file():
        die(f"local file not found: {args.file}")
    name = remote_name(args.name if args.name is not None else local.name)
    item = await upload_into_folder(a, drive_id, folder_id, name, local, conflict_value(args.conflict))
    item_id = str(item.get("id") or "")
    if not item_id:
        die("upload returned no item")
    file_url = f"{GRAPH_BASE}/drives/{quote_segment(drive_id)}/items/{quote_segment(item_id)}"
    payload = {"resource": {
        "@odata.type": "#microsoft.education.assignments.api.educationFileResource",
        "fileUrl": file_url,
        "displayName": name,
    }}
    st, created = await edu_call(a, f"{submission_path(class_id, assignment_id)}/"
                              f"{quote_segment(submission_id)}/resources",
                           "POST", payload, ok=(200, 201))
    resource_id = str((created or {}).get("id") or "") if isinstance(created, dict) else ""
    if args.json:
        print(json.dumps({"status": st, "assignmentId": assignment_id,
                          "submissionId": submission_id, "resourceId": resource_id,
                          "name": name, "bytes": local.stat().st_size}, indent=1))
        return
    print(f"attached {name} to {work.get('displayName', '')}")


async def cmd_remove_work(a: dict[str, Any], args: argparse.Namespace) -> None:
    work = await resolve_assignment(a, args.selector)
    class_id = str(work.get("classId") or "")
    assignment_id = str(work.get("id") or "")
    submission = await own_submission(a, class_id, assignment_id)
    submission_id = str(submission.get("id") or "")
    if not submission_id:
        die("no submission for this assignment")
    rows = resource_rows(submission)
    target = fold(args.resource)
    exact = [r for r in rows if args.resource == r["id"]]
    if exact:
        hits = exact
    else:
        folded = [r for r in rows if target == fold(r["name"])]
        hits = folded or [r for r in rows if target in fold(r["name"])]
    if not hits:
        die(f"submission resource not found: {args.resource}")
    if len(hits) > 1:
        for r in hits:
            print(f"amb: {r['id']}  {r['name']}", file=sys.stderr)
        die("matches multiple submission resources, be specific")
    resource_id = hits[0]["id"]
    st, _ = await edu_call(a, f"{submission_path(class_id, assignment_id)}/"
                        f"{quote_segment(submission_id)}/resources/{quote_segment(resource_id)}",
                     "DELETE", ok=(200, 204))
    if args.json:
        print(json.dumps({"status": st, "assignmentId": assignment_id,
                          "submissionId": submission_id,
                          "resourceId": resource_id}, indent=1))
        return
    print(f"removed {hits[0]['name']} from {work.get('displayName', '')}")
