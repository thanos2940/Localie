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

from ..core import glossary, pathguard, tasks, tm
from ..core.project import BUILD_FALLBACKS, EXPORT_MIN_STATUSES, EXPORT_MODES, EXPORT_QA_GATES

MAX_PROVIDER_TEST_TIMEOUT = 10.0
DEFAULT_PROVIDER_TEST_TIMEOUT = 8.0

GlossaryStatus = Literal["candidate", "proposed", "approved", "rejected"]
GlossaryOverrideStatus = Literal["approved", "proposed", "rejected"]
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
FallbackMode = Literal["reference", "source"]
ExportMinStatus = Literal["translated", "checked", "reviewed"]
ExportQaGate = Literal["off", "skip", "block"]
ExportMode = Literal["manual", "batch", "interval"]
UnitAction = Literal["save", "skip", "unskip", "reset", "dismiss_diff", "set_labels", "labels"]


def _empty_str_to_none(value: Any) -> Any:
    if value == "":
        return None
    return value


def _coerce_non_negative_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("must be a non-negative integer")
    if isinstance(value, int):
        ival = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            ival = int(raw)
        except ValueError as exc:
            raise ValueError("must be a non-negative integer") from exc
    else:
        raise ValueError("must be a non-negative integer")
    if ival < 0:
        raise ValueError("must be non-negative")
    return ival


def _coerce_non_negative_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("must be a non-negative number")
    if isinstance(value, (int, float)):
        fval = float(value)
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            fval = float(raw)
        except ValueError as exc:
            raise ValueError("must be a non-negative number") from exc
    else:
        raise ValueError("must be a non-negative number")
    if not math.isfinite(fval) or fval < 0:
        raise ValueError("must be a non-negative number")
    return fval


def _coerce_settings_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off", ""):
            return False
    raise ValueError("must be a boolean")


OptionalFallbackMode = Annotated[FallbackMode | None, BeforeValidator(_empty_str_to_none)]
OptionalExportMinStatus = Annotated[ExportMinStatus | None, BeforeValidator(_empty_str_to_none)]
OptionalExportQaGate = Annotated[ExportQaGate | None, BeforeValidator(_empty_str_to_none)]
OptionalExportMode = Annotated[ExportMode | None, BeforeValidator(_empty_str_to_none)]
OptionalNonNegativeInt = Annotated[int | None, BeforeValidator(_coerce_non_negative_int)]
OptionalNonNegativeFloat = Annotated[float | None, BeforeValidator(_coerce_non_negative_float)]
OptionalSettingsBool = Annotated[bool | None, BeforeValidator(_coerce_settings_bool)]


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

ExportMode = Literal["manual", "batch", "interval"]
BuildFallback = Literal["reference", "source"]
ExportMinStatus = Literal["translated", "checked", "reviewed"]
ExportQaGate = Literal["off", "skip", "block"]


