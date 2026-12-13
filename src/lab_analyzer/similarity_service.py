"""
Сервис baseline-сравнения сдач:
использует полный перебор в рамках assignment_id, исключает self-match,
выделяет повторные версии того же студента отдельно от top-k и кеширует
результаты по хешу содержимого и конфигурации
"""

from lab_analyzer.config import SimilarityConfig
from lab_analyzer.errors import AnalysisFailure
from lab_analyzer.lru_cache import LRUCache
from lab_analyzer.models import FeatureDocument, PairResult, Submission, TopKResult
from lab_analyzer.repositories import SubmissionRepository
from lab_analyzer.similarity_features import extract_features
from lab_analyzer.similarity_scoring import compare_documents, eligible_inter_student


class BaselineSimilarityService:
    def __init__(
        self,
        repository: SubmissionRepository,
        config: SimilarityConfig,
        *,
        cache_size: int = 10_000,
    ) -> None:
        self.config = config
        self.config_hash = config.config_hash
        self._repository = repository
        self._documents: dict[str, FeatureDocument] = {}
        self._by_assignment: dict[str, list[str]] = {}
        self.pair_cache: LRUCache[PairResult] = LRUCache(cache_size)
        self.top_cache: LRUCache[TopKResult] = LRUCache(cache_size)

    def register_submission(self, submission_id: str) -> FeatureDocument:
        """Извлекает и сохраняет признаки принятой сдачи по её ID"""
        submission = self._stored(submission_id)
        doc = extract_features(submission, self.config)
        self._documents[doc.submission_id] = doc
        group = self._by_assignment.setdefault(doc.assignment_id, [])
        if doc.submission_id not in group:
            group.append(doc.submission_id)
        return doc

    def compare_pair(self, left_id: str, right_id: str) -> PairResult:
        """Сравнивает две работы (включая версии одного студента)"""
        if left_id == right_id:
            raise AnalysisFailure("Сравнение работы с самой собой (self-match) не выполняется")
        return self._pair(self._indexed(left_id), self._indexed(right_id))

    def same_student_versions(self, submission_id: str) -> list[PairResult]:
        """Повторные версии того же студента по тому же assignment_id (отдельно от top-k)"""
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
        *,
        assignment_id: str | None = None,
    ) -> TopKResult:
        """Top-k межстуденческих кандидатов для заданной сдачи полным перебором"""
        return self.top_k_document(
            self._indexed(submission_id),
            k,
            assignment_id=assignment_id,
        )

    def top_k_submission(
        self,
        submission: Submission,
        k: int | None = None,
        *,
        assignment_id: str | None = None,
    ) -> TopKResult:
        """Top-k для переданной сдачи без изменения зарегистрированных документов"""
        query_doc = extract_features(submission, self.config)
        return self.top_k_document(query_doc, k, assignment_id=assignment_id)

    def top_k_document(
        self,
        query: FeatureDocument,
        k: int | None = None,
        *,
        assignment_id: str | None = None,
    ) -> TopKResult:
        limit = self.config.top_k if k is None else k
        if isinstance(limit, bool) or limit < 1:
            raise ValueError("k должен быть положительным целым числом")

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
            self.config_hash,
        )
        cached = self.top_cache.get(cache_key)
        if cached is not None:
            return cached

        compared = undefined = 0
        scored: list[PairResult] = []
        if query.status == "ok" and query.features:
            for cand_id in self._by_assignment.get(target_assignment, ()):
                candidate = self._documents[cand_id]
                if not eligible_inter_student(query, candidate):
                    continue
                compared += 1
                pair_res = self._pair(query, candidate)
                if pair_res.score is None:
                    undefined += 1
                elif pair_res.score > 0:
                    scored.append(pair_res)

        scored.sort(key=lambda item: (-(item.score or 0.0), item.right_id))
        result = TopKResult(
            query_id=query.submission_id,
            status="ok" if query.status == "ok" and query.features else "insufficient_data",
            hits=tuple(scored[:limit]),
            same_student_versions=same_student_ids,
            compared=compared,
            undefined=undefined,
            config_hash=self.config_hash,
        )
        self.top_cache.put(cache_key, result)
        return result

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