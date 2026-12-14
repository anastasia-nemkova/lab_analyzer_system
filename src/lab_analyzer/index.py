"""
Версионируемый инвертированный индекс n-грамм с инкрементальным обновлением
"""

from collections import Counter
from collections.abc import Iterator
from typing import Any, Literal

from lab_analyzer.hashing import stable_hash
from lab_analyzer.models import FeatureDocument

Change = Literal["added", "updated", "unchanged"]


class InvertedSimilarityIndex:
    """Обратный индекс признак -> идентификаторы работ, разделённый по assignment_id"""

    def __init__(self, config_hash: str) -> None:
        self.config_hash = config_hash
        self.revision = 0
        self._documents: dict[str, FeatureDocument] = {}
        self._groups: dict[str, set[str]] = {}
        self._postings: dict[str, dict[str, set[str]]] = {}
        self._version: str | None = None

    def __len__(self) -> int:
        return len(self._documents)

    def get(self, submission_id: str) -> FeatureDocument | None:
        return self._documents.get(submission_id)

    def group(self, assignment_id: str) -> Iterator[FeatureDocument]:
        for submission_id in self._groups.get(assignment_id, ()):
            yield self._documents[submission_id]

    def upsert(self, document: FeatureDocument) -> Change:
        """
        Добавляет или обновляет документ
        Повторный вызов с тем же хешем ничего не меняет
        """
        previous = self._documents.get(document.submission_id)
        if previous is not None and previous.content_hash == document.content_hash:
            return "unchanged"
        if previous is not None:
            self._drop(previous)

        self._documents[document.submission_id] = document
        self._groups.setdefault(document.assignment_id, set()).add(document.submission_id)
        postings = self._postings.setdefault(document.assignment_id, {})
        if document.status == "ok":
            for feature in document.features:
                postings.setdefault(feature, set()).add(document.submission_id)

        self._touch()
        return "added" if previous is None else "updated"

    def remove(self, submission_id: str) -> bool:
        """Удаляет документ из индекса"""
        document = self._documents.get(submission_id)
        if document is None:
            return False
        self._drop(document)
        self._touch()
        return True

    def candidates(
        self,
        query: FeatureDocument,
        *,
        max_posting_ratio: float | None = None,
        min_shared: int = 1,
    ) -> set[str]:
        """
        Находит кандидатов в том же assignment_id с общими признаками
        Без max_posting_ratio возвращает всех кандидатов с положительным пересечением
        """
        if isinstance(min_shared, bool) or min_shared < 1:
            raise ValueError("min_shared должен быть положительным целым числом")
        if max_posting_ratio is not None and (
            isinstance(max_posting_ratio, bool) or not (0.0 < max_posting_ratio <= 1.0)
        ):
            raise ValueError("max_posting_ratio должен лежать в (0.0, 1.0]")

        if query.status != "ok" or not query.features:
            return set()

        postings = self._postings.get(query.assignment_id, {})
        limit: float | None = None
        if max_posting_ratio is not None:
            size = len(self._groups.get(query.assignment_id, ()))
            limit = max(2.0, max_posting_ratio * size)

        counts: Counter[str] = Counter()
        found: set[str] = set()
        for feature in query.features:
            ids = postings.get(feature)
            if ids is None or (limit is not None and len(ids) > limit):
                continue
            if min_shared > 1:
                counts.update(ids)
            else:
                found.update(ids)

        if min_shared > 1:
            found = {doc_id for doc_id, cnt in counts.items() if cnt >= min_shared}

        found.discard(query.submission_id)
        return found

    @property
    def version(self) -> str:
        if self._version is None:
            self._version = stable_hash(
                {
                    "config_hash": self.config_hash,
                    "documents": sorted(
                        [doc.submission_id, doc.content_hash]
                        for doc in self._documents.values()
                    ),
                }
            )
        return self._version

    def manifest(self) -> dict[str, Any]:
        """Сводка состояния индекса для экспериментов и отчётов"""
        return {
            "index_version": self.version,
            "config_hash": self.config_hash,
            "revision": self.revision,
            "documents": len(self._documents),
            "features": sum(len(p) for p in self._postings.values()),
            "postings": sum(len(ids) for p in self._postings.values() for ids in p.values()),
        }

    def _drop(self, document: FeatureDocument) -> None:
        submission_id = document.submission_id
        del self._documents[submission_id]
        self._groups.get(document.assignment_id, set()).discard(submission_id)
        postings = self._postings.get(document.assignment_id, {})
        for feature in document.features:
            bucket = postings.get(feature)
            if bucket is not None:
                bucket.discard(submission_id)
                if not bucket:
                    del postings[feature]

    def _touch(self) -> None:
        self.revision += 1
        self._version = None