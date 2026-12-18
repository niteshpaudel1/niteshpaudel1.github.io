import json
import re
import time
import urllib3
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import requests

urllib3.disable_warnings()
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

notices = []

def add_notice(category, source_en, source_ne, title, url, date_str, detail=""):
    title = re.sub(r"\s+", " ", (title or "")).strip()
    if not title or len(title) < 4:
        return
    notices.append({
        "cat": category,
        "source_en": source_en,
        "source_ne": source_ne,
        "title": title,
        "url": url,
        "date": (date_str or "")[:19].replace("T", " "),
        "detail": re.sub(r"\s+", " ", (detail or "")).strip()[:220],
    })

# 1. Election Commission Nepal API
for ep, label_en, label_ne in [
    ("notice", "Election Commission (Notice)", "निर्वाचन आयोग (सूचना)"),
    ("press-release", "Election Commission (Press Release)", "निर्वाचन आयोग (प्रेस विज्ञप्ति)"),
    ("news", "Election Commission (News)", "निर्वाचन आयोग (समाचार)"),
]:
    try:
        r = requests.get(f"https://election.gov.np/admin/public/api/resources/{ep}", timeout=12, verify=False, headers=UA)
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
                add_notice("ecn", label_en, label_ne, title, link, item.get("created_at") or item.get("updated_at") or "")
    except Exception:
        pass

# 2. OPMCM Federal Government Notices
try:
    r = requests.get("https://www.opmcm.gov.np/", timeout=12, verify=False, headers=UA)
    if r.ok:
        seen = set()
        for href, text in re.findall(r'<a[^>]+href="([^"]*(?:/content/|/category/)[^"]*)"[^>]*>([\s\S]*?)</a>', r.text, re.I):
            clean = re.sub(r"<[^>]+>", " ", text)
            clean = re.sub(r"\s+", " ", clean).strip()
            full_url = urljoin("https://www.opmcm.gov.np/", href)
            if len(clean) >= 12 and full_url not in seen:
                seen.add(full_url)
                add_notice("gov", "OPMCM (Prime Minister Office)", "प्रधानमन्त्री तथा मन्त्रिपरिषद्को कार्यालय", clean, full_url, datetime.now(timezone.utc).strftime("%Y-%m-%d"))
                if len(seen) >= 10:
                    break
except Exception:
    pass

# 3. Sample Major Provincial / Metro Portals
for cat, src_en, src_ne, site_url, kw_re in [
    ("province", "Koshi Province Portal", "कोशी प्रदेश सरकार", "https://koshi.gov.np/", r"(?:notice|news|press|suchana|content|posts)"),
    ("local", "Kathmandu Metropolitan City", "काठमाडौँ महानगरपालिका", "https://kathmandu.gov.np/", r"(?:notice|news|ward|suchana|press|post)"),
    ("local", "Lalitpur Metropolitan City", "ललितपुर महानगरपालिका", "https://lmc.gov.np/", r"(?:notice|news|ward|suchana|press)"),
]:
    try:
        r = requests.get(site_url, timeout=12, verify=False, headers=UA)
        if r.ok:
            seen = set()
            for href, text in re.findall(r'<a[^>]+href="([^"]+)"[^>]*>([\s\S]*?)</a>', r.text, re.I):
                if not re.search(kw_re, href, re.I):
                    continue
                clean = re.sub(r"<[^>]+>", " ", text)
                clean = re.sub(r"\s+", " ", clean).strip()
                full_url = urljoin(site_url, href)
                if len(clean) >= 15 and full_url not in seen and "facebook.com" not in full_url:
                    seen.add(full_url)
                    add_notice(cat, src_en, src_ne, clean, full_url, datetime.now(timezone.utc).strftime("%Y-%m-%d"))
                    if len(seen) >= 8:
                        break
    except Exception:
        pass

# 4. Nepali News RSS Feeds filtered for Gov / Nagarpalika / Ward / Province / Election updates
rss_sources = [
    ("Onlinekhabar", "अनलाइनखबर", "https://www.onlinekhabar.com/feed"),
    ("Gorkhapatra", "गोरखापत्र", "https://gorkhapatraonline.com/rss"),
    ("Setopati", "सेतोपाटी", "https://www.setopati.com/feed"),
    ("Ratopati", "रातोपाटी", "https://www.ratopati.com/feed"),
    ("Khabarhub", "खबरहब", "https://www.khabarhub.com/feed"),
]
civic_kw = re.compile(r"नगरपालिका|गाउँपालिका|महानगर|वडा|प्रदेश|निर्वाचन|सरकार|मन्त्रिपरिषद्|संसद्|स्थानीय|आयोग|municipality|ward|province|election|government", re.I)

for src_en, src_ne, rss_url in rss_sources:
    try:
        r = requests.get(rss_url, timeout=10, headers=UA)
        if r.ok:
            root = ET.fromstring(r.content)
            for item in root.findall(".//item")[:20]:
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                pub = (item.findtext("pubDate") or "").strip()
                desc = re.sub(r"<[^>]+>", " ", item.findtext("description") or "")
                if civic_kw.search(title) or civic_kw.search(desc):
                    cat = "ecn" if re.search(r"निर्वाचन|election", title, re.I) else (
                        "local" if re.search(r"नगरपालिका|गाउँपालिका|महानगर|वडा|स्थानीय|ward|municipality", title, re.I) else (
                        "province" if re.search(r"प्रदेश|province", title, re.I) else "gov"
                    ))
                    add_notice(cat, f"{src_en} (Civic Feed)", f"{src_ne} (सरकारी/स्थानीय)", title, link, pub, desc)
    except Exception:
        pass

if not notices:
    print("WARN: 0 notices fetched (offline or unreachable); keeping existing nepal-gov-notices.json/.js")
else:
    out = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "count": len(notices),
        "items": notices,
    }
    out_path = Path(r"C:\Users\HP\nitesh-paudel-site\nepal-gov-notices.json")
    out_json = json.dumps(out, ensure_ascii=False, indent=2)
    out_path.write_text(out_json, encoding="utf-8")
    Path(r"C:\Users\HP\nitesh-paudel-site\nepal-gov-notices.js").write_text("window.NEPAL_GOV_NOTICES = " + out_json + ";\n", encoding="utf-8")
    print(f"Saved nepal-gov-notices.json & .js -> {len(notices)} items")