def _parse_bool_setting(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    raise ValueError("must be a boolean")


def _parse_non_neg_int_setting(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("must be a non-negative integer")
    if isinstance(value, int):
        ival = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError("must be a non-negative integer")
        try:
            ival = int(raw)
        except ValueError:
            raise ValueError("must be a non-negative integer") from None
    else:
        raise ValueError("must be a non-negative integer")
    if ival < 0:
        raise ValueError("must be non-negative")
    return ival


def _parse_non_neg_float_setting(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError("must be a non-negative number")
    if isinstance(value, (int, float)):
        fval = float(value)
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError("must be a non-negative number")
        try:
            fval = float(raw)
        except ValueError:
            raise ValueError("must be a non-negative number") from None
    else:
        raise ValueError("must be a non-negative number")
    if not math.isfinite(fval) or fval < 0:
        raise ValueError("must be a non-negative number")
    return fval


def _strip_path_str(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("must be a string")
    return value.strip().strip('"').strip()


BoolSetting = Annotated[bool, BeforeValidator(_parse_bool_setting)]
NonNegIntSetting = Annotated[int, BeforeValidator(_parse_non_neg_int_setting)]
NonNegFloatSetting = Annotated[float, BeforeValidator(_parse_non_neg_float_setting)]
PathStrSetting = Annotated[StrictStr, BeforeValidator(_strip_path_str)]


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

    dry_run: StrictBool = False
    diff_offset: OptionalNonNegativeInt = None
    diff_limit: OptionalNonNegativeInt = None
    active_slug: StrictStr | None = None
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


# ---- Projects and scan ----------------------------------------------------------------------
class ProjectCreateRequest(BaseModel):
    """Request body for ``POST /api/projects``."""

    name: StrictStr
    game: StrictStr | None = "bg3"
    target_code: StrictStr
    target_lang: StrictStr | None = None
    source_path: StrictStr = ""
    reference_path: StrictStr | None = ""
    game_dir: StrictStr | None = ""
    import_reference_as_editable: StrictBool = False
    start: StrictBool = False

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("give the project a name")
        return cleaned

    @field_validator("target_code")
    @classmethod
    def _validate_target_code(cls, value: str) -> str:
        code = value.strip().lower()
        return pathguard.validate_target_code(code)

    @field_validator("source_path")
    @classmethod
    def _clean_source_path(cls, value: str) -> str:
        return value.strip().strip('"').strip()

    @field_validator("reference_path", "game_dir")
    @classmethod
    def _clean_optional_path(cls, value: str | None) -> str:
        if value is None:
            return ""
        return value.strip().strip('"').strip()


class ScanRequest(BaseModel):
    """Request body for ``POST /api/scan``."""

    folder: StrictStr | None = None
    file: StrictStr | None = None
    source_lang: StrictStr | None = "en"
    target_code: StrictStr | None = None


class ScanResourceItem(BaseModel):
    """Resource descriptor item inside ``POST /api/projects/from-scan``."""

    model_config = ConfigDict(extra="allow")

    path: StrictStr | None = None
    format: StrictStr | None = None
    id: StrictStr | None = None
    engine_text: StrictBool | None = None


class ProjectFromScanRequest(BaseModel):
    """Request body for ``POST /api/projects/from-scan``."""

    name: StrictStr = ""
    target_code: StrictStr | None = None
    target_lang: StrictStr | None = None
    game_dir: StrictStr | None = None
    resources: list[ScanResourceItem] = Field(default_factory=list)
    reference: list[ScanResourceItem] | None = None
    reference_path: StrictStr | None = None
    import_reference_as_editable: StrictBool = False
    title: StrictStr | None = None
    engine: dict[StrictStr, Any] | None = None
    source_lang: StrictStr | None = "en"
    start: StrictBool = False


class AddTargetLanguageRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/add-language``."""

    target_code: StrictStr
    target_lang: StrictStr | None = None
    name: StrictStr | None = None
    copy_context_guide: StrictBool = True
    copy_glossary: StrictBool = True

    @field_validator("target_code")
    @classmethod
    def _validate_target_code(cls, value: str) -> str:
        code = value.strip().lower()
        if not code:
            raise ValueError("choose a target language")
        return pathguard.validate_target_code(code)


class GameGroupRescanRequest(BaseModel):
    """Request body for ``POST /api/game-groups/{group_id}/rescan``."""

    model_config = ConfigDict(extra="forbid")

    keep_uids: StrictStrList | None = None
    keep_all: StrictBool = False
    exclude_uids: StrictStrList | None = None
    keep_approvals: StrictBool = False


class SectionSwitchRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/sections``."""

    ids: StrictStrList = Field(default_factory=list)
    skip: StrictBool = False


class ProjectDeleteRequest(BaseModel):
    """Request body for ``DELETE /api/p/{slug}``."""

    restore: StrictBool = False
    force_delete_without_restore: StrictBool = False


class ProjectReimportRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/import``."""

    source_path: StrictStr | None = None
    reference_path: StrictStr | None = None
    import_reference_as_editable: StrictBool = False
    dry_run: StrictBool = False
    keep_uids: StrictStrList | None = None
    keep_all: StrictBool = False
    exclude_uids: StrictStrList | None = None
    keep_approvals: StrictBool = False
    diff_offset: StrictInt = Field(default=0, ge=0)
    diff_limit: StrictInt = Field(default=200, gt=0)


# ---- Providers and settings -----------------------------------------------------------------
class ProviderSaveRequest(BaseModel):
    """Request body for ``PUT /api/providers/{provider}``."""

    api_key: StrictStr | None = None
    base_url: StrictStr | None = None


class PickFileRequest(BaseModel):
    """Request body for ``POST /api/pick-file``."""

    folder: StrictBool = False
    title: StrictStr | None = None
    types: list[list[StrictStr]] | None = None


class ProjectSettingsRequest(BaseModel):
    """Request body for ``PUT /api/p/{slug}/settings``."""

    batch_units: OptionalNonNegativeInt = None
    batch_chars: OptionalNonNegativeInt = None
    review_units: OptionalNonNegativeInt = None
    review_chars: OptionalNonNegativeInt = None
    review_share: OptionalNonNegativeInt = None
    keep_work_days: OptionalNonNegativeInt = None
    keep_history: OptionalNonNegativeInt = None
    keep_builds: OptionalNonNegativeInt = None
    glossary_units: OptionalNonNegativeInt = None
    include_reference: OptionalSettingsBool = None
    stage_notes: OptionalSettingsBool = None
    tm_examples: OptionalNonNegativeInt = None
    tm_example_chars: OptionalNonNegativeInt = None
    around_chars: OptionalNonNegativeInt = None
    share_tm: OptionalSettingsBool = None
    auto_pretranslate_tm: OptionalSettingsBool = None
    share_glossary: OptionalSettingsBool = None
    use_workspace_glossary: OptionalSettingsBool = None
    build_fallback: OptionalFallbackMode = None
    export_min_status: OptionalExportMinStatus = None
    export_qa_gate: OptionalExportQaGate = None
    game_dir: StrictStr | None = None
    game_source_file: StrictStr | None = None
    game_context_files: StrictStr | None = None
    work_dir: StrictStr | None = None
    export_mode: OptionalExportMode = None
    export_min_gap: OptionalNonNegativeInt = None
    export_interval: OptionalNonNegativeInt = None
    claude_model: StrictStr | None = None
    antigravity_model: StrictStr | None = None
    antigravity_fallbacks: StrictStr | None = None
    api_fallbacks: StrictStr | None = None
    api_thinking_budget: StrictStr | StrictInt | None = None
    api_reasoning_effort: StrictStr | None = None
    cli_only: OptionalSettingsBool = None
    budget_tokens_day: OptionalNonNegativeInt = None
    budget_tokens_project: OptionalNonNegativeInt = None
    budget_cost_project: OptionalNonNegativeFloat = None
    claude_fallbacks: StrictStr | None = None
    gemini_fallbacks: StrictStr | None = None
    gemini_model: StrictStr | None = None


class MigrateModelRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/migrate-model``."""

    model: StrictStr | None = None


# ---- Units and labels -----------------------------------------------------------------------
class SavedFilterPayload(BaseModel):
    """Filter object for ``POST /api/p/{slug}/saved-filters``."""

    status: StrictStr | None = None
    kind: StrictStr | None = None
    q: StrictStr | None = None
    field: StrictStr | None = None
    code: StrictStr | None = None
    sort: StrictStr | None = None
    flagged: StrictBool | StrictStr | None = None
    has_note: StrictBool | StrictStr | None = None
    include_obsolete: StrictBool | StrictStr | None = None
    grp: StrictStr | None = None
    speaker: StrictStr | None = None
    origin: StrictStr | None = None
    label: StrictStr | None = None


class SavedFilterCreateRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/saved-filters``."""

    name: StrictStr
    filters: SavedFilterPayload


class UnitValidateRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/units/{uid}/validate``."""

    target: StrictStr = ""
    target_f: StrictStr | None = None
    plural_forms: dict[StrictStr, StrictStr] | None = None


class UnitDismissalCreateRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/units/{uid}/dismissals``."""

    code: StrictStr


class UnitDismissalDeleteRequest(BaseModel):
    """Request body for ``DELETE /api/p/{slug}/units/{uid}/dismissals``."""

    code: StrictStr | None = None


class UnitLabelsRequest(BaseModel):
    """Request body for ``POST`` and ``DELETE /api/p/{slug}/units/{uid}/labels``."""

    label: StrictStr | None = None
    labels: StrictStrList | None = None


class UnitSaveRequest(BaseModel):
    """Request body for ``PUT /api/p/{slug}/units/{uid}``."""

    action: UnitAction = "save"
    target: StrictStr = ""
    target_f: StrictStr | None = None
    plural_forms: dict[StrictStr, StrictStr] | None = None
    note: StrictStr | None = None
    approve: StrictBool | None = None
    force: StrictBool = False
    propagate: StrictBool = True
    label: StrictStr | None = None
    labels: StrictStrList | None = None


class UnitHistoryRestoreRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/units/{uid}/history/{hid}/restore``."""

    revert_batch: StrictBool = False


# ---- Project and workspace glossaries -------------------------------------------------------
class GlossaryWorkspaceSettingsRequest(BaseModel):
    """Request body for ``PUT /api/p/{slug}/glossary/workspace/settings``."""

    share_glossary: StrictBool | None = None
    use_workspace_glossary: StrictBool | None = None


class GlossaryWorkspaceSyncRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/glossary/workspace/sync``."""

    all_projects: StrictBool = True
    force: StrictBool = False


class GlossaryWorkspaceOverrideRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/glossary/workspace/override``."""

    term: StrictStr
    translation: StrictStr | None = ""
    type: StrictStr | None = ""
    gender: StrictStr | None = ""
    note: StrictStr | None = ""
    sense: StrictStr | None = ""
    status: GlossaryOverrideStatus = "approved"
    case_sensitive: StrictBool | None = None
    keep_original: StrictBool = False

    @field_validator("term")
    @classmethod
    def _validate_term(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("term is empty")
        return cleaned


class GlossaryBootstrapRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/glossary/bootstrap``."""

    min_freq: StrictInt = Field(default=3, gt=0)
    limit: StrictInt = Field(default=4000, gt=0)


class WorkspaceGlossaryAddRequest(BaseModel):
    """Request body for ``POST /api/workspace/glossary``."""

    term: StrictStr
    source_lang: StrictStr | None = "en"
    target_code: StrictStr | None = "el"
    translation: StrictStr | None = ""
    type: StrictStr | None = ""
    gender: StrictStr | None = ""
    note: StrictStr | None = ""
    sense: StrictStr | None = ""
    case_sensitive: StrictBool = False
    keep_original: StrictBool = False
    origin_project: StrictStr | None = ""

    @field_validator("term")
    @classmethod
    def _validate_term(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("term is empty")
        return cleaned


class WorkspaceGlossaryEditRequest(BaseModel):
    """Request body for ``PUT /api/workspace/glossary/{entry_id}``."""

    term: StrictStr | None = None
    translation: StrictStr | None = None
    type: StrictStr | None = None
    gender: StrictStr | None = None
    note: StrictStr | None = None
    sense: StrictStr | None = None
    case_sensitive: StrictBool | None = None
    keep_original: StrictBool | None = None
    origin_project: StrictStr | None = None

    @model_validator(mode="after")
    def _validate_term(self) -> WorkspaceGlossaryEditRequest:
        if "term" in self.model_fields_set and (self.term is None or not self.term.strip()):
            raise ValueError("term is empty")
        return self


# ---- Tasks and runner -----------------------------------------------------------------------
class TaskCreateRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/tasks``."""

    kind: StrictStr = "translate"
    unit_kind: StrictStr | None = None
    agent: StrictStr | None = None
    max_units: StrictInt | None = Field(default=None, gt=0)


class TaskActionRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/tasks/{task_id}/{action}``."""

    partial: StrictBool = False
    agent: StrictStr | None = None


class RunnerActionRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/runner/{action}``."""

    engine: StrictStr | None = None
    model: StrictStr | None = None
    fallback_models: StrictStr | StrictStrList | None = None
    review_model: StrictStr | None = None
    lanes: StrictInt | None = Field(default=None, gt=0)
    phases: StrictStrList | None = None
    unit_kind: StrictStr | None = None
    batch_units: StrictInt | None = Field(default=None, ge=0)
    fix_rounds: StrictInt | None = Field(default=None, ge=0)
    max_batches: StrictInt | None = Field(default=None, ge=0)
    auto_guides: StrictBool | None = None
    auto_fonts: StrictBool | None = None


# ---- Game and build -------------------------------------------------------------------------
class GameSettingsRequest(BaseModel):
    """Request body for ``PUT /api/p/{slug}/game``."""

    game_dir: StrictStr | None = None
    game_source_file: StrictStr | None = None
    game_context_files: StrictStr | None = None
    work_dir: StrictStr | None = None
    export_mode: OptionalExportMode = None
    export_min_gap: OptionalNonNegativeInt = None
    export_interval: OptionalNonNegativeInt = None
    build_fallback: OptionalFallbackMode = None
    export_min_status: OptionalExportMinStatus = None
    export_qa_gate: OptionalExportQaGate = None


class GameActionRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/game/{action}``."""

    model_config = ConfigDict(extra="forbid")

    candidate: StrictStr | None = None
    fallback: OptionalFallbackMode = None
    min_status: OptionalExportMinStatus = None
    qa_gate: OptionalExportQaGate = None
    dry_run: StrictBool = False
    keep_uids: StrictStrList | None = None
    keep_all: StrictBool = False
    exclude_uids: StrictStrList | None = None
    keep_approvals: StrictBool = False
    diff_offset: StrictInt = Field(default=0, ge=0)
    diff_limit: StrictInt = Field(default=200, gt=0)


class FontReplacementItem(BaseModel):
    """Single font replacement entry for ``PUT /api/p/{slug}/fonts``."""

    model_config = ConfigDict(extra="allow")

    font_id: StrictStr | None = None
    action: StrictStr | None = None
    install: StrictStr | None = None
    path: StrictStr | None = None
    member: StrictStr | None = None
    container: StrictStr | None = None
    name: StrictStr | None = None
    reason: StrictStr | None = None


class ProjectFontsSaveRequest(BaseModel):
    """Request body for ``PUT /api/p/{slug}/fonts``."""

    replacements: dict[StrictStr, FontReplacementItem] = Field(default_factory=dict)


class QaSendBackRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/qa/send-back``."""

    codes: StrictStrList = Field(default_factory=list)


class BuildRunRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/build``."""

    fallback: OptionalFallbackMode = None
    min_status: OptionalExportMinStatus = None
    qa_gate: OptionalExportQaGate = None


class InstallRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/install``."""

    game_dir: StrictStr | None = None
    restore: StrictBool = False
    build_name: StrictStr | None = None
    path: StrictStr | None = None

    @model_validator(mode="after")
    def _validate_explicit_game_dir(self) -> InstallRequest:
        if "game_dir" in self.model_fields_set:
            if self.game_dir is None:
                raise ValueError("game_dir must be a non-empty string")
            cleaned = self.game_dir.strip().strip('"').strip()
            if not cleaned:
                raise ValueError("game_dir must be a non-empty string")
            self.game_dir = cleaned
        return self


class ProjectSettingsUpdateRequest(BaseModel):
    """Request body for ``PUT /api/p/{slug}/settings`` and ``PUT /api/p/{slug}/game``."""

    batch_units: NonNegIntSetting | None = None
    batch_chars: NonNegIntSetting | None = None
    review_units: NonNegIntSetting | None = None
    review_chars: NonNegIntSetting | None = None
    review_share: NonNegIntSetting | None = None
    keep_work_days: NonNegIntSetting | None = None
    keep_history: NonNegIntSetting | None = None
    keep_builds: NonNegIntSetting | None = None
    glossary_units: NonNegIntSetting | None = None
    include_reference: BoolSetting | None = None
    stage_notes: BoolSetting | None = None
    tm_examples: NonNegIntSetting | None = None
    tm_example_chars: NonNegIntSetting | None = None
    around_chars: NonNegIntSetting | None = None
    share_tm: BoolSetting | None = None
    auto_pretranslate_tm: BoolSetting | None = None
    share_glossary: BoolSetting | None = None
    use_workspace_glossary: BoolSetting | None = None
    build_fallback: BuildFallback | None = None
    export_min_status: ExportMinStatus | None = None
    export_qa_gate: ExportQaGate | None = None
    game_dir: PathStrSetting | None = None
    game_source_file: PathStrSetting | None = None
    game_context_files: PathStrSetting | None = None
    work_dir: PathStrSetting | None = None
    export_mode: ExportMode | None = None
    export_min_gap: NonNegIntSetting | None = None
    export_interval: NonNegIntSetting | None = None
    claude_model: StrictStr | None = None
    antigravity_model: StrictStr | None = None
    antigravity_fallbacks: StrictStr | None = None
    api_fallbacks: StrictStr | None = None
    api_thinking_budget: StrictStr | None = None
    api_reasoning_effort: StrictStr | None = None
    cli_only: BoolSetting | None = None
    budget_tokens_day: NonNegIntSetting | None = None
    budget_tokens_project: NonNegIntSetting | None = None
    budget_cost_project: NonNegFloatSetting | None = None
    claude_fallbacks: StrictStr | None = None
    gemini_fallbacks: StrictStr | None = None
    gemini_model: StrictStr | None = None

    @model_validator(mode="after")
    def _reject_explicit_nulls_and_check_enums(self) -> ProjectSettingsUpdateRequest:
        for field_name in self.model_fields_set:
            if getattr(self, field_name) is None:
                raise ValueError(f"{field_name} cannot be null")
        if self.export_mode is not None and self.export_mode not in EXPORT_MODES:
            raise ValueError(f"export_mode must be one of {', '.join(EXPORT_MODES)}")
        if self.build_fallback is not None and self.build_fallback not in BUILD_FALLBACKS:
            raise ValueError(f"build_fallback must be one of {', '.join(BUILD_FALLBACKS)}")
        if self.export_min_status is not None and self.export_min_status not in EXPORT_MIN_STATUSES:
            raise ValueError(f"export_min_status must be one of {', '.join(EXPORT_MIN_STATUSES)}")
        if self.export_qa_gate is not None and self.export_qa_gate not in EXPORT_QA_GATES:
            raise ValueError(f"export_qa_gate must be one of {', '.join(EXPORT_QA_GATES)}")
        return self


# ---- TM and storage -------------------------------------------------------------------------
class TMSettingsRequest(BaseModel):
    """Request body for ``PUT /api/p/{slug}/tm/settings``."""

    share_tm: StrictBool | None = None
    auto_pretranslate_tm: StrictBool | None = None


class TMSyncRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/tm/sync``."""

    all_projects: StrictBool = False
    force: StrictBool = False


class StorageCleanRequest(BaseModel):
    """Request body for ``POST /api/p/{slug}/storage/clean``."""

    keep_work_days: OptionalNonNegativeInt = None
    keep_history: OptionalNonNegativeInt = None
    keep_builds: OptionalNonNegativeInt = None
    vacuum: StrictBool = True
