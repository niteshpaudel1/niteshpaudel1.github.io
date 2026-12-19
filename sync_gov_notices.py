from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import html
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from urllib.parse import urljoin
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup
from pypdf import PdfReader
import requests
import urllib3

urllib3.disable_warnings()
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"}
BASE_DIR = Path(__file__).resolve().parent
HAS_OCR = bool(shutil.which("tesseract") and shutil.which("pdftoppm"))

# Load 7 provinces, 77 districts, 753 municipalities
MUNICIPALITIES = []
DISTRICTS = {}
PROVINCES = {}
data_file = BASE_DIR / "nepal-gov-data.json"
if data_file.exists():
    try:
        gov_data = json.loads(data_file.read_text(encoding="utf-8"))
        PROVINCES = {p["id"]: p for p in gov_data.get("provinces", [])}
        DISTRICTS = {d["id"]: d for d in gov_data.get("districts", [])}
        MUNICIPALITIES = gov_data.get("municipalities", [])
    except Exception:
        pass

MUN_TERMS = []
for m in MUNICIPALITIES:
    ne = (m.get("name_ne") or "").strip()
    en = (m.get("name_en") or "").strip()
    short_ne = re.sub(r"\s*(महानगरपालिका|उपमहानगरपालिका|नगरपालिका|गाउँपालिका)$", "", ne).strip()
    d = DISTRICTS.get(m.get("did"), {})
    p = PROVINCES.get(d.get("pid"), {})
    terms = []
    if len(ne) >= 5:
        terms.append(ne)
    if len(short_ne) >= 3:
        terms.append(short_ne)
    if len(en) >= 5:
        terms.append(en.lower())
    if terms:
        MUN_TERMS.append((terms, ne or en, en or ne, p.get("name_ne", ""), p.get("name_en", "")))
MUN_TERMS.sort(key=lambda x: len(x[1]), reverse=True)

PARTY_RULES = [
    ("नेपाली कांग्रेस", "Nepali Congress", re.compile(r"नेपाली कांग्रेस|कांग्रेस|nepali congress", re.I)),
    ("नेकपा (एमाले)", "CPN (UML)", re.compile(r"एमाले|नेकपा \(एमाले\)|cpn-?uml|\buml\b", re.I)),
    ("नेकपा (माओवादी केन्द्र)", "CPN (Maoist Centre)", re.compile(r"माओवादी केन्द्र|माओवादी|maoist", re.I)),
    ("राष्ट्रिय स्वतन्त्र पार्टी (रास्वपा)", "Rastriya Swatantra Party (RSP)", re.compile(r"राष्ट्रिय स्वतन्त्र पार्टी|रास्वपा|\brsp\b|rastriya swatantra", re.I)),
    ("राष्ट्रिय प्रजातन्त्र पार्टी (राप्रपा)", "Rastriya Prajatantra Party (RPP)", re.compile(r"राष्ट्रिय प्रजातन्त्र पार्टी|राप्रपा|\brpp\b|prajatantra party", re.I)),
    ("जनता समाजवादी पार्टी (जसपा)", "Janata Samajwadi Party (JSP)", re.compile(r"जनता समाजवादी|जसपा|\bjsp\b|samajwadi party", re.I)),
    ("नेकपा (एकीकृत समाजवादी)", "CPN (Unified Socialist)", re.compile(r"एकीकृत समाजवादी|unified socialist", re.I)),
    ("जनमत पार्टी", "Janamat Party", re.compile(r"जनमत पार्टी|janamat party", re.I)),
    ("लोकतान्त्रिक समाजवादी पार्टी (लोसपा)", "Loktantrik Samajwadi Party (LSP)", re.compile(r"लोकतान्त्रिक समाजवादी|लोसपा|\blsp\b|loktantrik samajwadi", re.I)),
    ("नागरिक उन्मुक्ति पार्टी", "Nagarik Unmukti Party (NUP)", re.compile(r"नागरिक उन्मुक्ति|\bnup\b|unmukti party", re.I)),
    ("नेपाल मजदुर किसान पार्टी (नेमकिपा)", "Nepal Workers Peasants Party (NWPP)", re.compile(r"नेपाल मजदुर किसान|नेमकिपा|\bnwpp\b", re.I)),
    ("राष्ट्रिय जनमोर्चा", "Rastriya Janamorcha", re.compile(r"राष्ट्रिय जनमोर्चा|जनमोर्चा|janamorcha", re.I)),
    ("आम जनता पार्टी", "Aam Janata Party", re.compile(r"आम जनता पार्टी|aam janata", re.I)),
]

ACTIVITY_RULES = [
    ("work", "विकास / काम", "Development / Works", re.compile(r"निर्माण|सडक|पुल|आयोजना|योजना|उद्घाटन|शिलान्यास|खानेपानी|सिँचाइ|विद्युत्|स्वास्थ्य|विद्यालय|सरसफाइ|अभियान|मर्मत|कालोपत्रे|फोहोर|construction|road|bridge|project|inaugurat|clean|health|water", re.I)),
    ("notice", "सूचना / बोलपत्र / विज्ञापन", "Notice / Tender / Job", re.compile(r"सूचना|बोलपत्र|टेन्डर|दरभाउपत्र|विज्ञापन|पदपूर्ति|परीक्षा|नतिजा|बिदा|अवसर|छनोट|आवेदन|notice|tender|vacancy|exam|result|bid|procure", re.I)),
    ("budget", "बजेट / निर्णय / नीति", "Budget / Decision", re.compile(r"बजेट|नीति|कार्यक्रम|निर्णय|बैठक|कार्यपालिका|नगर सभा|गाउँ सभा|सभा|कर|राजस्व|अनुदान|विनियोजन|पारित|प्रस्ताव|विधेयक|budget|policy|decision|assembly|cabinet|tax|grant", re.I)),
    ("ward", "वडा गतिविधि / सेवा", "Ward Activity / Service", re.compile(r"वडा|वडाध्यक्ष|सिफारिस|नागरिकता|भत्ता|राहत|दर्ता|परिचयपत्र|शिविर|वितरण|सहयोग|ward|allowance|relief|camp|service", re.I)),
    ("security", "सुरक्षा / प्रहरी / सेना / नियम", "Security / Police / Army", re.compile(r"नेपाल प्रहरी|नेपाली सेना|सशस्त्र प्रहरी|ट्राफिक प्रहरी|साइबर ब्युरो|गृह मन्त्रालय|अख्तियार|सीडीओ|प्रहरी|सेना|आर्मी|पक्राउ|लागुऔषध|लागूऔषध|हेरोइन|तस्करी|चोरी|ठगी|हत्या|अपराध|बरामद|आगलागी|विपद्|साइबर|कारबाही|अनुगमन|बजार|सेबोन|धितोपत्र|सुरक्षा|न्यायिक|उजुरी|निषेधाज्ञा|अदालत|मुद्दा|भ्रष्टाचार|police|army|apf|ciaa|moha|arrest|cyber|monitor|inspection|sebon|security|heroin|drug|fraud|crime|smuggl|fire|disaster|court", re.I)),
    ("ecn", "निर्वाचन आयोग गतिविधि", "Election Commission", re.compile(r"निर्वाचन आयोग|मतदाता|उम्मेदवार|आचारसंहिता|उपनिर्वाचन|समानुपातिक|election commission|voter|ballot", re.I)),
    ("party", "राजनीतिक दल गतिविधि", "Political Party Update", re.compile(r"पार्टी|कांग्रेस|एमाले|माओवादी|रास्वपा|राप्रपा|जसपा|जनमत|लोसपा|समाजवादी|उन्मुक्ति|नेमकिपा|जनमोर्चा|अधिवेशन|महाधिवेशन|केन्द्रीय समिति|संसदीय दल", re.I)),
    ("aarthik", "आर्थिक / बजार / अर्थतन्त्र", "Aarthik / Economy / Market", re.compile(r"अर्थ|आर्थिक|नेप्से|सेयर|शेयर|आईपीओ|आइपिओ|राष्ट्र बैंक|बैंक|ब्याज|रेमिट्यान्स|राजस्व|कर|व्यापार|जलविद्युत|सुनचाँदी|nepse|ipo|bank|nrb|economy|remittance|trade", re.I)),
]

