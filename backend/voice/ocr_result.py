"""Interpret the OCR service's document and metadata response contracts."""

from collections.abc import Mapping


def ocr_text(result):
    data = result.get("ocr_data")
    text = data.get("full_text") if isinstance(data, Mapping) else None
    return text if isinstance(text, str) else ""


def metadata_fields(result):
    metadata = result.get("metadata")
    return metadata if isinstance(metadata, Mapping) else {}


def ocr_text_ready(result):
    return result.get("status") == "completed" and bool(ocr_text(result).strip())


def document_classification(result):
    """Use explicit OCR signals. A display label can never verify an FIR."""
    metadata = metadata_fields(result)
    if result.get("metadata_status") != "completed" or not metadata:
        return "UNCLEAR"
    labels = {value.strip().upper() if isinstance(value, str) else "UNCLEAR"
              for value in (metadata.get("document_class"), result.get("document_class")) if value is not None}
    if len(labels) > 1:
        return "UNCLEAR"
    label = next(iter(labels), None)
    flags = [result[key] for key in ("isFir", "is_fir") if key in result]
    if any(type(flag) is not bool for flag in flags) or (True in flags and False in flags):
        return "UNCLEAR"
    verified = True in flags
    kind = metadata.get("document_type")
    kind = " ".join(kind.casefold().split()) if isinstance(kind, str) else ""
    explicit_non_fir = {
        "case diary / investigation report", "case diary", "investigation report",
        "supplementary police document", "supplementary case diary", "supplementary report",
        "application", "complaint application", "other",
    }
    non_fir = label in ("APPLICATION", "OTHER") or kind in explicit_non_fir
    if verified:
        return "UNCLEAR" if non_fir or label not in (None, "FIR") else "FIR"
    if label not in (None, "APPLICATION", "OTHER"):
        return "UNCLEAR"
    return "NON_FIR" if non_fir else "UNCLEAR"


def ocr_state(result):
    if result.get("status") == "failed":
        return "OCR_FAILED"
    if result.get("status") != "completed":
        return "OCR_PENDING"
    if not ocr_text_ready(result):
        return "OCR_FAILED"
    if result.get("metadata_status") in ("pending", "processing"):
        return "OCR_PENDING"
    return "READY"


def fir_classification_error(result):
    if result.get("metadata_status") != "completed" or not metadata_fields(result):
        return "OCR_METADATA_UNAVAILABLE"
    classification = document_classification(result)
    if classification == "NON_FIR":
        return "NON_FIR_DOCUMENT"
    if classification != "FIR":
        return "FIR_CLASSIFICATION_UNCLEAR"
    return None
