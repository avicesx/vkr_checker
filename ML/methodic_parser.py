import argparse
import hashlib
import json
import math
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import List, Dict, Any, Optional, Literal, Tuple, Union

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

# Импортируем справочник типов правил из каталога
from rule_types import RULE_TYPES_CATALOG, RULE_TYPES_BY_CODE
from models import (
    GenerationMethod,
    Rule,
    RuleOrigin,
    RuleSet,
    RuleSetMetadata,
    RuleSetStatus,
    RuleStatus,
    TrustLevel,
)
from methodic_hashing import compute_content_hash, normalize_for_hash
from guideline_registry import GuidelineDecision, GuidelineVersionRegistry


PAGE_MARKER_PATTERN = re.compile(r"(?m)^\[\[PAGE:(\d+)\]\]\s*$")
LLM_ONLY_RULE_TYPES = {
    "table_placement",
    "table_format",
    "table_reference",
    "figure_reference",
    "table_numbering",
}

# PYDANTIC-МОДЕЛИ ДЛЯ ВАЛИДАЦИИ ОТВЕТА LLM

class ExtractedRule(BaseModel):
    """
    Модель одного извлечённого правила.
    Валидирует ответ LLM перед сохранением.
    """
    id: Optional[str] = Field(None, description="ID кандидата; формируется парсером")
    rule_type_code: str = Field(
        ...,
        description="Код типа правила из справочника",
        json_schema_extra={"enum": sorted(RULE_TYPES_BY_CODE.keys())},
    )
    category: str = Field(
        "",
        description="Категория правила",
        json_schema_extra={
            "enum": sorted({
                getattr(rt.category, "value", rt.category)
                for rt in RULE_TYPES_CATALOG
            })
        },
    )
    name: str = Field(..., description="Короткое название правила (1-5 слов)")
    description: str = Field(..., description="Описание правила (1-2 предложения)")
    parameters: Dict[str, Any] = Field(default_factory=dict, description="JSON с параметрами")
    quote: str = Field(..., description="Дословная цитата из методички")
    quote_location: Optional[str] = Field(None, description="Где в методичке найдено (страница, раздел)")
    confidence: Optional[float] = Field(
        None, ge=0.0, le=1.0, description="Уверенность AI в правиле, если она откалибрована"
    )
    strictness: Literal["error", "warning", "info"] = Field(
        ..., description="Строгость нарушения: error/warning/info"
    )
    verification_method: Literal["code", "llm_recommendation"] = Field(
        ..., description="Как проверяется: code/llm_recommendation"
    )
    scope: Literal[
        "all",
        "main_text",
        "headings",
        "bibliography",
        "tables",
        "figures",
        "structure",
    ] = Field(..., description="Область применения")
    target_element: Optional[str] = Field(None, description="К чему применяется: heading/table/figure")

    # Поля пост-обработки (заполняются после извлечения)
    needs_human_review: bool = Field(False, description="Требует ли правило ручной проверки")
    review_reason: Optional[str] = Field(None, description="Причина: low_confidence, unknown_type, ambiguous")
    source_chunk: Optional[int] = None
    source_title: Optional[str] = None
    source_section: Optional[str] = None

    model_config = ConfigDict(extra="forbid")

    @field_validator("rule_type_code")
    @classmethod
    def rule_type_code_must_be_valid(cls, v: str) -> str:
        """Проверяем, что код типа есть в справочнике."""
        if v not in RULE_TYPES_BY_CODE:
            allowed = ", ".join(sorted(RULE_TYPES_BY_CODE.keys()))
            raise ValueError(
                f"Недопустимый rule_type_code: '{v}'. "
                f"Разрешены только: {allowed}"
            )
        return v

    @field_validator("category")
    @classmethod
    def category_must_be_valid(cls, v: str) -> str:
        """Проверяем, что категория есть в справочнике."""
        if not v:
            return v
        allowed = {rt.category for rt in RULE_TYPES_CATALOG}
        if v not in allowed:
            raise ValueError(
                f"Недопустимая категория: '{v}'. Разрешены: {', '.join(sorted(allowed))}"
            )
        return v

    @field_validator("quote")
    @classmethod
    def quote_must_not_be_empty(cls, v: str) -> str:
        normalized = v.strip().lower()
        placeholders = (
            "не указано",
            "не указана",
            "нет данных",
            "unknown",
            "not specified",
        )
        if not normalized:
            raise ValueError("Цитата из методички не может быть пустой")
        if normalized in placeholders or any(
            normalized.startswith(f"{placeholder}:")
            or normalized.startswith(f"{placeholder} ")
            for placeholder in placeholders
        ):
            raise ValueError("Цитата является placeholder или содержит отсутствие данных")
        return v.strip()

    @model_validator(mode="after")
    def category_must_match_rule_type(self):
        expected = RULE_TYPES_BY_CODE[self.rule_type_code].category
        if not self.category:
            self.category = expected
            return self
        if self.category != expected:
            supplied_category = self.category
            self.category = expected
            self.needs_human_review = True
            self.review_reason = f"category_normalized:{supplied_category}"
        return self


class LLMResponse(BaseModel):
    """Обёртка для ответа LLM — массив правил."""
    rules: List[ExtractedRule]

    model_config = ConfigDict(extra="forbid")

# ПОСТРОЕНИЕ ПРОМТА

def _build_allowed_codes_section() -> str:
    """Генерирует секцию промта со списком допустимых rule_type_code."""
    lines = ["ДОПУСТИМЫЕ ТИПЫ ПРАВИЛ (rule_type_code) — используй ТОЛЬКО эти коды:"]
    lines.append("")
    for rt in RULE_TYPES_CATALOG:
        lines.append(f"  - {rt.code}: {rt.name} ({rt.description})")
    lines.append("")
    return "\n".join(lines)


def _build_allowed_categories_section() -> str:
    categories = sorted({rt.category for rt in RULE_TYPES_CATALOG})
    return "ДОПУСТИМЫЕ КАТЕГОРИИ: " + ", ".join(categories)


CONCISE_EXTRACTION_PROMPT = """Извлеки формальные требования из одного фрагмента методички.

{allowed_codes}
{allowed_categories}

Извлекай только явные требования к оформлению, структуре или обязательному
содержанию сдаваемой ВКР. Требование должно устанавливать, что в работе должно,
не должно или как именно должно быть оформлено. Не превращай учебный текст,
описание исследовательской деятельности, оглавление, совет, пример или описание
того, что обсуждается в главе, в требование.

Перед извлечением определи смысл высказывания:
- обязательство или предписание («должен», «обязан», «необходимо», «следует»,
  «включается») — извлекай, только если оно относится к самой ВКР;
- запрет («не допускается», «запрещается») — извлекай как обязательное ограничение;
- рекомендация («рекомендуется», «желательно», «целесообразно», «предпочтительно»)
  — не превращай в обязательное требование и не добавляй в rules;
- разрешение или вариант («допускается», «может быть выполнено») — не выдавай
  за обязанность выбрать именно этот вариант;
- описание, пример, вопрос для самопроверки или совет о процессе работы — не извлекай.
Слова сами по себе не доказывают модальность: учитывай предложение и контекст раздела.
«Строгость» — тяжесть нарушения уже установленного требования, а не степень
обязательности и не способ сохранить рекомендацию.

Если требование действует только при условии (например, «для некоторых направлений»,
«при наличии», «при сквозной нумерации»), сохрани это условие в цитате и описании.
Не превращай условное требование в общее для всех ВКР. Если из фрагмента нельзя
установить объект или область применения, не угадывай тип и не добавляй правило.

Одно правило — одно проверяемое положение. Объединяй несколько чисел одного
параметра (например, все поля страницы), но разделяй требования к разным объектам
и действиям. Не дублируй одно и то же положение разными формулировками. Выбирай
тип по объекту и действию в цитате:
- таблица размещается после упоминания -> table_placement;
- ссылка на таблицу/рисунок -> table_reference/figure_reference;
- нумерация таблиц/рисунков -> table_numbering/figure_numbering;
- название или подпись таблицы/рисунка -> table_caption/figure_caption;
- линии, границы, строки, графы или заголовки таблицы -> table_format;
- заголовок второго уровня -> heading_level_2, даже если упомянут абзацный отступ;
- правило о страницах выбирай только если речь действительно о нумерации страниц.
Если подходящего типа нет или тип нельзя определить по цитате, не угадывай — не
добавляй правило.

Для каждого правила дай дословную, минимально достаточную цитату из фрагмента.
Не используй общие знания и не дополняй цитату пересказом. Перед ответом проверь,
что цитата сама подтверждает формулировку, обязательность, условие применения
и выбранный тип.

Заполняй поля по схеме. Человекочитаемые значения должны быть на русском. Параметры
и единицы измерения указывай только если они прямо есть в цитате. Для смысловых
требований используй llm_recommendation; code выбирай, только если цитата задаёт
параметры для детерминированной проверки. Если требования нет, верни пустой массив.
id и category можно не указывать: парсер сформирует их локально. Не оценивай
уверенность модели.

Контекст: {section_context}
Страница: {page_number}
Методичка: {methodic_title}

Фрагмент методички:
\"\"\"
{chunk_text}
\"\"\"

Верни только JSON с объектом {{ "rules": [...] }}."""


