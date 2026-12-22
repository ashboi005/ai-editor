"""Hindi script (Devanagari) -> casual Roman Hinglish.

Captions must never show Devanagari. Transcribers return Hindi words in it, so every word is
converted right after transcription, before any cleanup rule looks at the text (the retake and
cue rules are written in Roman). Three layers, each covering what the previous one doesn't:
  1. a dictionary of common words, spelled the way Indian creators type them;
  2. one small LLM call for the remaining distinct words (checked against layer 3 by sound);
  3. letter-by-letter transliteration, which always gives an answer.
"""

from __future__ import annotations

import logging
import re

from rapidfuzz import fuzz

log = logging.getLogger(__name__)

DEVA = re.compile(r"[\u0900-\u097F]")
DEVA_RUN = re.compile(r"[\u0900-\u0963\u0966-\u097F\u200c\u200d]+")

COMMON = {k: v for line in """
मैं main|में mein|मे mein|मेरा mera|मेरे mere|मेरी meri|मुझे mujhe|मुझको mujhko|मैंने maine|हम hum|हमें humein|हमारा humara
हमारे humare|हमारी humari|हमने humne|तू tu|तुम tum|तुम्हें tumhe|तुम्हारा tumhara|तुम्हारे tumhare|तुम्हारी tumhari|तुमने tumne
आप aap|आपका aapka|आपके aapke|आपकी aapki|आपको aapko|आपने aapne|यह yeh|ये ye|इस iss|इसे ise|इसका iska|इसके iske|इसकी iski
इसको isko|इसमें ismein|इससे isse|इसने isne|इन in|इनका inka|इनके inke|इनकी inki|इनको inko|इन्हें inhe|वह woh|वो woh|वे ve|उस uss
उसे use|उसका uska|उसके uske|उसकी uski|उसको usko|उसमें usmein|उससे usse|उसने usne|उन un|उनका unka|उनके unke|उनकी unki
उनको unko|उन्हें unhe|जो jo|जिस jis|जिसका jiska|जिसके jiske|जिसकी jiski|जिसमें jismein|जिससे jisse|किस kis|किसी kisi|किसका kiska
कौन kaun|कोई koi|कुछ kuch|क्या kya|क्यों kyun|क्यूं kyun|क्योंकि kyunki|कैसे kaise|कैसा kaisa|कैसी kaisi|कब kab|कहां kahan|कहाँ kahan
कितना kitna|कितने kitne|कितनी kitni|यहां yahan|यहाँ yahan|वहां wahan|वहाँ wahan|जहां jahan|जहाँ jahan|इधर idhar|उधर udhar
है hai|हैं hain|हूं hoon|हूँ hoon|हो ho|था tha|थे the|थी thi|होगा hoga|होगी hogi|होंगे honge|होता hota|होती hoti|होते hote
होना hona|हुआ hua|हुई hui|हुए hue|का ka|के ke|की ki|को ko|से se|पर par|ने ne|तक tak|कि ki|और aur|या ya|तो toh|भी bhi|ही hi
ना na|न na|नहीं nahi|नही nahi|मत mat|हां haan|हाँ haan|जी ji|अगर agar|लेकिन lekin|मगर magar|फिर phir|अब ab|अभी abhi|तब tab|जब jab
बस bas|यार yaar|मतलब matlab|वैसे waise|ऐसे aise|ऐसा aisa|ऐसी aisi|जैसे jaise|जैसा jaisa|जैसी jaisi|वापस wapas|दोबारा dobara|दुबारा dobara
कर kar|करो karo|करना karna|करनी karni|करने karne|करता karta|करती karti|करते karte|करके karke|करें karein|करे kare|करेंगे karenge
करेगा karega|करूंगा karunga|करूँगा karunga|किया kiya|की ki|कीजिए kijiye|दे de|दो do|देना dena|देने dene|देता deta|देती deti|देते dete
दिया diya|दी di|देंगे denge|देख dekh|देखो dekho|देखना dekhna|देखता dekhta|देखते dekhte|देखा dekha|देखेंगे dekhenge|ले le|लो lo|लेना lena
लेता leta|लेते lete|लिया liya|लिए liye|लेकर lekar|जा ja|जाओ jao|जाना jaana|जाता jaata|जाती jaati|जाते jaate|गया gaya|गई gayi|गए gaye
आ aa|आओ aao|आना aana|आता aata|आती aati|आते aate|आया aaya|आई aayi|आए aaye|रहा raha|रही rahi|रहे rahe|रह reh|रहना rehna
सकता sakta|सकती sakti|सकते sakte|बोल bol|बोलो bolo|बोलना bolna|बोलता bolta|बोलते bolte|बोला bola|बता bata|बताओ batao|बताता batata
बताते batate|बताना batana|बताया bataya|बना bana|बनाना banana|बनाया banaya|बनाई banayi|बनाए banaye|बनाता banata|बनाते banate|बात baat|बातें baatein
चल chal|चलो chalo|चलता chalta|चलते chalte|चलती chalti|चाहिए chahiye|चाहता chahta|चाहते chahte|मिल mil|मिलता milta|मिलते milte|मिला mila
मिलेगा milega|लग lag|लगता lagta|लगती lagti|लगा laga|डाल daal|डालो daalo|डालना daalna|डालने daalne|पाओ paao|पास paas|साथ saath
काम kaam|चीज़ cheez|चीज cheez|चीज़ें cheezein|चीजें cheezein|चीज़ cheez|लोग log|लोगों logon|पैसे paise|पैसा paisa|समय samay|दिन din|साल saal
दिक्कत dikkat|घर ghar|नाम naam|दोस्त dost|दोस्तों doston|दोस्तो doston|भाई bhai|आज aaj|कल kal|पहले pehle|पहला pehla|पहली pehli|बाद baad
ऊपर upar|नीचे neeche|अंदर andar|बाहर bahar|आगे aage|पीछे peeche|सब sab|सारा saara|सारे saare|सारी saari|पूरा poora|पूरी poori|पूरे poore
बहुत bahut|काफी kaafi|काफ़ी kaafi|थोड़ा thoda|थोड़ा thoda|थोड़े thode|थोड़े thode|थोड़ी thodi|थोड़ी thodi|ज्यादा zyada|ज़्यादा zyada|कम kam
सिर्फ sirf|सिर्फ़ sirf|अच्छा accha|अच्छी acchi|अच्छे acche|बुरा bura|नया naya|नई nayi|नए naye|बड़ा bada|बड़ा bada|बड़ी badi|बड़ी badi|बड़े bade
छोटा chhota|छोटी chhoti|छोटे chhote|सही sahi|गलत galat|ठीक theek|सा sa|सी si|वाला wala|वाले wale|वाली wali|अपना apna|अपने apne|अपनी apni
एक ek|दोनों dono|तीन teen|चार chaar|पांच paanch|पाँच paanch|छह chhe|सात saat|आठ aath|नौ nau|दस das|बार baar|हर har|ज़रूर zaroor|जरूर zaroor
शायद shayad|इतना itna|इतने itne|इतनी itni|उतना utna|तरह tarah|वजह wajah|हिसाब hisaab|कहना kehna|कहते kehte|कहा kaha|रुको ruko|कैंसिल cancel
""".strip().splitlines() for k, v in (pair.rsplit(" ", 1) for pair in line.split("|") if pair.strip())}

