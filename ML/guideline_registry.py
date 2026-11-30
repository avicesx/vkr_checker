from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
import re
from typing import Any, Dict, Iterator, Literal, Optional

from models import RuleSet
from methodic_hashing import compute_content_hash, normalize_for_hash


def _validate_stored_ruleset(payload: Dict[str, Any]) -> None:
    if isinstance(payload.get("ruleset"), dict):
        from contract_models import validate_ruleset
        validate_ruleset(payload["ruleset"])
        return
    if "ruleset_id" in payload:
        from contract_models import validate_ruleset
        validate_ruleset(payload)
        return
    RuleSet.model_validate(payload)


RelationType = Literal["edition", "excerpt"]
DecisionType = Literal["exact_match", "edition", "excerpt", "new_document"]


@dataclass(frozen=True)
class GuidelineDiff:
    """Построчный diff двух редакций методички."""

    unchanged_count: int
    added: list  # новые абзацы (сырые) — требуют извлечения
    removed: list  # исчезнувшие абзацы (сырые)
    changed: list  # пары (старый, новый) — новые требуют извлечения

    @property
    def needs_extraction(self) -> bool:
        return bool(self.added or self.changed)

    @property
    def regions_to_extract(self) -> list:
        """Сырые новые абзацы, по которым нужно дельта-извлечение."""
        return list(self.added) + [new for _, new in self.changed]


@dataclass(frozen=True)
class GuidelineDecision:
    """Результат регистрации методического документа."""

    guideline_id: int
    content_hash: str
    action: DecisionType
    previous_guideline_id: Optional[int] = None
    relation_type: Optional[RelationType] = None
    similarity: Optional[float] = None
    ruleset: Optional[Dict[str, Any]] = None


