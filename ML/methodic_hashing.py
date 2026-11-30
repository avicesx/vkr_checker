from __future__ import annotations

import hashlib
import re
import unicodedata


def normalize_for_hash(text: str) -> str:
    """Нормализует Unicode и пробелы, не трогая значимый регистр."""
    normalized = unicodedata.normalize("NFC", text)
    return re.sub(r"\s+", " ", normalized).strip()


def compute_content_hash(text: str) -> str:
    """Возвращает модельно-независимый SHA-256 хэш нормализованного текста."""
    normalized = normalize_for_hash(text)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
