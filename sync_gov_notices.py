from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import html
import json
from pathlib import Path
import re
from urllib.parse import urljoin
import xml.etree.ElementTree as ET

import requests
import urllib3

urllib3.disable_warnings()
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
BASE_DIR = Path(__file__).resolve().parent

# Load 7 provinces, 77 districts, 753 municipalities to auto-tag which Nagarpalika did what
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

# Precompile municipality / district matchers (longest names first to avoid short false matches)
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
        MUN_TERMS.append((
            terms,
            ne or en,
            en or ne,
            p.get("name_ne", ""),
            p.get("name_en", ""),
        ))
MUN_TERMS.sort(key=lambda x: len(x[1]), reverse=True)

# Major & Parliamentary Political Parties of Nepal (balanced, neutral matchers)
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
    ("security", "सुरक्षा / अनुगमन / नियम", "Security / Regulation", re.compile(r"प्रहरी|पक्राउ|साइबर|कारबाही|अनुगमन|बजार|सेबोन|धितोपत्र|सुरक्षा|न्यायिक|उजुरी|police|arrest|cyber|monitor|inspection|sebon|security", re.I)),
    ("ecn", "निर्वाचन आयोग गतिविधि", "Election Commission", re.compile(r"निर्वाचन|मतदाता|उम्मेदवार|आचारसंहिता|आयोग|उपनिर्वाचन|election|voter|candidate|ballot", re.I)),
    ("party", "राजनीतिक दल गतिविधि", "Political Party Update", re.compile(r"पार्टी|कांग्रेस|एमाले|माओवादी|रास्वपा|राप्रपा|जसपा|जनमत|लोसपा|समाजवादी|उन्मुक्ति|नेमकिपा|जनमोर्चा|अधिवेशन|महाधिवेशन|केन्द्रीय समिति|संसदीय दल", re.I)),
]


def clean_text(val):
    txt = html.unescape(val or "")
    txt = re.sub(r"<[^>]+>", " ", txt)
    return re.sub(r"\s+", " ", txt).strip()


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


def parse_sort_ts(date_str):
    if not date_str:
        return 0.0
    try:
        dt = parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(date_str[:19], fmt).replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            pass
    return 0.0


def format_date(date_str):
    ts = parse_sort_ts(date_str)
    if ts > 0:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
    return clean_text(date_str)[:19]


def make_item(category, source_en, source_ne, title, url, date_str="", detail="", loc_ne="", loc_en=""):
    title = clean_text(title)
    detail = clean_text(detail)[:220]
    if not title or len(title) < 6:
        return None
    combined = f"{title} {detail} {source_ne} {source_en}"
    party_ne, party_en = match_party(combined)
    if category == "party" and party_ne:
        m_ne, m_en, p_ne, p_en = (party_ne, party_en, "", "")
    else:
        m_ne, m_en, p_ne, p_en = match_location(combined, loc_ne or party_ne, loc_en or party_en)
    act_code, act_ne, act_en = classify_activity(combined, category)
    return {
        "cat": category,
        "source_en": source_en,
        "source_ne": source_ne,
        "title": title,
        "url": url,
        "date": format_date(date_str),
        "ts": parse_sort_ts(date_str) or datetime.now(timezone.utc).timestamp(),
        "detail": detail,
        "loc_ne": m_ne,
        "loc_en": m_en,
        "prov_ne": p_ne,
        "prov_en": p_en,
        "party_ne": party_ne,
        "party_en": party_en,
        "act_code": act_code,
        "act_ne": act_ne,
        "act_en": act_en,
    }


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
                    it = make_item("ecn", label_en, label_ne, title, link, dt, "", "निर्वाचन आयोग नेपाल", "Election Commission Nepal")
                    if it:
                        out.append(it)
        except Exception:
            pass
    return out


def fetch_gov_portal(cfg):
    cat, src_en, src_ne, site_url, kw_re, loc_ne, loc_en = cfg
    out = []
    try:
        r = requests.get(site_url, timeout=8, verify=False, headers=UA)
        if r.ok:
            seen = set()
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
            for href, text in re.findall(r'<a[^>]+href="([^"]+)"[^>]*>([\s\S]*?)</a>', r.text, re.I):
                if not re.search(kw_re, href, re.I):
                    continue
                clean = clean_text(text)
                full_url = urljoin(site_url, href)
                if len(clean) >= 14 and full_url not in seen and "facebook.com" not in full_url and "twitter.com" not in full_url:
                    seen.add(full_url)
                    it = make_item(cat, src_en, src_ne, clean, full_url, today, "", loc_ne, loc_en)
                    if it:
                        out.append(it)
                    if len(seen) >= 8:
                        break
    except Exception:
        pass
    return out


