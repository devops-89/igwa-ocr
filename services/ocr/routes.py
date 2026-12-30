from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, Request, UploadFile
from services.ocr import service
from services.ocr.auth import AuthenticatedRoute, AuthenticatedTenant, AuthenticatedUser
from services.ocr.schemas import (
    ErrorResponse,
    MetadataStatusResponse,
    OCRResultResponse,
    OCRUploadResponse,
)

router = APIRouter(
    prefix="/python/ocr", tags=["OCR"], route_class=AuthenticatedRoute,
    responses={401: {"model": ErrorResponse, "description": "Missing, invalid or expired access token"}},
)

@router.post(
    "/upload",
    response_model=OCRUploadResponse,
    summary="Upload a document and extract its text with OCR",
    description="Accepts one PDF, or one or more PNG/JPG/JPEG/WEBP images (multipart/form-data, "
    "repeat the `file` field; the images are the pages of one document, in upload order), "
    "runs OCR and returns a job_id and conversation_id. Omit conversation_id to start a "
    "conversation or supply an existing owned, compatible conversation ID to continue it. "
    "Metadata is extracted in the background: the response has metadata=null and "
    "metadata_status=pending; poll GET /python/ocr/{job_id}/metadata.",
    openapi_extra={"parameters": [{
        "name": "X-CSRF-TOKEN",
        "in": "header",
        "required": False,
        "schema": {"type": "string"},
        "description": "Match the decoded csrf-token cookie for cookie authentication, "
                       "or for Bearer requests that carry the csrf-token cookie.",
    }]},
    responses={
        400: {"model": ErrorResponse,
              "description": "Unsupported, empty, corrupted or password-protected file, or a PDF "
                             "uploaded together with other files"},
        403: {"model": ErrorResponse, "description": "CSRF validation failed"},
        404: {"model": ErrorResponse, "description": "Conversation not found or inaccessible"},
        409: {"model": ErrorResponse, "description": "Conflicting conversation identifier or association"},
        413: {"model": ErrorResponse, "description": "File or stored OCR result too large"},
        502: {"model": ErrorResponse, "description": "OCR provider failure"},
        503: {"model": ErrorResponse, "description": "OCR storage, history or authentication unavailable"},
    },
)
async def upload_document(
    request: Request,
    background_tasks: BackgroundTasks,
    user_id: AuthenticatedUser,
    tenant_id: AuthenticatedTenant,
    file: list[UploadFile] = File(
        ...,
        description="One PDF, or one or more images",
        # Swagger UI only shows file pickers for a list when the items are declared as binary.
        json_schema_extra={"items": {"type": "string", "format": "binary"}},
    ),
    conversation_id: str | None = Form(
        default=None, description="An existing owned conversation ID. Omit to create a new conversation.",
    ),
) -> OCRUploadResponse:
    form = await request.form()
    if len(form.getlist("conversation_id")) > 1:
        raise HTTPException(404, "Conversation not found.")
    # FastAPI treats a blank Form field as omitted. An explicitly provided blank
    # is an invalid identifier, so distinguish it from the missing field.
    if conversation_id is None and "conversation_id" in form:
        conversation_id = ""
    return await service.process_upload(
        file, background_tasks, user_id=user_id, tenant_id=tenant_id, conversation_id=conversation_id,
        original_uploads=getattr(request.app.state, "original_uploads", None),
    )

@router.get(
    "/{job_id}/metadata",
    response_model=MetadataStatusResponse,
    summary="Get stored metadata status and its associated conversation ID",
    responses={
        404: {"model": ErrorResponse, "description": "Job not found or inaccessible"},
        503: {"model": ErrorResponse, "description": "OCR storage or authentication unavailable"},
    },
)
def get_metadata(job_id: str, user_id: AuthenticatedUser, tenant_id: AuthenticatedTenant) -> MetadataStatusResponse:
    return service.get_metadata_status(job_id, user_id=user_id, tenant_id=tenant_id)

@router.get(
    "/{document_id}",
    response_model=OCRResultResponse,
    summary="Retrieve an OCR result and its associated conversation ID",
    responses={
        404: {"model": ErrorResponse, "description": "Document not found or inaccessible"},
        503: {"model": ErrorResponse, "description": "OCR storage or authentication unavailable"},
    },
)
def get_document(document_id: str, user_id: AuthenticatedUser, tenant_id: AuthenticatedTenant) -> OCRResultResponse:
    return service.get_ocr_result(document_id, user_id=user_id, tenant_id=tenant_id)
