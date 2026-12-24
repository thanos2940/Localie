"""Typed Pydantic v2 request schemas for Localie server write endpoints."""
from __future__ import annotations

import math
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from ..core import glossary, tasks, tm

MAX_PROVIDER_TEST_TIMEOUT = 10.0
DEFAULT_PROVIDER_TEST_TIMEOUT = 8.0

GlossaryStatus = Literal["candidate", "proposed", "approved", "rejected"]
GlossaryBulkAction = Literal["delete", "approve_all_proposed", "candidate", "proposed", "approved", "rejected"]
UnitsBulkAction = Literal[
    "approve",
    "reset",
    "skip",
    "unskip",
    "replace",
    "pretranslate",
    "dismiss_warnings",
    "restore_warnings",
    "add_labels",
    "remove_labels",
]
PretranslateConflictMode = Literal["fill_empty", "overwrite_unapproved"]


def _require_int_list(value: Any) -> list[int]:
    if not isinstance(value, list):
        raise ValueError("must be a list of integers")
    for item in value:
        if not isinstance(item, int) or isinstance(item, bool):
            raise ValueError("must contain only non-boolean integers")
    return value


def _require_str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ValueError("must be a list of strings")
    for item in value:
        if not isinstance(item, str):
            raise ValueError("must contain only strings")
    return value


StrictIntList = Annotated[list[StrictInt], BeforeValidator(_require_int_list)]
StrictStrList = Annotated[list[StrictStr], BeforeValidator(_require_str_list)]


class ProviderTestRequest(BaseModel):
    """Request body for ``POST /api/providers/test``."""

    provider: StrictStr | None = None
    kind: StrictStr | None = None
    timeout: float | None = None
    api_key: StrictStr | None = None        # typed but not saved yet; used for this one test only
    base_url: StrictStr | None = None

    @field_validator("timeout", mode="before")
    @classmethod
    def _validate_timeout(cls, value: Any) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("timeout must be a finite positive number")
        fval = float(value)
        if not math.isfinite(fval) or fval <= 0:
            raise ValueError("timeout must be a finite positive number")
        return min(fval, MAX_PROVIDER_TEST_TIMEOUT)

    @property
    def normalized_provider(self) -> str:
        return (self.provider or "all").strip().lower() or "all"

    @property
    def normalized_kind(self) -> str:
        return (self.kind or "").strip().lower()

    @property
    def effective_timeout(self) -> float:
        return self.timeout if self.timeout is not None else DEFAULT_PROVIDER_TEST_TIMEOUT


class DocPutRequest(BaseModel):
    """Request body for ``PUT /api/p/{slug}/docs/{name}``."""

    text: StrictStr = ""


class BulkUnitsFilter(BaseModel):
    """Filter object for ``POST /api/p/{slug}/units/bulk``.

    An unknown key is refused: ignoring it would change more strings than the filter means."""

    model_config = ConfigDict(extra="forbid")

    status: StrictStr | None = None
    kind: StrictStr | None = None
    q: StrictStr | None = None
    field: StrictStr | None = None
    code: StrictStr | None = None
    sort: StrictStr | None = None
    flagged: StrictBool | StrictStr | None = False
    has_note: StrictBool | StrictStr | None = False
    include_obsolete: StrictBool | StrictStr | None = False
    ignored: StrictBool | StrictStr | None = False
    grp: StrictStr | None = None
    speaker: StrictStr | None = None
    origin: StrictStr | None = None
    label: StrictStr | None = None


class UnitsBulkRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/units/bulk``."""

    action: UnitsBulkAction
    ids: StrictIntList | None = None
    filter: BulkUnitsFilter | None = None
    exclude_ids: StrictIntList | None = None
    find: StrictStr | None = None
    replace: StrictStr | None = None
    case_sensitive: bool = True
    regex: bool = False
    dry_run: bool = False
    force: bool = False
    skip_errors: bool = False
    conflict_mode: PretranslateConflictMode | None = None
    code: StrictStr | None = None
    codes: StrictStrList | None = None
    label: StrictStr | None = None
    labels: StrictStrList | None = None


class GlossaryAddRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/glossary``."""

    term: StrictStr
    translation: StrictStr | None = ""
    type: StrictStr | None = ""
    gender: StrictStr | None = ""
    note: StrictStr | None = ""
    sense: StrictStr | None = ""
    status: GlossaryStatus = "approved"
    case_sensitive: StrictBool | None = None
    keep_original: StrictBool = False

    @field_validator("term")
    @classmethod
    def _validate_term(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("term is empty")
        return cleaned

    @field_validator("status")
    @classmethod
    def _validate_status(cls, value: str) -> str:
        if value not in glossary.STATUSES:
            raise ValueError(f"status must be one of: {', '.join(glossary.STATUSES)}")
        return value


class GlossaryEditRequest(BaseModel):
    """Request body for ``PUT /api/p/{slug}/glossary/{gid}``."""

    term: StrictStr | None = None
    translation: StrictStr | None = None
    type: StrictStr | None = None
    gender: StrictStr | None = None
    note: StrictStr | None = None
    sense: StrictStr | None = None
    status: GlossaryStatus | None = None
    case_sensitive: StrictBool | None = None
    keep_original: StrictBool | None = None

    @model_validator(mode="after")
    def _validate_explicit_fields(self) -> GlossaryEditRequest:
        if "status" in self.model_fields_set and self.status not in glossary.STATUSES:
            raise ValueError(f"status must be one of: {', '.join(glossary.STATUSES)}")
        if "term" in self.model_fields_set and (self.term is None or not self.term.strip()):
            raise ValueError("term is empty")
        return self


class GlossaryBulkRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/glossary/bulk``."""

    ids: StrictIntList = Field(default_factory=list)
    action: GlossaryBulkAction

    @field_validator("action")
    @classmethod
    def _validate_action(cls, value: str) -> str:
        valid = ("delete", "approve_all_proposed", *glossary.STATUSES)
        if value not in valid:
            raise ValueError(f"unknown action {value}")
        return value


class TaskSaveFileRequest(BaseModel):
    """Request body for ``PUT /api/p/{slug}/tasks/{task_id}/file``."""

    name: StrictStr
    text: StrictStr = ""

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if value not in (tasks.WORK, tasks.GLOSSARY_WORK, tasks.TERMS):
            raise ValueError("only the work file and new_terms.json can be edited")
        return value


class GameRescanRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/game/rescan``."""

    model_config = ConfigDict(extra="forbid")

    dry_run: StrictBool = False
    keep_uids: StrictStrList | None = None
    keep_all: StrictBool = False
    exclude_uids: StrictStrList | None = None
    keep_approvals: StrictBool = False
    diff_offset: StrictInt = Field(default=0, ge=0)
    diff_limit: StrictInt = Field(default=200, gt=0)


class GroupRescanRequest(BaseModel):
    """Request body for ``POST /api/game-groups/{group_id}/rescan``."""

    model_config = ConfigDict(extra="forbid")

    keep_uids: StrictStrList | None = None
    keep_all: StrictBool = False
    exclude_uids: StrictStrList | None = None
    keep_approvals: StrictBool = False


class TMPretranslateRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/tm/pretranslate``."""

    conflict_mode: PretranslateConflictMode = "fill_empty"
    dry_run: StrictBool = True
    exclude_ids: StrictIntList | None = None

    @field_validator("conflict_mode")
    @classmethod
    def _validate_conflict_mode(cls, value: str) -> str:
        if value not in tm.PRETRANSLATE_CONFLICT_MODES:
            raise ValueError(f"invalid conflict_mode: {value}")
        return value
