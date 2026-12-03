"""
Unit and Integration Tests for IGWA Case Diary Module.
Tests dynamic extraction, generation, parallel MongoDB storage, and PDF streaming.
"""

import unittest
import asyncio
from igwa_diary import extract_metadata, generate_case_diary, get_diary_markdown, get_diary_html, get_diary_pdf
from igwa_diary.bns_mapper import map_ipc_section, map_crpc_section
from igwa_diary.models import FIRMetadata, CaseDiary
from igwa_diary.api import process_fir_payload, health, download_pdf, FIRPayload


# Real Case 1: Nagar Thana Saran Case 675/25 (Homicide / BNS 103 / Fardbeyan)
RAW_OCR_SARAN_675 = """
अनुसूची-47प्रपत्रसं0-120अ आ0
ह0 प्रपत्र सं0- 30 अ कांड दैनिकी ......1.............
.........बनाम ..........
थाना – नगर जिला -सारण प्रथम इत्तिला रिपोर्ट सं0- 675/25 तिथि –01/12/25
घटना की तिथि- 30/11/25 स्थान- पुलिस केंद्र धारा-103(1)/61(2)/3(5) BNS & 27 arms act
दिनांक - 01/12/25 01:30 बजे
प्राथमिकी
(1)
पार्श्व में अंकित तिथि एवं समय को वादी प्रधान राय उम्र-42 वर्ष पे0- स्व0 बिंदा राय सा0- बिसाही थाना-दरियापुर जिला-सारण के फर्दब्यान के आधार पर अपरथानाध्यक्ष द्वारा नगर थाना कांड सं0-675/25 दिनांक -01/12/25 धारा 103(1)/61(2)/3(5) BNS & 27 आर्म्स एक्ट के अंतर्गत (1) शैलेश राय उम्र-32 वर्ष पे0-स्व0 विक्रम राय (2) मूरत राय उम्र-27 वर्ष पिता- स्व0 सुरेन्द्र राय दोनों सा0- बिसाही थाना- दरियापुर (3) नन्द किशोर राय उर्फ शिकारी पे0- रवीद्र राय सा0- अख्तियारपुर थाना-गरखा तीनों जिला-सारण (4) पप्पू राय उम्र-37 वर्ष पिता – न मालूम जिला- मुजफ्फरपुर एवं अन्य दो अज्ञात के विरुद्ध वादी के सहोदर भाई आजाद सिंह उर्फ भीष्म राय उम्र-41 वर्ष पिता स्व0 बिंदा राय उर्फ कृष्ण सिंह सा0-बिसाही थाना-दरियापुर जिला-सारण गोली मारकर हत्या कर देने के आरोप में प्रतिवेदित किया गया। कांड का अनुसंधान भार मुझे सौंपा गया।
Registered TOWN PS case no- 675 /25 dt-01/12/25 u/s-103(1)/61(2)/3(5) BNS & 27 arms act INS Sanjeev KUMAR will please investigate this case .
(2)
सनहा सं0- 1292
उल्लेखनीय हैं कि कल दिनांक-30/11/25 को समय करीब 14:50 बजे सूचना मिली की पुलीस लाइन के थोड़ा आगे पूरब दिशा में एक व्यक्ति की हत्या गोली मार कर हत्या कर दिया हैं। उक्त घटना का सनहा सं0- 1292 दर्ज करते हुए अनुसंधान हेतु प्रस्थान किया।
(3)
घटनास्थल:
इस कांड में घटनास्थल का निरीक्षण आस-पास के लोगो के समक्ष किया। इस कांड का घटनास्थल थाना से करीब ग्राम-छोटा तेलपा स्थित परशुराम राय का ईंट छतदार मकान हैं।
चौहदी:
उत्तर – नाला एवं गांधी चौक जाने वाली पक्की सड़क व पुलिस लाइन की बाउंड्री हैं।
दक्षिण – कपिल राय पे0-स्व0 सीता राम राय का कर्कट का घर
पूरब - राजकिशोर राय पे0- स्व0 जमींदार राय सा0- छोटा तेलपा का मकान
पश्चिम – रणजीत राय पे0-स्व0 रामपती राय का खटाल हैं।
"""