# Полный промт с примерами формата; реальные требования берутся только из чанка.
EXTRACTION_PROMPT = """Ты — эксперт по нормоконтролю выпускных квалификационных работ (ВКР) российских вузов.
Твоя задача — извлечь из фрагмента методички ВСЕ формальные требования к ВКР
и представить их в виде строго типизированного JSON-конфига.

# ВАЖНО: ТЫ ДОЛЖЕН СОБЛЮДАТЬ ВСЕ ОГРАНИЧЕНИЯ НИЖЕ. ЕСЛИ ПРАВИЛО НЕ СООТВЕТСТВУЕТ ОГРАНИЧЕНИЯМ — НЕ ИЗВЛЕКАЙ ЕГО.

{allowed_codes}

{allowed_categories}

# ПРАВИЛА РАБОТЫ

1. ИЗВЛЕКАЙ ТОЛЬКО формальные, проверяемые требования к оформлению, структуре или обязательному содержанию ВКР.
   - ✅ "Шрифт Times New Roman, 14 пт" — извлекай
   - ✅ "Поля: левое 30 мм, правое 15 мм" — извлекай
   - ✅ Явное требование к составу введения или заключения — извлекай как семантическое
   - ❌ "Рекомендуется использовать стили Word" — НЕ извлекай (это совет)
   - ❌ "Пример оформления показан на рисунке 1" — НЕ извлекай (это пример)
   - ❌ "Студент должен показать умение..." — НЕ извлекай (это оценка компетенций, а не проверяемое требование к работе)

2. ДЛЯ КАЖДОГО ПРАВИЛА укажи:
   - id: уникальный ID в формате SCREAMING_SNAKE_CASE (например, PAGE_MARGINS, FONT_MAIN)
   - rule_type_code: ТОЛЬКО из списка выше
   - category: ТОЛЬКО из списка выше
   - name: короткое название (1-5 слов)
   - description: описание (1-2 предложения)
   - parameters: конкретные параметры в зависимости от rule_type_code
   - quote: ДОСЛОВНАЯ цитата из методички (ОБЯЗАТЕЛЬНО!)
   - quote_location: где в методичке найдено (если есть номер страницы или раздел)
   - confidence: от 0.0 до 1.0 (если цитата чёткая — 1.0, если интерпретируешь — 0.7-0.9)
   - strictness: error/warning/info
   - verification_method: code/llm_recommendation
   - scope: область применения
   - target_element: к чему применяется (heading/table/figure/paragraph/page/null)
   - needs_human_review: true, если требование неоднозначно, противоречиво или его параметры нельзя уверенно определить; иначе false
   - review_reason: краткая причина ручной проверки или null

3. НЕ ВЫДУМЫВАЙ параметры.
   - Если в методичке сказано "шрифт 14 пт", но не сказано какой — НЕ добавляй font_name
   - Если сказано "поля по ГОСТ", но не указаны числа — НЕ добавляй left_mm, right_mm
   - Если правило неоднозначное, ставь confidence < 0.8 и needs_human_review=true

4. ГРУППИРУЙ связанные параметры в одно правило.
   - ✅ Одно правило PAGE_MARGINS с параметрами {{left_mm, right_mm, top_mm, bottom_mm}}
   - ❌ Четыре отдельных правила для каждого поля

5. РАБОТАЙ ТОЛЬКО С ТЕКУЩЕЙ МЕТОДИЧКОЙ. Примеры ниже показывают формат ответа, а не требования для текущего документа.
   Не копируй значения параметров, названия вузов или правила из примеров.
   Не объединяй требования разных методичек и не делай вывод о применимости по названию файла.

6. ИГНОРИРУЙ:
   - Водяные знаки, номера страниц, колонтитулы
   - Примеры оформления, если они не формулируют явного обязательного требования
   - Общие рекомендации без конкретных параметров
   - Не добавляй правило, если в текущем фрагменте для него нет точного основания
   - Не пропускай требование текущего фрагмента только из-за похожего правила в другом фрагменте

# ФОРМАТ ВЫВОДА

Верни СТРОГО валидный JSON-объект. Никакого текста до или после. Никаких markdown-обёрток.

Структура:
{{
  "rules": [
    {{
      "id": "ID_ПРАВИЛА",
      "rule_type_code": "код_типа",
      "category": "категория",
      "name": "Название",
      "description": "Описание",
      "parameters": {{}},
      "quote": "Дословная цитата",
      "quote_location": "Раздел X, страница Y",
      "confidence": 0.95,
      "strictness": "error",
      "verification_method": "code",
      "scope": "main_text",
      "target_element": null,
      "needs_human_review": false,
      "review_reason": null
    }}
  ]
}}

Если правил нет — верни {{"rules": []}}.

# ПРИМЕРЫ (FEW-SHOT)

## Пример 1: Поля страницы (УрФУ)
ВХОД: "Размеры полей: левое — 30 мм, правое — 15 мм, верхнее и нижнее — 20 мм."
ВЫХОД:
{{
  "rules": [{{
    "id": "PAGE_MARGINS",
    "rule_type_code": "margins",
    "category": "document_settings",
    "name": "Размеры полей страницы",
    "description": "Требования к размерам полей страницы ВКР",
    "parameters": {{"left_mm": 30, "right_mm": 15, "top_mm": 20, "bottom_mm": 20}},
    "quote": "Размеры полей: левое — 30 мм, правое — 15 мм, верхнее и нижнее — 20 мм.",
    "quote_location": "Раздел 'Общие требования к оформлению ВКР'",
    "confidence": 1.0,
    "strictness": "error",
    "verification_method": "code",
    "scope": "all",
    "target_element": "page"
  }}]
}}

## Пример 2: Шрифт основного текста (УрФУ)
ВХОД: "Цвет шрифта текста должен быть черным, размер шрифта — 14 пт для основного текста, 12 пт — для таблиц. Гарнитура шрифта — Times New Roman. Междустрочный интервал – 1,5."
ВЫХОД:
{{
  "rules": [
    {{
      "id": "FONT_NAME_MAIN",
      "rule_type_code": "font_name",
      "category": "document_settings",
      "name": "Гарнитура шрифта основного текста",
      "description": "Требование к названию шрифта для основного текста",
      "parameters": {{"font_name": "Times New Roman"}},
      "quote": "Гарнитура шрифта — Times New Roman.",
      "quote_location": "Раздел 'Общие требования к оформлению ВКР'",
      "confidence": 1.0,
      "strictness": "error",
      "verification_method": "code",
      "scope": "main_text",
      "target_element": "paragraph"
    }},
    {{
      "id": "FONT_SIZE_MAIN",
      "rule_type_code": "font_size",
      "category": "document_settings",
      "name": "Размер шрифта основного текста",
      "description": "Требование к размеру шрифта для основного текста",
      "parameters": {{"font_size_pt": 14}},
      "quote": "размер шрифта — 14 пт для основного текста",
      "quote_location": "Раздел 'Общие требования к оформлению ВКР'",
      "confidence": 1.0,
      "strictness": "error",
      "verification_method": "code",
      "scope": "main_text",
      "target_element": "paragraph"
    }},
    {{
      "id": "FONT_SIZE_TABLE",
      "rule_type_code": "font_size",
      "category": "document_settings",
      "name": "Размер шрифта в таблицах",
      "description": "Требование к размеру шрифта для таблиц",
      "parameters": {{"font_size_pt": 12, "context": "tables"}},
      "quote": "12 пт — для таблиц",
      "quote_location": "Раздел 'Общие требования к оформлению ВКР'",
      "confidence": 1.0,
      "strictness": "error",
      "verification_method": "code",
      "scope": "tables",
      "target_element": "table"
    }},
    {{
      "id": "LINE_SPACING",
      "rule_type_code": "line_spacing",
      "category": "document_settings",
      "name": "Межстрочный интервал",
      "description": "Требование к межстрочному интервалу",
      "parameters": {{"line_spacing": 1.5}},
      "quote": "Междустрочный интервал – 1,5.",
      "quote_location": "Раздел 'Общие требования к оформлению ВКР'",
      "confidence": 1.0,
      "strictness": "error",
      "verification_method": "code",
      "scope": "main_text",
      "target_element": "paragraph"
    }}
  ]
}}

## Пример 3: Нумерация страниц (МПГУ — отличается от УрФУ!)
ВХОД: "Номера страниц проставляются сверху посередине"
ВЫХОД:
{{
  "rules": [{{
    "id": "PAGE_NUMBERING_POSITION",
    "rule_type_code": "page_numbering",
    "category": "numbering",
    "name": "Положение номера страницы",
    "description": "Номер страницы располагается сверху по центру",
    "parameters": {{"position": "top_center"}},
    "quote": "Номера страниц проставляются сверху посередине",
    "quote_location": "Раздел 'Оформление страниц'",
    "confidence": 1.0,
    "strictness": "error",
    "verification_method": "code",
    "scope": "all",
    "target_element": "page"
  }}]
}}

## Пример 4: Нумерация глав (МПГУ — римские цифры, отличается от УрФУ!)
ВХОД: "Главы следует нумеровать римскими, параграфы – арабскими цифрами. Главы должны иметь порядковую нумерацию и обозначаться римскими цифрами с точкой, например: Глава I., Глава II."
ВЫХОД:
{{
  "rules": [{{
    "id": "SECTION_NUMBERING_CHAPTERS",
    "rule_type_code": "section_numbering",
    "category": "numbering",
    "name": "Нумерация глав римскими цифрами",
    "description": "Главы нумеруются римскими цифрами с точкой",
    "parameters": {{"chapter_format": "roman_with_dot", "example": "Глава I."}},
    "quote": "Главы следует нумеровать римскими, параграфы – арабскими цифрами. Главы должны иметь порядковую нумерацию и обозначаться римскими цифрами с точкой, например: Глава I., Глава II.",
    "quote_location": "Раздел 'Нумерация глав, параграфов'",
    "confidence": 1.0,
    "strictness": "error",
    "verification_method": "code",
    "scope": "headings",
    "target_element": "heading"
  }}]
}}

## Пример 5: Перечисления (УрГПУ — дефис, отличается от УрФУ!)
ВХОД: "Перечисления: дефис (другие маркеры не допустимы)"
ВЫХОД:
{{
  "rules": [{{
    "id": "LISTS_FORMAT_MARKER",
    "rule_type_code": "lists_format",
    "category": "lists",
    "name": "Маркер перечисления — дефис",
    "description": "В перечислениях используется дефис, другие маркеры запрещены",
    "parameters": {{"marker": "hyphen", "other_markers_forbidden": true}},
    "quote": "Перечисления: дефис (другие маркеры не допустимы)",
    "quote_location": "Раздел 'Оформление курсовых работ и выпускной квалификационной работы'",
    "confidence": 1.0,
    "strictness": "error",
    "verification_method": "code",
    "scope": "main_text",
    "target_element": "paragraph"
  }}]
}}

## Пример 6: Семантическое правило (требует LLM-проверки)
ВХОД: "Во введении указываются объект и предмет исследования, цель исследования и задачи. Цель ВКР всегда одна, а задачи призваны в прямой последовательности отражать логику предпринятого исследования."
ВЫХОД:
{{
  "rules": [{{
    "id": "INTRODUCTION_CONTENT",
    "rule_type_code": "introduction_content",
    "category": "structure",
    "name": "Содержание введения",
    "description": "Требования к содержанию раздела 'Введение'",
    "parameters": {{
      "required_elements": ["актуальность", "объект исследования", "предмет исследования", "цель", "задачи"],
      "single_goal": true,
      "tasks_match_goal": true
    }},
    "quote": "Во введении указываются объект и предмет исследования, цель исследования и задачи. Цель ВКР всегда одна, а задачи призваны в прямой последовательности отражать логику предпринятого исследования.",
    "quote_location": "Раздел 'Введение'",
    "confidence": 0.9,
    "strictness": "warning",
    "verification_method": "llm_recommendation",
    "scope": "structure",
    "target_element": null
  }}]
}}

## Пример 7: Нечёткое правило (низкая уверенность)
ВХОД: "Рекомендуется использовать автоматические стили Word для оформления заголовков."
ВЫХОД:
{{"rules": []}}
(Это рекомендация, не формальное требование — не извлекаем)

## Пример 8: Правило с параметрами по умолчанию
ВХОД: "Нумерация страниц сквозная, арабскими цифрами."
ВЫХОД:
{{
  "rules": [{{
    "id": "PAGE_NUMBERING_STYLE",
    "rule_type_code": "page_numbering",
    "category": "numbering",
    "name": "Стиль нумерации страниц",
    "description": "Страницы нумеруются арабскими цифрами сквозной нумерацией",
    "parameters": {{"style": "arabic", "continuous": true}},
    "quote": "Нумерация страниц сквозная, арабскими цифрами.",
    "quote_location": "Раздел 'Нумерация'",
    "confidence": 0.85,
    "strictness": "error",
    "verification_method": "code",
    "scope": "all",
    "target_element": "page"
  }}]
}}
(Параметры position, title_page_has_number не указаны — не добавляем)

# ТЕКУЩИЙ ФРАГМЕНТ МЕТОДИЧКИ

Контекст раздела: {section_context}
Номер страницы (если есть): {page_number}
Название методички: {methodic_title}

Текст фрагмента:
\"\"\"
{chunk_text}
\"\"\"

# ЗАДАНИЕ

Извлеки ВСЕ формальные требования из этого фрагмента.
Для каждого требования создай объект по структуре выше.
Если требований нет — верни {{"rules": []}}.

КРИТИЧЕСКИ ВАЖНО:
- Не выдумывай параметры, которых нет в тексте
- Указывай ТОЧНУЮ дословную цитату из методички в поле quote
- Ставь confidence < 1.0, если интерпретируешь текст
- Группируй связанные параметры в одно правило
- Используй ТОЛЬКО коды rule_type_code из списка выше
- Если rule_type_code не подходит — лучше не извлекай правило, чем выдумай код

Верни JSON-объект. НАЧНИ С {{ И ЗАКОНЧИ }}.
Никакого текста до или после JSON. Никаких markdown-обёрток."""

