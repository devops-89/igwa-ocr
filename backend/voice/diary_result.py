"""Keep per-diary and cumulative case PDF links distinct across Diary responses."""

from hashlib import sha256
from urllib.parse import urlsplit

from bson import ObjectId

PDF_STATUSES = {"current", "failed", "outdated"}
PDF_URL_FIELDS = {"diary_pdf_url", "pdf_download_url", "pdf_url", "download_url", "latest_diary_url", "case_pdf_url"}
DIARY_FIELDS = ("diary_id", "diary_no", "diary_number", "diary_date", "status", "entry_count", "is_locked")


def pdf_url(value):
    if not isinstance(value, str) or len(value) > 2048 or any(
        char.isspace() or ord(char) < 32 or ord(char) == 127 or char == "\\" for char in value
    ):
        return None
    try:
        url = urlsplit(value)
        if url.scheme == "https" and url.hostname and url.username is None and url.password is None:
            return value
    except ValueError:
        pass
    return None


def url_hash(url):
    return sha256(url.encode("utf-8")).hexdigest() if url else None


def diary_records(response, case_id):
    rows = response.get("diaries")
    if response.get("success") is False or response.get("case_id", case_id) != case_id or not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict) and row.get("case_id", case_id) == case_id
            and ObjectId.is_valid(row.get("diary_id"))]


def exact_diary(response, case_id, diary_id):
    matches = [row for row in diary_records(response, case_id) if row["diary_id"] == diary_id]
    return matches[0] if len(matches) == 1 else None


def case_pdf(source, case_id, *, fallback=None):
    """Read only the canonical cumulative field, including authoritative nulls."""
    if source.get("case_id", case_id) != case_id or source.get("success") is False:
        source = {}
    if not {"case_pdf_url", "case_pdf_status"}.intersection(source):
        source = fallback or {}
    status = source.get("case_pdf_status")
    address = pdf_url(source.get("case_pdf_url"))
    if status in ("failed", "outdated"):
        address = None
    return {"case_pdf_url": address,
            "case_pdf_status": "current" if address else "failed" if status == "failed" else "outdated"}


def normalize_diary(source, case_id, diary_id, *, write=False, record=None, listing=None):
    """Normalize a verified write response or a row from the owned case's diary list."""
    row = record if write else source
    upstream_status = source.get("pdf_status")
    # A write's download aliases refer to the cumulative PDF, even if the diary PDF is absent.
    write_url = pdf_url(source.get("diary_pdf_url")) if write else None
    row_url = pdf_url((row or {}).get("diary_pdf_url"))
    if "diary_pdf_url" not in (row or {}):
        row_url = next((value for key in ("pdf_url", "download_url", "pdf_download_url")
                        if (value := pdf_url((row or {}).get(key)))), None)
    status = (row or {}).get("pdf_status")
    status = status if isinstance(status, str) and status in PDF_STATUSES else None
    selected = row_url
    if not selected and "diary_pdf_url" not in (row or {}) and status not in ("failed", "outdated"):
        selected = write_url
    # Legacy writes report cumulative failure in pdf_status.
    if write and "case_pdf_status" not in source and upstream_status == "failed" and not selected:
        status = "failed"
    if status in ("failed", "outdated"):
        selected = None
    if selected:
        status = "current"
    elif status == "current":
        status = "outdated"
    elif status is None and row is None and write and upstream_status == "outdated":
        status = "outdated"

    authority = row if row is not None else source
    diary_status = authority.get("status")
    locked = authority.get("is_locked")
    if not isinstance(diary_status, str) or not diary_status:
        diary_status = "LOCKED" if locked is True else "OPEN" if locked is False else None
    result = {key: authority[key] for key in DIARY_FIELDS if key in authority}
    for candidate in (authority, source):
        details = candidate.get("diary_details")
        if (isinstance(details, dict) and diary_id and details.get("diary_id") == diary_id
                and isinstance(details.get("diaryNo"), str) and details["diaryNo"].isdigit()
                and isinstance(details.get("isDiaryLocked"), bool)):
            result["diary_details"] = {"diary_id": diary_id, "diaryNo": details["diaryNo"].zfill(2),
                                       "isDiaryLocked": details["isDiaryLocked"]}
            break
    result.update(case_id=case_id, diary_id=diary_id, status=diary_status, diary_status=diary_status,
                  pdf_status=status, diary_pdf_url=selected, pdf_url=selected, pdf_url_hash=url_hash(selected))
    result.update(case_pdf(listing if listing is not None else source, case_id,
                           fallback=source if write else None))
    if write and not result["case_pdf_url"] and source.get("case_pdf_status") == "failed":
        result["case_pdf_status"] = "failed"
    # Keep the original API aliases compatible with the context that supplied them.
    if write:
        for field in ("pdf_download_url", "download_url"):
            legacy = pdf_url(source.get(field)) or pdf_url(source.get(
                "download_url" if field == "pdf_download_url" else "pdf_download_url"))
            result[field] = result["case_pdf_url"] if "case_pdf_url" in source or "case_pdf_url" in (listing or {}) else (
                legacy if upstream_status not in ("failed", "outdated") else None)
    else:
        result["download_url"] = selected
    return result


def diary_context(result):
    return {key: result.get(key) for key in ("case_id", "diary_id", "diary_status", "pdf_status", "pdf_url_hash",
                                            "diary_pdf_url", "case_pdf_url", "case_pdf_status", "pdf_revision")} | {
        "latest_diary_url": result.get("diary_pdf_url"),
    }


def without_pdf_urls(result):
    if isinstance(result, list):
        return [without_pdf_urls(item) for item in result]
    if isinstance(result, dict):
        return {key: without_pdf_urls(value) for key, value in result.items()
                if key not in PDF_URL_FIELDS and key != "pdf_url_hash" and not key.startswith("api_response")}
    return result
