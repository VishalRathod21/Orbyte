"""Problem types of the evaluations API (Phase 8, ADR-0047)."""

from __future__ import annotations

from typing import ClassVar


class EvaluationError(Exception):
    status: ClassVar[int] = 400
    title: ClassVar[str] = "Bad Request"
    code: str = "invalid_evaluation_request"
    detail: ClassVar[str] = "The request could not be processed"

    def __init__(self, detail: str | None = None, *, code: str | None = None) -> None:
        super().__init__(code or type(self).code)
        self.message = detail or self.detail
        if code is not None:
            self.code = code


class DatasetNotFoundError(EvaluationError):
    status, title, code = 404, "Not Found", "eval_dataset_not_found"
    detail = "The evaluation dataset does not exist"


class DatasetNameTakenError(EvaluationError):
    status, title, code = 409, "Conflict", "eval_dataset_name_taken"
    detail = "Another evaluation dataset in this workspace has that name"


class EvaluationRunNotFoundError(EvaluationError):
    status, title, code = 404, "Not Found", "eval_run_not_found"
    detail = "The evaluation run does not exist"


class EvaluationRunActiveError(EvaluationError):
    status, title, code = 409, "Conflict", "eval_run_active"
    detail = "An evaluation run is already queued or running in this workspace"


class EvaluationModelUnavailableError(EvaluationError):
    status, title, code = 409, "Conflict", "eval_model_unavailable"
    detail = "Evaluations use a configured local, standard-tier model"


class EvaluationsUnavailableError(EvaluationError):
    status, title, code = 503, "Service Unavailable", "evaluations_unavailable"
    detail = "Evaluations need document search and the model gateway"


class EvaluationEnqueueFailedError(EvaluationError):
    status, title, code = 503, "Service Unavailable", "eval_run_enqueue_failed"
    detail = "The run was recorded but could not be queued; cancel it and start again"


class UserSessionRequiredError(EvaluationError):
    status, title, code = 403, "Forbidden", "user_session_required"
    detail = "Evaluations are managed by signed-in users"
