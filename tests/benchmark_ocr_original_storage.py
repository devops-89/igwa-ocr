"""Opt-in local OCR API benchmark with synthetic PDFs and isolated service doubles.

Run: python -m pytest -q -s tests/benchmark_ocr_original_storage.py
Set OCR_BENCHMARK_MODE=enabled to run the synthetic direct-upload benchmark.
"""
import asyncio
from hashlib import sha256
import json
import logging
import math
import os
import random
from statistics import mean, median
from time import perf_counter

import fitz
import httpx
import psutil
import pytest
from pydantic import SecretStr

from config.settings import get_settings
from main import app
from ocr_test_auth import bearer
from services.ocr import original_upload, service
from test_ocr_auth import pipeline  # noqa: F401

MODE = os.getenv("OCR_BENCHMARK_MODE", "")
pytestmark = pytest.mark.skipif(MODE != "enabled", reason="opt-in benchmark")


def synthetic_pdf(size):
    with fitz.open() as document:
        document.new_page().insert_text((70, 70), "Synthetic OCR benchmark")
        document.embfile_add("padding.bin", random.Random(1234).randbytes(size))
        attachment = document.xref_length() - 1
        for field in ("CreationDate", "ModDate"):
            document.xref_set_key(attachment, f"Params/{field}", "(D:20260101000000Z)")
        return document.tobytes(no_new_id=True)


@pytest.mark.parametrize(("label", "size", "concurrency", "storage"), [
    ("small", 16 * 1024, 1, "normal"),
    ("medium", 2 * 1024**2, 1, "normal"),
    ("large", 12 * 1024**2, 1, "normal"),
    ("concurrent", 2 * 1024**2, 4, "normal"),
    ("slow", 2 * 1024**2, 4, "slow"),
    ("failure", 2 * 1024**2, 4, "failure"),
])
def test_benchmark(label, size, concurrency, storage, pipeline, monkeypatch):
    logging.disable(logging.CRITICAL)
    settings = get_settings()
    payload = synthetic_pdf(size)
    stub_result = pipeline[0].return_value

    async def fake_ocr(*args):
        await asyncio.sleep(0.04)
        return stub_result

    monkeypatch.setattr(service, "_run_ocr", fake_ocr)
    samples = []
    process = psutil.Process()
    monkeypatch.setattr(settings, "blob_read_write_token", SecretStr("vercel_blob_rw_benchmark_fake"))

    async def simulated_put(self, key, content):
        if storage == "failure":
            raise httpx.ConnectError("simulated outage")
        if storage == "slow":
            await asyncio.sleep(120)
        else:
            await asyncio.sleep(0.005)
        return f"https://benchmark.public.blob.vercel-storage.com/{key}"

    monkeypatch.setattr(original_upload.PublicBlob, "put", simulated_put)

    async def measure():
        sent = {}
        request_number = 0

        async def timed_app(scope, receive, send):
            marker = dict(scope["headers"])[b"x-benchmark-request"]

            async def timed_send(message):
                await send(message)
                if message["type"] == "http.response.body" and not message.get("more_body"):
                    sent[marker] = perf_counter()

            await app(scope, receive, timed_send)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=timed_app), base_url="http://test") as client:
            async def request():
                nonlocal request_number
                request_number += 1
                marker = str(request_number)
                began = perf_counter()
                response = await client.post("/python/ocr/upload", headers={**bearer(), "X-Benchmark-Request": marker},
                                             files={"file": ("benchmark.pdf", payload, "application/pdf")})
                return (sent.pop(marker.encode()) - began) * 1000, response.status_code

            await request()
            started = perf_counter()
            cpu = sum(process.cpu_times()[:2])
            times = []
            reserved = []
            for _ in range(24 // concurrency):
                times.extend(await asyncio.gather(*(request() for _ in range(concurrency))))
                samples.append(process.memory_info().rss)
                reserved.append(app.state.original_uploads.retained_bytes)
            cpu_percent = 100 * (sum(process.cpu_times()[:2]) - cpu) / (perf_counter() - started)
            durations = sorted(duration for duration, _ in times)
            print(json.dumps(dict(
                mode=MODE, scenario=label, bytes=len(payload), sha256=sha256(payload).hexdigest(), requests=len(times),
                mean_ms=round(mean(durations), 2), p50_ms=round(median(durations), 2),
                p95_ms=round(durations[math.ceil(0.95 * len(durations)) - 1], 2),
                cpu_pct_one_core=round(cpu_percent, 1), peak_sampled_rss_mib=round(max(samples) / 1024**2, 1),
                peak_sampled_reserved_pdf_mib=round(max(reserved) / 1024**2, 2),
                success_pct=100 * sum(status == 200 for _, status in times) / len(times),
            )))
            assert all(status == 200 for _, status in times)

    async def run():
        async with app.router.lifespan_context(app):
            await measure()

    try:
        asyncio.run(run())
    finally:
        logging.disable(logging.NOTSET)
