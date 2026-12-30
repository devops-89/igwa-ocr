"""Load bounded OCR reference material from an already authorized conversation."""

from backend.tenancy import read_scope
import json
import re
from uuid import UUID

from bson import ObjectId

from backend.history_context import estimate_tokens
from backend.history_repo import HistoryRepo

_METADATA_STATUSES = {"pending", "processing", "completed", "failed", "skipped"}
_MAX_REFERENCE_ROWS = 50
_MAX_DOCUMENTS = 3
_DOCUMENT_QUESTION = re.compile(
    r"\b(fir|pdf|document|upload|ocr|summari[sz]e|summary|transcribe)\b|\u092a\u094d\u0930\u093e\u0925\u092e\u093f\u0915\u0940|\u0926\u0938\u094d\u0924\u093e\u0935\u0947\u091c|\u0938\u093e\u0930\u093e\u0902\u0936",
    re.IGNORECASE,
)
_COMPARE = re.compile(r"\b(compare|contrast|both|all documents)\b|\u0924\u0941\u0932\u0928\u093e|\u0926\u094b\u0928\u094b\u0902", re.IGNORECASE)


def is_document_question(query: str) -> bool:
    return _DOCUMENT_QUESTION.search(query) is not None


def _valid_uuid(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _clip(text: str, budget: int, *, json_string: bool = False) -> str:
    low, high = 0, min(len(text), max(0, budget) * 4)
    while low < high:
        middle = (low + high + 1) // 2
        prefix = text[:middle]
        if estimate_tokens(json.dumps(prefix, ensure_ascii=False) if json_string else prefix) <= budget:
            low = middle
        else:
            high = middle - 1
    return text[:low]


def _select(candidates: list[tuple[dict, dict]], query: str) -> list[tuple[dict, dict]]:
    question = query.casefold()
    named = []
    for scope, header in candidates:
        filename = str(header.get("filename") or "").casefold()
        stem = filename.rpartition(".")[0]
        if (scope["document_id"] in question or (filename and re.search(rf"(?<![\w.-]){re.escape(filename)}(?![\w.-])", question))
                or (len(stem) >= 4 and re.search(rf"(?<!\w){re.escape(stem)}(?!\w)", question))):
            named.append((scope, header))
    if named:
        return named[:_MAX_DOCUMENTS]
    if re.search(r"\bfir\b|प्राथमिकी", question):
        candidates = sorted(candidates, key=lambda item: item[1].get("isFir") is True, reverse=True)
    return candidates[:_MAX_DOCUMENTS if _COMPARE.search(question) else 1]


def load_ocr_context(
    repo: HistoryRepo, owner: str, conversation_id: ObjectId, query: str, before_sequence: int, *, max_tokens: int,
) -> str | None:
    """Use completed, owner-scoped history references as the entry point to OCR storage."""
    references = repo.messages.find(
        {"conversation_id": conversation_id, **read_scope(owner), "user_id": owner, "source": "ocr", "role": "assistant",
         "type": "ocr_result", "status": "completed", "sequence_number": {"$lt": before_sequence}},
        {"references": 1},
    ).sort("sequence_number", -1).limit(_MAX_REFERENCE_ROWS)
    documents = repo.database["ocr_documents"]
    candidates = []
    seen = set()
    for message in references:
        reference = message.get("references")
        if not isinstance(reference, dict):
            continue
        document_id, job_id = reference.get("ocr_document_id"), reference.get("job_id")
        if not _valid_uuid(document_id) or not _valid_uuid(job_id) or (document_id, job_id) in seen:
            continue
        seen.add((document_id, job_id))
        scope = {
            "document_id": document_id, "job_id": job_id, **read_scope(owner), "user_id": owner,
            "conversation_id": str(conversation_id), "status": "completed", "deleted_at": None,
            "ocr_data.full_text": {"$type": "string", "$ne": ""},
        }
        header = documents.find_one(scope, {"filename": 1, "isFir": 1})
        if header is not None:
            candidates.append((scope, header))

    selected = _select(candidates, query)
    material = []
    budget = max_tokens // max(1, len(selected))
    for scope, header in selected:
        record = documents.find_one(
            {**scope, "_id": header["_id"]},
            {"filename": 1, "ocr_data.full_text": 1, "metadata": 1, "metadata_status": 1},
        )
        if record is None:
            continue
        text = record["ocr_data"]["full_text"]
        status = record.get("metadata_status")
        entry = {
            "filename": _clip(str(record.get("filename") or ""), min(80, budget // 5), json_string=True),
            "ocr_document_id": scope["document_id"],
            "metadata_status": status if isinstance(status, str) and status in _METADATA_STATUSES else "unknown",
        }
        metadata = record.get("metadata")
        if status == "completed" and isinstance(metadata, dict):
            serialized = json.dumps(metadata, ensure_ascii=False, default=str)
            if estimate_tokens(serialized) <= budget // 3:
                entry["metadata"] = metadata
            else:
                entry["metadata_excerpt"] = _clip(serialized, budget // 5, json_string=True)
        entry.update(text_excerpt="", text_truncated=True)
        available = budget - estimate_tokens(json.dumps(entry, ensure_ascii=False, default=str)) - 4
        excerpt = _clip(text, available, json_string=True)
        entry["text_excerpt"] = excerpt
        entry["text_truncated"] = len(excerpt) < len(text)
        encoded = json.dumps([*material, entry], ensure_ascii=False, default=str)
        if estimate_tokens(encoded) <= max_tokens:
            material.append(entry)

    return json.dumps(material, ensure_ascii=False, default=str) if material else None