IRRELEVANT_EXCLUDE_RE = re.compile(
    r"घाना|बेलायत|लन्डन|रूस|युक्रेन|इजरायल|गाजा|पाकिस्तान|अफगानिस्तान|बङ्गलादेश|अमेरिकी राष्ट्रपति|ट्रम्प|पुटिन|आदिपुरुष|Adipurush|Ghana|House of Lords|"
    r"हुस्सुकुहीरो|चिसो बढायो|राशिफल|पञ्चाङ्ग|ज्योतिष|फिल्म|चलचित्र|अभिनेत्री|अभिनेता|बलिउड|हलिउड|गीत|म्युजिक|ट्रेलर|"
    r"टिप्परको ठक्कर|स्कुटर चालक|क्रिकेट|फुटबल|आइपिएल|\bipl\b|प्रिमियर लिग|बार्सिलोना|रियल मड्रिड|आइसिसी|विश्वकप|क्वालिफायर|प्लेअफ|नेपाल प्रिमियर लिग|एन्फा|साफ|horoscope|cricket|football|celebrity|world cup|qualifier",
    re.I,
)
BLOCKED_FOREIGN_SOURCES_RE = re.compile(
    r"youtube|newslaundry|ani news|times of india|hindustan times|ndtv|bbc hindi|al jazeera|dw news|reuters|firstpost|india today|the hindu|zeenews|aaj tak|nyc\.gov|new york|london|chicago|toronto|los angeles",
    re.I,
)
GENERIC_STUB_TITLE_RE = re.compile(
    r"^(?:प्रेस\s*(?:विज्ञप्ति|बिज्ञप्ति|विज्ञप्ती|बिज्ञप्ती)|अत्यावश्यक\s*सूचना|अन्य\s*सूचना(?:\s*\(करियर\))?|सूचना|परीक्षाको\s*कार्यक्रम|हराएको\s*परिचय\s*पत्र|सरुवा\s*र\s*पदस्थापन|press\s*release|notice|important\s*notice|urgent\s*notice)$",
    re.I,
)
STALE_BS_YEAR_RE = re.compile(r"(?:^|[\s(\[–\-/:,])(२०७[0-9]|२०८[0-2]|207[0-9]|208[0-2])(?:[\s\-–/.,:\])]|$)")
BS_DATE_EXTRACT_RE = re.compile(r"(२०८[०-९]|208[0-9])[\s\-/\.]([०-९0-9]{1,2})[\s\-/\.]([०-९0-9]{1,2})")
URL_DATE_RE = re.compile(r"/(202[0-9])[-/](0[1-9]|1[0-2])[-/](0[1-9]|[12][0-9]|3[01])(?:[-/]([0-2]?[0-9])[-:]([0-5][0-9])(?:[-:]([0-5][0-9]))?)?")
URL_COMPACT_DATE_RE = re.compile(r"-(202[0-9])-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])(?:-([0-2]?[0-9])-([0-5][0-9])-([0-5][0-9]))?")
CURRENT_BS_YEAR = 2083
NEPALI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")


def clean_text(val):
    txt = html.unescape(val or "")
    txt = re.sub(r"<[^>]+>", " ", txt)
    return re.sub(r"\s+", " ", txt).strip()


def trim_sentence(txt, limit):
    txt = clean_text(txt)
    if len(txt) <= limit:
        return txt
    cut = txt[:limit].rsplit(" ", 1)[0].strip()
    return (cut or txt[:limit]).rstrip(",;:") + "..."


def extract_ward_no(text):
    patterns = [
        r"वडा\s*(?:नं\.?|नम्बर)?\s*([०-९0-9]{1,2})",
        r"([०-९0-9]{1,2})\s*(?:नं\.?|नम्बर)\s*वडा",
        r"Ward\s*(?:No\.?|#)?\s*([0-9]{1,2})",
        r"(?:महानगरपालिका|उपमहानगरपालिका|नगरपालिका|गाउँपालिका)[\s\-–]+([०-९0-9]{1,2})",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.I)
        if m:
            num = m.group(1).translate(NEPALI_DIGITS)
            if num.isdigit() and 1 <= int(num) <= 35:
                return f"वडा नं. {num}", f"Ward No. {num}"
    if re.search(r"सम्पूर्ण\s+वडा|सबै\s+वडा|वडा\s+कार्यालय", text):
        return "सम्पूर्ण वडा / वडा कार्यालय", "All Wards / Ward Office"
    return "", ""