class GuidelineVersionRegistry:
    """Хранит методички, exact-match наборы правил и версии по кафедрам."""

    SIMILARITY_THRESHOLD = 0.85

    def __init__(self, database_path: str | Path):
        self.database_path = str(database_path)
        if self.database_path == ":memory:":
            raise ValueError("Для реестра требуется постоянный путь к SQLite-файлу")
        Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connection() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS guidelines (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    source_file TEXT,
                    raw_text TEXT NOT NULL,
                    content_hash TEXT NOT NULL UNIQUE,
                    previous_guideline_id INTEGER REFERENCES guidelines(id),
                    relation_type TEXT CHECK (
                        relation_type IS NULL OR relation_type IN ('edition', 'excerpt')
                    ),
                    similarity REAL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS guideline_departments (
                    guideline_id INTEGER NOT NULL REFERENCES guidelines(id) ON DELETE CASCADE,
                    department_key TEXT NOT NULL,
                    PRIMARY KEY (guideline_id, department_key)
                );

                CREATE TABLE IF NOT EXISTS rulesets (
                    guideline_id INTEGER PRIMARY KEY REFERENCES guidelines(id) ON DELETE CASCADE,
                    ruleset_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                """
            )

    def register(
        self,
        title: str,
        raw_text: str,
        department_key: Optional[str],
        source_file: Optional[str] = None,
    ) -> GuidelineDecision:
        """Регистрирует методичку или возвращает решение о точном совпадении/версионировании."""
        content_hash = compute_content_hash(raw_text)

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            exact = connection.execute(
                "SELECT id FROM guidelines WHERE content_hash = ?",
                (content_hash,),
            ).fetchone()
            if exact:
                guideline_id = int(exact["id"])
                self._link_department(connection, guideline_id, department_key)
                ruleset = self._load_ruleset(connection, guideline_id)
                return GuidelineDecision(
                    guideline_id=guideline_id,
                    content_hash=content_hash,
                    action="exact_match",
                    ruleset=ruleset,
                )

            previous_id = None
            relation_type = None
            similarity = None
            if department_key:
                candidates = connection.execute(
                    """
                    SELECT g.id, g.raw_text
                    FROM guidelines AS g
                    JOIN guideline_departments AS d ON d.guideline_id = g.id
                    WHERE d.department_key = ?
                    ORDER BY g.id DESC
                    """,
                    (department_key,),
                ).fetchall()
                best = self._best_version_candidate(raw_text, candidates)
                if best:
                    action, similarity = best[1], best[2]
                    if action in ("edition", "excerpt"):
                        previous_id = best[0]
                        relation_type = action
                    else:
                        action = "new_document"
                else:
                    action = "new_document"
            else:
                action = "new_document"

            cursor = connection.execute(
                """
                INSERT INTO guidelines (
                    title, source_file, raw_text, content_hash,
                    previous_guideline_id, relation_type, similarity
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    title,
                    source_file,
                    raw_text,
                    content_hash,
                    previous_id,
                    relation_type,
                    similarity,
                ),
            )
            guideline_id = int(cursor.lastrowid)
            self._link_department(connection, guideline_id, department_key)

        return GuidelineDecision(
            guideline_id=guideline_id,
            content_hash=content_hash,
            action=action,
            previous_guideline_id=previous_id,
            relation_type=relation_type,
            similarity=similarity,
        )

    def load_ruleset(self, guideline_id: int) -> Optional[Dict[str, Any]]:
        """Публичный доступ к сохранённому набору правил версии."""
        with self._connection() as connection:
            return self._load_ruleset(connection, guideline_id)

    def diff_with(self, previous_guideline_id: int, new_text: str) -> GuidelineDiff:
        """Diff абзацев указанной версии с новым текстом."""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT raw_text FROM guidelines WHERE id = ?",
                (previous_guideline_id,),
            ).fetchone()
        if not row:
            raise ValueError(f"Методичка {previous_guideline_id} не найдена в реестре")
        return diff_guideline_texts(row["raw_text"], new_text)

    def save_ruleset(self, guideline_id: int, ruleset: Dict[str, Any] | RuleSet) -> None:
        """Сохраняет провалидированный набор правил (legacy ERD, контракт или обёртку контракта)."""
        if isinstance(ruleset, RuleSet):
            payload = ruleset.export_ruleset()
        else:
            _validate_stored_ruleset(ruleset)
            payload = ruleset
            extraction = ruleset.get("extraction")
            if isinstance(extraction, dict) and "ruleset" not in ruleset:
                payload = dict(ruleset)
                payload["extraction"] = {
                    key: extraction[key]
                    for key in (
                        "review_items",
                        "candidate_stats",
                        "schema_review_candidates",
                    )
                    if key in extraction
                }
        serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO rulesets (guideline_id, ruleset_json)
                VALUES (?, ?)
                ON CONFLICT(guideline_id) DO UPDATE SET
                    ruleset_json = excluded.ruleset_json,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (guideline_id, serialized),
            )

    def _link_department(
        self,
        connection: sqlite3.Connection,
        guideline_id: int,
        department_key: Optional[str],
    ) -> None:
        if department_key:
            connection.execute(
                """
                INSERT OR IGNORE INTO guideline_departments (guideline_id, department_key)
                VALUES (?, ?)
                """,
                (guideline_id, department_key),
            )

    def _load_ruleset(
        self,
        connection: sqlite3.Connection,
        guideline_id: int,
    ) -> Optional[Dict[str, Any]]:
        row = connection.execute(
            "SELECT ruleset_json FROM rulesets WHERE guideline_id = ?",
            (guideline_id,),
        ).fetchone()
        if not row:
            return None
        stored = json.loads(row["ruleset_json"])
        _validate_stored_ruleset(stored)
        return stored

    def _best_version_candidate(
        self,
        raw_text: str,
        candidates: list[sqlite3.Row],
    ) -> Optional[tuple[int, DecisionType, float]]:
        best_related = None
        best_unrelated = None
        for candidate in candidates:
            action, similarity = self._classify_relation(candidate["raw_text"], raw_text)
            current = (int(candidate["id"]), action, similarity)
            if action in ("edition", "excerpt"):
                if best_related is None or similarity > best_related[2]:
                    best_related = current
            elif best_unrelated is None or similarity > best_unrelated[2]:
                best_unrelated = current
        return best_related or best_unrelated

    @classmethod
    def _classify_relation(cls, previous_text: str, new_text: str) -> tuple[DecisionType, float]:
        previous = cls._paragraphs(previous_text)
        current = cls._paragraphs(new_text)
        if not previous or not current:
            return "new_document", 0.0

        previous_set = set(previous)
        current_coverage = sum(paragraph in previous_set for paragraph in current) / len(current)
        sequence_similarity = SequenceMatcher(
            None,
            previous,
            current,
            autojunk=False,
        ).ratio()

        if len(current) < len(previous) and current_coverage >= cls.SIMILARITY_THRESHOLD:
            return "excerpt", current_coverage
        if sequence_similarity >= cls.SIMILARITY_THRESHOLD:
            return "edition", sequence_similarity
        return "new_document", max(current_coverage, sequence_similarity)

    @staticmethod
    def _paragraphs(text: str) -> list[str]:
        raw_paragraphs = re.split(r"\n\s*\n+", text)
        if len(raw_paragraphs) == 1 and "\n" in text:
            raw_paragraphs = text.splitlines()
        paragraphs = [
            normalize_for_hash(paragraph).casefold()
            for paragraph in raw_paragraphs
        ]
        paragraphs = [paragraph for paragraph in paragraphs if paragraph]
        return paragraphs


def _raw_paragraphs(text: str) -> list:
    """Сырые (ненормализованные) непустые абзацы, в том же порядке разбиения."""
    raw = re.split(r"\n\s*\n+", text)
    if len(raw) == 1 and "\n" in text:
        raw = text.splitlines()
    return [paragraph for paragraph in raw if normalize_for_hash(paragraph)]


def diff_guideline_texts(previous_text: str, new_text: str) -> GuidelineDiff:
    """
    Построчный diff двух редакций методички (difflib по нормализованным
    абзацам). Пары «замена» сопоставляются по позиции внутри блока.
    """
    previous_raw = _raw_paragraphs(previous_text)
    new_raw = _raw_paragraphs(new_text)
    previous_norm = [normalize_for_hash(p).casefold() for p in previous_raw]
    new_norm = [normalize_for_hash(p).casefold() for p in new_raw]

    matcher = SequenceMatcher(None, previous_norm, new_norm, autojunk=False)
    added: list = []
    removed: list = []
    changed: list = []
    unchanged = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            unchanged += i2 - i1
        elif tag == "delete":
            removed.extend(previous_raw[i1:i2])
        elif tag == "insert":
            added.extend(new_raw[j1:j2])
        else:  # replace
            old_part = previous_raw[i1:i2]
            new_part = new_raw[j1:j2]
            for position in range(max(len(old_part), len(new_part))):
                changed.append((
                    old_part[position] if position < len(old_part) else "",
                    new_part[position] if position < len(new_part) else "",
                ))
    return GuidelineDiff(
        unchanged_count=unchanged,
        added=added,
        removed=removed,
        changed=changed,
    )
