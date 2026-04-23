from fastapi import FastAPI
from pydantic import BaseModel
import psycopg2
from psycopg2.extras import RealDictCursor
import os
import re

app = FastAPI()

DATABASE_URL = os.getenv("DATABASE_URL_T")

# ----------- REQUEST SCHEMA -----------
class LookupRequest(BaseModel):
    petitioner_name: str
    applicant_mark: str


# ----------- DB CONNECTION -----------
def get_connection():
    return psycopg2.connect(DATABASE_URL, sslmode="require")


# ----------- CONSTANTS -----------

LEGAL_SUFFIX_TOKENS = {
    "inc", "incorporated", "corp", "corporation",
    "company", "co", "llc", "l.l.c", "ltd", "limited",
    "plc", "gmbh", "sa", "ag", "bv", "nv", "lp", "llp",
    "pte", "pty", "sarl", "spa", "s.p.a",
    "delaware", "california", "new", "york", "usa", "us",
    "state", "states", "united",
    "liability", "partner", "partners", "general",
    "trust", "trustee", "association", "associates",
    "holdco", "parent", "subsidiary"
}

NON_DISTINCTIVE_TOKENS = {
    "THE", "A", "AN", "AND", "OR", "OF", "FOR", "BY", "IN", "ON", "AT", "TO",
    "WITH", "FROM", "INC", "LLC", "LTD", "CO", "CORP", "COMPANY",
}


# ----------- NORMALIZATION -----------

def normalize_owner_name(owner_name: str) -> str:
    if not owner_name:
        return ""
    base_name = re.split(r"[,(/\[]", owner_name)[0]
    normalized = re.sub(r"[^0-9A-Za-z\s-]", " ", base_name).lower()
    normalized = re.sub(r"\s+", " ", normalized).strip()
    if not normalized:
        return ""
    tokens = normalized.split(" ")
    while tokens and tokens[-1] in LEGAL_SUFFIX_TOKENS:
        tokens.pop()
    return " ".join(tokens) if tokens else normalized


def normalize_owner_name_with_suffix(owner_name: str) -> str:
    if not owner_name:
        return ""
    base_name = re.split(r"[,(/\[]", owner_name)[0]
    normalized = re.sub(r"[^0-9A-Za-z\s-]", " ", base_name).lower()
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized if normalized else ""


# ----------- HELPERS -----------

def parse_family_mark(family_mark_str: str) -> list:
    if not family_mark_str:
        return []
    parts = family_mark_str.split(" || ")
    results = []
    for part in parts:
        part = part.strip()
        match = re.match(r'^(.+?)\s*\{(\d+)\}$', part)
        if match:
            results.append((match.group(1).strip(), int(match.group(2))))
        elif part:
            results.append((part, 0))
    return results


def generate_fallback_slices(np_words):
    n = len(np_words)
    slices = []
    if n >= 5:
        slices = [" ".join(np_words[:2]), " ".join(np_words[:3]),
                  " ".join(np_words[-2:]), " ".join(np_words[-3:])]
    elif n == 4:
        slices = [" ".join(np_words[:2]), " ".join(np_words[:3]),
                  " ".join(np_words[-2:])]
    elif n == 3:
        slices = [" ".join(np_words[:2]), " ".join(np_words[-2:])]
    elif n == 2:
        slices = [" ".join(np_words[:2])]
    seen = set()
    return [s for s in slices if s not in seen and not seen.add(s)]


def build_result(petitioner_norm, family_mark_raw, applicant_mark):
    if not family_mark_raw:
        return {
            "petitioner_norm": petitioner_norm,
            "family_exists": False,
            "dominant_terms": [],
            "family_strength": "weak",
            "mark_count": 0,
            "applicant_mark_overlap": []
        }

    parsed = parse_family_mark(family_mark_raw)
    dominant_terms = [t[0] for t in parsed]
    freq_map = {t[0].upper(): t[1] for t in parsed}

    raw_tokens = set(re.findall(r'\b[A-Z0-9]+\b', applicant_mark.upper()))
    app_tokens = raw_tokens - NON_DISTINCTIVE_TOKENS
    overlap = list(app_tokens & set(t.upper() for t in dominant_terms))

    mark_count = max((freq_map.get(t, 0) for t in overlap), default=0)

    strength = "strong" if mark_count >= 10 else \
               "moderate" if mark_count >= 3 else \
               "weak"

    return {
        "petitioner_norm": petitioner_norm,
        "family_exists": True,
        "dominant_terms": dominant_terms,
        "family_strength": strength,
        "mark_count": mark_count,
        "applicant_mark_overlap": overlap
    }


# ----------- MAIN LOGIC -----------

def lookup_logic(conn, petitioner_name, applicant_mark):
    norm_stripped = normalize_owner_name(petitioner_name)
    norm_full = normalize_owner_name_with_suffix(petitioner_name)

    norms = list(dict.fromkeys([n for n in [norm_stripped, norm_full] if n]))
    if not norms:
        return []

    cur = conn.cursor(cursor_factory=RealDictCursor)

    cur.execute(
        "SELECT petitioner_norm, family_mark FROM familymarkT WHERE petitioner_norm IN %s",
        (tuple(norms),)
    )

    rows = {r['petitioner_norm']: r['family_mark'] for r in cur.fetchall()}

    results = []

    for norm in norms:
        fm = rows.get(norm)
        if fm is not None:
            results.append(build_result(norm, fm, applicant_mark))
        else:
            results.append({
                "petitioner_norm": norm,
                "family_exists": False,
                "dominant_terms": [],
                "family_strength": "weak",
                "mark_count": 0,
                "applicant_mark_overlap": []
            })

    found = [r for r in results if r["family_exists"]]
    if found and len(found) < len(results):
        results = found

    # ----------- FALLBACK ILIKE -----------
    if not found and norm_stripped:
        words = norm_stripped.split()
        if len(words) >= 2:
            for pattern in generate_fallback_slices(words):
                cur.execute(
                    "SELECT petitioner_norm, family_mark FROM familymarkT "
                    "WHERE petitioner_norm ILIKE %s AND family_mark IS NOT NULL AND family_mark != '' "
                    "ORDER BY petitioner_norm ASC LIMIT 1",
                    (f"%{pattern}%",)
                )
                row = cur.fetchone()
                if row and row['family_mark']:
                    results = [build_result(row['petitioner_norm'], row['family_mark'], applicant_mark)]
                    break

    cur.close()
    return results


# ----------- API ENDPOINT -----------

@app.post("/lookup")
def lookup(data: LookupRequest):
    try:
        conn = get_connection()
        results = lookup_logic(conn, data.petitioner_name, data.applicant_mark)
        conn.close()
        return {"results": results}
    except Exception as e:
        return {"error": str(e)}