# Real Case 2: Nagar Thana Saran Case 813/26 (Homicide / Brick / Confession)
RAW_OCR_SARAN_813 = """
अनुसूची 47 , प्रपत्र सं० 120 अ केस-दैनिकी सं० 01
थाना– नगर, जिला – सारण, प्रथम इत्तिला रिपोर्ट सं० – 813/26 तिथि –22/09/26
धारा - 103(1)/3(5)/61(2) BNS
दिनांक 22/09/26 04:05 am
प्राथमिकी
(1)
पार्श्व में अंकित तिथि एवं समय को वादी संतोष कुमार उम्र करीब 31 वर्ष पिता - रामईकबाल राय पता - रानी खैरा बनुआ थाना मीनापुर जिला - मुजफ्फरपुर नगर आए एवं एक टंकित आवेदन थाना पर दिए जिसके आधार पर अपर थानाध्यक्ष महोदय, नगर थाना द्वारा अज्ञात के विरुद्ध वादी के स्टाफ सचिन कुमार पिता - स्व० बिनोद कुमार राय पता - नरमा चक्की थाना - रामपुर हरी जिला - मुजफ्फरपुर का हत्या करने के आरोप में दर्ज कर नगर थाना कांड संख्या - 813/26 , दिनांक - 22/09/26 धारा - 103(1)/3(5)/61(2) BNS दर्ज कर कांड का अनुसंधान भार मुझे सौंपा गया।
(2)
सनहा नं० - 901/26 21/09/26
इस समय मृतक का साथी मनोहर कुमार पिता - श्री चंदेश्वर राय पता - नरमा चक्की थाना - हरीरामपुर जिला - मुजफ्फरपुर समय 23:30 बजे थाना आए एवं आवेदन दिया।
(4)
घटनास्थल: पुलिस लाइन हवाई अड्डा के दक्षिणी छोर
चौहदी:
उत्तर -हवाई अड्डा का रनवे
दक्षिण -अजीत कुमार पिता गोपाल महतो का ईट छतदार मकान
पूरब -ब्लॉक की तरफ जाने का रास्ता
पश्चिम -पुलिस लाइन और फायर ब्रिगेड जाने का रास्ता
"""


