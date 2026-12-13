from enum import StrEnum


class Role(StrEnum):
    ADMIN = "admin"
    MANAGER = "manager"
    MARKETER = "marketer"
    VIEWER = "viewer"


class Channel(StrEnum):
    EMAIL = "email"
    SMS = "sms"
    PUSH = "push"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    DEAD_LETTER = "dead_letter"
    CANCELLED = "cancelled"


WRITE_ROLES = (Role.ADMIN, Role.MANAGER, Role.MARKETER)
AUTH_WINDOW_SECONDS = 60
MAX_PAGE_SIZE = 200
