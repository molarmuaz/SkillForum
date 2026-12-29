"""HTTP adapter. Run with uvicorn skillforum.server:create_app --factory."""

import sqlite3
from contextlib import closing
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from skillforum import auth, db
from skillforum.config import Settings, load_settings
from skillforum.schemas import (
    ErrorBody, FieldError, HealthResponse, HideRequest, KeyCreate, KeyCreated, KeyView,
    NoteCreate, NoteType, Outcome, Role, SearchRequest, SearchResponse, SideEffectLevel,
    SkillForumError, SkillPatch, SkillSubmit, SkillView, VerifierSource, VoteRequest,
)
from skillforum.service import Registry


def _registry(request: Request, caller: Annotated[auth.Caller, Depends(auth.current_caller)]) -> Registry:
    return Registry(request.app.state.settings, caller)


Session = Annotated[Registry, Depends(_registry)]
_FIELDS = frozenset(
    name for model in (SearchRequest, SkillSubmit, SkillPatch, VoteRequest, NoteCreate, HideRequest, KeyCreate)
    for name in model.model_fields
)
_ENUMS = {
    "role": Role, "outcome": Outcome, "verifier_source": VerifierSource,
    "side_effect_level": SideEffectLevel, "note_type": NoteType,
}


async def _invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    # FastAPI diagnostics can include the full input, unknown keys and validator text.
    errors = []
    for error in exc.errors():
        location = error["loc"]
        field = location[1] if len(location) > 1 and location[1] in _FIELDS else "body"
        code = error["type"]
        hint = "Check this field against the request schema."
        if code == "extra_forbidden":
            hint = "Remove unrecognized fields."
        elif field in _ENUMS:
            hint = "Choose one of " + ", ".join(member.value for member in _ENUMS[field])
        elif field == "limit" and code == "greater_than_equal":
            code, hint = "out_of_range", "limit must be >= 1"
        errors.append(FieldError(field=field, code=code, hint=hint))
    body = ErrorBody(detail="Invalid request", errors=errors)
    return JSONResponse(body.model_dump(mode="json"), status_code=422)


async def _domain_error(request: Request, exc: SkillForumError) -> JSONResponse:
    body = ErrorBody(detail=exc.detail, errors=exc.errors)
    headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else {}
    return JSONResponse(body.model_dump(mode="json"), status_code=exc.status_code, headers=headers)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    with closing(db.connect(settings.db_path)) as conn:
        db.init_db(conn)
    app = FastAPI(title="SkillForum")
    app.state.settings = settings
    app.add_exception_handler(SkillForumError, _domain_error)
    app.add_exception_handler(RequestValidationError, _invalid_request)
    exclude = None if settings.server.expose_author_on_reads else {"author_caller_id"}
    exclude_results = {"results": {"__all__": exclude}} if exclude else None

    @app.get("/health")
    def health() -> HealthResponse:
        try:
            with closing(db.connect(settings.db_path)) as conn:
                conn.execute("SELECT id FROM skills LIMIT 1").fetchone()
        except sqlite3.Error:
            raise HTTPException(status_code=503, detail="Database unavailable") from None
        return HealthResponse(status="ok", db="ok")

    @app.post("/search", response_model_exclude=exclude_results)
    def search(request: SearchRequest, registry: Session) -> SearchResponse:
        return registry.search(request)

    @app.get("/skills/{id}", response_model_exclude=exclude)
    def get_skill(id: str, registry: Session) -> SkillView:
        return registry.get_skill(id)

    @app.post("/skills", status_code=201, response_model_exclude=exclude)
    def submit(request: SkillSubmit, registry: Session) -> SkillView:
        return registry.submit(request)

    @app.patch("/skills/{id}", response_model_exclude=exclude)
    def edit(id: str, request: SkillPatch, registry: Session) -> SkillView:
        return registry.edit(id, request)

    @app.post("/skills/{id}/votes", status_code=201)
    def vote(id: str, request: VoteRequest, registry: Session) -> dict[str, str]:
        return {"id": registry.vote(id, request)}

    @app.post("/skills/{id}/notes", status_code=201)
    def add_note(id: str, request: NoteCreate, registry: Session) -> dict[str, str]:
        return {"id": registry.add_note(id, request)}

    @app.post("/admin/skills/{id}/hide", status_code=204)
    def hide(id: str, request: HideRequest, registry: Session) -> Response:
        registry.set_hidden(id, request)
        return Response(status_code=204)

    @app.delete("/admin/skills/{id}", status_code=204)
    def delete(id: str, registry: Session) -> Response:
        registry.delete_skill(id)
        return Response(status_code=204)

    @app.post("/admin/keys", status_code=201)
    def create_key(request: KeyCreate, registry: Session, response: Response) -> KeyCreated:
        response.headers["Cache-Control"] = "no-store"
        return registry.create_key(request)

    @app.get("/admin/keys")
    def list_keys(registry: Session) -> list[KeyView]:
        return registry.list_keys()

    @app.post("/admin/keys/{key_id}/revoke", status_code=204)
    def revoke(key_id: str, registry: Session) -> Response:
        registry.revoke_key(key_id)
        return Response(status_code=204)

    return app
