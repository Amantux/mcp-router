"""/api/v1/config — the secret-free configuration transfer document (idea 351).

Admin-only: the document names every server, skill source, policy rule and agent
principal of this router, which is inventory an unprivileged caller must not see.
The same gate covers import, which writes configuration.

Thin shell over `mcprouter.config_transfer`: the document is built there (one
allowlist, one redaction pass) and so is the import plan/apply, so every emitter
— this route, and whatever writes it to a file — agrees field for field.

Import is dry-run by default and create-only: it plans first, writes inside one
transaction, and never rewrites an existing server, skill source, rule or
principal (those differences come back as conflicts). Only this layer maps the
plan to HTTP status codes.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from mcprouter.api.deps import session_factory
from mcprouter.api.deps_auth import require_admin
from mcprouter.config_transfer import (
    ConfigDocument,
    ImportApplyError,
    ImportDocumentError,
    ImportReport,
    OnConflict,
    apply_import,
    build_document,
    plan_import,
)
from mcprouter.generation import bump_catalog, bump_policy

# Router-level admin dependency: tests/support/auth_matrix.py classifies it as
# ADMIN automatically, and tests/test_auth_matrix.py fails if it is removed.
router = APIRouter(prefix="/api/v1/config", tags=["config"], dependencies=[Depends(require_admin)])

_factory = session_factory  # P-206: one spelling, in api/deps.py


@router.get("/export", response_model=ConfigDocument)
def export_config(request: Request) -> ConfigDocument:
    """Export the versioned, secret-free configuration document.

    Servers, skill sources, policy rules and principals, with credential-shaped
    values replaced (endpoints redacted, env var NAMES only, stdio arguments
    redacted) and rules referencing their target by name. Two exports of
    unchanged configuration differ only in `exportedAt`.
    """
    with _factory(request)() as s:
        return build_document(s)


@router.post(
    "/import",
    response_model=ImportReport,
    responses={
        409: {"description": "conflicts under onConflict=abort; the body is the report"},
        422: {"description": "the document is malformed or names nothing it can restore"},
        500: {"description": "the apply failed and was rolled back"},
    },
)
def import_config(
    doc: ConfigDocument,
    request: Request,
    dry_run: bool = Query(default=True, alias="dryRun"),
    on_conflict: OnConflict = Query(default="abort", alias="onConflict"),
) -> ImportReport | JSONResponse:
    """Import a configuration document: dry run by default, create-only apply.

    The body is the export document verbatim. A dry run only reads and reports
    what it would do. An apply creates what is missing (and restores reviewed
    tool classifications) in one transaction; a conflict refuses the whole
    document under `onConflict=abort` (409, same report body) and is left in the
    report under `onConflict=skip`. Never writes a credential or creates an
    agent: `credentialsMissing` names the values only the operator can supply.
    """
    with _factory(request)() as s:
        try:
            if dry_run:
                return plan_import(s, doc, on_conflict=on_conflict)
            report = apply_import(s, doc, on_conflict=on_conflict)
        except ImportDocumentError as exc:
            raise HTTPException(status_code=422, detail=exc.message) from None
        except ImportApplyError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from None
    if report.counts.conflict and on_conflict == "abort":
        return JSONResponse(status_code=409, content=report.model_dump(mode="json", by_alias=True))
    if report.counts.create or report.counts.update:
        bump_catalog()  # the route cache must see new servers/tools
        if any(d.kind == "policyRule" and d.action == "create" for d in report.decisions):
            bump_policy()  # ... and new grants
    return report