PREETI_HINT_RE = re.compile(r"\b(?:g\]kfn|;/sf/|sfof\{no|ldlt|k\|x/L|k\|slzt|;\"rgf|cfXjfg)\b")
PREETI_MULTI = [
    ("k|", "प्र"), ("q+", "त्र"), ("q", "त्र"), ("1", "ज्ञ"), ("If", "क्ष"),
    ("G`", "ङ्ग"), ("t|", "त्र"), ("b|", "द्र"), ("w|", "ध्र"), ("z|", "श्र"),
    ("d|", "म्र"), ("s|", "क्र"), ("r|", "च्र"), ("h|", "ज्र"), ("g|", "न्र"),
    ("T|", "त्र"), ("B|", "ध्र"), ("cf]", "ओ"), ("cf}", "औ"), ("cf", "आ"),
    ("O{", "ई"), ("O", "इ"), ("p]", "ऊ"), ("pm", "ऊ"), ("p", "उ"),
    ("P]", "ऐ"), ("P", "ए"), ("c+", "अं"), ("c", "अ"), ("km", "फ"),
    ("]", "े"), ("}", "ै"), ("f]", "ो"), ("f}", "ौ"), ("f", "ा"),
    ("'", "ु"), ('"', "ू"), ("\\", "्"), ("+", "ं"), ("M", "ः"),
    ("F", "ँ"), ("÷", "/"), ("–", "-"), ("—", "-"),
]
PREETI_SINGLE = {
    "s": "क", "v": "ख", "u": "ग", "3": "घ", "ª": "ङ",
    "r": "च", "5": "छ", "h": "ज", "´": "झ", "`": "ञ",
    "6": "ट", "7": "ठ", "8": "ड", "9": "ढ", "0": "ण",
    "t": "त", "y": "थ", "b": "द", "w": "ध", "g": "न",
    "k": "प", "a": "ब", "e": "भ", "d": "म",
    "o": "य", "/": "र", "n": "ल", "j": "व", "z": "श",
    "i": "ष्", ";": "स", "x": "ह",
    "S": "क्", "V": "ख्", "U": "ग्", "R": "च्", "H": "ज्",
    "T": "त्", "Y": "थ्", "W": "ध्", "G": "न्", "K": "प्",
    "A": "ब्", "E": "भ्", "D": "म्", "O": "इ", "N": "ल्",
    "J": "व्", "Z": "श्", ":": "स्", "X": "ह्", "‚": "स्",
    "L": "ी", "C": "ृ", "[": "ृ", "Í": "ङ्ग", "~": "ञ्", "ƒ": "र",
    ")": "०", "!": "१", "@": "२", "#": "३", "$": "४",
    "%": "५", "^": "६", "&": "७", "*": "८", "(": "९",
    ".": "।",
}


