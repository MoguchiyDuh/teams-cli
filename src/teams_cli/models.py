from dataclasses import dataclass


@dataclass(frozen=True)
class DriveRef:
    id: str
    name: str
    drive_type: str
    web_url: str
    team: str


@dataclass(frozen=True)
class ItemRef:
    id: str
    name: str
    drive_id: str
    path: str
    kind: str
    size: int
    modified: str
    web_url: str
    download_url: str
    remote: bool
    blocked: bool = False

