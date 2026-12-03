"""
IGWA Case Diary Generator - Simple Python Flow
------------------------------------------------
Input: Raw FIR OCR text
Output: Official Schedule 47 Form 120A Case Diary
"""

from igwa_diary import generate_case_diary, get_diary_markdown, get_diary_html, get_diary_pdf

# Example: Goriyakothi Fraud Case OCR
sample_fir_ocr = """सेवा में,
थाना प्रभारी, गोरियाकोठी थाना, जिला – सिवान, बिहार।
दिनांक: अक्टूबर 01, 2025
विषय: फर्जी हस्ताक्षरों द्वारा ऋण धोखाधड़ी एवं आर्थिक गबन के संबंध में प्राथमिकी दर्ज कराने हेतु

महोदय,
मैं, जयंत कुमार सिंह, ग्राम – सादिपुर, थाना – गोरियाकोठी, जिला – सिवान, सावित्री ऑटोमोबाइल्स, महाराजगंज का वर्तमान साझेदार हूं।
सपना कुमारी उर्फ सपना तिवारी और उसके परिवारजनों ने पूर्व नियोजित साजिश के तहत श्रीमती सावित्री देवी के फर्जी हस्ताक्षरों का प्रयोग कर ₹50 लाख का अवैध ऋण प्राप्त किया एवं राशि हड़प ली।
"""

def main():
    # 1. OCR text pass karo -> Case Diary generate ho jayegi
    # (Optional: evidence_images=["path/to/img.jpg" or "base64..."] pass kar sakte ho)
    # (Optional: api_key pass kar sakte ho, ya env var LLM_API_KEY="..." set kar sakte ho)
    diary = generate_case_diary(sample_fir_ocr)

    print("=== 1. EXTRACTED METADATA ===")
    print(f"थाना: {diary.police_station}")
    print(f"जिला: {diary.district}")
    print(f"दिनांक: {diary.fir_date}")
    print(f"धारा: {diary.acts_and_sections}")

    print("\n=== 2. CHATBOT MARKDOWN (Chatbot chat bubble ke liye) ===")
    markdown_output = get_diary_markdown(diary)
    print(markdown_output[:400] + "\n... [truncated] ...\n")

    print("=== 3. OFFICIAL FORM 120A PDF (Court / Police Printable PDF) ===")
    pdf_path = "output/latest_diary.pdf"
    get_diary_pdf(diary, output_path=pdf_path)
    print(f"✅ Saved Form 120A PDF to: {pdf_path}")

    print("\n=== 4. OFFICIAL FORM 120A HTML ===")
    html_output = get_diary_html(diary)
    html_path = "output/latest_diary.html"
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html_output)
    print(f"✅ Saved Form 120A HTML to: {html_path}")

if __name__ == "__main__":
    main()

