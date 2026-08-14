"""Pydantic models for the deterministic Action DSL."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, field_validator, model_validator


class ActionBase(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class LoginWithFields(ActionBase):
    action: Literal["login_with_fields"]
    username: str | None = None
    password: str | None = None
    captcha: str | None = None
    captcha_env: str | None = Field(default=None, alias="captchaEnv")
    sms_code: str | None = Field(default=None, alias="smsCode")
    sms_code_env: str | None = Field(default=None, alias="smsCodeEnv")
    otp: str | None = None
    otp_env: str | None = Field(default=None, alias="otpEnv")
    mfa_code: str | None = Field(default=None, alias="mfaCode")
    mfa_code_env: str | None = Field(default=None, alias="mfaCodeEnv")
    username_env: str = Field(default="TEST_USERNAME", alias="usernameEnv")
    password_env: str = Field(default="TEST_PASSWORD", alias="passwordEnv")


class ClickMenuItem(ActionBase):
    action: Literal["click_menu_item"]
    text: str


class ExpandSidebarGroup(ActionBase):
    action: Literal["expand_sidebar_group"]
    text: str
    preferred_role: str = Field(default="menuitem", alias="preferredRole")
    exact: bool = True
    scope: str = "sidebar"
    expected_child: str | None = Field(default=None, alias="expectedChild")


class ClickSidebarItem(ActionBase):
    action: Literal["click_sidebar_item"]
    text: str
    preferred_role: str = Field(default="menuitem", alias="preferredRole")
    exact: bool = True
    scope: str = "sidebar"
    parent_name: str | None = Field(default=None, alias="parentName")
    expected_url_contains: str | None = Field(default=None, alias="expectedUrlContains")
    expected_text: str | None = Field(default=None, alias="expectedText")


class RowMatchBase(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class ColumnRowMatchBase(RowMatchBase):
    column: str
    operator: Literal["equals", "contains"] = "equals"
    value: str | None = None
    value_from_context: str | None = Field(default=None, alias="valueFromContext")
    value_source: Literal["user-provided", "planner-observed", "runtime-env"] | None = Field(
        default=None,
        alias="valueSource",
    )
    evidence_ref: str | None = Field(default=None, alias="evidenceRef")

    @model_validator(mode="after")
    def validate_value_source(self) -> "ColumnRowMatchBase":
        literal = bool(self.value and self.value.strip())
        contextual = bool(self.value_from_context and self.value_from_context.strip())
        if literal == contextual:
            raise ValueError("RowMatch requires exactly one of value or valueFromContext.")
        if not self.column.strip():
            raise ValueError("RowMatch column cannot be empty.")
        if contextual and (self.value_source or self.evidence_ref):
            raise ValueError("Context-backed RowMatch cannot declare literal value provenance.")
        if self.value_source == "planner-observed" and not (self.evidence_ref or "").strip():
            raise ValueError("Planner-observed RowMatch requires evidenceRef.")
        return self


class ColumnValueRowMatch(ColumnRowMatchBase):
    type: Literal["column-value"]


class BusinessKeyRowMatch(ColumnRowMatchBase):
    type: Literal["business-key"]


class MultiColumnRowMatch(RowMatchBase):
    type: Literal["multi-column"]
    conditions: list[ColumnValueRowMatch]

    @field_validator("conditions")
    @classmethod
    def validate_conditions(cls, value: list[ColumnValueRowMatch]) -> list[ColumnValueRowMatch]:
        if len(value) < 2:
            raise ValueError("multi-column RowMatch requires at least two conditions.")
        return value


class PositionRowMatch(RowMatchBase):
    type: Literal["position"]
    position: PositiveInt


RowMatch = Annotated[
    ColumnValueRowMatch | BusinessKeyRowMatch | MultiColumnRowMatch | PositionRowMatch,
    Field(discriminator="type"),
]


class ClickTableRowAction(ActionBase):
    action: Literal["click_table_row_action"]
    row_match: RowMatch | None = Field(default=None, alias="rowMatch")
    row: PositiveInt | None = None
    row_text: str | None = Field(default=None, alias="rowText")
    row_text_from_context: str | None = Field(default=None, alias="rowTextFromContext")
    serial: str | None = None
    action_text: str | None = Field(default=None, alias="actionText")
    action_semantic: str | None = Field(default=None, alias="actionSemantic")
    accepted_action_names: list[str] = Field(default_factory=list, alias="acceptedActionNames")
    column_hint: str | None = Field(default=None, alias="columnHint")
    table_hint: str | None = Field(default=None, alias="tableHint")
    postcondition_texts: list[str] = Field(default_factory=list, alias="postconditionTexts")
    postcondition_from_context: list[str] = Field(default_factory=list, alias="postconditionFromContext")

    @model_validator(mode="after")
    def validate_row_target(self) -> "ClickTableRowAction":
        if (
            self.row_match is None
            and self.row is None
            and not (self.row_text and self.row_text.strip())
            and not (self.row_text_from_context and self.row_text_from_context.strip())
            and not (self.serial and self.serial.strip())
        ):
            raise ValueError("click_table_row_action requires rowMatch, row, rowText, rowTextFromContext, or serial.")
        if not (self.action_text and self.action_text.strip()) and not (
            self.action_semantic and self.action_semantic.strip()
        ):
            raise ValueError("click_table_row_action requires actionText or actionSemantic.")
        return self


class CaptureOrderNumber(ActionBase):
    action: Literal["capture_order_number"]
    label: str = "订单号"
    context_key: Literal["createdOrderNumber"] = Field(
        default="createdOrderNumber",
        alias="contextKey",
    )
    pattern: str | None = None
    # Kept optional in the schema for previously persisted DSL, but required
    # by Generator feasibility checks before a new required context producer is
    # rendered.  `label` is only presentation metadata; it is not evidence.
    source_type: Literal[
        "network-response", "page-result", "table-delta", "receipt", "explicit-dom"
    ] | None = Field(default=None, alias="sourceType")
    source_ref: str | None = Field(default=None, alias="sourceRef")
    evidence_ref: str | None = Field(default=None, alias="evidenceRef")


class ExpectModalOpen(ActionBase):
    action: Literal["expect_modal_open"]
    title: str


class CloseModal(ActionBase):
    action: Literal["close_modal"]
    title: str | None = None


class ExpectModalClosed(ActionBase):
    action: Literal["expect_modal_closed"]
    title: str | None = None


class ReturnFromDetail(ActionBase):
    action: Literal["return_from_detail"]
    title: str | None = None
    timeout: PositiveInt | None = None


class TakeEvidenceScreenshot(ActionBase):
    action: Literal["take_evidence_screenshot"]
    name: str

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Screenshot name cannot be empty.")
        if "/" in cleaned or "\\" in cleaned or cleaned in {".", ".."}:
            raise ValueError("Screenshot name must be a file name, not a path.")
        return cleaned


class FillField(ActionBase):
    action: Literal["fill_field"]
    label: str
    value: str | None = None
    value_env: str | None = Field(default=None, alias="valueEnv")
    allow_empty: bool = Field(default=False, alias="allowEmpty")
    value_source: Literal["user-provided", "planner-observed", "runtime-env"] | None = Field(
        default=None,
        alias="valueSource",
    )
    evidence_ref: str | None = Field(default=None, alias="evidenceRef")


class Search(ActionBase):
    action: Literal["search"]
    label: str
    value: str | None = None
    value_from_context: str | None = Field(default=None, alias="valueFromContext")
    allow_empty: bool = Field(default=False, alias="allowEmpty")
    value_source: Literal["user-provided", "planner-observed", "runtime-env"] | None = Field(
        default=None,
        alias="valueSource",
    )
    evidence_ref: str | None = Field(default=None, alias="evidenceRef")
    expected_result: str | None = Field(default=None, alias="expectedResult")

    @model_validator(mode="after")
    def validate_value(self) -> "Search":
        if not (self.value and self.value.strip()) and not (
            self.value_from_context and self.value_from_context.strip()
        ) and not self.allow_empty:
            raise ValueError("search requires value, valueFromContext, or allowEmpty=true.")
        return self


class SearchAndSelect(ActionBase):
    action: Literal["search_and_select"]
    label: str
    value: str
    result_text: str = Field(alias="resultText")
    timeout: PositiveInt | None = None
    value_source: Literal["user-provided", "planner-observed", "runtime-env"] | None = Field(
        default=None,
        alias="valueSource",
    )
    evidence_ref: str | None = Field(default=None, alias="evidenceRef")


class SelectOption(ActionBase):
    action: Literal["select_option"]
    label: str
    option: str


class FillRichText(ActionBase):
    action: Literal["fill_rich_text"]
    label: str | None = None
    value: str | None = None
    value_env: str | None = Field(default=None, alias="valueEnv")


class AddTodo(ActionBase):
    action: Literal["add_todo"]
    text: str


class CompleteTodo(ActionBase):
    action: Literal["complete_todo"]
    text: str


class ExpectTodoCount(ActionBase):
    action: Literal["expect_todo_count"]
    count: int = Field(ge=0)


class ClickText(ActionBase):
    action: Literal["click_text"]
    text: str
    scope_text: str | None = Field(default=None, alias="scopeText")
    allow_any: bool = Field(default=False, alias="allowAny")

    @field_validator("scope_text")
    @classmethod
    def validate_scope_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("click_text scopeText cannot be empty.")
        return cleaned

    @model_validator(mode="after")
    def validate_allow_any_scope(self) -> "ClickText":
        if self.allow_any and not self.scope_text:
            raise ValueError("click_text allowAny=true requires scopeText.")
        return self


class ClickPaginationPage(ActionBase):
    action: Literal["click_pagination_page"]
    page: PositiveInt
    timeout: PositiveInt | None = None


class PressKey(ActionBase):
    action: Literal["press_key"]
    key: str


class ExpectTextVisible(ActionBase):
    action: Literal["expect_text_visible"]
    text: str


class ExpectTextNotVisible(ActionBase):
    action: Literal["expect_text_not_visible"]
    texts: list[str]
    timeout: PositiveInt | None = None

    @field_validator("texts")
    @classmethod
    def validate_texts(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip() for item in value if item.strip()]
        if not cleaned:
            raise ValueError("texts must contain at least one non-empty string.")
        return cleaned


class ExpectAnyTextVisible(ActionBase):
    action: Literal["expect_any_text_visible"]
    texts: list[str]

    @field_validator("texts")
    @classmethod
    def validate_texts(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip() for item in value if item.strip()]
        if not cleaned:
            raise ValueError("texts must contain at least one non-empty string.")
        return cleaned


class ExpectPageOrPanelContains(ActionBase):
    action: Literal["expect_page_or_panel_contains"]
    texts: list[str]
    timeout: PositiveInt | None = None

    @field_validator("texts")
    @classmethod
    def validate_texts(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip() for item in value if item.strip()]
        if not cleaned:
            raise ValueError("texts must contain at least one non-empty string.")
        return cleaned


class ExpectUrlContains(ActionBase):
    action: Literal["expect_url_contains"]
    text: str

class ExpectPageInteractive(ActionBase):
    action: Literal["expect_page_interactive"]



ActionStep = Annotated[
    LoginWithFields
    | ClickMenuItem
    | ExpandSidebarGroup
    | ClickSidebarItem
    | ClickTableRowAction
    | CaptureOrderNumber
    | ExpectModalOpen
    | CloseModal
    | ExpectModalClosed
    | ReturnFromDetail
    | TakeEvidenceScreenshot
    | FillField
    | Search
    | SearchAndSelect
    | SelectOption
    | FillRichText
    | AddTodo
    | CompleteTodo
    | ExpectTodoCount
    | ClickText
    | ClickPaginationPage
    | PressKey
    | ExpectTextVisible
    | ExpectTextNotVisible
    | ExpectAnyTextVisible
    | ExpectPageOrPanelContains
    | ExpectPageInteractive
    | ExpectUrlContains,
    Field(discriminator="action"),
]


class ActionPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    steps: list[ActionStep] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @field_validator("steps")
    @classmethod
    def validate_steps(cls, value: list[ActionStep]) -> list[ActionStep]:
        if not value:
            raise ValueError("Action plan must contain at least one step.")
        return value