# МОДЕЛИ ДАННЫХ (для чанков и метаданных)

@dataclass
class Chunk:
    """Смысловой фрагмент методички."""
    chunk_id: int
    title: str
    text: str
    start_char: int
    end_char: int
    level: int = 0  # уровень заголовка (0 = без заголовка)
    section_context: str = ""  # контекст раздела (родительский заголовок)
    page_number: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class MethodicMetadata:
    """Метаданные обработанной методички."""
    source_file: str
    content_hash: str
    text_length: int
    chunks_count: int
    rules_count: int
    model: str
    processing_time_sec: float
    llm_calls: int
    llm_time_sec: float
    llm_errors: int  # количество ошибок валидации
    validation_retries: int  # количество retry из-за невалидного ответа
    candidate_stats: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

# ИЗВЛЕЧЕНИЕ ТЕКСТА

def extract_text_from_docx(file_path: str) -> str:
    """Извлекает абзацы и таблицы DOCX, сохраняя порядок и заголовки."""
    try:
        from docx import Document
        from docx.oxml.ns import qn
        from docx.table import Table
        from docx.text.paragraph import Paragraph
    except ImportError:
        print("python-docx не установлен. Выполните: pip install python-docx")
        sys.exit(1)

    doc = Document(file_path)
    parts = []
    for block in doc.element.body.iterchildren():
        if block.tag == qn("w:p"):
            para = Paragraph(block, doc)
            text = para.text.strip()
            if not text:
                continue
            style = para.style.name if para.style else ""
            if style.startswith("Heading"):
                try:
                    level = int(style.split()[-1])
                    parts.append(f"\n{'#' * level} {text}\n")
                except (ValueError, IndexError):
                    parts.append(text)
            else:
                parts.append(text)
        elif block.tag == qn("w:tbl"):
            table = Table(block, doc)
            for row in table.rows:
                cells = [" ".join(cell.text.split()) for cell in row.cells]
                if any(cells):
                    parts.append(" | ".join(cells))
    return "\n".join(parts)


def _clean_pdf_pages(page_texts: List[str]) -> str:
    """Убирает повторяющиеся колонтитулы по краям страниц и отдельно стоящие номера страниц."""
    pages = [[line.strip() for line in text.splitlines()] for text in page_texts]
    pages = [[line for line in lines if line] for lines in pages]
    if not pages:
        return ""

    page_number_offsets: Dict[int, int] = {}
    for page_number, lines in enumerate(pages, 1):
        for line in set(lines[:1] + lines[-1:]):
            if re.fullmatch(r"\d{1,4}", line):
                offset = int(line) - page_number
                page_number_offsets[offset] = page_number_offsets.get(offset, 0) + 1
    min_sequence_pages = max(2, min(3, len(pages)))
    page_number_offsets = {
        offset: count
        for offset, count in page_number_offsets.items()
        if count >= min_sequence_pages
    }

    edge_frequency: Dict[str, int] = {}
    for lines in pages:
        for line in set(lines[:2] + lines[-2:]):
            key = normalize_for_hash(line).casefold()
            edge_frequency[key] = edge_frequency.get(key, 0) + 1

    threshold = max(2, math.ceil(len(pages) * 0.6))
    repeated_edges = {
        line for line, count in edge_frequency.items() if count >= threshold
    }
    cleaned_pages = []
    for page_number, lines in enumerate(pages, 1):
        while lines and (
            (
                re.fullmatch(r"\d{1,4}", lines[0])
                and int(lines[0]) - page_number in page_number_offsets
            )
            or normalize_for_hash(lines[0]).casefold() in repeated_edges
        ):
            lines.pop(0)
        while lines and (
            (
                re.fullmatch(r"\d{1,4}", lines[-1])
                and int(lines[-1]) - page_number in page_number_offsets
            )
            or normalize_for_hash(lines[-1]).casefold() in repeated_edges
        ):
            lines.pop()
        if lines:
            cleaned_pages.append(
                f"[[PAGE:{page_number}]]\n" + "\n".join(lines)
            )
    return "\n\n".join(cleaned_pages)


def _text_without_page_markers(text: str) -> str:
    """Возвращает чистый текст методички без служебных маркеров страниц PDF-парсера."""
    return PAGE_MARKER_PATTERN.sub("", text)


def extract_text_from_pdf(file_path: str) -> str:
    """Извлекает текст PDF, убирая повторные колонтитулы и номера страниц."""
    try:
        import pdfplumber
    except ImportError:
        print("[ERROR] pdfplumber не установлен. Выполните: pip install pdfplumber")
        sys.exit(1)

    page_texts = []
    with pdfplumber.open(file_path) as pdf:
        for page in pdf.pages:
            text = page.extract_text()
            page_texts.append(text or "")
    return _clean_pdf_pages(page_texts)


def extract_text(file_path: str) -> str:
    """Извлекает текст из методички (DOCX или PDF)."""
    path = Path(file_path)
    suffix = path.suffix.lower()

    if suffix == ".docx":
        return extract_text_from_docx(file_path)
    elif suffix == ".pdf":
        return extract_text_from_pdf(file_path)
    elif suffix == ".txt":
        # Плоский текст без разметки (запасной путь для legacy-форматов .doc и
        # пр.: «Сохранить как → Обычный текст»). Экстрактору нужен только текст.
        return Path(file_path).read_text(encoding="utf-8", errors="replace")
    else:
        raise ValueError(
            f"Неподдерживаемый формат: {suffix}. "
            "Используйте .docx, .pdf или .txt "
            "(для .doc сохраните файл как .docx или .txt)"
        )

# ХЭШИРОВАНИЕ И КЭШИРОВАНИЕ

