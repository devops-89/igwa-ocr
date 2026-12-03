"""Upload validation (corrupted files, one PDF or many images) and multi-image OCR. No network."""
import asyncio
import io
import json
from types import SimpleNamespace

import fitz
import pytest
from PIL import Image

from ocr_test_auth import authenticated_client
from config.settings import get_settings
from main import app
from services.ocr import gemini_client, groq_client, service

URL = "/python/ocr/upload"


def image(fmt="PNG", color=(10, 20, 30)):
    pixels = Image.effect_noise((120, 160), 64).convert("RGB")
    pixels.paste(color, (0, 0, 20, 20))
    out = io.BytesIO()
    pixels.save(out, fmt)
    return out.getvalue()


def pdf(pages=2, **save):
    doc = fitz.open()
    for i in range(pages):
        doc.new_page().insert_text((72, 100), f"page {i + 1}", fontsize=11)
    return doc.tobytes(**save)


def scanned_pdf():
    doc = fitz.open()
    for _ in range(4):
        doc.new_page().insert_image(fitz.Rect(0, 0, 400, 500), stream=image("JPEG"))
    return doc.tobytes()


def part(name, data, mime):
    return ("file", (name, data, mime))


@pytest.fixture
def calls(monkeypatch):
    """Records every OCR provider call and answers with one page per page of the document."""
    seen = []

    async def ocr(data, mime):
        seen.append((data, mime))
        count = gemini_client.count_pages(data, mime)
        return {"pages": [{"page_number": n, "text": f"text {n}"} for n in range(1, count + 1)],
                "metadata": {"document_type": "Application", "document_class": "APPLICATION"}}

    monkeypatch.setattr(gemini_client, "extract_text", ocr)
    return seen


def post(*files):
    return authenticated_client(app).post(URL, files=list(files))


def rejected(response, calls, *words):
    assert response.status_code == 400, response.text
    for word in words:
        assert word in response.json()["detail"]
    assert calls == []


# ---- corrupted / invalid files ------------------------------------------------------------