class TestDynamicCaseDiary(unittest.TestCase):

    def test_bns_mappings(self):
        """Verify statutory section mapping between legacy and modern criminal laws."""
        self.assertEqual(map_ipc_section("379")["bns"], "303(2)")
        self.assertEqual(map_ipc_section("302")["bns"], "103(1)")
        self.assertEqual(map_crpc_section("161")["bnss"], "180")
        self.assertEqual(map_crpc_section("172")["bnss"], "192")

    def test_dynamic_extraction_saran_675(self):
        """Test extraction of Case 675/25 without hardcoded data."""
        meta = extract_metadata(RAW_OCR_SARAN_675)
        self.assertEqual(meta.police_station, "नगर")
        self.assertEqual(meta.district, "सारण")
        self.assertEqual(meta.fir_number, "675/25")
        self.assertEqual(meta.fir_date, "01/12/25")
        self.assertIn("103(1)", meta.acts_and_sections)
        self.assertIn("BNS", meta.acts_and_sections)
        self.assertEqual(meta.offence_type, "Homicide")
        self.assertTrue(meta.is_fardbeyan)
        self.assertEqual(meta.complainant.name, "प्रधान राय")
        self.assertIn("Sanjeev KUMAR", meta.investigating_officer_name)
        self.assertIsNotNone(meta.boundaries)
        self.assertIn("गांधी चौक", meta.boundaries.north)
        self.assertEqual(len(meta.sanha_entries), 1)
        self.assertEqual(meta.sanha_entries[0].sanha_number, "1292")

    def test_dynamic_extraction_saran_813(self):
        """Test extraction of Case 813/26 without hardcoded data."""
        meta = extract_metadata(RAW_OCR_SARAN_813)
        self.assertEqual(meta.police_station, "नगर")
        self.assertEqual(meta.district, "सारण")
        self.assertEqual(meta.fir_number, "813/26")
        self.assertEqual(meta.fir_date, "22/09/26")
        self.assertEqual(meta.complainant.name, "संतोष कुमार")
        self.assertIsNotNone(meta.deceased)
        self.assertIn("सचिन कुमार", meta.deceased.name)
        self.assertIsNotNone(meta.boundaries)
        self.assertIn("हवाई अड्डा का रनवे", meta.boundaries.north)

    def test_dynamic_diary_01_generation(self):
        """Test Case Diary 01 generation in Form 120A format."""
        diary = generate_case_diary(RAW_OCR_SARAN_675, diary_number="01")
        self.assertIsInstance(diary, CaseDiary)
        self.assertEqual(diary.police_station, "नगर")
        self.assertEqual(diary.district, "सारण")
        self.assertEqual(diary.fir_number, "675/25")

        # Verify entry tags in left column
        action_tags = [e.action_location for e in diary.entries if e.action_location]
        self.assertIn("प्राथमिकी", action_tags)
        self.assertIn("घटनास्थल", action_tags)
        self.assertIn("चौहदी", action_tags)
        self.assertIn("आमद", action_tags)
        self.assertIn("दैनिकी बंद", action_tags)

        # Check rendered HTML
        html = get_diary_html(diary)
        self.assertIn("अनुसूची-47 प्रपत्र सं० 120 अ", html)
        self.assertIn("नगर", html)
        self.assertIn("सारण", html)
        self.assertIn("675/25", html)

    def test_subsequent_diary_02_generation(self):
        """Test Case Diary 02 generation with 'पूर्ववत' and reference to Diary 01."""
        meta = extract_metadata(RAW_OCR_SARAN_675)
        diary_02 = generate_case_diary(meta, diary_number="02")
        self.assertEqual(diary_02.diary_number, "02")
        self.assertEqual(diary_02.acts_and_sections, "पूर्ववत")
        self.assertIn("कांड दैनिकी संख्या-01", diary_02.entries[0].content)

    def test_api_endpoints_dynamism(self):
        """Verify health check and primary API."""
        h = health()
        self.assertEqual(h["status"], "online")
        self.assertEqual(h["primary_endpoint"], "POST /python/api/process-fir-payload")

    def test_app_team_ocr_payload_flow(self):
        """Verify end-to-end 13-field OCR payload → parallel DB save + diary generation."""
        payload = FIRPayload(**{
            "fir Number":         "FIR-UNITTEST/2026",
            "Police station":     "सिगरा",
            "District":           "वाराणसी",
            "Case Number":        "कांड सं० UNIT/2026",
            "FIR Date":           "2026-11-20",
            "Case type":          "CRIMINAL",
            "Incident Date":      "2026-11-19",
            "Incident location.": "लहुराबीर मार्केट, वाराणसी",
            "legal section":      "धारा 303(2) BNS",
            "Complaint name":     "अजय कुमार",
            "accused persons":    ["दीपक शर्मा"],
            "fir Document":       "https://example.com/fir.pdf",
            "title":              "चोरी की प्राथमिकी",
        })
        res = asyncio.run(process_fir_payload(payload))
        self.assertTrue(res.success)
        self.assertIsNotNone(res.case_id)
        self.assertIsNotNone(res.diary_id)
        self.assertTrue(res.pdf_download_url.startswith("http") or "/download-pdf/" in res.pdf_download_url)
        self.assertTrue(res.db_saved)

        # Verify PDF download by diary_id
        pdf_resp = download_pdf(res.diary_id)
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp.media_type, "application/pdf")
        self.assertTrue(len(pdf_resp.body) > 1000)

        # Clean up unittest records from DB
        from igwa_diary.database import get_db
        from bson import ObjectId
        db = get_db()
        db["cases"].delete_one({"_id": ObjectId(res.case_id)})
        db["case_diaries"].delete_one({"_id": ObjectId(res.diary_id)})
        db["case_diary_entries"].delete_many({"caseDiaryId": res.diary_id})

    def test_llm_fallback_resilience(self):
        """Verify fallback to regex parser works seamlessly if LLM fails."""
        meta = extract_metadata(RAW_OCR_SARAN_675, api_key="invalid_dummy_test_key_12345")
        self.assertEqual(meta.police_station, "नगर")
        self.assertEqual(meta.district, "सारण")
        self.assertEqual(meta.fir_number, "675/25")
        diary = generate_case_diary(RAW_OCR_SARAN_675, api_key="invalid_dummy_test_key_12345")
        self.assertEqual(diary.fir_number, "675/25")
        self.assertTrue(len(diary.entries) >= 5)

    def test_evidence_images_support(self):
        """Verify evidence images are embedded into diary entry and rendered in HTML & PDF."""
        sample_img_b64 = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        diary = generate_case_diary(
            RAW_OCR_SARAN_813,
            evidence_images=[sample_img_b64]
        )
        
        seizure_entries = [e for e in diary.entries if "जप्ति" in (e.action_location or "")]
        self.assertTrue(len(seizure_entries) > 0)
        self.assertEqual(len(seizure_entries[0].images), 1)
        self.assertEqual(seizure_entries[0].images[0], sample_img_b64)

        html = get_diary_html(diary)
        self.assertIn("प्रदर्श / साक्ष्य छायाचित्र", html)
        self.assertIn("<img src=", html)

        pdf_bytes = get_diary_pdf(diary)
        self.assertTrue(len(pdf_bytes) > 1000)


if __name__ == "__main__":
    unittest.main()
