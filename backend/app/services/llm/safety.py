"""Safety layer around the LLM: input sanitising, red-flag triage and output
validation. Everything here is deterministic and unit-tested; the LLM is never
trusted to be the last line of defence for a clinical decision.
"""
from __future__ import annotations

import difflib
import re
import unicodedata

LEVELS = ("Low", "Medium", "High")
_RANK = {lvl: i for i, lvl in enumerate(LEVELS)}

MAX_INPUT_CHARS = 4000


# --------------------------------------------------------------------------
# Input sanitising (prompt-injection hygiene + PHI minimisation)
# --------------------------------------------------------------------------
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"(?<!\d)(?:\+?\d[\s-]?){9,14}\d(?!\d)")
_TAGS = re.compile(r"</?\s*(patient_input|clinical_notes|prescriptions|system|assistant|user)\s*>", re.I)


def sanitize_for_llm(text: str, *, limit: int = MAX_INPUT_CHARS) -> str:
    """Make free text safe to embed inside a delimited block of a prompt.

    * drops control characters, normalises unicode,
    * neutralises our own delimiter tags so the text cannot close the block,
    * redacts e-mail addresses / phone numbers (data minimisation: the provider
      is a third party and the model does not need contact details).
    """
    text = unicodedata.normalize("NFKC", text or "")
    text = "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch)[0] != "C")
    text = _TAGS.sub("", text)
    text = _EMAIL.sub("[email removed]", text)
    text = _PHONE.sub("[phone removed]", text)
    return text.strip()[:limit]


# --------------------------------------------------------------------------
# Red-flag triage (negation aware)
# --------------------------------------------------------------------------
_HIGH = [
    (r"chest (pain|tightness|pressure)|pain in (my )?chest|crushing", "chest pain/pressure"),
    (r"(short(ness)? of breath|difficulty breathing|trouble breathing|can'?t breathe|cannot breathe|breathless(ness)?|gasping)", "breathing difficulty"),
    (r"(faint(ed|ing)?|unconscious|passed out|blackout|unresponsive)", "loss of consciousness"),
    (r"(slurred speech|face droop\w*|facial droop\w*|sudden (weakness|numbness)|one[- ]sided weakness|paralys\w+|stroke)", "possible stroke signs"),
    (r"(seizure|convulsion|\bfits\b)", "seizure"),
    (r"(bleeding|blood)\s+(heavily|badly|profusely|a lot)|(bleeding|blood)[^.]{0,40}(won'?t|wont|will not|cannot|can'?t|not)\s+(stop|stopping)|"
     r"(severe|heavy|uncontrol\w+|profuse) (bleeding|blood loss)|vomiting blood|coughing (up )?blood|blood in (stool|vomit)|black tarry stool", "significant bleeding"),
    (r"(suicid\w+|kill myself|end my life|self[- ]harm|want to die)", "self-harm risk"),
    (r"(overdos\w+|poison(ed|ing)?|(swallowed|ingested|drank|took) [^.]{0,30}(pills|tablets|bleach|poison|medicine|cleaner|kerosene))", "overdose/poisoning"),
    (r"(anaphyla\w+|throat (swelling|closing)|(blue|bluish) (lips|skin|face)|lips? (are |is |turning |going |turned )?(blue|bluish)|swelling of (the )?(face|tongue|lips))", "severe allergic reaction/cyanosis"),
    (r"sudden (severe|worst)[^.]{0,20}headache|worst headache", "thunderclap headache"),
    (r"(severe|unbearable|excruciating) (abdominal|stomach|belly) pain", "severe abdominal pain"),
    (r"pregnan\w+[^.]{0,40}(bleeding|severe pain)|(bleeding|severe pain)[^.]{0,40}pregnan\w+", "pregnancy complication"),
]
_MEDIUM = [
    (r"\bfever\b|high temperature|temperature of 10[0-9]", "fever"),
    (r"persistent|for (more than )?(a )?(week|weeks|days)|worsening|getting worse", "persistent/worsening"),
    (r"vomit\w*|diarrh\w+|dehydrat\w+", "GI symptoms / dehydration"),
    (r"swelling|swollen|rash|infection|pus\b", "swelling/rash/infection"),
    (r"dizz\w+|migraine|abdominal pain|stomach pain|\bpain\b", "pain/dizziness"),
    (r"\bcough\w*|sore throat|sprain|injur\w+|fracture", "cough/injury"),
    (r"blood", "blood noted"),
]