@pytest.mark.parametrize("data", [
    b"%PDF-1.7 broken",
    b"%PDF-1.7\n" + bytes(range(256)) * 20,
    pdf(4)[: len(pdf(4)) // 4],
    scanned_pdf()[: len(scanned_pdf()) // 2],
], ids=["header-only", "garbage", "truncated-text", "truncated-scan"])
def test_corrupted_pdf_is_rejected(calls, data):
    rejected(post(part("bad.pdf", data, "application/pdf")), calls,
             "'bad.pdf' is corrupted or unreadable", "Please upload a valid document")


@pytest.mark.parametrize("fmt,ext,mime", [
    ("PNG", "png", "image/png"), ("JPEG", "jpg", "image/jpeg"), ("WEBP", "webp", "image/webp"),
])
def test_valid_image_is_accepted_and_truncated_one_rejected(calls, fmt, ext, mime):
    data = image(fmt)
    rejected(post(part(f"cut.{ext}", data[: len(data) // 2], mime)), calls,
             "corrupted or unreadable", "Please upload a valid document")
    assert post(part(f"ok.{ext}", data, mime)).status_code == 200
    assert calls == [(data, mime)]  # a single image is still sent exactly as before


def test_password_protected_pdf_is_rejected(calls):
    locked = pdf(1, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="u", owner_pw="o")
    rejected(post(part("locked.pdf", locked, "application/pdf")), calls, "password-protected")


def test_damaged_trailer_only_pdf_is_still_accepted(calls):
    data = pdf(2)[:-30]  # needs a repair, but every page is intact
    assert post(part("ok.pdf", data, "application/pdf")).status_code == 200


@pytest.mark.parametrize("name,data,mime,word", [
    ("a.pdf", b"", "application/pdf", "empty"),
    ("a.pdf", b"not a pdf", "application/pdf", "not a real PDF file"),
    ("a.png", pdf(1), "image/png", "not a real PNG file"),
    ("a.docx", b"x", "application/msword", "Unsupported file type"),
])
def test_invalid_uploads_ask_for_a_valid_document(calls, name, data, mime, word):
    rejected(post(part(name, data, mime)), calls, word, "Please upload a valid document")


# ---- one PDF or many images ---------------------------------------------------------------


@pytest.mark.parametrize("second", [
    part("b.pdf", pdf(1), "application/pdf"), part("b.png", image(), "image/png"),
], ids=["two-pdfs", "pdf-and-image"])
def test_only_one_pdf_per_upload(calls, second):
    rejected(post(part("a.pdf", pdf(1), "application/pdf"), second), calls, "Only one PDF")


def test_single_pdf_is_sent_unchanged(calls):
    data = pdf(2)
    body = post(part("a.pdf", data, "application/pdf")).json()
    assert calls == [(data, "application/pdf")] and body["filename"] == "a.pdf"
    assert len(body["ocr_data"]["pages"]) == 2


def test_multiple_images_form_one_document_in_upload_order(calls, ocr_collection):
    first, second, third = image("JPEG"), image("PNG"), image("WEBP")
    response = post(part("1.jpg", first, "image/jpeg"), part("2.png", second, "image/png"),
                    part("3.webp", third, "image/webp"))
    assert response.status_code == 200, response.text
    assert calls == [([(first, "image/jpeg"), (second, "image/png"), (third, "image/webp")],
                      gemini_client.IMAGE_SET_MIME)]
    body = response.json()
    assert body["filename"] == "1.jpg, 2.png, 3.webp"
    assert [p["page_number"] for p in body["ocr_data"]["pages"]] == [1, 2, 3]
    assert body["ocr_data"]["full_text"] == "text 1\n\ntext 2\n\ntext 3"
    assert ocr_collection.count_documents({}) == 1


def test_one_corrupted_image_rejects_the_whole_upload(calls):
    rejected(post(part("good.png", image(), "image/png"), part("bad.png", image()[:60], "image/png")),
             calls, "'bad.png' is corrupted")


def test_size_limit_covers_all_images_together(calls, monkeypatch):
    data = image()
    cfg = get_settings().model_copy()
    monkeypatch.setattr(type(cfg), "max_file_size_bytes", property(lambda self: len(data) + 10))
    monkeypatch.setattr(service, "get_settings", lambda: cfg)
    response = post(part("1.png", data, "image/png"), part("2.png", data, "image/png"))
    assert response.status_code == 413 and calls == []


def test_swagger_shows_a_multiple_file_picker():
    schemas = app.openapi()["components"]["schemas"]
    body = next(v for k, v in schemas.items() if k.startswith("Body_upload_document"))
    assert body["properties"]["file"]["items"] == {"type": "string", "format": "binary"}


# ---- providers receive every image --------------------------------------------------------

IMAGES = [(b"one", "image/png"), (b"two", "image/jpeg"), (b"three", "image/png")]


def test_gemini_sends_all_images_in_one_request_and_recovers_a_missing_page(monkeypatch):
    requests = []
    answers = [[1, 3], [1]]  # whole document misses page 2; the recovery call returns it

    class Manager:
        policy = SimpleNamespace(overall_budget_seconds=60)

        async def execute(self, call, *, purpose, budget, validate, scope):
            async def generate_content(**kwargs):
                requests.append(kwargs["contents"])
                numbers = answers[len(requests) - 1]
                return SimpleNamespace(candidates=[], text=json.dumps(
                    {"pages": [{"page_number": n, "text": f"r{len(requests)}p{n}"} for n in numbers]}))

            models = SimpleNamespace(generate_content=generate_content)
            response = await call(SimpleNamespace(aio=SimpleNamespace(models=models)))
            validate(response)
            return response

    monkeypatch.setattr(gemini_client.key_manager, "get_manager", lambda: Manager())
    result = asyncio.run(gemini_client.extract_text(IMAGES, gemini_client.IMAGE_SET_MIME))

    assert [p["text"] for p in result["pages"]] == ["r1p1", "r2p1", "r1p3"]
    first, recovery = requests
    assert [p.inline_data.data for p in first[:3]] == [b"one", b"two", b"three"]
    assert "3 images above are the pages of ONE document" in first[3]
    assert [p.inline_data.data for p in recovery[:1]] == [b"two"]


def test_groq_reads_every_image_in_order(monkeypatch):
    sent = []

    async def one_page(image_bytes, mime, sem):
        sent.append((image_bytes, mime))
        return image_bytes.decode()

    monkeypatch.setattr(groq_client, "_ocr_page", one_page)
    result = asyncio.run(groq_client.extract_text(IMAGES, gemini_client.IMAGE_SET_MIME))
    assert sent == IMAGES and result["full_text"] == "one\n\ntwo\n\nthree"