CONS = dict(zip("कखगघङचछजझञटठडढणतथदधनपफबभमयरलवशषसहळ",
                "k kh g gh n ch chh j jh n t th d dh n t th d dh n p ph b bh m y r l v sh sh s h l".split()))
NUKTA = {"क": "q", "ख": "kh", "ग": "g", "ज": "z", "ड": "d", "ढ": "dh", "फ": "f", "य": "y"}
PRE = {"क़": "क़", "ख़": "ख़", "ग़": "ग़", "ज़": "ज़", "ड़": "ड़", "ढ़": "ढ़", "फ़": "फ़", "य़": "य़"}
VOWELS = dict(zip("अआइईउऊऋएऐओऔऑऍ", "a aa i ee u oo ri e ai o au o e".split()))
MATRA = dict(zip("ािीुूृेैोौॉॅ", "aa i ee u oo ri e ai o au o e".split()))
DIGITS = {chr(0x966 + i): str(i) for i in range(10)}


def has_deva(text: str | None) -> bool:
    return bool(text) and bool(DEVA.search(text))


def _nfc(run: str) -> str:
    for a, b in PRE.items():
        run = run.replace(a, b)
    return run.replace("\u200c", "").replace("\u200d", "")


COMMON = {_nfc(k): v for k, v in COMMON.items()}


