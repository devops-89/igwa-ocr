"""Local script selection for cumulative Gemini input transcription snapshots."""

import re

from wordfreq import iter_wordlist


# Match common phonetic spellings against Hindi vocabulary in frequency order.
# Implicit schwas are frequently dropped in both speech and Roman spellings.
_SOUNDS = str.maketrans({
    "अ": "a", "आ": "a", "इ": "i", "ई": "i", "उ": "u", "ऊ": "u", "ऋ": "ri",
    "ए": "e", "ऐ": "ai", "ओ": "o", "औ": "au", "ा": "a", "ि": "i", "ी": "i",
    "ु": "u", "ू": "u", "ृ": "ri", "े": "e", "ै": "ai", "ो": "o", "ौ": "au",
    "क": "k", "ख": "kh", "ग": "g", "घ": "gh", "च": "ch", "छ": "chh", "ज": "j",
    "झ": "jh", "ट": "t", "ठ": "th", "ड": "d", "ढ": "dh", "ण": "n", "त": "t",
    "थ": "th", "द": "d", "ध": "dh", "न": "n", "प": "p", "फ": "ph", "ब": "b",
    "भ": "bh", "म": "m", "य": "y", "र": "r", "ल": "l", "व": "v", "श": "sh",
    "ष": "sh", "स": "s", "ह": "h", "ं": "n", "ँ": "n", "्": "", "़": "",
})


def _key(word):
    word = word.replace("ee", "i").replace("oo", "u").replace("w", "v").replace("aa", "a")
    return re.sub(r"(?<=[bcdfghjklmnpqrstvwxyz])a(?![iu]|$)", "", word)


def _vocabulary():
    words = {}
    for word in iter_wordlist("hi", "small"):
        if re.fullmatch("[ऀ-ॿ]+", word):
            words.setdefault(_key(word.translate(_SOUNDS)), word)
    return words


_HINDI = _vocabulary()
_ENGLISH = frozenset(iter_wordlist("en", "small")) | {
    "igwa", "fir", "ipc", "bnss", "bns", "pdf", "ocr", "crpc", "chargesheet", "whatsapp",
}
_ENGLISH_EXTENDED = frozenset(iter_wordlist("en", "large"))
# High-frequency ambiguities, alternate spellings and words missing from the lexicon.
_COMMON = {
    "mujhe": "मुझे", "mujhey": "मुझे", "muje": "मुझे", "mujhko": "मुझको", "mujko": "मुझको",
    "mera": "मेरा", "meri": "मेरी", "paas": "पास", "ek": "एक", "hai": "है", "hain": "हैं",
    "hu": "हूँ", "hun": "हूँ", "hoon": "हूँ", "ho": "हो", "aap": "आप", "aapko": "आपको",
    "kya": "क्या", "kaise": "कैसे", "kyun": "क्यों", "kyon": "क्यों", "kab": "कब",
    "kahan": "कहाँ", "kaha": "कहा", "chiz": "चीज़", "cheez": "चीज़", "jise": "जिसे",
    "mein": "में", "mai": "मैं", "maine": "मैंने", "mene": "मैंने",
    "kar": "कर", "karo": "करो", "karke": "करके", "karna": "करना", "karni": "करनी",
    "karne": "करने", "kijiye": "कीजिए", "kariye": "करिए", "kardijiye": "कर दीजिए",
    "sakte": "सकते", "sakta": "सकता", "sakti": "सकती", "chahta": "चाहता", "chahti": "चाहती",
    "chahte": "चाहते", "chaahata": "चाहता", "chahiye": "चाहिए", "chahie": "चाहिए",
    "banani": "बनानी", "banao": "बनाओ", "banane": "बनाने", "bana": "बना", "banaiye": "बनाइए",
    "batao": "बताओ", "bataiye": "बताइए", "bataye": "बताएँ", "dijiye": "दीजिए", "dikhao": "दिखाओ",
    "namaste": "नमस्ते", "haan": "हाँ", "han": "हाँ", "nahi": "नहीं", "nahin": "नहीं",
    "ka": "का", "ki": "की", "ke": "के", "ko": "को", "se": "से", "aur": "और", "bhi": "भी",
    "ye": "ये", "yeh": "यह", "woh": "वह", "abhi": "अभी", "aaj": "आज", "kal": "कल",
    "darj": "दर्ज", "jaanch": "जाँच", "thana": "थाना", "thane": "थाने", "shikayat": "शिकायत",
    "gawah": "गवाह", "bayan": "बयान", "mamla": "मामला", "maamla": "मामला", "dhara": "धारा",
    "tha": "था", "thi": "थी", "hui": "हुई", "hua": "हुआ", "ne": "ने",
    "karein": "करें", "karu": "करूँ", "karun": "करूँ", "kahaan": "कहाँ", "kuch": "कुछ",
    "kuchh": "कुछ", "humne": "हमने", "hamne": "हमने", "tum": "तुम", "tumhe": "तुम्हें",
    "dikhaiye": "दिखाइए", "batayein": "बताएँ", "angrezi": "अंग्रेज़ी", "pichla": "पिछला",
    "likhwana": "लिखवाना", "likhwa": "लिखवा", "ji": "जी", "accha": "अच्छा", "achha": "अच्छा",
    "kripya": "कृपया", "karoonga": "करूँगा", "lekin": "लेकिन", "dalo": "डालो", "daal": "डाल",
    "pas": "पास", "suniye": "सुनिए", "batayen": "बताएँ", "arzi": "अर्जी", "karwayi": "करवाई",
    "likhwani": "लिखवानी", "badhiya": "बढ़िया", "padhna": "पढ़ना", "padhkar": "पढ़कर",
}
_AMBIGUOUS = {"mere": "मेरे", "main": "मैं", "banana": "बनाना", "is": "इस", "us": "उस",
              "par": "पर", "do": "दो", "to": "तो", "me": "में", "hi": "ही", "or": "और",
              "the": "थे", "pass": "पास", "bar": "बार", "iss": "इस", "ab": "अब", "mil": "मिल",
              "hum": "हम", "ham": "हम", "karen": "करें", "hue": "हुए"}