CIVIC_OR_PARTY_KW = re.compile(
    r"नगरपालिका|गाउँपालिका|महानगर|उपमहानगर|वडा|प्रदेश|निर्वाचन|सरकार|मन्त्रिपरिषद्|संसद्|स्थानीय|आयोग|प्रहरी|बोलपत्र|सूचना|बजेट|शिलान्यास|उद्घाटन|कांग्रेस|एमाले|माओवादी|रास्वपा|राप्रपा|जसपा|जनमत|लोसपा|समाजवादी|उन्मुक्ति|नेमकिपा|जनमोर्चा|पार्टी|municipality|ward|province|election|government",
    re.I,
)


def fetch_rss(cfg):
    src_en, src_ne, rss_url, force_keep, forced_cat = cfg
    out = []
    try:
        r = requests.get(rss_url, timeout=9, headers=UA)
        if r.ok:
            root = ET.fromstring(r.content)
            for item in root.findall(".//item")[:30]:
                title = clean_text(item.findtext("title") or "")
                link = (item.findtext("link") or "").strip()
                pub = (item.findtext("pubDate") or "").strip()
                desc = clean_text(item.findtext("description") or "")
                if not force_keep and not (CIVIC_OR_PARTY_KW.search(title) or CIVIC_OR_PARTY_KW.search(desc)):
                    continue
                cat = forced_cat
                if not cat:
                    p_ne, _ = match_party(title)
                    cat = "ecn" if re.search(r"निर्वाचन आयोग|मतदाता|election commission", title, re.I) else (
                        "local" if re.search(r"नगरपालिका|गाउँपालिका|महानगर|उपमहानगर|वडा|स्थानीय|ward|municipality", title, re.I) else (
                        "party" if p_ne else (
                        "province" if re.search(r"प्रदेश|मुख्यमन्त्री|province", title, re.I) else "gov"
                    )))
                g_src = ""
                if ("Feed" in src_en or "लाइभ" in src_ne or "दल" in src_ne) and " - " in title:
                    parts = title.rsplit(" - ", 1)
                    if len(parts) == 2 and len(parts[1]) <= 40:
                        title = parts[0].strip()
                        g_src = parts[1].strip()
                s_en = f"{g_src} ({src_en})" if g_src else src_en
                s_ne = f"{g_src} ({src_ne})" if g_src else src_ne
                it = make_item(cat, s_en, s_ne, title, link, pub, desc)
                if it:
                    out.append(it)
    except Exception:
        pass
    return out