def transliterate(run: str) -> str:
    """Letter-by-letter, dropping the silent 'a' (schwa) the way Hindi is spoken."""
    run = _nfc(run)
    units: list[list] = []   # [consonant or "", vowel, vowel_is_inherent]
    i = 0
    while i < len(run):
        ch = run[i]
        if ch in CONS:
            c = CONS[ch]
            if i + 1 < len(run) and run[i + 1] == "़":
                c = NUKTA.get(ch, c)
                i += 1
            nxt = run[i + 1] if i + 1 < len(run) else ""
            if nxt in MATRA:
                units.append([c, MATRA[nxt], False])
                i += 1
            elif nxt == "्":
                units.append([c, "", False])
                i += 1
            else:
                units.append([c, "a", True])
        elif ch in VOWELS:
            units.append(["", VOWELS[ch], False])
        elif ch in "ंँ" and units:
            units[-1][1] += "n"
            units[-1][2] = False
        elif ch in DIGITS:
            units.append([DIGITS[ch], "", False])
        i += 1
    if len(units) > 1 and units[-1][2]:
        units[-1][1] = ""                      # word-final schwa is silent
    for k in range(len(units) - 2, 0, -1):     # medial: V C(a) C V -> V C C V
        if units[k][2] and units[k - 1][1] and units[k + 1][1]:
            units[k][1] = ""
            units[k][2] = False
    out = "".join(c + v for c, v, _ in units)
    if len(units) > 2:
        out = out.replace("aa", "a")           # "bahaane" -> "bahane"; short "kaam" keeps it
    return re.sub(r"aa$", "a", re.sub(r"ee$", "i", out)) if len(units) > 1 else out


def romanize(text: str, extra: dict[str, str] | None = None) -> str:
    """Convert every Devanagari run in `text`; everything else (punctuation, English) stays."""
    if not has_deva(text):
        return text

    def one(m: re.Match) -> str:
        run = _nfc(m.group(0))
        return (extra or {}).get(run) or COMMON.get(run) or transliterate(run)
    return re.sub(r"[\u0900-\u097F]", "", DEVA_RUN.sub(one, text.replace("।", ".")))


# ---- LLM layer for words that aren't in the dictionary -------------------------------------
SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "integer"}, "roman": {"type": "string"}},
        "required": ["id", "roman"], "additionalProperties": False}}},
    "required": ["items"], "additionalProperties": False,
}
SYSTEM = """Write each Hindi word in Roman letters exactly as young Indian creators type it in chat (Hinglish).
Never translate: "पैसे" -> "paise", not "money". English words written in Hindi script get their normal English spelling: "वीडियो" -> "video", "कंप्यूटर" -> "computer".
Input lines are id<TAB>word. Return one item for EVERY id."""


def _sound(s: str) -> str:
    s = re.sub(r"[^a-z]", "", s.lower())
    for a, b in (("ph", "f"), ("ck", "k"), ("c", "k"), ("q", "k"), ("w", "v"), ("z", "j"), ("x", "ks"),
                 ("ee", "i"), ("oo", "u"), ("y", "i")):
        s = s.replace(a, b)
    return re.sub(r"(.)\1+", r"\1", re.sub(r"(?<=.)[aeh]", "", s))


def _plausible(run: str, roman: str) -> bool:
    """A spelling, not a translation: it must sound like the letters."""
    if not re.fullmatch(r"[A-Za-z0-9' -]{1,40}", roman):
        return False
    return fuzz.ratio(_sound(transliterate(run)), _sound(roman)) >= 50


def romanize_words(words, use_llm: bool = True) -> int:
    """Rewrite Devanagari words in place (original kept in `native`). Returns how many."""
    from editor import llm  # late: models imports this module
    todo = [w for w in words if has_deva(w.text)]
    unknown = sorted({_nfc(r) for w in todo for r in DEVA_RUN.findall(w.text)} - set(COMMON))
    extra: dict[str, str] = {}
    if use_llm and unknown and llm.available():
        for k in range(0, len(unknown), 80):
            part = unknown[k:k + 80]
            try:
                data, _ = llm.complete_json(SYSTEM, "\n".join(f"{i}\t{r}" for i, r in enumerate(part)),
                                            SCHEMA, "romanize")
            except llm.LLMUnavailable as e:
                log.warning("Romanizing with the LLM failed, using letter rules: %s", e)
                break
            for it in data["items"]:
                i, roman = it.get("id"), str(it.get("roman", "")).strip()
                if isinstance(i, int) and 0 <= i < len(part) and _plausible(part[i], roman):
                    extra[part[i]] = roman
    for w in todo:
        w.native, w.text = w.text, romanize(w.text, extra)
    if todo:
        log.info("Romanized %d Hindi words (%d distinct not in dictionary, %d spelled by the LLM)",
                 len(todo), len(unknown), len(extra))
    return len(todo)
