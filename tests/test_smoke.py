import pytest

from teams_cli import core
from teams_cli.calendar import local_stamp


def test_mock_transport_roundtrip(api, run, auth) -> None:
    api.route("GET", "/me/joinedTeams", payload={
        "value": [{"id": "team-1", "displayName": "Class A"}],
    })

    team = run(core.resolve_team(auth, "class a"))

    assert team["id"] == "team-1"
    request = api.last("/me/joinedTeams")
    assert request.headers["Authorization"].startswith("Bearer ")


def test_local_stamp_converts_utc() -> None:
    stamped = local_stamp({"dateTime": "2026-12-10T22:00:00", "timeZone": "UTC"})

    assert stamped.startswith("2026-12-10")


def test_die_exits() -> None:
    with pytest.raises(SystemExit):
        core.die("boom")
