from fastapi import Request
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from psycopg import OperationalError
from psycopg_pool import PoolTimeout

from src.domain.trial import TrialRuleError


class Problem(Exception):
    def __init__(self, status: int, code: str, detail: str):
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


async def problem_response(request: Request, error: Problem) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if error.status == 401 else None
    return JSONResponse(
        {"code": error.code, "detail": error.detail, "request_id": request.state.request_id},
        status_code=error.status, headers=headers,
    )


async def unavailable(request: Request, _error) -> JSONResponse:
    return await problem_response(request, Problem(503, "dependency_unavailable", "Storage is temporarily unavailable."))


def configure_errors(app) -> None:
    app.add_exception_handler(Problem, problem_response)

    async def trial_rule_response(request: Request, error: TrialRuleError) -> JSONResponse:
        status = 409 if error.code == "issuance_stopped" else 422
        return JSONResponse(
            {"code": error.code, "detail": error.message, "request_id": request.state.request_id},
            status_code=status,
        )

    app.add_exception_handler(TrialRuleError, trial_rule_response)
    for error in (RedisError, OperationalError, PoolTimeout):
        app.add_exception_handler(error, unavailable)