def main():
    gov_portals = [
        ("gov", "OPMCM (Prime Minister Office)", "प्रधानमन्त्री तथा मन्त्रिपरिषद्", "https://www.opmcm.gov.np/", r"(?:/content/|/category/)", "नेपाल सरकार (संघीय)", "Federal Gov Nepal"),
        ("gov", "SEBON (Securities Board)", "नेपाल धितोपत्र बोर्ड (SEBON)", "https://sebon.gov.np/", r"(?:notice|news|press|uploads|circular)", "SEBON नेपाल", "SEBON Nepal"),
        ("province", "Koshi Province Portal", "कोशी प्रदेश सरकार", "https://koshi.gov.np/", r"(?:notice|news|press|suchana|content|posts)", "कोशी प्रदेश", "Koshi Province"),
        ("province", "Madhesh Province Portal", "मधेश प्रदेश सरकार", "https://madhesh.gov.np/", r"(?:notice|news|press|suchana|content|posts)", "मधेश प्रदेश", "Madhesh Province"),
        ("local", "Kathmandu Metro", "काठमाडौँ महानगरपालिका", "https://kathmandu.gov.np/", r"(?:notice|news|ward|suchana|press|post)", "काठमाडौँ महानगरपालिका", "Kathmandu Metro"),
        ("local", "Lalitpur Metro", "ललितपुर महानगरपालिका", "https://lmc.gov.np/", r"(?:notice|news|ward|suchana|press)", "ललितपुर महानगरपालिका", "Lalitpur Metro"),
        ("local", "Pokhara Metro", "पोखरा महानगरपालिका", "https://pokharamun.gov.np/", r"(?:notice|news|ward|suchana|press|uploads)", "पोखरा महानगरपालिका", "Pokhara Metro"),
        ("local", "Biratnagar Metro", "विराटनगर महानगरपालिका", "https://biratnagarmun.gov.np/", r"(?:notice|news|ward|suchana|press)", "विराटनगर महानगरपालिका", "Biratnagar Metro"),
        ("local", "Birgunj Metro", "वीरगञ्ज महानगरपालिका", "https://birgunjmun.gov.np/", r"(?:notice|news|ward|suchana|press)", "वीरगञ्ज महानगरपालिका", "Birgunj Metro"),
        ("party", "Nepali Congress Portal", "नेपाली कांग्रेस पोर्टल", "https://nepalicongress.org/", r"(?:news|notice|press|post|article)", "नेपाली कांग्रेस", "Nepali Congress"),
        ("party", "RSP Portal", "राष्ट्रिय स्वतन्त्र पार्टी (रास्वपा)", "https://rspnepal.org/", r"(?:news|notice|press|post|article|updates)", "राष्ट्रिय स्वतन्त्र पार्टी (रास्वपा)", "Rastriya Swatantra Party (RSP)"),
    ]

    rss_sources = [
        # 753 Municipalities, Wards, 7 Provinces, ECN
        ("Nagarpalika Live Feed", "नगरपालिका/गाउँपालिका लाइभ", "https://news.google.com/rss/search?q=%E0%A4%A8%E0%A4%97%E0%A4%B0%E0%A4%AA%E0%A4%BE%E0%A4%B2%E0%A4%BF%E0%A4%95%E0%A4%BE+OR+%E0%A4%97%E0%A4%BE%E0%A4%89%E0%A4%81%E0%A4%AA%E0%A4%BE%E0%A4%B2%E0%A4%BF%E0%A4%95%E0%A4%BE+OR+%E0%A4%AE%E0%A4%B9%E0%A4%BE%E0%A4%A8%E0%A4%97%E0%A4%B0+Nepal&hl=ne&gl=NP&ceid=NP:ne", True, "local"),
        ("Ward & Local Works Feed", "वडा र विकास काम लाइभ", "https://news.google.com/rss/search?q=%E0%A4%B5%E0%A4%A1%E0%A4%BE+%E0%A4%A8%E0%A4%97%E0%A4%B0%E0%A4%AA%E0%A4%BE%E0%A4%B2%E0%A4%BF%E0%A4%95%E0%A4%BE+OR+%E0%A4%B8%E0%A5%82%E0%A4%9A%E0%A4%A8%E0%A4%BE+%E0%A4%B8%E0%A5%8D%E0%A4%A5%E0%A4%BE%E0%A4%A8%E0%A5%80%E0%A4%AF+%E0%A4%A4%E0%A4%B9+OR+%E0%A4%AC%E0%A5%8B%E0%A4%B2%E0%A4%AA%E0%A4%A4%E0%A5%8D%E0%A4%B0&hl=ne&gl=NP&ceid=NP:ne", True, "local"),
        ("Province Gov Feed", "७ प्रदेश सरकार गतिविधि", "https://news.google.com/rss/search?q=%E0%A4%AA%E0%A5%8D%E0%A4%B0%E0%A4%A6%E0%A5%87%E0%A4%B6+%E0%A4%B8%E0%A4%B0%E0%A4%95%E0%A4%BE%E0%A4%B0+OR+%E0%A4%AE%E0%A5%81%E0%A4%96%E0%A5%8D%E0%A4%AF%E0%A4%AE%E0%A4%A8%E0%A5%8D%E0%A4%A4%E0%A5%8D%E0%A4%B0%E0%A5%80+Nepal&hl=ne&gl=NP&ceid=NP:ne", True, "province"),
        ("Election Commission News", "निर्वाचन आयोग समाचार", "https://news.google.com/rss/search?q=%E0%A4%A8%E0%A4%BF%E0%A4%B0%E0%A5%8D%E0%A4%B5%E0%A4%BE%E0%A4%9A%E0%A4%A8+%E0%A4%86%E0%A4%AF%E0%A5%8B%E0%A4%97+OR+%E0%A4%AE%E0%A4%A4%E0%A4%A6%E0%A4%BE%E0%A4%A4%E0%A4%BE+%E0%A4%A8%E0%A4%BE%E0%A4%AE%E0%A4%BE%E0%A4%B5%E0%A4%B2%E0%A5%80+Nepal&hl=ne&gl=NP&ceid=NP:ne", True, "ecn"),
        # All Political Parties Live Updates (equal coverage queries across parties)
        ("Parties Feed (NC / UML / Maoist)", "राजनीतिक दल अपडेट (कांग्रेस/एमाले/माओवादी)", "https://news.google.com/rss/search?q=%E0%A4%A8%E0%A5%87%E0%A4%AA%E0%A4%BE%E0%A4%B2%E0%A5%80+%E0%A4%95%E0%A4%BE%E0%A4%82%E0%A4%97%E0%A5%8D%E0%A4%B0%E0%A5%87%E0%A4%B8+OR+%E0%A4%8F%E0%A4%AE%E0%A4%BE%E0%A4%B2%E0%A5%87+OR+%E0%A4%AE%E0%A4%BE%E0%A4%93%E0%A4%B5%E0%A4%BE%E0%A4%A6%E0%A5%80+Nepal&hl=ne&gl=NP&ceid=NP:ne", True, "party"),
        ("Parties Feed (RSP / RPP / JSP / US)", "राजनीतिक दल अपडेट (रास्वपा/राप्रपा/जसपा/समाजवादी)", "https://news.google.com/rss/search?q=%E0%A4%B0%E0%A4%BE%E0%A4%B8%E0%A5%8D%E0%A4%B5%E0%A4%AA%E0%A4%BE+OR+%E0%A4%B0%E0%A4%BE%E0%A4%AA%E0%A5%8D%E0%A4%B0%E0%A4%AA%E0%A4%BE+OR+%E0%A4%9C%E0%A4%B8%E0%A4%AA%E0%A4%BE+OR+%E0%A4%8F%E0%A4%95%E0%A5%80%E0%A4%95%E0%A5%83%E0%A4%A4+%E0%A4%B8%E0%A4%AE%E0%A4%BE%E0%A4%9C%E0%A4%B5%E0%A4%BE%E0%A4%A6%E0%A5%80&hl=ne&gl=NP&ceid=NP:ne", True, "party"),
        ("Parties Feed (Janamat / LSP / NUP / Other)", "राजनीतिक दल अपडेट (जनमत/लोसपा/नागरिक उन्मुक्ति/अन्य)", "https://news.google.com/rss/search?q=%E0%A4%9C%E0%A4%A8%E0%A4%AE%E0%A4%A4+%E0%A4%AA%E0%A4%BE%E0%A4%B0%E0%A5%8D%E0%A4%9F%E0%A5%80+OR+%E0%A4%B2%E0%A5%8B%E0%A4%B8%E0%A4%AA%E0%A4%BE+OR+%E0%A4%A8%E0%A4%BE%E0%A4%97%E0%A4%B0%E0%A4%BF%E0%A4%95+%E0%A4%89%E0%A4%A8%E0%A5%8D%E0%A4%AE%E0%A5%81%E0%A4%95%E0%A5%8D%E0%A4%A4%E0%A4%BF+OR+%E0%A4%A8%E0%A5%87%E0%A4%AE%E0%A4%95%E0%A4%BF%E0%A4%AA%E0%A4%BE+OR+%E0%A4%9C%E0%A4%A8%E0%A4%AE%E0%A5%8B%E0%A4%B0%E0%A5%8D%E0%A4%9A%E0%A4%BE&hl=ne&gl=NP&ceid=NP:ne", True, "party"),
        # Direct Major Nepali News Portals
        ("Onlinekhabar", "अनलाइनखबर", "https://www.onlinekhabar.com/feed", False, ""),
        ("Gorkhapatra", "गोरखापत्र", "https://gorkhapatraonline.com/rss", False, ""),
        ("Setopati", "सेतोपाटी", "https://www.setopati.com/feed", False, ""),
        ("Ratopati", "रातोपाटी", "https://www.ratopati.com/feed", False, ""),
        ("Khabarhub", "खबरहब", "https://www.khabarhub.com/feed", False, ""),
        ("Annapurna Post", "अन्नपूर्ण पोस्ट", "https://annapurnapost.com/rss/", False, ""),
        ("Nagarik News", "नागरिक न्यूज", "https://nagariknews.nagariknetwork.com/feed", False, ""),
        ("Kantipur", "कान्तिपुर", "https://ekantipur.com/rss", False, ""),
        ("Makalukhabar", "मकालुखबर", "https://www.makalukhabar.com/feed", False, ""),
    ]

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

    all_items.sort(key=lambda x: x.get("ts", 0), reverse=True)
    deduped = []
    seen_titles = set()
    seen_urls = set()
    cat_counts = {}
    cat_caps = {"local": 110, "ecn": 45, "province": 35, "gov": 45, "party": 75}
    for it in all_items:
        nt = re.sub(r"\W+", "", it["title"].lower())[:80]
        if not nt or nt in seen_titles or (it["url"] and it["url"] in seen_urls):
            continue
        c = it.get("cat", "gov")
        if cat_counts.get(c, 0) >= cat_caps.get(c, 40):
            continue
        seen_titles.add(nt)
        if it["url"]:
            seen_urls.add(it["url"])
        cat_counts[c] = cat_counts.get(c, 0) + 1
        it.pop("ts", None)
        deduped.append(it)
        if len(deduped) >= 280:
            break

    if not deduped:
        print("WARN: 0 notices fetched (offline or unreachable); keeping existing nepal-gov-notices.json/.js")
        return

    out = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "count": len(deduped),
        "items": deduped,
    }
    out_json = json.dumps(out, ensure_ascii=False, indent=2)
    (BASE_DIR / "nepal-gov-notices.json").write_text(out_json, encoding="utf-8")
    (BASE_DIR / "nepal-gov-notices.js").write_text("window.NEPAL_GOV_NOTICES = " + out_json + ";\n", encoding="utf-8")
    print(f"Saved nepal-gov-notices.json & .js -> {len(deduped)} items | counts={cat_counts}")


if __name__ == "__main__":
    main()
