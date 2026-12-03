"""
IGWA Case Diary - App Team Payload Example (Post-OCR Flow)
------------------------------------------------------------
Demonstrates how the mobile/app team payload is received,
how case metadata and Case Diary 01 are processed in parallel,
persisted into MongoDB ('cases', 'case_diaries', 'case_diary_entries'),
and how the unique diary ID and download URL are returned for Flutter.
"""

import asyncio
import json
from igwa_diary.models import GenerateDiaryRequest
from igwa_diary.api import generate_diary_api, download_pdf_by_id

# Example payload received from the app / OCR team
app_team_ocr_payload = {
    # Case Identification
    "firNumber": "FIR-2026/0122",
    "policeStation": "सिगरा",
    "district": "वाराणसी",
    "firDate": "2026-11-20",
    "incidentDate": "2026-11-19",
    "incidentLocation": "लहुराबीर मार्केट, वाराणसी",
    
    # Legal Sections
    "legalSections": "धारा 303(2) BNS एवं 3(5) BNS",
    
    # Parties
    "firRegisteredBy": "अजय कुमार",
    "accusedPersons": ["दीपक शर्मा", "रोहित वर्मा"],
    
    # Narrative from FIR OCR
    "complaintText": (
        "सेवा में, थाना प्रभारी, सिगरा थाना, वाराणसी।\n"
        "विषय: दुकान का ताला तोड़कर नकदी एवं कीमती सामान चोरी के संबंध में।\n"
        "महाशय, मैं अजय कुमार, लहुराबीर बाजार स्थित अपनी किराना दुकान कल रात बंद करके गया था। "
        "सुबह आने पर देखा कि शटर का ताला टूटा हुआ है और गल्ले से ₹45,000 नकद एवं लैपटॉप गायब है। "
        "जांच करने पर ज्ञात हुआ कि दीपक शर्मा व रोहित वर्मा को रात में वहां संदिग्ध स्थिति में देखा गया था।"
    ),
    
    # Optional evidence images from app
    "evidenceImages": [
        "https://wv9qiathcc2z56f9.public.blob.vercel-storage.com/sample_shutter_broken.jpg"
    ],
    
    # Optional IO details (defaults to assigned officer if omitted)
    "custom_io_name": "पु०अ०नि० राजेश कुमार",
    
    # Flags
    "diaryNumber": "01",
    "save_to_db": True
}


async def main():
    print("================================================================")
    print("🚀 1. RECEIVING APP TEAM OCR PAYLOAD & PROCESSING IN PARALLEL")
    print("================================================================")
    
    req = GenerateDiaryRequest(**app_team_ocr_payload)
    response = await generate_diary_api(req)

    print("\n✅ API Response received:")
    print(f"  • Success       : {response.success}")
    print(f"  • Message       : {response.message}")
    print(f"  • Case ID (DB)  : {response.case_id}")
    print(f"  • Diary ID (DB) : {response.diary_id}")
    print(f"  • Download URL  : {response.pdf_download_url}")
    print(f"  • DB Saved      : {response.db_saved}")
    
    print("\n================================================================")
    print("📱 2. FLUTTER APP INTEGRATION (Download PDF)")
    print("================================================================")
    print(f"Flutter app will call: GET http://<server-or-ngrok>{response.pdf_download_url}")

    
    pdf_res = download_pdf_by_id(response.diary_id)
    print(f"Downloaded PDF status : {pdf_res.status_code}")
    print(f"Content Type          : {pdf_res.media_type}")
    print(f"PDF File Size         : {len(pdf_res.body)} bytes")
    
    # Save a local preview copy
    local_preview = f"output/diaries/sample_flutter_download.pdf"
    with open(local_preview, "wb") as f:
        f.write(pdf_res.body)
    print(f"✅ Saved local sample PDF to: {local_preview}")

    print("\n================================================================")
    print("📊 3. GENERATED CASE DIARY 01 ENTRIES")
    print("================================================================")
    for entry in response.case_diary.entries[:4]:
        print(f"\n{entry.para_number} [{entry.action_location or 'कार्रवाई'}]")
        print(f"  {entry.content[:140]}...")


if __name__ == "__main__":
    asyncio.run(main())