# Hinglish (Hindi in Latin letters, loosely spelled) and Devanagari. Spellings vary
# wildly, so the patterns are deliberately permissive.
_HIGH += [
    (r"(seene|sine|chhati|chaati|chati)\s*(mein|me|m)?\s*(tez |bahut |zyada )?(dard|jakdan|bhaari|bhari)|सीने\s*(में)?\s*(तेज़? )?(दर्द|जकड़न)", "chest pain/pressure"),
    (r"(saans|sans|sanss)\s*(lene\s*(mein|me)\s*)?(bahut\s*|zyada\s*|tez\s*)?(takleef|taklif|dikkat|nahi\s*aa|phool|ruk)|dum\s*ghut|सांस\s*(लेने)?\s*(में)?\s*(तकलीफ|दिक्कत|फूल)", "breathing difficulty"),
    (r"(be|bay)?hosh|dora\s*pad|chakkar\s*(khaa|kha)\s*(ke|kar)\s*gir|बेहोश", "loss of consciousness"),
    (r"(zyada|bahut|tez)\s*khoon|khoon\s*(nahi\s*ruk|beh|aa\s*raha)|khoon\s*ki\s*ulti|खून\s*(बह|नहीं\s*रुक)|खून\s*की\s*उल्टी", "significant bleeding"),
    (r"(mirgi|daura\s*pad|jhatke)|मिर्गी|दौरा\s*पड़", "seizure"),
    (r"(lakwa|laqwa|ek\s*taraf\s*(ki\s*)?kamzori|zubaan\s*(lad|atak))|लकवा|जुबान\s*(लड़|अटक)", "possible stroke signs"),
    (r"(zeher|jehar|zahar)\s*(kha|pi|le)|ज़?हर\s*(खा|पी)|bahut\s*saari\s*(goliyan|goli|dawai)", "overdose/poisoning"),
    (r"(khudkushi|khud\s*kushi|jaan\s*de\s*du|marna\s*chahta|marna\s*chahti|mar\s*jaana\s*chahta)|आत्महत्या|मरना\s*चाह", "self-harm risk"),
]
_MEDIUM += [
    (r"bukhar|bukhaar|तेज़?\s*बुखार|बुखार", "fever"),
    (r"ulti|ultee|उल्टी|dast|loose\s*motion|दस्त", "GI symptoms / dehydration"),
    (r"khansi|khaansi|खांसी|zukam|gale\s*(mein|me)\s*dard", "cough/injury"),
    (r"dard|दर्द|chakkar|चक्कर|sir\s*dard|pet\s*dard", "pain/dizziness"),
    (r"sujan|सूजन|daane|khujli|खुजली", "swelling/rash/infection"),
]

# A negation cue must appear shortly BEFORE the match, inside the same clause.
_NEG_CUE = re.compile(
    r"\b(no|not|without|denies|denied|never|none|nor|negative for|free of|isn'?t|aren'?t|"
    r"don'?t have|doesn'?t have|didn'?t have|haven'?t had|hasn'?t had|bina|koi)\b|बिना"
)
# Hindi/Hinglish put the negation AFTER the symptom: "seene mein dard nahi hai".
_NEG_AFTER = re.compile(r"^\W*(\w+\W+){0,3}?(nahi|nahin|nhi|nai|नहीं|नही)\b|^\W*(\w+\W+){0,3}?(नहीं|नही)")
_CLAUSE_BREAK = re.compile(
    r"[.;!?\n]|\bbut\b|\bhowever\b|\balthough\b|\blekin\b|\bmagar\b|\bparantu\b|लेकिन|मगर"
)
_NEG_WINDOW = 40  # characters


_NEG_WORDS = 4  # a cue only reaches the next few words ("no appetite ... severe chest pain" is NOT negated)


def _is_negated(text: str, start: int, end: int | None = None) -> bool:
    clause = _CLAUSE_BREAK.split(text[:start])[-1]
    tail = " ".join(clause.split()[-_NEG_WORDS:])
    if _NEG_CUE.search(tail):
        return True
    if end is not None:
        after = _CLAUSE_BREAK.split(text[end: end + 30])[0]
        if _NEG_AFTER.search(after):
            return True
    return False


# --------------------------------------------------------------------------
# Typo tolerance: snap near-miss tokens ("chets pian", "breathng", "bleding")
# onto the words the rules know. Over-triage (a false positive) is the safe
# direction, so the cut-off is permissive; the first letter must match.
# --------------------------------------------------------------------------
_VOCAB = sorted({
    "chest", "pain", "pressure", "tightness", "breath", "breathing", "breathless", "breathlessness",
    "shortness", "difficulty", "trouble", "fainted", "fainting", "unconscious", "unresponsive",
    "seizure", "convulsion", "stroke", "paralysis", "slurred", "speech", "numbness", "weakness",
    "bleeding", "blood", "severe", "heavy", "vomiting", "suicidal", "suicide", "overdose", "poison",
    "poisoned", "poisoning", "allergic", "anaphylaxis", "swelling", "swollen", "throat", "tongue",
    "headache", "abdominal", "stomach", "pregnant", "pregnancy", "fever", "diarrhea", "diarrhoea",
    "dehydration", "dizziness", "dizzy", "infection", "cough", "coughing", "migraine", "rash",
    "persistent", "worsening", "excruciating", "unbearable", "crushing", "droop", "drooping",
    "cannot", "breathe", "black", "stool", "worst", "sudden", "faint", "passed", "blackout",
})
_VOCAB_SET = frozenset(_VOCAB)
_COMMON = frozenset({  # real words that must never be "corrected" into a medical term
    "breast", "bread", "chess", "chose", "check", "heavy", "heart", "health", "chesty", "peace",
    "paint", "plain", "pains", "stool", "stoop", "tough", "through", "thought", "throw", "price",
})


