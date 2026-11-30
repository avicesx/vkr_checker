from pydantic import AliasChoices, BaseModel, Field, field_validator
from typing import List, Dict, Any, Optional, Literal
from enum import Enum
from datetime import datetime

# ENUMS (справочники)

class RuleCategory(str, Enum):
    """Категории правил из каталога (вкр.xlsx)."""
    DOCUMENT_SETTINGS = "document_settings"
    HEADINGS = "headings"
    FIGURES = "figures"
    TABLES = "tables"
    FORMULAS = "formulas"
    REFERENCES = "references"
    STRUCTURE = "structure"
    LISTS = "lists"
    NUMBERING = "numbering"
    SCIENTIFIC_STYLE = "scientific_style"
    GENERAL = "general"


class Severity(str, Enum):
    """Критичность нарушения (из ERD Дамира)."""
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class RuleStatus(str, Enum):
    """Статус правила (из ERD Дамира)."""
    DRAFT = "draft"
    REVIEW = "review"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"


class RuleOrigin(str, Enum):
    """Происхождение правила (из ERD Дамира)."""
    LLM = "llm"
    MANUAL = "manual"


class VerificationMethod(str, Enum):
    """Метод проверки (из ERD Дамира)."""
    CODE = "code"
    LLM_RECOMMENDATION = "llm_recommendation"


class RuleSetStatus(str, Enum):
    """Статус набора правил (из ERD Дамира)."""
    DRAFT = "draft"
    ACTIVE = "active"
    ARCHIVE = "archive"


class TrustLevel(str, Enum):
    """Уровень доверия к набору правил (из ERD Дамира)."""
    AUTO = "auto"
    STUDENT_VERIFIED = "student_verified"
    ADMIN_VERIFIED = "admin_verified"


class GenerationMethod(str, Enum):
    """Как создан набор правил (из ERD Дамира)."""
    MANUAL = "manual"
    AI = "ai"
    DELTA = "delta"

# МОДЕЛИ ДАННЫХ

class RuleType(BaseModel):
    """
    Справочник типов правил (таблица Rule_Type из ERD Дамира).
    По каталогу (вкр.xlsx).
    """
    id: Optional[int] = None
    code: str = Field(
        ...,
        description="Машинный код типа (например, font_name, font_size). По нему бэк ищет функцию проверки"
    )
    name: str = Field(..., description="Человекочитаемое название (например, 'Название шрифта')")
    description: Optional[str] = Field(None, description="Описание типа правила")
    category: RuleCategory

    model_config = {"use_enum_values": True}


class Rule(BaseModel):
    """
    Правило (таблица Rule из ERD Дамира).
    """
    id: Optional[int] = None
    ruleset_id: Optional[int] = None
    rule_type_id: Optional[int] = Field(None, description="Ссылка на тип правила из справочника")
    rule_type_code: Optional[str] = Field(None, description="Код типа для удобства")
    name: str = Field(..., description="Короткое название правила")
    display_name: Optional[str] = Field(None, description="Человекочитаемое название правила")
    description: Optional[str] = Field(None, description="Описание правила")
    params: Dict[str, Any] = Field(default_factory=dict, description="JSON с параметрами")
    scope: Optional[str] = Field(
        None,
        description="Область применения: main_text/headings/bibliography/tables"
    )
    quote: Optional[str] = Field(None, description="Цитата из методички")
    quote_location: Optional[str] = Field(None, description="Ссылка на место в методичке")
    confidence: Optional[float] = Field(None, ge=0.0, le=1.0, description="Уверенность AI в правиле")
    status: RuleStatus = RuleStatus.DRAFT
    origin: RuleOrigin = RuleOrigin.LLM
    target_element: Optional[str] = Field(
        None,
        description="К чему применяется: heading/table/figure"
    )
    verification_method: VerificationMethod = VerificationMethod.CODE
    strictness: Severity = Severity.ERROR
    inherited_from_rule_id: Optional[int] = None

    model_config = {"use_enum_values": True}

    @field_validator("params")
    @classmethod
    def params_must_be_dict(cls, v):
        if not isinstance(v, dict):
            raise ValueError("params должен быть словарём")
        return v


class Violation(BaseModel):
    """
    Нарушение (таблица Violation из ERD Дамира).
    """
    id: Optional[int] = None
    check_id: Optional[int] = None
    rule_id: Optional[int] = None
    rule_code: Optional[str] = Field(None, description="Код правила для удобства")
    page_number: Optional[int] = None
    selection_path: Optional[str] = Field(None, description="Путь по разделам (например, 'Глава 2 Параграф 2.1')")
    paragraph_number: Optional[int] = None
    quote: Optional[str] = Field(None, description="Цитата из ВКР, где найдено нарушение")
    expected: str
    found: str
    location: str
    severity: Severity = Severity.ERROR
    comment: Optional[str] = Field(None, description="Пояснение к нарушению")
    status: str = "open"  # open / false_positive

    model_config = {"use_enum_values": True}


class LLMViolation(BaseModel):
    """
    Нарушение, возвращаемое LLM (для валидации ответа).
    Упрощённая версия Violation без ID.
    """
    rule_id: str
    location: str
    found: str
    expected: str
    message: str
    severity: Severity = Severity.WARNING

    model_config = {"use_enum_values": True}

    @field_validator("rule_id")
    @classmethod
    def rule_id_not_empty(cls, v):
        if not v.strip():
            raise ValueError("rule_id не может быть пустым")
        return v


class RuleSetMetadata(BaseModel):
    """
    Метаданные набора правил (таблица RuleSet из ERD Дамира).
    """
    id: Optional[int] = None
    guideline_id: Optional[int] = None
    name: str
    version: str = "1.0"
    generation_method: GenerationMethod = GenerationMethod.AI
    status: RuleSetStatus = RuleSetStatus.DRAFT
    parent_ruleset_id: Optional[int] = None
    confirmed_at: Optional[datetime] = None
    confirmed_by: Optional[str] = None
    trust_level: TrustLevel = TrustLevel.AUTO

    model_config = {"use_enum_values": True}


class RuleSet(BaseModel):
    """
    Полный набор правил (агрегат RuleSet + Rule + RuleType).
    """
    metadata: RuleSetMetadata = Field(
        validation_alias=AliasChoices("metadata", "ruleset")
    )
    rules: List[Rule] = Field(default_factory=list)
    rule_types: List[RuleType] = Field(default_factory=list)

    def get_rule(self, rule_name: str) -> Optional[Rule]:
        """Найти правило по имени."""
        return next((r for r in self.rules if r.name == rule_name), None)

    def get_rules_by_type_code(self, rule_type_code: str) -> List[Rule]:
        """Найти правила по машинному коду типа."""
        return [
            rule for rule in self.rules
            if rule.rule_type_code == rule_type_code
        ]

    def get_rules_by_category(self, category: RuleCategory) -> List[Rule]:
        """Найти все правила категории."""
        return [
            r for r in self.rules
            if r.rule_type_code and
            any(rt.code == r.rule_type_code and rt.category == category for rt in self.rule_types)
        ]

    def export_ruleset(self) -> Dict[str, Any]:
        return self.model_dump(mode="json")