def maybe_fix_preeti_text(txt):
    if not txt or not PREETI_HINT_RE.search(txt):
        return txt
    tokens = []
    i = 0
    n = len(txt)
    while i < n:
        if txt[i:i + 4] in ("http", "www.") or re.match(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+", txt[i:]):
            m = re.match(r"\S+", txt[i:])
            tokens.append(("RAW", m.group(0)))
            i += len(m.group(0))
            continue
        matched = False
        for k, v in PREETI_MULTI:
            if txt.startswith(k, i):
                tokens.append(("UNI", v))
                i += len(k)
                matched = True
                break
        if matched:
            continue
        ch = txt[i]
        if ch == "l":
            tokens.append(("IMATRA", "ि"))
        elif ch == "{":
            tokens.append(("REPH", "र्"))
        elif ch in PREETI_SINGLE:
            tokens.append(("UNI", PREETI_SINGLE[ch]))
        else:
            tokens.append(("RAW", ch))
        i += 1

    res = []
    idx = 0
    while idx < len(tokens):
        kind, val = tokens[idx]
        if kind == "IMATRA" and idx + 1 < len(tokens):
            cluster = []
            j = idx + 1
            while j < len(tokens) and tokens[j][0] == "UNI" and tokens[j][1].endswith("्"):
                cluster.append(tokens[j][1])
                j += 1
            if j < len(tokens) and tokens[j][0] == "UNI":
                cluster.append(tokens[j][1])
                j += 1
            res.append("".join(cluster) + "ि")
            idx = j
            continue
        if kind == "REPH" and res:
            tail = []
            while res and res[-1] in ("ा", "ि", "ी", "ु", "ू", "े", "ै", "ो", "ौ", "ं", "ः", "ँ"):
                tail.append(res.pop())
            if res:
                tail.append(res.pop())
            res.append("र्" + "".join(reversed(tail)))
            idx += 1
            continue
        res.append(val)
        idx += 1
    return clean_text("".join(res))


def is_readable_extracted_text(txt):
    if not txt or len(txt) < 25:
        return False
    deva = len(re.findall(r"[\u0900-\u097F]", txt))
    ascii_words = len(re.findall(r"[A-Za-z]{3,}", txt))
    weird = len(re.findall(r"[~^\\|`¥©®§¤]", txt))
    if deva >= 15 and weird < deva * 0.25:
        return True
    if ascii_words >= 12 and weird < len(txt) * 0.05 and "camscanner" not in txt.lower():
        return True
    return False


def extract_pdf_text_bytes(raw_bytes):
    try:
        rd = PdfReader(io.BytesIO(raw_bytes))
        pages_txt = []
        for p in rd.pages[:4]:
            t = (p.extract_text() or "").strip()
            if t:
                pages_txt.append(t)
        joined = maybe_fix_preeti_text(clean_text(" ".join(pages_txt)))
        if is_readable_extracted_text(joined):
            return trim_sentence(joined, 1800)
    except Exception:
        pass

    # Optional OCR fallback (active automatically on GitHub Actions Linux if tesseract-ocr-nep is installed)
    if HAS_OCR:
        try:
            with tempfile.TemporaryDirectory() as td:
                pdf_file = Path(td) / "doc.pdf"
                pdf_file.write_bytes(raw_bytes)
                subprocess.run(
                    ["pdftoppm", "-png", "-r", "160", "-f", "1", "-l", "2", str(pdf_file), str(Path(td) / "page")],
                    check=False,
                    timeout=20,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                ocr_parts = []
                for img in sorted(Path(td).glob("page*.png")):
                    res = subprocess.run(
                        ["tesseract", str(img), "stdout", "-l", "nep+eng", "--psm", "6"],
                        capture_output=True,
                        text=True,
                        timeout=20,
                    )
                    if res.stdout:
                        ocr_parts.append(res.stdout)
                joined = clean_text(" ".join(ocr_parts))
                if is_readable_extracted_text(joined):
                    return trim_sentence(joined, 1800)
        except Exception:
            pass
    return ""


def fetch_full_page_details(item):
    url = item.get("url") or ""
    if not url or "news.google.com/rss/articles" in url:
        return item

    full_txt = ""
    pdf_url = item.get("pdf_url") or (url if url.lower().endswith(".pdf") else "")
    try:
        r = requests.get(url, timeout=7, verify=False, headers=UA)
        if not r.ok:
            return item
        ctype = (r.headers.get("Content-Type") or "").lower()
        if "pdf" in ctype or url.lower().endswith(".pdf"):
            if len(r.content) <= 3_500_000:
                pdf_url = url
                full_txt = extract_pdf_text_bytes(r.content)
        elif "html" in ctype or "<html" in r.text[:400].lower():
            if not r.encoding or r.encoding.lower() == "iso-8859-1":
                r.encoding = r.apparent_encoding or "utf-8"
            sp = BeautifulSoup(r.text, "html.parser")
            # Discover attached notice PDF inside .gov.np page if any
            if not pdf_url:
                for a in sp.select("a[href]"):
                    href = (a.get("href") or "").strip()
                    if ".pdf" in href.lower():
                        pdf_url = urljoin(url, href)
                        break

            # Extract real publication date from HTML meta tags or <time> if item date is missing
            if not item.get("date"):
                found_dt = ""
                for meta_sel, attr in [
                    ('meta[property="article:published_time"]', "content"),
                    ('meta[name="publish-date"]', "content"),
                    ('meta[name="pubdate"]', "content"),
                    ('meta[name="DC.date.issued"]', "content"),
                    ("time[datetime]", "datetime"),
                ]:
                    el = sp.select_one(meta_sel)
                    if el and el.get(attr):
                        cand = clean_text(el.get(attr))
                        if parse_sort_ts(cand) > 0:
                            found_dt = cand
                            break
                if not found_dt:
                    # Try JSON-LD datePublished
                    for sc in sp.select('script[type="application/ld+json"]'):
                        m_dp = re.search(r'"datePublished"\s*:\s*"([^"]+)"', sc.string or "")
                        if m_dp and parse_sort_ts(m_dp.group(1)) > 0:
                            found_dt = m_dp.group(1)
                            break
                if found_dt:
                    item["date"] = format_date(found_dt)
                    item["ts"] = parse_sort_ts(found_dt)
                else:
                    # Try BS date in title/full_detail
                    bs_m = BS_DATE_EXTRACT_RE.search(f"{item.get('title', '')} {full_txt[:220]}")
                    if bs_m:
                        by, bm, bd = (g.translate(NEPALI_DIGITS) for g in bs_m.groups())
                        item["date"] = f"{by}-{int(bm):02d}-{int(bd):02d} BS"
                        item["bs_year"] = int(by)

            # Remove noisy nav/sidebar/footer blocks before extracting article/notice paragraphs
            for bad in sp.select("nav, header, footer, script, style, aside, .menu, .sidebar, .related-posts, .comments"):
                bad.decompose()

            selectors = [
                "article p", ".ok18-single-post-content-wrap p", ".entry-content p",
                ".post-content p", ".news-content p", ".detail-content p", ".content-detail p",
                ".field-item p", ".description p", ".notice-detail", "main p",
            ]
            paras = []
            seen_p = set()
            for sel in selectors:
                found = sp.select(sel)
                if found:
                    for el in found:
                        t = clean_text(el.get_text(" ", strip=True))
                        if len(t) >= 28 and t not in seen_p and not re.search(r"^(Copyright|All Rights|THE OFFICIAL PORTAL|Follow Us|Read Also|थप समाचार)", t, re.I):
                            seen_p.add(t)
                            paras.append(t)
                            if len(" ".join(paras)) >= 1700:
                                break
                if len(" ".join(paras)) >= 450:
                    break
            full_txt = clean_text(" ".join(paras))

            # If HTML body on a .gov.np page was just a wrapper around an attached PDF, extract the PDF too!
            if pdf_url and len(full_txt) < 160 and ".gov.np" in pdf_url:
                try:
                    pr = requests.get(pdf_url, timeout=7, verify=False, headers=UA)
                    if pr.ok and len(pr.content) <= 3_500_000:
                        pdf_txt = extract_pdf_text_bytes(pr.content)
                        if pdf_txt:
                            full_txt = clean_text(f"{full_txt} {pdf_txt}").strip()
                except Exception:
                    pass
    except Exception:
        pass

    if pdf_url:
        item["pdf_url"] = pdf_url
    if full_txt and len(full_txt) > len(item.get("detail") or ""):
        item["full_detail"] = trim_sentence(full_txt, 1800)
        item["detail"] = trim_sentence(full_txt, 460)
    elif item.get("detail"):
        item["full_detail"] = item["detail"]
    return item


def match_party(text):
    for p_ne, p_en, rx in PARTY_RULES:
        if rx.search(text):
            return (p_ne, p_en)
    return ("", "")


def classify_activity(text, cat_hint="gov"):
    if cat_hint == "ecn":
        return ("ecn", "निर्वाचन आयोग गतिविधि", "Election Commission")
    if cat_hint == "party":
        return ("party", "राजनीतिक दल गतिविधि", "Political Party Update")
    for code, ne_lbl, en_lbl, rx in ACTIVITY_RULES:
        if rx.search(text):
            return (code, ne_lbl, en_lbl)
    if cat_hint == "local":
        return ("ward", "स्थानीय तह गतिविधि", "Local Gov Activity")
    if cat_hint == "province":
        return ("budget", "प्रदेश सरकार गतिविधि", "Provincial Activity")
    return ("notice", "आधिकारिक अपडेट", "Official Update")


def match_location(text, fallback_ne="", fallback_en=""):
    low = text.lower()
    for terms, m_ne, m_en, p_ne, p_en in MUN_TERMS:
        for t in terms:
            if t in text or t in low:
                if t.isascii() and not re.search(rf"\b{re.escape(t)}\b", low):
                    continue
                return (m_ne, m_en, p_ne, p_en)
    for d in DISTRICTS.values():
        d_ne = d.get("name_ne", "")
        d_en = (d.get("name_en", "") or "").lower()
        if (len(d_ne) >= 3 and d_ne in text) or (len(d_en) >= 4 and re.search(rf"\b{re.escape(d_en)}\b", low)):
            p = PROVINCES.get(d.get("pid"), {})
            return (f"{d_ne} जिल्ला", f"{d.get('name_en')} District", p.get("name_ne", ""), p.get("name_en", ""))
    for p in PROVINCES.values():
        p_ne = p.get("name_ne", "")
        p_en = (p.get("name_en", "") or "").lower()
        if (p_ne and p_ne in text) or (p_en and p_en.split()[0] in low):
            return (p_ne, p.get("name_en", ""), p_ne, p.get("name_en", ""))
    return (fallback_ne, fallback_en, "", "")


def re_enrich_after_visit(item):
    # IMPORTANT: match using title + full_detail/detail ONLY (never publisher names like 'Annapurna Post')
    title = item.get("title", "")
    body = f"{title} {item.get('full_detail', '') or item.get('detail', '')}"
    # Re-classify unforced RSS items using full article text + improved category rules
    if not item.get("forced_cat"):
        new_cat = infer_category(title, item.get("full_detail", "") or item.get("detail", ""))
        item["cat"] = new_cat
    ward_ne, ward_en = extract_ward_no(body)
    party_ne, party_en = match_party(body)
    m_ne, m_en, p_ne, p_en = match_location(body, item.get("base_loc_ne", "") or party_ne, item.get("base_loc_en", "") or party_en)
    if item.get("cat") == "party" and party_ne:
        m_ne, m_en = party_ne, party_en
    act_code, act_ne, act_en = classify_activity(body, item.get("cat", "gov"))

    item["ward_ne"] = ward_ne
    item["ward_en"] = ward_en
    item["loc_ne"] = m_ne
    item["loc_en"] = m_en
    item["prov_ne"] = p_ne
    item["prov_en"] = p_en
    item["party_ne"] = party_ne
    item["party_en"] = party_en
    item["act_code"] = act_code
    item["act_ne"] = act_ne
    item["act_en"] = act_en
    item.pop("base_loc_ne", None)
    item.pop("base_loc_en", None)
    item.pop("forced_cat", None)
    return item


def infer_category(title, detail=""):
    t = title or ""
    p_ne, _ = match_party(t)
    if re.search(r"निर्वाचन आयोग|मतदाता|election commission|आचारसंहिता", t, re.I):
        return "ecn"
    if re.search(r"नेपाल प्रहरी|नेपाली सेना|सशस्त्र प्रहरी|ट्राफिक प्रहरी|साइबर ब्युरो|गृह मन्त्रालय|अख्तियार|सीडीओ|सेबोन|प्रहरी|सेना|सुरक्षा|पक्राउ|लागुऔषध|लागूऔषध|हेरोइन|तस्करी|चोरी|ठगी|हत्या|अपराध|बरामद|आगलागी|विपद्|साइबर|अदालत|मुद्दा|भ्रष्टाचार|police|army|apf|ciaa|cyber|sebon|security|arrest|heroin|drug|fraud|crime|fire|court", t, re.I):
        return "security"
    if re.search(r"नगरपालिका|गाउँपालिका|महानगर|उपमहानगर|वडा|स्थानीय तह|ward|municipality", t, re.I):
        return "local"
    if p_ne or re.search(r"महाधिवेशन|केन्द्रीय समिति|संसदीय दल|गठबन्धन", t, re.I):
        return "party"
    if re.search(r"नेप्से|सेयर|शेयर|आइपिओ|आईपीओ|राष्ट्र बैंक|बैंक|ब्याज|रेमिट्यान्स|अर्थतन्त्र|बजेट|राजस्व|सुनचाँदी|निर्यात|आयात|मूल्यवृद्धि|महँगी|मुद्रास्फीति|nepse|ipo|economy|bank|budget|remittance|inflation", t, re.I):
        return "aarthik"
    if re.search(r"प्रदेश सरकार|मुख्यमन्त्री|प्रदेश सभा|province", t, re.I):
        return "province"
    return "gov"


def extract_date_from_url(url):
    if not url:
        return ""
    m = URL_DATE_RE.search(url)
    if m:
        y, mo, d, hh, mm, ss = m.groups()
        if hh and mm:
            return f"{y}-{mo}-{d} {int(hh):02d}:{int(mm):02d}:{int(ss or 0):02d}"
        return f"{y}-{mo}-{d}"
    m = URL_COMPACT_DATE_RE.search(url)
    if m:
        y, mo, d, hh, mm, ss = m.groups()
        if hh and mm:
            return f"{y}-{mo}-{d} {int(hh):02d}:{int(mm):02d}:{int(ss or 0):02d}"
        return f"{y}-{mo}-{d}"
    return ""


def is_stale_item(item, now_ts):
    title = item.get("title") or ""
    date_str = item.get("date") or ""
    cat = item.get("cat") or "gov"
    # Drop items explicitly marked with old BS years (2070-2082) in title unless it's a current fiscal/policy discussion in fresh news
    bs_y = item.get("bs_year")
    if bs_y and bs_y < CURRENT_BS_YEAR:
        return True
    if STALE_BS_YEAR_RE.search(title):
        # Allow news discussing FY 2082/83 or election reports ONLY if published within last 30 days
        if not re.search(r"२०८२/८३|2082/83|२०८२/०८३|प्रतिवेदन|खर्च विवरण", title):
            ts_check = item.get("ts") or 0
            if ts_check == 0 or (now_ts - ts_check) > 30 * 86400:
                return True
        if re.search(r"२०८[0-1]|208[0-1]|२०८१/८२|2081/82", title):
            return True
    ts = item.get("ts") or 0
    if ts > 0:
        max_age_days = 150 if cat in ("ecn", "local", "province") else 45
        if (now_ts - ts) > max_age_days * 86400:
            return True
        # Reject impossible far-future timestamps (> 1 day ahead)
        if ts > now_ts + 86400:
            return True
    return False


def parse_sort_ts(date_str):
    if not date_str:
        return 0.0
    s = str(date_str).strip()
    if not s or s.endswith("BS"):
        return 0.0
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        pass
    try:
        iso = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s[:19], fmt).replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            pass
    return 0.0


def format_date(date_str):
    s = str(date_str or "").strip()
    if s.endswith("BS"):
        return s
    ts = parse_sort_ts(s)
    if ts > 0:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
    return ""


def make_seed_item(category, source_en, source_ne, title, url, date_str="", detail="", base_loc_ne="", base_loc_en="", forced_cat=False):
    title = clean_text(title)
    detail = trim_sentence(detail, 460)
    if not title or len(title) < 8:
        return None
    if IRRELEVANT_EXCLUDE_RE.search(title):
        return None
    if BLOCKED_FOREIGN_SOURCES_RE.search(source_en or ""):
        return None
    if GENERIC_STUB_TITLE_RE.match(title):
        return None
    d_raw = (date_str or "").strip()
    if not d_raw:
        d_raw = extract_date_from_url(url)
    ts = parse_sort_ts(d_raw)
    bs_year = None
    fmt_date = format_date(d_raw)
    if not fmt_date:
        bs_m = BS_DATE_EXTRACT_RE.search(title)
        if bs_m:
            by, bm, bd = (g.translate(NEPALI_DIGITS) for g in bs_m.groups())
            bs_year = int(by)
            fmt_date = f"{by}-{int(bm):02d}-{int(bd):02d} BS"
    item = {
        "cat": category,
        "source_en": source_en,
        "source_ne": source_ne,
        "title": title,
        "url": url,
        "pdf_url": url if url.lower().endswith(".pdf") else "",
        "date": fmt_date,
        "ts": ts,  # 0.0 if unknown — NEVER fake datetime.now()!
        "detail": detail,
        "full_detail": detail,
        "base_loc_ne": base_loc_ne,
        "base_loc_en": base_loc_en,
        "forced_cat": forced_cat,
    }
    if bs_year is not None:
        item["bs_year"] = bs_year
    return item


def fetch_ecn():
    out = []
    for ep, label_en, label_ne in [
        ("notice", "Election Commission (Notice)", "निर्वाचन आयोग (सूचना)"),
        ("press-release", "Election Commission (Press Release)", "निर्वाचन आयोग (प्रेस विज्ञप्ति)"),
        ("news", "Election Commission (News)", "निर्वाचन आयोग (समाचार)"),
    ]:
        try:
            r = requests.get(f"https://election.gov.np/admin/public/api/resources/{ep}", timeout=10, verify=False, headers=UA)
            if r.ok:
                for item in r.json().get("data", [])[:12]:
                    title = item.get("name") or item.get("title") or ""
                    if not title and item.get("translations"):
                        for tr in item["translations"]:
                            if tr.get("name") or tr.get("title"):
                                title = tr.get("name") or tr.get("title")
                                break
                    if not title:
                        title = item.get("key") or item.get("slug") or "ECN Official Document"
                    link = item.get("value") or ""
                    if not link and item.get("translations"):
                        for tr in item["translations"]:
                            if tr.get("value") and str(tr.get("value")).startswith("http"):
                                link = tr.get("value")
                                break
                    if not link or not str(link).startswith("http"):
                        link = f"https://election.gov.np/np/{ep}"
                    dt = item.get("created_at") or item.get("updated_at") or ""
                    it = make_seed_item("ecn", label_en, label_ne, title, link, dt, "", "निर्वाचन आयोग नेपाल", "Election Commission Nepal", forced_cat=True)
                    if it:
                        out.append(it)
        except Exception:
            pass
    return out


BAD_NAV_HREF_RE = re.compile(r"(#|javascript:|mailto:|tel:|facebook|twitter|instagram|youtube|list-all-ward|login|contact|about|gallery|faq|sitemap|category$)", re.I)


def fetch_gov_portal(cfg):
    cat, src_en, src_ne, site_url, kw_re, loc_ne, loc_en = cfg
    out = []
    try:
        r = requests.get(site_url, timeout=10, verify=False, headers=UA)
        if r.ok:
            if not r.encoding or r.encoding.lower() == "iso-8859-1":
                r.encoding = r.apparent_encoding or "utf-8"
            seen = set()
            sp = BeautifulSoup(r.text, "html.parser")
            for a in sp.select("a[href]"):
                href = (a.get("href") or "").strip()
                if BAD_NAV_HREF_RE.search(href) or not re.search(kw_re, href, re.I):
                    continue
                clean = clean_text(a.get_text(" ", strip=True))
                full_url = urljoin(site_url, href)
                if len(clean) >= 16 and full_url not in seen:
                    seen.add(full_url)
                    # Do NOT stamp fake today's date! Let fetch_full_page_details extract real date or leave empty.
                    it = make_seed_item(cat, src_en, src_ne, clean, full_url, "", "", loc_ne, loc_en, forced_cat=True)
                    if it:
                        out.append(it)
                    if len(seen) >= 8:
                        break
        else:
            print(f"  [WARN] Portal {src_en}: HTTP {r.status_code}")
    except Exception as e:
        print(f"  [WARN] Portal {src_en}: {type(e).__name__}: {str(e)[:60]}")
    return out


CIVIC_OR_PARTY_KW = re.compile(
    r"नगरपालिका|गाउँपालिका|महानगर|उपमहानगर|वडा|प्रदेश|निर्वाचन|मन्त्रिपरिषद्|संसद्|स्थानीय|आयोग|बोलपत्र|बजेट|शिलान्यास|उद्घाटन|कांग्रेस|एमाले|माओवादी|रास्वपा|राप्रपा|जसपा|जनमत|लोसपा|समाजवादी|उन्मुक्ति|नेमकिपा|जनमोर्चा|नेप्से|सेयर|राष्ट्र बैंक|रेमिट्यान्स|अर्थतन्त्र|राजस्व|नेपाल प्रहरी|नेपाली सेना|सशस्त्र प्रहरी|साइबर ब्युरो|गृह मन्त्रालय|अख्तियार|प्रहरी|सुरक्षा|पक्राउ|भ्रष्टाचार|अदालत|विपद्|आगलागी|बजार अनुगमन|municipality|ward|province|election|nepse|economy|police|army|cyber|security|arrest|cabinet|parliament",
    re.I,
)


def fetch_rss(cfg):
    src_en, src_ne, rss_url, force_keep, forced_cat = cfg
    out = []
    try:
        r = requests.get(rss_url, timeout=10, verify=False, headers=UA)
        if not r.ok:
            print(f"  [WARN] RSS {src_en}: HTTP {r.status_code}")
            return out
        # Strip leading BOM / whitespace (fixes DCNepal & similar feeds!)
        xml_bytes = r.content.lstrip(b"\xef\xbb\xbf \t\r\n")
        root = ET.fromstring(xml_bytes)
        items = root.findall(".//item")
        for item in items[:28]:
            title = clean_text(item.findtext("title") or "")
            link = (item.findtext("link") or "").strip()
            pub = (item.findtext("pubDate") or "").strip()
            desc = clean_text(item.findtext("description") or "")
            if IRRELEVANT_EXCLUDE_RE.search(title) or IRRELEVANT_EXCLUDE_RE.search(desc):
                continue
            if not force_keep and not (CIVIC_OR_PARTY_KW.search(title) or CIVIC_OR_PARTY_KW.search(desc)):
                continue
            cat = forced_cat or infer_category(title, desc)
            g_src = ""
            if ("Feed" in src_en or "लाइभ" in src_ne or "दल" in src_ne) and " - " in title:
                parts = title.rsplit(" - ", 1)
                if len(parts) == 2 and len(parts[1]) <= 40:
                    title = parts[0].strip()
                    g_src = parts[1].strip()
            if BLOCKED_FOREIGN_SOURCES_RE.search(g_src):
                continue
            s_en = f"{g_src} ({src_en})" if g_src else src_en
            s_ne = f"{g_src} ({src_ne})" if g_src else src_ne
            it = make_seed_item(cat, s_en, s_ne, title, link, pub, desc, forced_cat=bool(forced_cat))
            if it:
                out.append(it)
    except Exception as e:
        print(f"  [WARN] RSS {src_en}: {type(e).__name__}: {str(e)[:60]}")
    return out


def main():
    gov_portals = [
        ("gov", "OPMCM (Prime Minister Office)", "प्रधानमन्त्री तथा मन्त्रिपरिषद्", "https://www.opmcm.gov.np/", r"/content/[0-9]+", "नेपाल सरकार (संघीय)", "Federal Gov Nepal"),
        ("security", "SEBON (Securities Board)", "नेपाल धितोपत्र बोर्ड (SEBON)", "https://sebon.gov.np/", r"(?:notice|news|press|uploads|circular|content).+[0-9]", "SEBON नेपाल", "SEBON Nepal"),
        ("security", "Nepal Police HQ", "नेपाल प्रहरी (Nepal Police)", "https://www.nepalpolice.gov.np/", r"(?:notice|news|press|bulletin|alert|content|page).+", "नेपाल प्रहरी", "Nepal Police"),
        ("security", "Nepal Police Cyber Bureau", "साइबर ब्युरो (Cyber Bureau)", "https://cyberbureau.nepalpolice.gov.np/", r"(?:notice|news|press|alert|content|bulletin).+", "नेपाल प्रहरी साइबर ब्युरो", "Nepal Police Cyber Bureau"),
        ("security", "Nepal Army", "नेपाली सेना (Nepal Army)", "https://www.nepalarmy.mil.np/", r"(?:notice|news|press|vacancy|article|content).+", "नेपाली सेना", "Nepal Army"),
        ("security", "Armed Police Force (APF)", "सशस्त्र प्रहरी बल (APF)", "https://www.apf.gov.np/", r"(?:notice|news|press|tender|content).+", "सशस्त्र प्रहरी बल (APF)", "Armed Police Force (APF)"),
        ("security", "NCSC Nepal (National CERT)", "राष्ट्रिय साइबर सुरक्षा केन्द्र (NCSC)", "https://www.ncsc.gov.np/", r"/content/[0-9]+", "NCSC नेपाल", "NCSC Nepal"),
        ("province", "Koshi Province Portal", "कोशी प्रदेश सरकार", "https://koshi.gov.np/", r"/notices/[0-9]+", "कोशी प्रदेश", "Koshi Province"),
        ("local", "Biratnagar Metro", "विराटनगर महानगरपालिका", "https://biratnagarmun.gov.np/", r"(?:notice|news|suchana|press).+", "विराटनगर महानगरपालिका", "Biratnagar Metro"),
        ("local", "Birgunj Metro", "वीरगञ्ज महानगरपालिका", "https://birgunjmun.gov.np/", r"(?:notice|news|suchana|press).+", "वीरगञ्ज महानगरपालिका", "Birgunj Metro"),
        ("party", "Nepali Congress Portal", "नेपाली कांग्रेस पोर्टल", "https://nepalicongress.org/", r"(?:news|notice|press|post|article)/.+", "नेपाली कांग्रेस", "Nepali Congress"),
    ]

    rss_sources = [
        # Reliable Google News queries (parenthesized so Nepal applies to EVERY term!)
        ("Nagarpalika Live Feed", "नगरपालिका/गाउँपालिका लाइभ", "https://news.google.com/rss/search?q=Nepal+%28municipality+OR+metropolitan+OR+mayor+OR+ward+OR+%22local+government%22%29&hl=en-US&gl=US&ceid=US:en", True, "local"),
        ("Nepal Gov & Civic Live", "नेपाल सरकार र नागरिक सेवा", "https://news.google.com/rss/search?q=Nepal+%28government+OR+cabinet+OR+%22election+commission%22+OR+police+OR+parliament%29&hl=en-US&gl=US&ceid=US:en", False, ""),
        ("Aarthik & NEPSE Feed", "नेपाल आर्थिक / नेप्से सारांश", "https://news.google.com/rss/search?q=%E0%A4%85%E0%A4%B0%E0%A5%8D%E0%A4%A5%E0%A4%A4%E0%A4%A8%E0%A5%8D%E0%A4%A4%E0%A5%8D%E0%A4%B0+OR+%E0%A4%A8%E0%A5%87%E0%A4%AA%E0%A5%8D%E0%A4%B8%E0%A5%87+OR+%E0%A4%B0%E0%A4%BE%E0%A4%B7%E0%A5%8D%E0%A4%9F%E0%A5%8D%E0%A4%B0+%E0%A4%AC%E0%A5%88%E0%A4%82%E0%A4%95+OR+%E0%A4%AC%E0%A4%9C%E0%A5%87%E0%A4%9F+Nepal&hl=ne&gl=NP&ceid=NP:ne", True, "aarthik"),
        ("Parties Feed (NC / UML / Maoist)", "राजनीतिक दल अपडेट (कांग्रेस/एमाले/माओवादी)", "https://news.google.com/rss/search?q=%E0%A4%A8%E0%A5%87%E0%A4%AA%E0%A4%BE%E0%A4%B2%E0%A5%80+%E0%A4%95%E0%A4%BE%E0%A4%82%E0%A4%97%E0%A5%8D%E0%A4%B0%E0%A5%87%E0%A4%B8+OR+%E0%A4%8F%E0%A4%AE%E0%A4%BE%E0%A4%B2%E0%A5%87+OR+%E0%A4%AE%E0%A4%BE%E0%A4%93%E0%A4%B5%E0%A4%BE%E0%A4%A6%E0%A5%80+Nepal&hl=ne&gl=NP&ceid=NP:ne", True, "party"),
        ("Parties Feed (RSP / RPP / JSP / US)", "राजनीतिक दल अपडेट (रास्वपा/राप्रपा/जसपा/समाजवादी)", "https://news.google.com/rss/search?q=%E0%A4%B0%E0%A4%BE%E0%A4%B8%E0%A5%8D%E0%A4%B5%E0%A4%AA%E0%A4%BE+OR+%E0%A4%B0%E0%A4%BE%E0%A4%AA%E0%A5%8D%E0%A4%B0%E0%A4%AA%E0%A4%BE+OR+%E0%A4%9C%E0%A4%B8%E0%A4%AA%E0%A4%BE+OR+%E0%A4%8F%E0%A4%95%E0%A5%80%E0%A4%95%E0%A5%83%E0%A4%A4+%E0%A4%B8%E0%A4%AE%E0%A4%BE%E0%A4%9C%E0%A4%B5%E0%A4%BE%E0%A4%A6%E0%A5%80&hl=ne&gl=NP&ceid=NP:ne", True, "party"),
        # Verified Direct Aarthik RSS Portals
        ("Bizmandu Aarthik", "बिजमाण्डू (आर्थिक)", "https://www.bizmandu.com/feed", True, "aarthik"),
        ("Arthasarokar Aarthik", "अर्थसरोकार (आर्थिक)", "https://www.arthasarokar.com/feed", True, "aarthik"),
        ("Clickmandu", "क्लिकमाण्डू (आर्थिक)", "https://clickmandu.com/feed", True, ""),
        # Verified Direct Nepali News Portals (Kantipur/Nagarik removed — HTTP 404; ImageKhabar/Shilapatra/NepalKhabar/Baahrakhari/etc. added!)
        ("Onlinekhabar", "अनलाइनखबर", "https://www.onlinekhabar.com/feed", False, ""),
        ("Gorkhapatra", "गोरखापत्र", "https://gorkhapatraonline.com/rss", False, ""),
        ("Setopati", "सेतोपाटी", "https://www.setopati.com/feed", False, ""),
        ("Ratopati", "रातोपाटी", "https://www.ratopati.com/feed", False, ""),
        ("Khabarhub", "खबरहब", "https://www.khabarhub.com/feed", False, ""),
        ("Baahrakhari", "बाह्रखरी", "https://baahrakhari.com/feed", False, ""),
        ("Deshsanchar", "देशसञ्चार", "https://www.deshsanchar.com/feed", False, ""),
        ("NepalKhabar", "नेपालखबर", "https://www.nepalkhabar.com/feed", False, ""),
        ("ImageKhabar", "इमेजखबर", "https://www.imagekhabar.com/feed", False, ""),
        ("Shilapatra", "शिलापत्र", "https://shilapatra.com/feed", False, ""),
        ("HimalKhabar", "हिमालखबर", "https://www.himalkhabar.com/feed", False, ""),
        ("Ujyaalo Online", "उज्यालो अनलाइन", "https://ujyaaloonline.com/feed", False, ""),
        ("DCNepal", "डीसीनेपाल", "https://www.dcnepal.com/feed", False, ""),
        ("Annapurna Post", "अन्नपूर्ण पोस्ट", "https://annapurnapost.com/rss/", False, ""),
        ("Makalukhabar", "मकालुखबर", "https://www.makalukhabar.com/feed", False, ""),
        ("TechPana", "टेकपाना", "https://www.techpana.com/feed", False, ""),
        ("Kathmandu Post", "काठमाडौँ पोस्ट", "https://kathmandupost.com/rss", False, ""),
        ("Onlinekhabar EN", "अनलाइनखबर (EN)", "https://english.onlinekhabar.com/feed", False, ""),
        ("Rising Nepal", "राइजिङ नेपाल", "https://risingnepaldaily.com/rss", False, ""),
    ]

    now_ts = datetime.now(timezone.utc).timestamp()
    all_items = []
    with ThreadPoolExecutor(max_workers=14) as pool:
        futures = [pool.submit(fetch_ecn)]
        for g in gov_portals:
            futures.append(pool.submit(fetch_gov_portal, g))
        for r in rss_sources:
            futures.append(pool.submit(fetch_rss, r))
        for fut in as_completed(futures):
            try:
                all_items.extend(fut.result())
            except Exception:
                pass

    # Filter out stale/old-year items BEFORE deduplicating & capping
    fresh_items = [it for it in all_items if not is_stale_item(it, now_ts)]
    dropped_stale = len(all_items) - len(fresh_items)
    # Sort dated items strictly newest-first; undated items (ts=0) go AFTER dated ones
    fresh_items.sort(key=lambda x: (1 if x.get("ts", 0) > 0 else 0, x.get("ts", 0)), reverse=True)

    deduped = []
    seen_titles = set()
    seen_urls = set()
    cat_counts = {}
    cat_caps = {"local": 45, "security": 40, "ecn": 25, "province": 25, "gov": 35, "party": 45, "aarthik": 45}
    for it in fresh_items:
        nt = re.sub(r"\W+", "", it["title"].lower())[:80]
        if not nt or nt in seen_titles or (it["url"] and it["url"] in seen_urls):
            continue
        c = it.get("cat", "gov")
        if cat_counts.get(c, 0) >= cat_caps.get(c, 35):
            continue
        seen_titles.add(nt)
        if it["url"]:
            seen_urls.add(it["url"])
        cat_counts[c] = cat_counts.get(c, 0) + 1
        deduped.append(it)
        if len(deduped) >= 220:
            break

    if not deduped:
        print("WARN: 0 notices fetched (offline or unreachable); keeping existing nepal-gov-notices.json/.js")
        return

    # Visit all non-Google-News portal/news/PDF URLs concurrently to extract FULL article text, PDF text, real dates & Ward Nos!
    enriched = []
    with ThreadPoolExecutor(max_workers=18) as pool:
        futs = [pool.submit(fetch_full_page_details, it) for it in deduped]
        for fut in futs:
            try:
                item = re_enrich_after_visit(fut.result())
                if not is_stale_item(item, now_ts):
                    enriched.append(item)
            except Exception:
                pass

    # Re-sort strictly newest-first after visiting pages (since meta/JSON-LD dates were discovered!)
    enriched.sort(key=lambda x: (1 if x.get("ts", 0) > 0 else 0, x.get("ts", 0)), reverse=True)
    final_counts = {}
    for x in enriched:
        x.pop("ts", None)
        x.pop("bs_year", None)
        c = x.get("cat", "gov")
        final_counts[c] = final_counts.get(c, 0) + 1

    ward_count = sum(1 for x in enriched if x.get("ward_ne"))
    pdf_count = sum(1 for x in enriched if x.get("pdf_url"))
    dated_count = sum(1 for x in enriched if x.get("date"))
    out = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "count": len(enriched),
        "items": enriched,
    }
    out_json = json.dumps(out, ensure_ascii=False, indent=2)
    (BASE_DIR / "nepal-gov-notices.json").write_text(out_json, encoding="utf-8")
    (BASE_DIR / "nepal-gov-notices.js").write_text("window.NEPAL_GOV_NOTICES = " + out_json + ";\n", encoding="utf-8")
    print(f"Saved nepal-gov-notices.json & .js -> {len(enriched)} items (dropped_stale={dropped_stale}, dated={dated_count}) | wards={ward_count} | pdfs={pdf_count} | counts={final_counts}")


if __name__ == "__main__":
    main()