def normalise_for_rules(text: str) -> str:
    """Lower-case, fold unicode, squash letter-stuttering ("paiiiin"), and fix typos."""
    t = unicodedata.normalize("NFKC", text or "").lower().replace("\u2019", "'")
    t = re.sub(r"([a-z])\1{2,}", r"\1\1", t)  # 3+ repeats -> 2
    out: list[str] = []
    last = 0
    for m in re.finditer(r"[a-z]{5,}", t):
        w = m.group(0)
        out.append(t[last:m.start()])
        if w in _VOCAB_SET or w in _COMMON:
            out.append(w)
        else:
            cands = [v for v in difflib.get_close_matches(w, _VOCAB, n=1, cutoff=0.80) if v[0] == w[0]]
            out.append(cands[0] if cands else w)
        last = m.end()
    out.append(t[last:])
    # short key words ("pian" -> "pain") need a stricter, anagram-style check
    t = "".join(out)
    t = re.sub(r"\bpian\b|\bpian\b|\bpaen\b|\bpane\b", "pain", t)
    t = re.sub(r"\bchets\b|\bchset\b|\bchesst\b", "chest", t)
    return t


def _scan(text: str, rules) -> list[str]:
    hits: list[str] = []
    for pattern, label in rules:
        for m in re.finditer(pattern, text):
            if not _is_negated(text, m.start(), m.end()):
                if label not in hits:
                    hits.append(label)
                break
    return hits


def assess_urgency(symptoms: str) -> tuple[str, list[str]]:
    """Deterministic triage. Returns (level, red_flag_labels).

    ``red_flag_labels`` lists the HIGH triggers; they are shown to the doctor and
    used to escalate an LLM answer that under-triaged.
    """
    text = normalise_for_rules(symptoms)
    high = _scan(text, _HIGH)
    if high:
        return "High", high
    if _scan(text, _MEDIUM):
        return "Medium", []
    return "Low", []


def reconcile_urgency(llm_level: str | None, rule_level: str) -> tuple[str, bool]:
    """Take the more severe of the LLM's and the rules' urgency.

    Returns ``(level, escalated)``; ``escalated`` means the rules overrode a
    *lower* LLM answer. An unknown/garbled LLM level is treated as Low.
    """
    llm_rank = _RANK.get((llm_level or "").strip().capitalize(), 0)
    rule_rank = _RANK[rule_level]
    return LEVELS[max(llm_rank, rule_rank)], rule_rank > llm_rank


# --------------------------------------------------------------------------
# Post-visit output validation
# --------------------------------------------------------------------------
_DOSE = re.compile(r"(\d+(?:\.\d+)?)\s*(mg|mcg|µg|ug|g|ml|iu|units?)\b", re.I)
_DIAG = re.compile(r"\byou (have been diagnosed with|definitely have|have (cancer|diabetes|hiv|a tumou?r))\b", re.I)


def _norm_dose(value: str, unit: str) -> str:
    unit = unit.lower().replace("µg", "mcg").replace("ug", "mcg")
    if unit.startswith("unit"):
        unit = "unit"
    num = value.rstrip("0").rstrip(".") if "." in value else value
    return f"{num}{unit}"


def find_unsupported_doses(text: str, *sources: str) -> list[str]:
    """Doses (e.g. ``500 mg``) in ``text`` that appear in none of ``sources``
    (doctor notes + structured prescriptions). Catches an invented/altered dose."""
    allowed = {_norm_dose(v, u) for src in sources for v, u in _DOSE.findall(src or "")}
    bad: list[str] = []
    for v, u in _DOSE.findall(text or ""):
        n = _norm_dose(v, u)
        if n not in allowed and n not in bad:
            bad.append(n)
    return bad


_STOP = {"plenty", "rest", "this", "your", "the", "them", "care", "some", "extra", "it", "any", "water", "food"}


def validate_postvisit_text(
    text: str, *, notes: str, prescription_text: str, drug_names: list[str]
) -> list[str]:
    """Return a list of problems; empty means the draft is acceptable."""
    issues: list[str] = []
    if not text or len(text.strip()) < 20:
        return ["summary is empty or too short"]
    bad = find_unsupported_doses(text, notes, prescription_text)
    if bad:
        issues.append("mentions doses not in the doctor's notes/prescription: " + ", ".join(bad))
    if _DIAG.search(text):
        issues.append("states a diagnosis the doctor did not record")
    allowed = {w.lower() for n in drug_names for w in re.findall(r"[A-Za-z]{4,}", n)}
    allowed |= {w.lower() for w in re.findall(r"[A-Za-z]{4,}", notes or "")}
    for m in re.finditer(r"\b(?:take|start|taking|use|apply)\s+([A-Z][a-z]{3,})\b", text):
        w = m.group(1).lower()
        if w not in allowed and w not in _STOP:
            issues.append(f"mentions medicine '{m.group(1)}' that was not prescribed")
            break
    return issues