def compute_cache_key(
    content_hash: str,
    model: str,
    max_chunk_chars: int = 10000,
    max_retries: int = 3,
) -> str:
    """Создает ключ кэша с учетом модели, промпта и версии формата результата."""
    prompt_spec = {
        "prompt": CONCISE_EXTRACTION_PROMPT,
        "rule_types": [rule_type.model_dump(mode="json") for rule_type in RULE_TYPES_CATALOG],
        "schema": LLMResponse.model_json_schema(),
        "result_schema_version": 10,
        "max_chunk_chars": max_chunk_chars,
        "max_retries": max_retries,
    }
    prompt_fingerprint = hashlib.sha256(
        json.dumps(prompt_spec, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    cache_spec = {
        "content_hash": content_hash,
        "model": model,
        "prompt_fingerprint": prompt_fingerprint,
    }
    return hashlib.sha256(
        json.dumps(cache_spec, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def compute_text_hash(
    text: str,
    model: str = "",
    max_chunk_chars: int = 10000,
    max_retries: int = 3,
) -> str:
    """Сохраняет совместимость со старым API и возвращает ключ кэша по модели."""
    return compute_cache_key(
        compute_content_hash(text),
        model,
        max_chunk_chars=max_chunk_chars,
        max_retries=max_retries,
    )


def _registry_metadata(decision: GuidelineDecision) -> Dict[str, Any]:
    return {
        "guideline_id": decision.guideline_id,
        "action": decision.action,
        "previous_guideline_id": decision.previous_guideline_id,
        "relation_type": decision.relation_type,
        "similarity": decision.similarity,
    }


def load_cached_rules(cache_dir: Path, cache_key: str) -> Optional[Dict]:
    """Загружает правила из кэша, если они есть."""
    cache_file = cache_dir / f"{cache_key}.json"
    if cache_file.exists():
        with open(cache_file, "r", encoding="utf-8") as f:
            cached = json.load(f)
        try:
            RuleSet.model_validate(cached)
        except ValidationError:
            return None
        extraction = cached.get("extraction")
        if isinstance(extraction, dict) and extraction.get("status") != "completed":
            return None
        return cached
    return None


def save_to_cache(cache_dir: Path, cache_key: str, data: Dict) -> None:
    """Сохраняет результат в кэш."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"{cache_key}.json"
    with open(cache_file, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

# СЕМАНТИЧЕСКИЙ ЧАНКИНГ С КОНТЕКСТОМ

def chunk_by_headings(text: str, max_chunk_chars: int = 10000) -> List[Chunk]:
    """
    Разбивает текст методички на смысловые чанки по заголовкам.
    Каждый чанк знает свой раздел-родитель (section_context) для лучшего понимания LLM.
    max_chunk_chars ≈ 2500 токенов × 4 символа/токен.
    """
    # Паттерн заголовков: # Заголовок, ## Подзаголовок, или "Глава 1", "1.2 Подраздел"
    heading_pattern = re.compile(
        r"^(#{1,6})\s+(.+)$|"
        r"^(Глава\s+\d+|Раздел\s+\d+|ПРИЛОЖЕНИЕ\s+\d*|ПРИЛОЖЕНИЕ\s+[А-Я]).?\s*.+$|"
        r"^(\d+(?:\.\d+)*\s+[А-ЯA-Z].+)$",
        re.MULTILINE
    )

    matches = list(heading_pattern.finditer(text))

    if not matches:
        return _chunk_by_paragraphs(text, max_chunk_chars)

    chunks: List[Chunk] = []
    chunk_id = 0
    section_stack = []  # стек родительских разделов для контекста

    first_heading_start = matches[0].start()
    if text[:first_heading_start].strip():
        preamble_spans = _split_into_bounded_spans(
            text[:first_heading_start],
            max_chunk_chars,
        )
        for part_index, (part_start, part_end) in enumerate(preamble_spans, 1):
            chunk_id += 1
            chunk_text = text[part_start:part_end].strip()
            chunks.append(Chunk(
                chunk_id=chunk_id,
                title="Вводная часть" if len(preamble_spans) == 1 else f"Вводная часть (часть {part_index})",
                text=chunk_text,
                start_char=part_start + len(text[part_start:part_end]) - len(text[part_start:part_end].lstrip()),
                end_char=part_end - (len(text[part_start:part_end]) - len(text[part_start:part_end].rstrip())),
                level=0,
                section_context="",
                page_number=_page_number_in(chunk_text),
            ))

    for i, match in enumerate(matches):
        start = match.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        chunk_text = text[start:end]

        # Определяем уровень заголовка
        level = 0
        title = ""
        if match.group(1):  # Markdown-style (#)
            level = len(match.group(1))
            title = match.group(2)[:100]
        elif match.group(3):  # Глава N / Приложение
            level = 1
            title = match.group(3)[:100]
        elif match.group(4):  # 1.2 Подраздел
            level = match.group(4).count(".") + 1
            title = match.group(4)[:100]

        # Обновляем стек контекста
        while section_stack and section_stack[-1]["level"] >= level:
            section_stack.pop()
        section_stack.append({"level": level, "title": title})

        # Формируем контекст раздела
        section_context = " > ".join(s["title"] for s in section_stack)

        spans = _split_into_bounded_spans(chunk_text, max_chunk_chars)
        for part_index, (part_start, part_end) in enumerate(spans, 1):
            chunk_id += 1
            raw_part = chunk_text[part_start:part_end]
            leading = len(raw_part) - len(raw_part.lstrip())
            trailing = len(raw_part) - len(raw_part.rstrip())
            part_title = title
            if len(spans) > 1:
                part_title = f"{title} (часть {part_index})"
            chunks.append(Chunk(
                chunk_id=chunk_id,
                title=part_title,
                text=raw_part.strip(),
                start_char=start + part_start + leading,
                end_char=start + part_end - trailing,
                level=level,
                section_context=section_context,
                page_number=_page_number_in(raw_part),
            ))

    return chunks


def _page_number_in(text: str) -> Optional[int]:
    match = PAGE_MARKER_PATTERN.search(text)
    return int(match.group(1)) if match else None


def _normalize_quote_for_match(text: str) -> str:
    # Перенос строки на дефисе («квалифи-\nкационным», «50–\n90») склеиваем;
    # неоднозначность «дефис был в слове или нет» снимаем ниже, удаляя все дефисы.
    unhyphenated = re.sub(r"(?<=\w)[\-\u2010-\u2015\u2212]\s*\n\s*(?=\w)", "", text)
    unified = re.sub(r"[«»“”„‟]", '"', unhyphenated)
    unified = unified.replace("‘", "'").replace("’", "'")
    normalized = normalize_for_hash(unified).casefold()
    # Дефисы и тире не участвуют в совпадении: PDF и модель используют разные
    # варианты, а пробелы вокруг них после переносов строк непредсказуемы.
    without_dashes = re.sub(r"[\-\u2010-\u2015\u2212]", "", normalized)
    return re.sub(r"\s+", " ", without_dashes).strip()


def _quote_fragments(quote: str) -> List[str]:
    """Фрагменты цитаты, разбитой моделью многоточием."""
    normalized = _normalize_quote_for_match(quote).strip("\"' ")
    fragments = [f.strip(" .") for f in re.split(r"\.{2,}|…", normalized)]
    return [f for f in fragments if len(f) >= 8]


def _quote_matches_text(quote: str, text: str) -> bool:
    # Модель нередко оборачивает цитату в кавычки — снимаем их перед сравнением.
    normalized_quote = _normalize_quote_for_match(quote).strip("\"' ")
    if not normalized_quote:
        return False
    normalized_text = _normalize_quote_for_match(text)
    if normalized_quote in normalized_text:
        return True
    # Цитата, сокращённая многоточием, подтверждается по всем фрагментам.
    fragments = _quote_fragments(quote)
    return bool(fragments) and all(f in normalized_text for f in fragments)


def _is_toc_or_page_marker(text: str) -> bool:
    return bool(
        re.search(r"(?:\.{3,}|…{2,}|·{3,})[.\s]*\d+\s*$", text.strip())
    )


def _is_self_check_question(text: str) -> bool:
    return "?" in text


def _page_for_quote(
    quote: str,
    text: str,
    fallback_page: Optional[int] = None,
) -> Optional[int]:
    markers = list(PAGE_MARKER_PATTERN.finditer(text))
    if not markers:
        return fallback_page if _quote_matches_text(quote, text) else None

    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(text)
        page_text = text[marker.end():end]
        if _quote_matches_text(quote, page_text):
            return int(marker.group(1))

    if len(markers) == 1 and _quote_matches_text(quote, text):
        return int(markers[0].group(1))
    return None


def _as_number(value: str) -> Union[int, float]:
    number = float(value.replace(",", "."))
    return int(number) if number.is_integer() else number


def _measurement_in_mm(value: str, unit: str) -> Union[int, float]:
    number = float(value.replace(",", "."))
    if unit.casefold() in {"см", "cm"}:
        number *= 10
    return int(number) if number.is_integer() else number


def _scope_for_rule_type(rule_type_code: str, quote: str = "") -> str:
    if rule_type_code == "font_size" and re.search(
        r"\bтаблиц\w*\b",
        quote,
        re.IGNORECASE,
    ):
        return "tables"
    if rule_type_code.startswith("heading") or rule_type_code == "section_numbering":
        return "headings"
    if rule_type_code.startswith("table"):
        return "tables"
    if rule_type_code.startswith("figure"):
        return "figures"
    if rule_type_code in {"references_list", "intext_citation", "quotation"}:
        return "bibliography"
    if rule_type_code in {
        "structure_required",
        "abstract_content",
        "introduction_content",
        "conclusion_content",
        "toc_format",
        "appendix_format",
    }:
        return "structure"
    if rule_type_code in {"margins", "page_format", "page_numbering"}:
        return "all"
    return "main_text"


def _target_element_for_rule_type(rule_type_code: str) -> Optional[str]:
    if rule_type_code.startswith("heading"):
        return "heading"
    if rule_type_code.startswith("table"):
        return "table"
    if rule_type_code.startswith("figure"):
        return "figure"
    return None


def _candidate_id(rule_type_code: str, quote: str) -> str:
    fingerprint = hashlib.sha256(
        f"{rule_type_code}\n{_normalize_quote_for_match(quote)}".encode("utf-8")
    ).hexdigest()[:10].upper()
    return f"{rule_type_code.upper()}_{fingerprint}"


def _correct_obvious_rule_type(rule: ExtractedRule) -> None:
    quote = _normalize_quote_for_match(rule.quote)
    inferred_code = None
    if re.search(r"\bгарнитура\s+шрифта\b|\btimes new roman\b", quote):
        inferred_code = "font_name"
    elif re.search(
        r"\bразмер\s+шрифта\b|\b\d+(?:[.,]\d+)?\s*(?:пт|pt)\b",
        quote,
    ):
        inferred_code = "font_size"
    elif (
        re.search(r"\bтаблиц\w*\b", quote)
        and re.search(r"\b(?:располаг\w*|размещ\w*)\b", quote)
        and re.search(r"\b(?:после|следующ\w*)\b", quote)
    ):
        inferred_code = "table_placement"
    elif (
        re.search(r"\bтаблиц\w*\b", quote)
        and re.search(r"\bссылк\w*\b", quote)
    ):
        inferred_code = "table_reference"
    elif (
        re.search(r"\bрисунк\w*\b", quote)
        and re.search(r"\bссылк\w*\b", quote)
    ):
        inferred_code = "figure_reference"
    elif (
        re.search(r"\b(?:рисунк\w*|иллюстрац\w*)\b", quote)
        and re.search(r"\b(?:нумер\w*|нумерац\w*|обознач\w*)\b", quote)
    ):
        inferred_code = "figure_numbering"
    elif (
        re.search(r"\b(?:рисунк\w*|иллюстрац\w*)\b", quote)
        and re.search(
            r"\b(?:подпис\w*|наименован\w*|подрисуночн\w*)\b",
            quote,
        )
    ):
        inferred_code = "figure_caption"
    elif (
        re.search(r"\bтаблиц\w*\b", quote)
        and re.search(r"\b(?:нумер\w*|нумерац\w*|обознач\w*)\b", quote)
    ):
        inferred_code = "table_numbering"
    elif (
        re.search(r"\bтаблиц\w*\b", quote)
        and re.search(
            r"\b(?:лини\w*|границ\w*|строк\w*|граф\w*|ячейк\w*)\b",
            quote,
        )
    ):
        inferred_code = "table_format"
    elif (
        re.search(r"\bсодержани\w*\b", quote)
        and re.search(r"\b(?:включа\w*|содерж\w*)\b", quote)
    ):
        inferred_code = "toc_format"
    elif re.search(
        r"\bзаголов\w*\b.{0,50}\b(?:второго|2-го|2)\s+уровн",
        quote,
    ):
        inferred_code = "heading_level_2"
    elif re.search(r"\bзаголов\w*\b.{0,60}\bпервого\s+уровн", quote):
        inferred_code = "heading_level_1"
    elif re.search(r"\bпол\w*\b.{0,30}\d+(?:[.,]\d+)?\s*(?:мм|см)", quote):
        inferred_code = "margins"
    elif re.search(r"\bабзацн\w*\s+отступ", quote):
        inferred_code = "paragraph_indent"
    elif re.search(r"\bмежстрочн\w*\s+интервал", quote):
        inferred_code = "line_spacing"

    if inferred_code and inferred_code != rule.rule_type_code:
        supplied_code = rule.rule_type_code
        rule.rule_type_code = inferred_code
        rule_type = RULE_TYPES_BY_CODE[inferred_code]
        rule.id = _candidate_id(inferred_code, rule.quote)
        rule.category = getattr(rule_type.category, "value", rule_type.category)
        rule.name = rule_type.name
        rule.scope = _scope_for_rule_type(inferred_code, rule.quote)
        rule.target_element = _target_element_for_rule_type(inferred_code)
        _mark_for_review(
            rule,
            f"rule_type_corrected:{supplied_code}->{inferred_code}",
        )


def _rule_type_is_supported_by_quote(rule: ExtractedRule) -> bool:
    quote = _normalize_quote_for_match(rule.quote)
    if rule.rule_type_code == "figure_reference":
        return bool(
            re.search(r"\b(?:рисунк\w*|иллюстрац\w*)\b", quote)
            and re.search(r"\bссылк\w*\b", quote)
        )
    if rule.rule_type_code == "figure_numbering":
        return bool(
            re.search(r"\b(?:рисунк\w*|иллюстрац\w*)\b", quote)
            and re.search(r"\b(?:нумер\w*|нумерац\w*|обознач\w*)\b", quote)
        )
    if rule.rule_type_code == "figure_caption":
        return bool(
            re.search(r"\b(?:рисунк\w*|иллюстрац\w*)\b", quote)
            and re.search(
                r"\b(?:подпис\w*|наименован\w*|помещ\w*|располаг\w*)\b",
                quote,
            )
        )
    if rule.rule_type_code == "table_placement":
        return bool(
            re.search(r"\bтаблиц\w*\b", quote)
            and re.search(r"\b(?:располаг\w*|размещ\w*)\b", quote)
            and re.search(r"\b(?:после|следующ\w*)\b", quote)
        )
    if rule.rule_type_code == "table_reference":
        return bool(
            re.search(r"\bтаблиц\w*\b", quote)
            and re.search(r"\bссылк\w*\b", quote)
        )
    if rule.rule_type_code == "table_numbering":
        return bool(
            re.search(r"\bтаблиц\w*\b", quote)
            and re.search(r"\b(?:нумер\w*|нумерац\w*|обознач\w*)\b", quote)
        )
    if rule.rule_type_code == "table_format":
        return bool(
            re.search(r"\bтаблиц\w*\b", quote)
            and re.search(
                r"\b(?:лини\w*|границ\w*|строк\w*|граф\w*|ячейк\w*)\b",
                quote,
            )
        )
    if rule.rule_type_code == "toc_format":
        return bool(
            re.search(r"\b(?:содержани\w*|оглавлени\w*)\b", quote)
            and re.search(
                r"\b(?:включа\w*|содерж\w*|отточ\w*|заголов\w*)\b",
                quote,
            )
        )
    if rule.rule_type_code == "scientific_style":
        has_scientific_style = bool(
            re.search(r"\bнаучн\w*\b.{0,40}\bстил\w*\b", quote)
            or re.search(r"\bстил\w*\b.{0,40}\bнаучн\w*\b", quote)
        )
        has_requirement_language = bool(re.search(
            r"\b(?:должн\w*|следует|необходим\w*|требован\w*|соблюд\w*|"
            r"соответств\w*)\b",
            quote,
        ))
        return has_scientific_style and has_requirement_language
    if rule.rule_type_code == "abstract_content":
        return bool(
            re.search(r"\b(?:реферат|аннотац\w*|ключев\w*\s+слов)\b", quote)
        )
    if rule.rule_type_code == "structure_required":
        has_structural_element = bool(re.search(
                r"\b(?:титульн\w*\s+лист|реферат|содержани\w*|введени\w*|"
                r"основн\w*\s+част\w*|заключени\w*|список\s+(?:использованных\s+)?"
                r"источник\w*|приложени\w*)\b",
                quote,
            ))
        has_requirement_language = bool(re.search(
            r"\b(?:должн\w*|обязательн\w*|состо\w*|включа\w*|предусмотр\w*)\b",
            quote,
        ))
        return has_structural_element and has_requirement_language
    return True


def _correct_verification_method(rule: ExtractedRule) -> None:
    requires_llm = rule.rule_type_code in LLM_ONLY_RULE_TYPES or (
        rule.rule_type_code in {"figure_caption", "figure_numbering"}
        and not rule.parameters
    )
    if requires_llm and rule.verification_method == "code":
        rule.verification_method = "llm_recommendation"
        _mark_for_review(
            rule,
            "verification_method_corrected:code->llm_recommendation",
        )


def _parameters_from_quote(rule: ExtractedRule) -> Dict[str, Any]:
    # Для извлечения параметров дефисы значимы (диапазоны вида «1–2 пт»),
    # поэтому используем мягкую нормализацию, а не матчинговую.
    quote = normalize_for_hash(rule.quote).casefold()
    measurement = r"(\d+(?:[.,]\d+)?)\s*(мм|см)"
    parameters: Dict[str, Any] = {}

    if rule.rule_type_code == "margins":
        side_patterns = {
            "left_mm": r"\bлев\w*\s*(?:поле)?\s*[:—–-]?\s*" + measurement,
            "right_mm": r"\bправ\w*\s*(?:поле)?\s*[:—–-]?\s*" + measurement,
            "top_mm": r"\bверх\w*\s*(?:поле)?\s*[:—–-]?\s*" + measurement,
            "bottom_mm": r"\bниж\w*\s*(?:поле)?\s*[:—–-]?\s*" + measurement,
        }
        for key, pattern in side_patterns.items():
            match = re.search(pattern, quote)
            if match:
                parameters[key] = _measurement_in_mm(match.group(1), match.group(2))
        shared_vertical = re.search(
            r"\bверх\w*\s+и\s+ниж\w*\s*[:—–-]?\s*" + measurement,
            quote,
        )
        if shared_vertical:
            value = _measurement_in_mm(shared_vertical.group(1), shared_vertical.group(2))
            parameters.setdefault("top_mm", value)
            parameters.setdefault("bottom_mm", value)

    elif rule.rule_type_code == "font_size":
        absolute_size_quote = re.sub(
            r"\b\d+(?:[.,]\d+)?\s*[–—-]\s*\d+(?:[.,]\d+)?\s*(?:пт\b|pt\b|кег(?:ль)?)",
            " ",
            quote,
            flags=re.IGNORECASE,
        )
        sizes = re.findall(
            r"(\d+(?:[.,]\d+)?)\s*(?:пт\b|pt\b|кег(?:ль)?)",
            absolute_size_quote,
            re.IGNORECASE,
        )
        if len(sizes) == 1:
            parameters["font_size_pt"] = _as_number(sizes[0])

    elif rule.rule_type_code == "line_spacing":
        spacing = re.search(
            r"\bмежстрочн\w*\s+интервал\w*[^0-9]{0,20}(\d+(?:[.,]\d+)?)",
            quote,
        )
        if spacing:
            parameters["line_spacing"] = _as_number(spacing.group(1))
        elif re.search(r"через\s+полуторн\w*\s+интервал", quote):
            parameters["line_spacing"] = 1.5

    elif rule.rule_type_code == "paragraph_indent":
        indent = re.search(
            r"\bабзацн\w*\s+отступ\w*.{0,80}?(\d+(?:[.,]\d+)?)\s*(см|мм)",
            quote,
        )
        if indent:
            value = float(indent.group(1).replace(",", "."))
            if indent.group(2) == "мм":
                value /= 10
            parameters["first_line_indent_cm"] = int(value) if value.is_integer() else value

    elif rule.rule_type_code == "font_name":
        font = re.search(
            r"\b(Times\s+New\s+Roman|Arial|Calibri|Garamond)\b",
            quote,
            re.IGNORECASE,
        )
        if font:
            canonical_names = {
                "times new roman": "Times New Roman",
                "arial": "Arial",
                "calibri": "Calibri",
                "garamond": "Garamond",
            }
            parameters["font_name"] = canonical_names[font.group(1).casefold()]

    return parameters


def _fill_parameters_from_quote(rule: ExtractedRule) -> None:
    parsed_parameters = _parameters_from_quote(rule)
    if rule.rule_type_code in {
        "margins",
        "font_size",
        "line_spacing",
        "paragraph_indent",
        "font_name",
    }:
        if rule.parameters and rule.parameters != parsed_parameters:
            _mark_for_review(rule, "model_parameters_replaced_with_quote_values")
        rule.parameters = parsed_parameters
    elif not rule.parameters:
        rule.parameters = parsed_parameters
    if parsed_parameters:
        rule.verification_method = "code"
        _mark_for_review(rule, "parameters_parsed_from_verified_quote")


def _mark_for_review(rule: ExtractedRule, reason: str) -> None:
    rule.needs_human_review = True
    reasons = [item for item in (rule.review_reason or "").split(";") if item]
    if reason not in reasons:
        reasons.append(reason)
    rule.review_reason = ";".join(reasons)


def _is_latin_dominant(text: Optional[str], threshold: float = 0.25) -> bool:
    letters = [character for character in (text or "") if character.isalpha()]
    if not letters:
        return False
    latin_letters = sum(character.isascii() for character in letters)
    return latin_letters / len(letters) > threshold


def _split_into_bounded_spans(text: str, max_chars: int) -> List[Tuple[int, int]]:
    """Разбивает непустые абзацные спаны, жёстко разрезая слишком длинные абзацы."""
    if max_chars < 1:
        raise ValueError("max_chars должен быть больше нуля")

    paragraphs = [
        (match.start(), match.start() + len(match.group().rstrip()))
        for match in re.finditer(r"\S.*?(?=\n\s*\n|\Z)", text, re.DOTALL)
        if match.group().strip()
    ]
    spans: List[Tuple[int, int]] = []
    current_start: Optional[int] = None
    current_end: Optional[int] = None

    def flush_current() -> None:
        nonlocal current_start, current_end
        if current_start is not None and current_end is not None:
            spans.append((current_start, current_end))
        current_start = None
        current_end = None

    for paragraph_start, paragraph_end in paragraphs:
        if paragraph_end - paragraph_start > max_chars:
            flush_current()
            cursor = paragraph_start
            while cursor < paragraph_end:
                limit = min(cursor + max_chars, paragraph_end)
                if limit < paragraph_end:
                    split_at = max(
                        text.rfind(" ", cursor, limit),
                        text.rfind("\n", cursor, limit),
                        text.rfind("\t", cursor, limit),
                    )
                    if split_at <= cursor:
                        split_at = limit
                    part_end = split_at
                else:
                    part_end = limit
                if part_end > cursor:
                    spans.append((cursor, part_end))
                cursor = part_end
                while cursor < paragraph_end and text[cursor].isspace():
                    cursor += 1
            continue

        if current_start is None:
            current_start, current_end = paragraph_start, paragraph_end
        elif paragraph_end - current_start <= max_chars:
            current_end = paragraph_end
        else:
            flush_current()
            current_start, current_end = paragraph_start, paragraph_end

    flush_current()
    return spans


def _chunk_by_paragraphs(text: str, max_chunk_chars: int) -> List[Chunk]:
    """Разбиение по абзацам, если заголовков нет."""
    spans = _split_into_bounded_spans(text, max_chunk_chars)
    chunks = []
    for chunk_id, (start, end) in enumerate(spans, 1):
        raw_chunk = text[start:end]
        leading = len(raw_chunk) - len(raw_chunk.lstrip())
        trailing = len(raw_chunk) - len(raw_chunk.rstrip())
        chunks.append(Chunk(
            chunk_id=chunk_id,
            title=f"Фрагмент {chunk_id}",
            text=raw_chunk.strip(),
            start_char=start + leading,
            end_char=end - trailing,
            level=0,
            section_context="",
            page_number=_page_number_in(raw_chunk),
        ))
    return chunks

# LLM-ВЫЗОВЫ С PYDANTIC-ВАЛИДАЦИЕЙ

class OllamaClient:
    """Клиент для работы с Ollama с Pydantic-валидацией ответа."""

    def __init__(self, model: str = "qwen2.5:7b", request_timeout_sec: int = 180,
                 num_ctx: int = 16384, num_predict: int = 4000,
                 temperature: float = 0.1):
        self.model = model
        self.request_timeout_sec = request_timeout_sec
        self.num_ctx = num_ctx
        self.num_predict = num_predict
        self.temperature = temperature
        try:
            import ollama
            self.ollama = ollama
        except ImportError:
            raise RuntimeError(
                "Пакет Python ollama не установлен. Выполните: pip install ollama"
            ) from None
        self._check_availability()

    def _check_availability(self) -> None:
        """Проверяет доступность API и модели до запуска извлечения чанков."""
        try:
            response = self.ollama.list()
        except Exception as exc:
            raise RuntimeError(
                "Ollama недоступна или не отвечает. Запустите Ollama "
                "и проверьте API http://127.0.0.1:11434/api/tags"
            ) from exc

        if isinstance(response, dict):
            models = response.get("models", [])
        else:
            models = getattr(response, "models", []) or []
        installed = set()
        for item in models:
            if isinstance(item, dict):
                name = item.get("model") or item.get("name")
            else:
                name = getattr(item, "model", None) or getattr(item, "name", None)
            if name:
                installed.add(str(name).lower())

        if installed:
            requested = str(self.model).lower()
            # Имя без тега сопоставляется с <name>:latest (локальные модели
            # ollama create регистрируются именно так).
            if (requested not in installed
                    and f"{requested}:latest" not in installed):
                available = ", ".join(sorted(installed))
                raise RuntimeError(
                    f"Модель Ollama '{self.model}' не установлена. "
                    f"Установите: ollama pull {self.model}. "
                    f"Доступные модели: {available}"
                )

    def _chat(
        self,
        prompt: str,
        response_schema: Optional[Dict[str, Any]] = None,
        num_predict: Optional[int] = None,
        timeout_sec: Optional[int] = None,
        temperature: Optional[float] = None,
    ) -> str:
        """Отправляет запрос напрямую через локальный API с ограничением времени.

        num_predict, timeout_sec и temperature переопределяют настройки клиента
        (эскалация лимитов, независимые прогоны оценки уверенности).
        """
        if response_schema is None:
            response_schema = LLMResponse.model_json_schema()
        if num_predict is None:
            num_predict = self.num_predict
        if timeout_sec is None:
            timeout_sec = self.request_timeout_sec
        if temperature is None:
            temperature = self.temperature
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "format": response_schema,
            "think": False,
            "keep_alive": "10m",
            "options": {
                "temperature": temperature,
                "num_ctx": self.num_ctx,
                "num_predict": num_predict,
            },
        }
        request = urllib.request.Request(
            "http://127.0.0.1:11434/api/chat",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request,
                timeout=timeout_sec,
            ) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
            raise RuntimeError(
                f"Ollama API вернула HTTP {exc.code}: {detail}"
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(
                f"Ollama недоступна на http://127.0.0.1:11434: {exc.reason}"
            ) from exc
        except TimeoutError as exc:
            raise TimeoutError(
                f"Ответ Ollama не получен за {timeout_sec} секунд"
            ) from exc
        except (ConnectionError, http.client.HTTPException, OSError) as exc:
            # Разрыв соединения (модель перезагружена, keep-alive истёк,
            # сеть/прокси) — единый сигнал «повтори попытку» для вызывающих.
            raise RuntimeError(
                f"Сбой соединения с Ollama: {exc}"
            ) from exc

        if data.get("done_reason") == "length":
            raise RuntimeError(
                "Ответ Ollama обрезан ограничением длины генерации "
                "(done_reason=length)"
            )

        message = data.get("message", {})
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise RuntimeError("Ollama API вернула ответ без message.content")
        return content

    def extract_rules(
        self,
        chunk: Chunk,
        methodic_title: str,
        max_retries: int = 3
    ) -> Tuple[List[ExtractedRule], int, str, List[Dict[str, Any]]]:
        """
        Извлекает правила из одного чанка с Pydantic-валидацией.
        Возвращает правила, число повторов, ошибку и кандидатов для модерации.
        """
        allowed_codes = _build_allowed_codes_section()
        allowed_categories = _build_allowed_categories_section()

        prompt = CONCISE_EXTRACTION_PROMPT.format(
            allowed_codes=allowed_codes,
            allowed_categories=allowed_categories,
            section_context=chunk.section_context or "Неизвестный раздел",
            page_number=chunk.page_number or "Неизвестно",
            methodic_title=methodic_title,
            chunk_text=chunk.text
        )

        last_error = ""
        retries_used = 0
        review_candidates: List[Dict[str, Any]] = []

        for attempt in range(max_retries):
            try:
                raw = self._chat(prompt).strip()

                # Извлекаем JSON-объект
                start = raw.find("{")
                end = raw.rfind("}")
                if start == -1 or end == -1:
                    last_error = (
                        "JSON-объект не найден в ответе"
                        f"\nraw_response: {raw[:600].replace(chr(10), ' ')}"
                    )
                    retries_used += 1
                    if attempt < max_retries - 1:
                        prompt = self._build_retry_prompt(prompt, raw, last_error)
                    continue

                json_str = raw[start:end + 1]
                data = json.loads(json_str)
                if not isinstance(data, dict):
                    raise ValueError("Ответ Ollama должен быть JSON-объектом")

                # Валидируем правила по отдельности: один конфликтный объект
                # не должен выбрасывать все остальные корректно извлечённые правила.
                rules_data = data.get("rules") if isinstance(data, dict) else None
                if not isinstance(rules_data, list):
                    raise ValueError("Ответ Ollama не содержит массив rules")
                validated_rules = []
                invalid_rules = []
                for index, rule_data in enumerate(rules_data):
                    if not isinstance(rule_data, dict):
                        review_candidates.append({
                            "kind": "schema_invalid_rule",
                            "needs_human_review": True,
                            "review_reason": "schema_validation_failed",
                            "candidate": rule_data,
                            "validation_error": "Ожидался JSON-объект правила",
                        })
                        invalid_rules.append(f"rules.{index}: объект не найден")
                        continue
                    try:
                        extracted_rule = ExtractedRule.model_validate(rule_data)
                        extracted_rule.confidence = None
                        extracted_rule.needs_human_review = True
                        _mark_for_review(
                            extracted_rule,
                            "candidate_requires_manual_confirmation",
                        )
                        quote_matches = _quote_matches_text(
                            extracted_rule.quote,
                            chunk.text,
                        )
                        if not quote_matches:
                            _mark_for_review(extracted_rule, "quote_not_found")
                        extracted_rule.id = _candidate_id(
                            extracted_rule.rule_type_code,
                            extracted_rule.quote,
                        )
                        extracted_rule.scope = _scope_for_rule_type(
                            extracted_rule.rule_type_code,
                            extracted_rule.quote,
                        )
                        extracted_rule.target_element = _target_element_for_rule_type(
                            extracted_rule.rule_type_code
                        )
                        if not quote_matches:
                            review_candidates.append({
                                "kind": "quote_unverified_candidate",
                                "needs_human_review": True,
                                "review_reason": "quote_not_found",
                                "candidate": extracted_rule.model_dump(mode="json"),
                            })
                            continue

                        if _is_toc_or_page_marker(extracted_rule.quote):
                            _mark_for_review(extracted_rule, "toc_or_page_marker")
                            review_candidates.append({
                                "kind": "toc_or_page_marker_candidate",
                                "needs_human_review": True,
                                "review_reason": "toc_or_page_marker",
                                "candidate": extracted_rule.model_dump(mode="json"),
                            })
                            continue

                        if _is_self_check_question(extracted_rule.quote):
                            _mark_for_review(extracted_rule, "self_check_question")
                            review_candidates.append({
                                "kind": "non_requirement_candidate",
                                "needs_human_review": True,
                                "review_reason": "self_check_question",
                                "candidate": extracted_rule.model_dump(mode="json"),
                            })
                            continue

                        _correct_obvious_rule_type(extracted_rule)
                        if not _rule_type_is_supported_by_quote(extracted_rule):
                            _mark_for_review(
                                extracted_rule,
                                "rule_type_not_supported_by_quote",
                            )
                            review_candidates.append({
                                "kind": "rule_type_unverified_candidate",
                                "needs_human_review": True,
                                "review_reason": "rule_type_not_supported_by_quote",
                                "candidate": extracted_rule.model_dump(mode="json"),
                            })
                            continue

                        _correct_verification_method(extracted_rule)
                        _fill_parameters_from_quote(extracted_rule)
                        if (
                            extracted_rule.verification_method == "code"
                            and not extracted_rule.parameters
                        ):
                            _mark_for_review(extracted_rule, "missing_parameters")
                            review_candidates.append({
                                "kind": "uncheckable_code_candidate",
                                "needs_human_review": True,
                                "review_reason": "missing_parameters",
                                "candidate": extracted_rule.model_dump(mode="json"),
                            })
                            continue
                        if not extracted_rule.quote_location:
                            quote_page = _page_for_quote(
                                extracted_rule.quote,
                                chunk.text,
                                chunk.page_number,
                            )
                            if quote_page is not None:
                                extracted_rule.quote_location = f"Страница {quote_page}"
                        elif _is_latin_dominant(extracted_rule.quote_location):
                            extracted_rule.quote_location = None
                            _mark_for_review(extracted_rule, "quote_location_not_russian")
                            quote_page = _page_for_quote(
                                extracted_rule.quote,
                                chunk.text,
                                chunk.page_number,
                            )
                            if quote_page is not None:
                                extracted_rule.quote_location = f"Страница {quote_page}"
                        validated_rules.append(extracted_rule)
                    except ValidationError as rule_error:
                        review_candidates.append({
                            "kind": "schema_invalid_rule",
                            "needs_human_review": True,
                            "review_reason": "schema_validation_failed",
                            "candidate": rule_data,
                            "validation_error": str(rule_error)[:500],
                        })
                        invalid_rules.append(
                            f"rules.{index}: {str(rule_error)[:250]}"
                        )
                if invalid_rules:
                    print(
                        "      [WARN] Пропущены невалидные объекты в ответе: "
                        + "; ".join(invalid_rules)[:500]
                    )
                return validated_rules, retries_used, "", review_candidates

            except ValidationError as e:
                raw_preview = (raw if 'raw' in locals() else "")[:600].replace("\n", " ")
                last_error = (
                    f"Pydantic validation error: {str(e)[:150]}"
                    f"\nraw_response: {raw_preview}"
                )
                retries_used += 1
                if attempt < max_retries - 1:
                    prompt = self._build_retry_prompt(prompt, last_error)
                continue
            except (json.JSONDecodeError, ValueError, RuntimeError, TimeoutError) as e:
                raw_preview = (raw if 'raw' in locals() else "")[:600].replace("\n", " ")
                last_error = f"{str(e)[:200]}\nraw_response: {raw_preview}"
                retries_used += 1
                if attempt < max_retries - 1:
                    prompt = self._build_retry_prompt(prompt, raw if 'raw' in locals() else "", last_error)
                continue

        return [], retries_used, last_error, review_candidates

    def _build_retry_prompt(self, original_prompt: str, error: str) -> str:
        """Строит уточняющий промт для retry."""
        return f"""{original_prompt}

# ОШИБКА В ПРЕДЫДУЩЕМ ОТВЕТЕ
Не удалось разобрать предыдущий ответ: {error}
Сгенерируй ответ заново, кратко и строго по JSON-схеме. Не копируй и не
продолжай предыдущий ответ. Не добавляй рекомендации, разрешения, описания и
примеры как обязательные требования. Закончи JSON полностью; никакого текста
до или после объекта."""

# ПОСТ-ОБРАБОТКА

def post_process_rules(rules: List[ExtractedRule]) -> Dict[str, Any]:
    """
    Пост-обработка извлечённых правил:
    - Помечает правила с низкой уверенностью как "требует человека"
    - Считает число кандидатов по типам, не выдавая это за качество/полноту
    - Возвращает статистику
    """
    for rule in rules:
        rule_type = RULE_TYPES_BY_CODE.get(rule.rule_type_code)
        if rule_type:
            if _is_latin_dominant(rule.name):
                rule.name = rule_type.name
                _mark_for_review(rule, "human_name_replaced_with_russian_catalog_label")
            if _is_latin_dominant(rule.description):
                rule.description = rule_type.description or (
                    f"Требование: {rule_type.name.lower()}."
                )
                _mark_for_review(rule, "english_description_replaced_with_catalog_text")
        if _is_latin_dominant(rule.quote_location):
            rule.quote_location = None
            _mark_for_review(rule, "quote_location_not_russian")

        if rule.confidence is None:
            _mark_for_review(rule, "confidence_not_calibrated")
        elif rule.confidence < 0.7:
            _mark_for_review(rule, "low_confidence")
        if rule.rule_type_code not in RULE_TYPES_BY_CODE:
            _mark_for_review(rule, "unknown_type")
        if (
            rule.verification_method == "code"
            and not rule.parameters
        ):
            _mark_for_review(rule, "missing_parameters")
        if re.search(
            r"\b(?:в главе|в разделе)\s+.{0,80}\b(?:рассказывается|приведены|"
            r"рассмотрены|описаны|представлены)\b|пример оформления",
            rule.quote,
            re.IGNORECASE,
        ):
            _mark_for_review(rule, "descriptive_or_example_quote")
        if _is_toc_or_page_marker(rule.quote):
            _mark_for_review(rule, "toc_or_page_marker")

    # Без размеченного эталона нельзя определить полноту или применимость типов.
    candidate_type_stats = {}
    for rt in RULE_TYPES_CATALOG:
        candidate_type_stats[rt.code] = {
            "name": rt.name,
            "count": 0,
            "rules": []
        }

    for rule in rules:
        if rule.rule_type_code in candidate_type_stats:
            candidate_type_stats[rule.rule_type_code]["count"] += 1
            candidate_type_stats[rule.rule_type_code]["rules"].append(rule.id)

    total_rules = len(rules)
    needs_review = sum(1 for r in rules if r.needs_human_review)
    review_reason_counts: Dict[str, int] = {}
    for rule in rules:
        for reason in (rule.review_reason or "").split(";"):
            if reason:
                review_reason_counts[reason] = review_reason_counts.get(reason, 0) + 1
    candidate_type_stats = {
        code: stats
        for code, stats in candidate_type_stats.items()
        if stats["count"]
    }

    summary = {
        "candidate_rules": total_rules,
        "candidate_type_count": len(candidate_type_stats),
        "catalog_type_count": len(RULE_TYPES_CATALOG),
        "needs_human_review": needs_review,
        "needs_review_percent": round(needs_review / total_rules * 100, 1) if total_rules > 0 else 0,
        "rules_without_parameters": sum(
            not rule.parameters and rule.verification_method == "code"
            for rule in rules
        ),
        "rules_with_page_location": sum(
            bool(rule.quote_location) for rule in rules
        ),
        "review_reasons": review_reason_counts,
        "confirmed_rules": 0,
        "by_type": candidate_type_stats,
    }

    return summary


def deduplicate_rules(rules: List[ExtractedRule]) -> List[ExtractedRule]:
    """Сливает точные дубликаты evidence, не склеивая разные требования по ID."""
    seen: Dict[Tuple[str, str, str, str], ExtractedRule] = {}
    for rule in rules:
        key = (
            rule.rule_type_code,
            normalize_for_hash(rule.scope).casefold(),
            json.dumps(rule.parameters, ensure_ascii=False, sort_keys=True),
            normalize_for_hash(rule.quote).casefold(),
        )
        current = seen.get(key)
        current_confidence = (
            current.confidence if current and current.confidence is not None else -1.0
        )
        rule_confidence = rule.confidence if rule.confidence is not None else -1.0
        if current is None or rule_confidence > current_confidence:
            seen[key] = rule
    return list(seen.values())


def build_ruleset_from_extraction(
    rules: List[ExtractedRule],
    methodic_title: str,
) -> RuleSet:
    """Преобразует проверенные результаты извлечения в общую модель RuleSet."""
    return RuleSet(
        metadata=RuleSetMetadata(
            name=methodic_title,
            generation_method=GenerationMethod.AI,
            status=RuleSetStatus.DRAFT,
            trust_level=TrustLevel.AUTO,
        ),
        rules=[
            Rule(
                name=rule.id,
                display_name=rule.name,
                description=rule.description,
                rule_type_code=rule.rule_type_code,
                params=rule.parameters,
                scope=rule.scope,
                quote=rule.quote,
                quote_location=rule.quote_location,
                confidence=rule.confidence,
                status=RuleStatus.REVIEW if rule.needs_human_review else RuleStatus.DRAFT,
                origin=RuleOrigin.LLM,
                target_element=rule.target_element,
                verification_method=rule.verification_method,
                strictness=rule.strictness,
            )
            for rule in rules
        ],
        rule_types=RULE_TYPES_CATALOG,
    )

# ОСНОВНОЙ ПАРСЕР

class MethodicParser:
    """Парсер методичек: извлечение правил через LLM с Pydantic-валидацией."""

    def __init__(
        self,
        model: str = "qwen2.5:7b",
        max_chunk_tokens: int = 4000,
        cache_dir: str = ".methodic_cache",
        dry_run: bool = False,
        max_retries: int = 1,
        request_timeout_sec: int = 180,
        no_cache: bool = False,
        registry_db: Optional[str] = None,
        department_key: Optional[str] = None,
    ):
        if registry_db and not department_key:
            raise ValueError("--department-key обязателен при использовании реестра")
        self.model = model
        self.max_chunk_chars = max_chunk_tokens * 4  # ~4 символа на токен
        self.cache_dir = Path(cache_dir)
        self.dry_run = dry_run
        self.max_retries = max_retries
        self.no_cache = no_cache
        self.registry = GuidelineVersionRegistry(registry_db) if registry_db else None
        self.department_key = department_key
        self.client = (
            None
            if dry_run
            else OllamaClient(model, request_timeout_sec=request_timeout_sec)
        )
        self.all_rules: List[ExtractedRule] = []
        self.llm_calls = 0
        self.llm_time = 0.0
        self.llm_errors = 0
        self.validation_retries = 0
        self.failed_chunks: List[Dict[str, Any]] = []
        self.review_candidates: List[Dict[str, Any]] = []

    def parse(self, file_path: str) -> Dict[str, Any]:
        """Полный пайплайн: файл -> JSON правил."""
        start_total = time.time()
        self.all_rules = []
        self.llm_calls = 0
        self.llm_time = 0.0
        self.llm_errors = 0
        self.validation_retries = 0
        self.failed_chunks = []
        self.review_candidates = []

        # Извлекаем название методички из пути
        methodic_title = Path(file_path).stem

        # 1. Извлечение текста
        print(f"\n[1/5] Извлечение текста из {file_path}...")
        text = extract_text(file_path)
        clean_text = _text_without_page_markers(text)
        if not clean_text.strip():
            raise ValueError(
                "Не удалось извлечь текст методички. Проверьте файл; "
                "сканированный PDF требует OCR и сейчас не поддерживается."
            )
        print(f"   Извлечено символов: {len(clean_text):,}")

        # 2. Идентификатор содержимого отдельно от ключа модельного кэша.
        content_hash = compute_content_hash(clean_text)
        cache_key = compute_cache_key(
            content_hash,
            self.model,
            max_chunk_chars=self.max_chunk_chars,
            max_retries=self.max_retries,
        )
        print(f"[2/5] content_hash методички: {content_hash}")

        registry_decision = None
        if self.registry and not self.dry_run:
            registry_decision = self.registry.register(
                title=methodic_title,
                raw_text=clean_text,
                department_key=self.department_key,
                source_file=file_path,
            )
            if (
                registry_decision.action == "exact_match"
                and registry_decision.ruleset
                and not self.no_cache
            ):
                reused = dict(registry_decision.ruleset)
                previous_extraction = reused.get("extraction")
                reused["extraction"] = {
                    "source_file": file_path,
                    "content_hash": content_hash,
                    "cache_key": cache_key,
                    "model": self.model,
                    "status": "reused",
                    "rules_reused": True,
                    "chunks_count": 0,
                    "rules_count": len(reused.get("rules", [])),
                    "processing_time_sec": 0.0,
                    "llm_calls": 0,
                    "llm_time_sec": 0.0,
                    "llm_errors": 0,
                    "validation_retries": 0,
                    "registry": _registry_metadata(registry_decision),
                }
                if isinstance(previous_extraction, dict):
                    for key in (
                        "review_items",
                        "candidate_stats",
                        "schema_review_candidates",
                    ):
                        if key in previous_extraction:
                            reused["extraction"][key] = previous_extraction[key]
                return reused

        # 3. Проверка кэша
        if not self.no_cache:
            cached = load_cached_rules(self.cache_dir, cache_key)
            if cached:
                print(f"[3/5] [OK] Найден кэш. Загружено {len(cached.get('rules', []))} правил.")
                cached["extraction"]["source_file"] = file_path
                if registry_decision:
                    cached["extraction"]["registry"] = _registry_metadata(registry_decision)
                    if cached["extraction"].get("status") == "completed":
                        self.registry.save_ruleset(
                            registry_decision.guideline_id,
                            cached,
                        )
                return cached

        print("[3/5] Кэш не найден. Запускаем полный пайплайн.")

        # 4. Разбиение на чанки
        print("[4/5] Разбиение на смысловые чанки...")
        chunks = chunk_by_headings(text, self.max_chunk_chars)
        print(f"   Получено чанков: {len(chunks)}")

        if self.dry_run:
            print("\n   [DRY RUN] Сохраняем чанки без вызова LLM...")
            dry_output = {
                "metadata": {
                    "source_file": file_path,
                    "content_hash": content_hash,
                    "cache_key": cache_key,
                    "chunks_count": len(chunks),
                    "rules_count": 0,
                    "dry_run": True
                },
                "chunks": [c.to_dict() for c in chunks]
            }
            return dry_output

        # 5. Извлечение правил из каждого чанка
        print("[5/5] Извлечение правил через LLM...")
        for i, chunk in enumerate(chunks, 1):
            print(f"   [{i}/{len(chunks)}] {chunk.title[:60]}...")
            start_chunk = time.time()

            rules, retries, last_error, review_candidates = self.client.extract_rules(
                chunk=chunk,
                methodic_title=methodic_title,
                max_retries=self.max_retries
            )

            chunk_time = time.time() - start_chunk
            self.llm_calls += 1
            self.llm_time += chunk_time
            self.validation_retries += retries

            if last_error:
                self.llm_errors += 1
                self.failed_chunks.append({
                    "chunk_id": chunk.chunk_id,
                    "title": chunk.title,
                    "section": chunk.section_context,
                    "error": last_error,
                    "needs_human_review": True,
                })
                print(f"      [WARN] Ошибка извлечения ({chunk_time:.1f}с, {retries} retry)")
                print(f"         Ошибка: {last_error[:100]}")
            elif not rules:
                print(f"      [INFO] Правил не найдено ({chunk_time:.1f}с, {retries} retry)")
            else:
                print(f"      [INFO] {len(rules)} правил ({chunk_time:.1f}с, {retries} retry)")

            for rule in rules:
                # Добавляем метаданные о происхождении
                rule.source_chunk = chunk.chunk_id
                rule.source_title = chunk.title
                rule.source_section = chunk.section_context
                self.all_rules.append(rule)
            for candidate in review_candidates:
                candidate.update({
                    "source_chunk": chunk.chunk_id,
                    "source_title": chunk.title,
                    "source_section": chunk.section_context,
                })
                self.review_candidates.append(candidate)

        # Удаляем совпадающие требования, не объединяя разные параметры/цитаты по ID.
        self.all_rules = deduplicate_rules(self.all_rules)

        candidate_stats = post_process_rules(self.all_rules)
        candidate_stats["schema_review_candidates"] = sum(
            candidate.get("kind") == "schema_invalid_rule"
            for candidate in self.review_candidates
        )
        candidate_stats["quote_unverified_candidates"] = sum(
            candidate.get("kind") == "quote_unverified_candidate"
            for candidate in self.review_candidates
        )
        candidate_stats["uncheckable_code_candidates"] = sum(
            candidate.get("kind") == "uncheckable_code_candidate"
            for candidate in self.review_candidates
        )
        candidate_stats["toc_or_page_marker_candidates"] = sum(
            candidate.get("kind") == "toc_or_page_marker_candidate"
            for candidate in self.review_candidates
        )
        candidate_stats["rule_type_unverified_candidates"] = sum(
            candidate.get("kind") == "rule_type_unverified_candidate"
            for candidate in self.review_candidates
        )
        candidate_stats["non_requirement_candidates"] = sum(
            candidate.get("kind") == "non_requirement_candidate"
            for candidate in self.review_candidates
        )

        total_time = time.time() - start_total

        ruleset = build_ruleset_from_extraction(self.all_rules, methodic_title)
        result = ruleset.export_ruleset()
        review_items = [
            {
                "kind": "rule_candidate",
                "candidate": rule.model_dump(mode="json"),
                "source_chunk": rule.source_chunk,
                "source_title": rule.source_title,
                "source_section": rule.source_section,
            }
            for rule in self.all_rules
            if rule.needs_human_review
        ]
        review_items.extend(self.review_candidates)
        result["extraction"] = {
            "source_file": file_path,
            "content_hash": content_hash,
            "cache_key": cache_key,
            "text_length": len(clean_text),
            "chunks_count": len(chunks),
            "rules_count": len(self.all_rules),
            "schema_review_candidates": candidate_stats["schema_review_candidates"],
            "quote_unverified_candidates": candidate_stats[
                "quote_unverified_candidates"
            ],
            "uncheckable_code_candidates": candidate_stats[
                "uncheckable_code_candidates"
            ],
            "toc_or_page_marker_candidates": candidate_stats[
                "toc_or_page_marker_candidates"
            ],
            "rule_type_unverified_candidates": candidate_stats[
                "rule_type_unverified_candidates"
            ],
            "non_requirement_candidates": candidate_stats[
                "non_requirement_candidates"
            ],
            "model": self.model,
            "processing_time_sec": round(total_time, 2),
            "llm_calls": self.llm_calls,
            "llm_time_sec": round(self.llm_time, 2),
            "llm_errors": self.llm_errors,
            "validation_retries": self.validation_retries,
            "candidate_stats": candidate_stats,
            "review_items": review_items,
            "status": "partial" if self.failed_chunks else "completed",
            "failed_chunks": self.failed_chunks,
        }
        if registry_decision:
            result["extraction"]["registry"] = _registry_metadata(registry_decision)

        # Кэшируем только завершённое извлечение: partial-кэш нельзя переиспользовать
        # как подтверждённые правила или точный результат методички.
        if result["extraction"]["status"] == "completed":
            save_to_cache(self.cache_dir, cache_key, result)
            print(f"\n   [OK] Результат сохранён в кэш ({self.cache_dir / f'{cache_key}.json'})")
        else:
            print(
                "\n   [WARN] Частичный результат не сохранён в кэш "
                "(повторный запуск будет выполнять извлечение заново)"
            )
        if registry_decision and result["extraction"]["status"] == "completed":
            self.registry.save_ruleset(registry_decision.guideline_id, result)

        return result

# CLI

def main():
    parser = argparse.ArgumentParser(
        description="Парсер методичек для извлечения правил нормоконтроля ВКР (v2 с Pydantic)"
    )
    parser.add_argument("file", help="Путь к методичке (.docx или .pdf)")
    parser.add_argument("--model", default="qwen2.5:7b",
                        help="Модель Ollama (по умолчанию: установленная локально qwen2.5:7b)")
    parser.add_argument("--output", default="extracted_rules.json",
                        help="Выходной JSON файл")
    parser.add_argument("--max-chunk-tokens", type=int, default=2500,
                        help="Макс. размер чанка в токенах")
    parser.add_argument("--cache-dir", default=".methodic_cache",
                        help="Директория для кэша")
    parser.add_argument("--dry-run", action="store_true",
                        help="Только чанкинг, без вызова LLM")
    parser.add_argument("--retry", type=int, default=1,
                        help="Макс. попыток при невалидном ответе (по умолчанию 1)")
    parser.add_argument("--timeout", type=int, default=180,
                        help="Таймаут одного вызова Ollama в секундах (по умолчанию 180)")
    parser.add_argument("--no-cache", action="store_true",
                        help="Не использовать кэш (всегда запускать LLM)")
    parser.add_argument("--registry-db",
                        help="SQLite-файл реестра методичек и версий")
    parser.add_argument("--department-key",
                        help="Стабильный идентификатор кафедры для сравнения версий")

    args = parser.parse_args()

    if args.department_key and not args.registry_db:
        parser.error("--department-key требует --registry-db")
    if args.retry < 1:
        parser.error("--retry должен быть не меньше 1")
    if args.timeout < 10:
        parser.error("--timeout должен быть не меньше 10 секунд")

    if not Path(args.file).exists():
        print(f"[ERROR] Файл не найден: {args.file}")
        sys.exit(1)

    print("=" * 70)
    print(" ПАРСЕР МЕТОДИЧЕК -> JSON ПРАВИЛ НОРМОКОНТРОЛЯ (v2 Pydantic)")
    print("=" * 70)
    print(f"   Файл: {args.file}")
    print(f"   Модель: {args.model}")
    print(f"   Режим: {'DRY RUN (без LLM)' if args.dry_run else 'LLM-извлечение'}")
    print(f"   Retry: {args.retry}")
    print(f"   Кэш: {'отключён' if args.no_cache else 'включён'}")
    print(f"   Справочник типов правил: {len(RULE_TYPES_CATALOG)} кодов")

    try:
        methodic_parser = MethodicParser(
            model=args.model,
            max_chunk_tokens=args.max_chunk_tokens,
            cache_dir=args.cache_dir,
            dry_run=args.dry_run,
            max_retries=args.retry,
            request_timeout_sec=args.timeout,
            no_cache=args.no_cache,
            registry_db=args.registry_db,
            department_key=args.department_key,
        )
    except RuntimeError as exc:
        print(f"[ERROR] {exc}")
        sys.exit(2)

    result = methodic_parser.parse(args.file)

    # Сохраняем результат
    output_path = Path(args.output)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    # Итоговая статистика
    print("\n" + "=" * 70)
    print(" ИТОГ:")
    print("=" * 70)
    meta = result.get("extraction", result["metadata"])
    print(f"   Файл: {meta['source_file']}")
    print(f"   Хэш содержимого: {meta['content_hash']}")
    print(f"   Чанков: {meta['chunks_count']}")
    print(f"   Правил извлечено: {meta['rules_count']}")
    if not args.dry_run:
        print(f"   LLM-вызовов: {meta['llm_calls']}")
        print(f"   Ошибок валидации: {meta['llm_errors']}")
        print(f"   Retry из-за валидации: {meta['validation_retries']}")
        print(f"   Время LLM: {meta['llm_time_sec']:.2f} сек")
        print(f"   Общее время: {meta['processing_time_sec']:.2f} сек")
        print(f"   Модель: {meta['model']}")

        if "candidate_stats" in meta:
            stats = meta["candidate_stats"]
            print("\n   КАНДИДАТЫ (ЕЩЁ НЕ ПОДТВЕРЖДЕНЫ НОРМОКОНТРОЛЁРОМ):")
            print(f"   • Извлечено кандидатов: {stats['candidate_rules']}")
            print(
                f"   • Типов с кандидатами: {stats['candidate_type_count']} "
                f"из {stats['catalog_type_count']} в справочнике"
            )
            print(
                f"   • Кандидатов с флагом ручной проверки: "
                f"{stats['needs_human_review']} ({stats['needs_review_percent']}%)"
            )
            print(f"   • Кандидатов без параметров: {stats['rules_without_parameters']}")
            print(f"   • Цитат с найденной страницей: {stats['rules_with_page_location']}")
            print(
                f"   • Объектов с ошибкой схемы: "
                f"{stats['schema_review_candidates']}"
            )
            print(
                f"   • Кандидатов с неподтверждённой цитатой: "
                f"{stats['quote_unverified_candidates']}"
            )
            print(
                f"   • Кодовых кандидатов без параметров: "
                f"{stats['uncheckable_code_candidates']}"
            )
            print(
                f"   • Строк оглавления/маркеров страниц: "
                f"{stats['toc_or_page_marker_candidates']}"
            )
            print(
                f"   • Кандидатов с неподтверждённым типом: "
                f"{stats['rule_type_unverified_candidates']}"
            )
            print(
                f"   • Вопросов/не-требований: "
                f"{stats['non_requirement_candidates']}"
            )
            if stats["review_reasons"]:
                print("   • Причины ручной проверки:")
                for reason, count in sorted(
                    stats["review_reasons"].items(),
                    key=lambda item: item[1],
                    reverse=True,
                ):
                    print(f"     - {reason}: {count}")
            if stats["by_type"]:
                print("   • Типы кандидатов:")
                for code, info in sorted(
                    stats["by_type"].items(),
                    key=lambda item: item[1]["count"],
                    reverse=True,
                ):
                    print(f"     - {code}: {info['count']} ({info['name']})")
            print("   • Полноту извлечения можно оценить только сравнением с эталонной разметкой")
    print(f"\n   Результат сохранён: {output_path}")

    # Превью первых 5 правил
    rules = result.get("rules", [])
    if rules and not args.dry_run:
        print("\n" + "-" * 70)
        print(" ПЕРВЫЕ 5 ПРАВИЛ:")
        print("-" * 70)
        for i, rule in enumerate(rules[:5], 1):
            is_review = rule.get("status") == RuleStatus.REVIEW.value
            marker = "[!]" if is_review else "[DRAFT]"
            rule_code = rule.get("rule_type_code", "")
            rule_category = (
                getattr(RULE_TYPES_BY_CODE[rule_code].category, "value", RULE_TYPES_BY_CODE[rule_code].category)
                if rule_code in RULE_TYPES_BY_CODE
                else "неизвестно"
            )
            print(
                f"\n{i}. [{marker}] [{rule_code or 'NO_TYPE'}] "
                f"{rule.get('display_name') or rule.get('name', '')}"
            )
            print(f"   Категория: {rule_category}")
            print(f"   Строгость: {rule.get('strictness', '')} | Метод: {rule.get('verification_method', '')}")
            print(f"   Уверенность: {rule.get('confidence', 0)}")
            params = rule.get("params", {})
            print(f"   Параметры: {json.dumps(params, ensure_ascii=False)[:100]}")
            quote = rule.get("quote", "")
            if quote:
                print(f"   Цитата: \"{quote[:100]}...\"")


if __name__ == "__main__":
    main()