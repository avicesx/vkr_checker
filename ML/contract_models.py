from __future__ import annotations

import copy
from typing import Any, Callable, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, create_model, model_validator
from typing_extensions import Annotated

import contract_registry as reg

STRICTNESS_VALUES = ("error", "warning", "info")
CONFIDENCE_VALUES = ("explicit_outline_or_style", "structural_keyword_match", "heuristic_visual")

ScopeLiteral = Literal[
    "body_text", "body_paragraphs", "all_paragraphs", "table_cells", "headers_footers",
    "footnotes", "sections", "headings", "document_structure", "toc", "bibliography",
    "captions", "document",
]
RoleLiteral = Literal[
    "title_page", "task_sheet", "abstract_referat", "toc", "abbreviations", "introduction",
    "main_chapter", "sub_section", "conclusion", "bibliography", "appendix", "unknown",
]

EXCLUDE_ROLES_SCOPES = ("headings", "document_structure")


def _camel(name: str) -> str:
    return "".join(part.capitalize() for part in name.split("_"))


def _annotation_for(spec: Dict[str, Any], nested: Dict[str, type]) -> Any:
    kind = spec["kind"]
    if kind == "bool":
        base: Any = bool
    elif kind == "int":
        base = int
    elif kind == "float":
        base = float
    elif kind == "str":
        base = str
    elif kind == "literal":
        base = Literal[tuple(spec["values"])]
    elif kind == "list":
        base = List[_annotation_for(spec["item"], nested)]
    elif kind == "dict_str_int":
        base = Dict[str, int]
    elif kind == "model":
        base = nested[spec["name"]]
    else:
        raise ValueError(f"Неизвестный вид типа: {kind}")
    if spec.get("optional"):
        base = Optional[base]
    return base


def _field_for(spec: Dict[str, Any], nested: Dict[str, type]) -> tuple:
    annotation = _annotation_for(spec["type"], nested)
    constraints = dict(spec.get("constraints") or {})
    kind = spec["type"]["kind"]
    if kind in ("list", "str"):
        # Числовые границы к спискам/строкам не применяются: «не меньше 1»
        # в колонке допустимых значений для них означает длину.
        constraints = {k: v for k, v in constraints.items() if k == "min_length"}
    else:
        constraints.pop("min_length", None)
    # Числовые границы целочисленных параметров приводим к int.
    if kind == "int":
        constraints = {
            key: (int(value) if isinstance(value, float) and value.is_integer() else value)
            for key, value in constraints.items()
        }
    default = spec.get("default", reg.MISSING)
    if default == reg.MISSING:
        field = Field(**constraints)
    elif default == reg.DEFAULT_CONTEXTS:
        field = Field(default_factory=lambda: list(reg.DEFAULT_EXCLUDED_CONTEXTS), **constraints)
    elif isinstance(default, (list, dict)):
        field = Field(default_factory=lambda d=default: copy.deepcopy(d), **constraints)
    else:
        field = Field(default=default, **constraints)
    return annotation, field


def _build_nested_models() -> Dict[str, type]:
    """Строит FontColorExpectation, FontExpectation, SectionSpec, ListLevelMarkerSpec."""
    built: Dict[str, type] = {}
    pending = dict(reg.NESTED_MODELS)
    while pending:
        progressed = False
        for name, fields in list(pending.items()):
            refs = {
                f["type"]["name"] if f["type"]["kind"] == "model"
                else f["type"].get("item", {}).get("name")
                for f in fields.values()
            }
            refs.discard(None)
            refs.discard(name)
            if refs - set(built):
                continue
            built[name] = create_model(
                name,
                __config__=ConfigDict(extra="forbid"),
                **{key: _field_for(spec, built) for key, spec in fields.items()},
            )
            del pending[name]
            progressed = True
        if not progressed:
            raise ValueError(f"Циклические ссылки во вложенных моделях: {sorted(pending)}")
    return built


NESTED_MODELS: Dict[str, type] = _build_nested_models()
FontColorExpectation = NESTED_MODELS["FontColorExpectation"]
FontExpectation = NESTED_MODELS["FontExpectation"]
SectionSpec = NESTED_MODELS["SectionSpec"]
ListLevelMarkerSpec = NESTED_MODELS["ListLevelMarkerSpec"]


def _validate_heading_page_break(params: Any) -> Any:
    roles = set(params.roles)
    forbidden = set(params.forbid_new_page_roles)
    if not roles and not forbidden:
        raise ValueError("задайте roles или forbid_new_page_roles")
    if roles & forbidden:
        raise ValueError(
            "roles и forbid_new_page_roles пересекаются: "
            + ", ".join(sorted(roles & forbidden))
        )
    return params