_WORD = re.compile(r"[A-Za-z]+|[ऀ-ॿ]+")

# For inflections missing from the frequency lists, spell sounds locally.
# Only use this in Hindi context, after protecting English and identifiers.
_CONSONANTS = {sound: chr(code) for code, sound in _SOUNDS.items() if "क" <= chr(code) <= "ह"}
_CONSONANTS.update(c="क", q="क", w="व", z="ज़", f="फ़", x="क्स", sh="श")
_VOWELS = {"a": ("अ", ""), "aa": ("आ", "ा"), "i": ("इ", "ि"), "ee": ("ई", "ी"),
           "u": ("उ", "ु"), "oo": ("ऊ", "ू"), "e": ("ए", "े"), "ai": ("ऐ", "ै"),
           "o": ("ओ", "ो"), "au": ("औ", "ौ")}
_SOUND = re.compile(r"chh|[ckgtpdjbs]h|aa|ee|oo|ai|au|[a-z]")


def _spell(word):
    result = []
    consonant = False
    for match in _SOUND.finditer(word):
        sound = match.group()
        if sound in _VOWELS:
            if match.end() == len(word):
                sound = {"a": "aa", "i": "ee", "u": "oo"}.get(sound, sound)
            result.append(_VOWELS[sound][int(consonant)])
            consonant = False
        else:
            if consonant and sound not in ("w", "v"):
                result.append("्")
            result.append(_CONSONANTS[sound])
            consonant = True
    return "".join(result)


def _hindi(word):
    if not word.isascii():
        return word
    lower = word.lower()
    if word.isupper() and (len(word) <= 3 or lower not in _COMMON):
        return None
    if lower in _COMMON:
        return _COMMON[lower]
    if lower in _ENGLISH or lower in _AMBIGUOUS or len(lower) < 3:
        return None
    return _HINDI.get(_key(lower))


def _context_word(word, previous, following, before_hindi, after_hindi):
    if word == "upload" and following.startswith("kar"):
        return "अपलोड"
    if word == "main":
        if following in {"road", "point", "reason", "issue", "menu", "office"} or previous == "the":
            return None
        if previous in {"case", "report", "diary", "fir", "file", "chiz", "cheez", "isme", "baare"}:
            return "में"
        return "मैं"
    if word == "banana" and previous in {"a", "the", "eat", "one"}:
        return None
    if word in {"is", "us"} and (previous in {"what", "where", "how", "this", "help", "tell"}
                                or following in {"the", "a", "this", "it", "there"}):
        return None
    if word in {"do", "hi", "the", "bar"} and not before_hindi:
        return None
    if word in {"to", "or"} and not after_hindi:
        return None
    if word == "me" and previous in {"help", "tell", "show", "let", "give", "for"}:
        return None
    return _AMBIGUOUS.get(word)


def _sentence(text, partial=False):
    matches = list(_WORD.finditer(text))
    words = [m.group() for m in matches]
    hindi = [_hindi(word) for word in words]
    if not any(hindi):
        if partial:
            # "main case diary ..." may still be English or Hindi. Keep
            # the stable prefix until the following verb resolves the sense.
            for i, word in enumerate(words):
                if word.lower() in {"main", "mere", "banana"} or (
                    i == len(words) - 1 and word.lower() in _AMBIGUOUS
                ):
                    return text[:matches[i].start()].rstrip()
        return text
    pieces = []
    end = 0
    for i, match in enumerate(matches):
        word = words[i]
        lower = word.lower()
        following = words[i + 1].lower() if i + 1 < len(words) else ""
        previous = words[i - 1].lower() if i else ""
        value = hindi[i]
        if lower == "ki" and previous in ("hai", "hain", "tha", "thi", "kaha"):
            value = "कि"
        if not value and not word.isupper():
            value = _context_word(lower, previous, following, i and hindi[i - 1], following and hindi[i + 1])
            if (not value and len(word) >= 3 and lower not in _AMBIGUOUS and lower not in _ENGLISH
                    and lower not in _ENGLISH_EXTENDED and (word.islower() or word.istitle())):
                value = _spell(lower)
        pieces.extend((text[end:match.start()], value or word))
        end = match.end()
    pieces.append(text[end:])
    return re.sub(r"(?<=[ऀ-ॿ])\.(?=\s|$)", "।", "".join(pieces))


def speech_text(text, *, final):
    # A provider delta can split a word anywhere. Hold an unfinished Latin
    # token until a boundary arrives, then reconsider it with its context.
    if not final:
        tail = re.search(r"(?<![A-Za-z])[A-Za-z]+\Z", text)
        if tail and tail.group().lower() not in _COMMON and not (
            tail.group().isupper() and len(tail.group()) >= 3
        ):
            text = text[:tail.start()].rstrip()
    parts = re.split(r"(?<=[.?!।])(?=\s)", text)
    return "".join(_sentence(part, partial=not final and i == len(parts) - 1)
                   for i, part in enumerate(parts))
