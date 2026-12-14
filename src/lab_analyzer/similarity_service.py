"""
Сервис сравнения сдач:
поддерживает полный перебор ('full'), точный поиск по инвертированному индексу ('index')
и отсечение частых признаков ('pruned') в рамках assignment_id, исключает self-match,
выделяет повторные версии того же студента отдельно от top-k и кеширует
результаты по хешу содержимого, версии индекса и конфигурации.
"""

import heapq
from typing import Literal

from lab_analyzer.config import SimilarityConfig
from lab_analyzer.errors import AnalysisFailure
from lab_analyzer.index import Change, InvertedSimilarityIndex
from lab_analyzer.lru_cache import LRUCache
from lab_analyzer.models import FeatureDocument, PairResult, Submission, TopKResult
from lab_analyzer.repositories import SubmissionRepository
from lab_analyzer.similarity_features import extract_features
from lab_analyzer.similarity_scoring import compare_documents, eligible_inter_student

SearchMode = Literal["full", "index", "pruned"]


class BaselineSimilarityService:
    def __init__(
        self,
        repository: SubmissionRepository,
        config: SimilarityConfig,
        *,
        max_posting_ratio: float = 0.5,
        cache_size: int = 10_000,
    ) -> None:
        self.config = config
        self.config_hash = config.config_hash
        self._repository = repository
        self._max_posting_ratio = max_posting_ratio
        self._documents: dict[str, FeatureDocument] = {}
        self._by_assignment: dict[str, list[str]] = {}
        self.index = InvertedSimilarityIndex(self.config_hash)
        self.pair_cache: LRUCache[PairResult] = LRUCache(cache_size)
        self.top_cache: LRUCache[TopKResult] = LRUCache(cache_size)

    def upsert_submission(self, submission_id: str) -> Change:
        """Добавляет/обновляет сдачу в индексе и возвращает статус изменения"""
        submission = self._stored(submission_id)
        doc = extract_features(submission, self.config)
        self._documents[doc.submission_id] = doc
        group = self._by_assignment.setdefault(doc.assignment_id, [])
        if doc.submission_id not in group:
            group.append(doc.submission_id)
        return self.index.upsert(doc)

    def register_submission(self, submission_id: str) -> FeatureDocument:
        """Извлекает, индексирует и возвращает признаки принятой сдачи по её ID"""
        self.upsert_submission(submission_id)
        return self._documents[submission_id]

    def remove_submission(self, submission_id: str) -> bool:
        """Удаляет сдачу из сервиса и индекса."""
        removed_from_index = self.index.remove(submission_id)
        doc = self._documents.pop(submission_id, None)
        if doc is not None and doc.assignment_id in self._by_assignment:
            self._by_assignment[doc.assignment_id] = [
                sid for sid in self._by_assignment[doc.assignment_id] if sid != submission_id
            ]
        return removed_from_index or doc is not None

    def compare_pair(self, left_id: str, right_id: str) -> PairResult:
        """Сравнивает две работы (включая версии одного студента)"""
        if left_id == right_id:
            raise AnalysisFailure("Сравнение работы с самой собой (self-match) не выполняется")
        return self._pair(self._indexed(left_id), self._indexed(right_id))

    def same_student_versions(self, submission_id: str) -> list[PairResult]:
        """Повторные версии того же студента по тому же assignment_id"""
        query = self._indexed(submission_id)
        other_ids = sorted(
            sub_id
            for sub_id in self._by_assignment.get(query.assignment_id, ())
            if sub_id != submission_id
            and (doc := self._documents.get(sub_id)) is not None
            and doc.student_id == query.student_id
        )
        return [self._pair(query, self._indexed(other_id)) for other_id in other_ids]

    def top_k(
        self,
        submission_id: str,
        k: int | None = None,
        mode: SearchMode = "index",
        *,
        assignment_id: str | None = None,
    ) -> TopKResult:
        """Top-k межстуденческих кандидатов для заданной сдачи"""
        return self.top_k_document(
            self._indexed(submission_id),
            k,
            mode,
            assignment_id=assignment_id,
        )

    def top_k_submission(
        self,
        submission: Submission,
        k: int | None = None,
        mode: SearchMode = "index",
        *,
        assignment_id: str | None = None,
    ) -> TopKResult:
        """Top-k для переданной сдачи без изменения зарегистрированных документов"""
        query_doc = extract_features(submission, self.config)
        return self.top_k_document(query_doc, k, mode, assignment_id=assignment_id)

    def top_k_document(
        self,
        query: FeatureDocument,
        k: int | None = None,
        mode: SearchMode = "index",
        *,
        assignment_id: str | None = None,
    ) -> TopKResult:
        limit = self.config.top_k if k is None else k
        if isinstance(limit, bool) or limit < 1:
            raise ValueError("k должен быть положительным целым числом")
        if mode not in ("full", "index", "pruned"):
            raise ValueError(f"Неизвестный режим поиска: {mode!r}")

        target_assignment = query.assignment_id if assignment_id is None else assignment_id
        if query.assignment_id != target_assignment:
            raise ValueError(
                f"Сдача {query.submission_id!r} относится к {query.assignment_id!r}, "
                f"а не к {target_assignment!r}"
            )

        same_student_ids = tuple(
            sorted(
                sub_id
                for sub_id in self._by_assignment.get(target_assignment, ())
                if sub_id != query.submission_id
                and (cand := self._documents.get(sub_id)) is not None
                and cand.student_id == query.student_id
            )
        )

        cache_key = (
            query.submission_id,
            query.content_hash,
            target_assignment,
            limit,
            mode,
            self.index.version,
            self.config_hash,
        )
        cached = self.top_cache.get(cache_key)
        if cached is not None:
            return cached

        compared = undefined = 0
        scored: list[PairResult] = []
        if query.status == "ok" and query.features:
            for candidate in self._candidates(query, target_assignment, mode):
                if not eligible_inter_student(query, candidate):
                    continue
                compared += 1
                pair_res = self._pair(query, candidate)
                if pair_res.score is None:
                    undefined += 1
                elif pair_res.score > 0:
                    scored.append(pair_res)

        hits = heapq.nsmallest(
            limit, 
            scored, 
            key=lambda item: (-(item.score or 0.0), item.right_id)
        )
        result = TopKResult(
            query_id=query.submission_id,
            status="ok" if query.status == "ok" and query.features else "insufficient_data",
            hits=tuple(hits),
            same_student_versions=same_student_ids,
            compared=compared,
            undefined=undefined,
            config_hash=self.config_hash,
        )
        self.top_cache.put(cache_key, result)
        return result

    def verify_index_consistency(
        self,
        submission_id: str,
        k: int | None = None,
        *,
        assignment_id: str | None = None,
    ) -> bool:
        """Проверяет, что точный режим 'index' даёт те же результаты, что и 'full'"""
        full_res = self.top_k(submission_id, k, mode="full", assignment_id=assignment_id)
        idx_res = self.top_k(submission_id, k, mode="index", assignment_id=assignment_id)
        return [(h.right_id, h.score) for h in full_res.hits] == [
            (h.right_id, h.score) for h in idx_res.hits
        ]

    def _candidates(
        self,
        query: FeatureDocument,
        target_assignment: str,
        mode: SearchMode,
    ) -> list[FeatureDocument]:
        if mode == "full":
            return [
                self._documents[cand_id]
                for cand_id in self._by_assignment.get(target_assignment, ())
                if cand_id in self._documents
            ]
        ratio = self._max_posting_ratio if mode == "pruned" else None
        if target_assignment == query.assignment_id:
            cand_ids = self.index.candidates(query, max_posting_ratio=ratio)
        else:
            scoped_query = FeatureDocument(
                submission_id=query.submission_id,
                student_id=query.student_id,
                assignment_id=target_assignment,
                content_hash=query.content_hash,
                status=query.status,
                features=query.features,
                template_spans=query.template_spans,
            )
            cand_ids = self.index.candidates(scoped_query, max_posting_ratio=ratio)
        return [doc for cand_id in cand_ids if (doc := self._documents.get(cand_id)) is not None]

    def _pair(self, left: FeatureDocument, right: FeatureDocument) -> PairResult:
        key = (
            left.submission_id,
            left.content_hash,
            right.submission_id,
            right.content_hash,
            self.config_hash,
        )
        cached = self.pair_cache.get(key)
        if cached is not None:
            return cached
        res = compare_documents(left, right, self.config, self.config_hash)
        self.pair_cache.put(key, res)
        return res

    def _stored(self, submission_id: str) -> Submission:
        submission = self._repository.get(submission_id)
        if submission is None:
            raise AnalysisFailure(f"Сдача {submission_id!r} не найдена")
        return submission

    def _indexed(self, submission_id: str) -> FeatureDocument:
        doc = self._documents.get(submission_id)
        if doc is None:
            raise AnalysisFailure(f"Сдача {submission_id!r} не зарегистрирована в сервисе")
        return doc