def _build_params_models() -> Dict[str, type]:
    models: Dict[str, type] = {}
    for code, params in reg.PARAMS.items():
        validators: Dict[str, Any] = {}
        if code == "heading_page_break":
            validators["check_roles"] = model_validator(mode="after")(_validate_heading_page_break)
        models[code] = create_model(
            f"{_camel(code)}Params",
            __config__=ConfigDict(extra="forbid"),
            __validators__=validators,
            **{key: _field_for(spec, NESTED_MODELS) for key, spec in params.items()},
        )
    return models


PARAMS_MODELS: Dict[str, type] = _build_params_models()


class RuleTarget(BaseModel):
    """Выборка блоков документа для проверки (§4.2 контракта)."""

    model_config = ConfigDict(extra="forbid")

    scope: ScopeLiteral = "body_text"
    style_ids: List[str] = Field(default_factory=list)
    exclude_roles: List[RoleLiteral] = Field(default_factory=list)
    min_heading_confidence: Literal[tuple(CONFIDENCE_VALUES)] = "heuristic_visual"
    include_headings: bool = False
    include_captions: bool = False
    include_list_items: bool = False
    include_empty: bool = False
    exclude_contexts: List[str] = Field(
        default_factory=lambda: list(reg.DEFAULT_EXCLUDED_CONTEXTS)
    )

    @model_validator(mode="after")
    def _check_exclude_roles_scope(self) -> "RuleTarget":
        if self.exclude_roles and self.scope not in EXCLUDE_ROLES_SCOPES:
            raise ValueError(
                "exclude_roles применим только к scope 'headings' и 'document_structure'"
            )
        return self


def _non_blank(value: str, field_name: str) -> str:
    if not value.strip():
        raise ValueError(f"{field_name} не может быть пустым")
    return value


def _make_scope_checker(code: str) -> Callable[[Any], Any]:
    allowed = reg.CODES[code]["allowed_scopes"]

    def check(rule: Any) -> Any:
        if rule.target.scope not in allowed:
            raise ValueError(
                f"scope '{rule.target.scope}' не применим к коду '{code}': "
                f"допустимые области: {', '.join(allowed)}"
            )
        return rule

    return check


def _build_rule_model(code: str) -> type:
    default_scope = reg.CODES[code]["default_scope"]
    default_strictness = reg.CODES[code]["default_strictness"]
    return create_model(
        f"{_camel(code)}Rule",
        __config__=ConfigDict(extra="forbid"),
        __validators__={"check_scope": model_validator(mode="after")(_make_scope_checker(code))},
        rule_id=(str, Field()),
        code=(Literal[code], Field()),
        params=(PARAMS_MODELS[code], Field()),
        strictness=(Literal[tuple(STRICTNESS_VALUES)], default_strictness),
        message=(str, Field()),
        quote=(Optional[str], None),
        target=(RuleTarget, Field(default_factory=lambda: RuleTarget(scope=default_scope))),
    )


RULE_MODELS: Dict[str, type] = {code: _build_rule_model(code) for code in reg.CODES}

Rule = Annotated[Union[tuple(RULE_MODELS.values())], Field(discriminator="code")]


class RuleSet(BaseModel):
    """Набор правил (§5 контракта). Профиль отличается заполненным `extends`."""

    model_config = ConfigDict(extra="forbid")

    ruleset_id: str
    ruleset_version: str
    description: Optional[str] = None
    extends: Optional[str] = None
    rules: List[Rule] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_ruleset(self) -> "RuleSet":
        if not self.ruleset_id.strip() or not self.ruleset_version.strip():
            raise ValueError("ruleset_id и ruleset_version не могут быть пустыми")
        seen: set = set()
        for rule in self.rules:
            _non_blank(rule.rule_id, "rule_id")
            _non_blank(rule.message, "message")
            if rule.rule_id in seen:
                raise ValueError(
                    f"rule_id '{rule.rule_id}' встречается в наборе более одного раза"
                )
            seen.add(rule.rule_id)
        return self

    def export_ruleset(self) -> Dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)


def validate_ruleset(data: Dict[str, Any]) -> RuleSet:
    """Проверить JSON-объект набора правил по контракту 2.2.0."""
    return RuleSet.model_validate(data)


def ruleset_json_schema() -> Dict[str, Any]:
    """JSON Schema набора правил (для экспорта и промптов)."""
    return RuleSet.model_json_schema()
