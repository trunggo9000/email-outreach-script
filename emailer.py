#!/usr/bin/env python3
"""
Bay Area startup outreach — LinkedIn research + Gmail sending.

Workflow:
  1. python emailer.py discover
  2. python emailer.py linkedin-plan
  3. Manually research on LinkedIn Premium, paste contact into outreach_targets.csv
  4. python emailer.py preview
  5. python emailer.py send --dry-run
  6. python emailer.py send

LinkedIn is NEVER scraped automatically. You paste contacts manually.
"""

from __future__ import annotations

import argparse
import csv
import fcntl
import json
import random
import re
import smtplib
import sys
import time
from datetime import date, datetime, timezone
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote_plus, urlparse

import requests

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

CONFIG_PATH = ROOT / "info.json"
TARGETS_CSV = ROOT / "outreach_targets.csv"
DATA_TARGETS_CSV = ROOT / "data" / "outreach_targets.csv"
LINKEDIN_PLAN_CSV = ROOT / "linkedin_daily_plan.csv"
PREVIEW_CSV = ROOT / "preview_emails.csv"
SENT_LOG_PATH = ROOT / "sent_log.json"
SEND_LOCK_PATH = ROOT / ".send.lock"

TARGET_FIELDS = [
    "company",
    "website",
    "domain",
    "location",
    "linkedin_founder_search",
    "linkedin_cto_search",
    "linkedin_engineer_search",
    "linkedin_recruiter_search",
    "linkedin_school_alumni_search",
    "contact_name",
    "contact_title",
    "contact_linkedin_url",
    "email",
    "email_source",
    "email_approved",
    "subject",
    "body",
    "sent_status",
    "sent_at",
    "notes",
]

SOUTH_BAY = [
    "San Jose", "Santa Clara", "Sunnyvale", "Mountain View",
    "Palo Alto", "Cupertino", "Fremont", "Milpitas", "Campbell",
]
BAY_AREA = SOUTH_BAY + [
    "San Francisco", "Oakland", "Berkeley", "Redwood City",
    "Menlo Park", "San Mateo", "Bay Area", "Silicon Valley", "South Bay",
]

YC_BASE = "https://yc-oss.github.io/api"
YC_BATCHES = [
    "spring-2026", "winter-2026", "fall-2025", "summer-2025",
    "spring-2025", "winter-2025", "fall-2024", "summer-2024",
    "spring-2024", "winter-2024", "summer-2023", "winter-2023",
]

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", re.I)
COMPANY_SUFFIXES = (" inc", " llc", " ltd", " corp", " co", " ai", " io")

DEFAULT_SUBJECT = "Quick question - {company}"
DEFAULT_BODY = (
    "My name is {your_name} and I'm a {your_school} student studying {your_major}.\n\n"
    "{interest_line} I've worked on software projects related to {your_skills}, and I'm "
    "looking for an opportunity to contribute and learn at a startup this summer.\n\n"
    "I'd love to help however I can. I've attached my resume and would be grateful for the chance "
    "to chat if there might be a fit.\n\n"
    "Best,\n\n"
    "{your_name}\n"
    "LinkedIn: {your_linkedin}\n"
    "GitHub: {your_github}\n"
    "Website: {your_website}"
)


# ---------------------------------------------------------------------------
# Utils
# ---------------------------------------------------------------------------


def load_config() -> dict:
    with open(CONFIG_PATH) as f:
        return json.load(f)


def normalize_company_key(name: str) -> str:
    s = (name or "").lower().strip()
    s = re.sub(r"[^\w\s]", "", s)
    for suffix in COMPANY_SUFFIXES:
        if s.endswith(suffix):
            s = s[: -len(suffix)].strip()
    return re.sub(r"\s+", " ", s).strip()


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def normalize_linkedin_url(url: str) -> str:
    url = (url or "").strip().lower().split("?")[0].rstrip("/")
    if url.startswith("http://"):
        url = "https://" + url[7:]
    return url


def domain_from_website(website: str) -> str:
    if not website:
        return ""
    url = website if "://" in website else f"https://{website}"
    return urlparse(url).netloc.lower().removeprefix("www.")


def domain_from_email(email: str) -> str:
    e = normalize_email(email)
    return e.split("@", 1)[1] if "@" in e else ""


def linkedin_search(keywords: str) -> str:
    return f"https://www.linkedin.com/search/results/people/?keywords={quote_plus(keywords)}"


def is_bay_area(location: str, config: dict) -> bool:
    loc = (location or "").lower()
    cities = [c.lower() for c in config.get("primary_locations", BAY_AREA)]
    return any(c in loc for c in cities)


def is_south_bay_priority(location: str) -> bool:
    loc = (location or "").lower()
    return any(c.lower() in loc for c in SOUTH_BAY)


def load_targets() -> list[dict]:
    if not TARGETS_CSV.exists():
        raise FileNotFoundError(f"{TARGETS_CSV} not found. Run: python emailer.py discover")
    with open(TARGETS_CSV, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    for row in rows:
        for field in TARGET_FIELDS:
            row.setdefault(field, "")
    return rows


def save_targets(rows: list[dict]) -> None:
    with open(TARGETS_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=TARGET_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def load_sent_log() -> dict:
    if SENT_LOG_PATH.exists():
        with open(SENT_LOG_PATH) as f:
            return json.load(f)
    return {"sent": []}


def save_sent_log(log: dict) -> None:
    with open(SENT_LOG_PATH, "w") as f:
        json.dump(log, f, indent=2)


def sent_today_count(log: dict) -> int:
    today = date.today().isoformat()
    return sum(1 for e in log.get("sent", []) if e.get("at", "")[:10] == today)


def one_liner_from_row(row: dict) -> str:
    notes = (row.get("notes") or "").strip()
    if notes.startswith("one_liner:"):
        line = notes[10:].strip().rstrip(".")
        if len(line) > 120:
            line = line[:117].rsplit(" ", 1)[0] + "..."
        return line
    return ""


def format_one_liner_for_interest(line: str) -> str:
    """Turn YC-style one-liners into natural phrasing after 'work on'."""
    l = line.strip().rstrip(".")
    verb_map = {
        "finds": "finding", "builds": "building", "helps": "helping",
        "makes": "making", "uses": "using", "provides": "providing",
        "offers": "offering", "creates": "creating", "automates": "automating",
        "detects": "detecting", "enables": "enabling", "powers": "powering",
        "delivers": "delivering", "simplifies": "simplifying", "fixes": "fixing",
        "connects": "connecting", "manages": "managing", "runs": "running",
        "gives": "giving", "lets": "letting", "turns": "turning",
    }
    words = l.split()
    if words and words[0].lower() in verb_map:
        words[0] = verb_map[words[0].lower()]
        l = " ".join(words)
        for src, dst in verb_map.items():
            l = l.replace(f" and {src} ", f" and {dst} ")
        return l[0].lower() + l[1:] if l else l
    return l


def interest_line(row: dict) -> str:
    company = row.get("company", "")
    line = one_liner_from_row(row)
    if line and company:
        topic = format_one_liner_for_interest(line)
        return f"I came across {company} because I liked your work on {topic}."
    if company:
        return f"I came across {company} and thought what you're building was interesting."
    return "I came across your company and thought what you're building was interesting."


def template_context(row: dict, config: dict) -> dict:
    name = row.get("contact_name") or "there"
    title = row.get("contact_title") or ""
    if title and name != "there":
        name = name.split()[0] if name else "there"
    full_name = config.get("your_name", "")
    interest = interest_line(row)
    return {
        "contact_name": name,
        "company": row["company"],
        "your_name": full_name,
        "your_first_name": full_name.split()[0] if full_name else "",
        "your_school": config.get("your_school", ""),
        "your_major": config.get("your_major", ""),
        "your_skills": config.get("your_skills", "full-stack, ML/AI, and security"),
        "your_github": config.get("your_github", ""),
        "your_linkedin": config.get("your_linkedin", ""),
        "your_website": config.get("your_website", ""),
        "interest_line": interest,
        "company_hook": interest,  # legacy alias
        "company_line": interest,  # legacy alias
    }


def render_email(row: dict, config: dict) -> tuple[str, str]:
    ctx = template_context(row, config)
    subject = config.get("subject_template", DEFAULT_SUBJECT).format(**ctx)
    body = config.get("body_template", DEFAULT_BODY).format(**ctx)
    words = len(body.split())
    if words > 120:
        body = " ".join(body.split()[:118]) + "..."
    return subject, body


def is_approved(row: dict) -> bool:
    return (row.get("email_approved") or "").strip().lower() == "yes"


def convert_legacy_row(d: dict, config: dict) -> dict:
    company = d.get("company", "")
    school = config.get("linkedin_school") or config.get("your_school") or "School"
    searches = build_linkedin_searches(company, school) if company else {}
    for key, legacy in (
        ("linkedin_founder_search", "linkedin_founder_search"),
        ("linkedin_cto_search", "linkedin_hiring_manager_search"),
        ("linkedin_engineer_search", "linkedin_engineer_search"),
        ("linkedin_recruiter_search", "linkedin_recruiter_search"),
        ("linkedin_school_alumni_search", "linkedin_school_alumni_search"),
    ):
        if d.get(legacy):
            searches[key] = d[legacy]
    notes = (d.get("notes") or "").strip()
    if d.get("one_liner") and not notes.startswith("one_liner:"):
        notes = f"one_liner:{d['one_liner']}"
    return {
        "company": company,
        "website": d.get("website", ""),
        "domain": d.get("domain", "") or domain_from_website(d.get("website", "")),
        "location": d.get("location", ""),
        **searches,
        "contact_name": d.get("contact_name") or d.get("linkedin_best_contact_name", ""),
        "contact_title": d.get("linkedin_contact_role", ""),
        "contact_linkedin_url": d.get("linkedin_best_contact_url", ""),
        "email": d.get("email", ""),
        "email_source": d.get("email_source", ""),
        "email_approved": d.get("email_approved", "no"),
        "subject": d.get("subject", ""),
        "body": d.get("body", ""),
        "sent_status": d.get("sent_status", "pending"),
        "sent_at": d.get("sent_at", ""),
        "notes": notes,
    }


def mass_approve(rows: list[dict]) -> int:
    n = 0
    for row in rows:
        if not normalize_email(row.get("email", "")):
            continue
        if (row.get("sent_status") or "").lower() == "sent":
            continue
        if is_approved(row):
            continue
        row["email_approved"] = "yes"
        n += 1
    return n


def import_data_targets(config: dict) -> list[dict]:
    if not DATA_TARGETS_CSV.exists():
        raise FileNotFoundError(f"{DATA_TARGETS_CSV} not found")
    log = load_sent_log()
    sent_keys = {normalize_company_key(e["company"]) for e in log.get("sent", [])}
    sent_emails = {normalize_email(e["email"]) for e in log.get("sent", [])}
    existing = {normalize_company_key(r["company"]): r for r in load_targets()} if TARGETS_CSV.exists() else {}
    merged: dict[str, dict] = dict(existing)

    with open(DATA_TARGETS_CSV, encoding="utf-8") as f:
        for d in csv.DictReader(f):
            row = convert_legacy_row(d, config)
            key = normalize_company_key(row["company"])
            if not key or not normalize_email(row.get("email", "")):
                continue
            if key in sent_keys or normalize_email(row.get("email", "")) in sent_emails:
                row["sent_status"] = "sent"
            if key in merged:
                old = merged[key]
                for f in ("contact_name", "contact_title", "contact_linkedin_url",
                          "email", "email_source", "email_approved"):
                    if old.get(f) and not row.get(f):
                        row[f] = old[f]
                if (old.get("sent_status") or "").lower() == "sent":
                    row["sent_status"] = old["sent_status"]
                    row["sent_at"] = old.get("sent_at", "")
            merged[key] = row

    rows = list(merged.values())
    sync_sent(rows, log)
    save_targets(rows)
    return rows


def resolve_resume(config: dict) -> Optional[Path]:
    raw = config.get("resume_path")
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        p = ROOT / p
    return p if p.exists() else None


# ---------------------------------------------------------------------------
# Duplicate protection
# ---------------------------------------------------------------------------


class DuplicateGuard:
    def __init__(self, log: dict, rows: list[dict], config: dict):
        self.max_per_company = config.get("max_contacts_per_company", 1)
        self.max_per_domain = config.get("max_contacts_per_domain", 2)
        self.emails: set[str] = set()
        self.linkedin_urls: set[str] = set()
        self.company_counts: dict[str, int] = {}
        self.domain_counts: dict[str, int] = {}

        for e in log.get("sent", []):
            self._record(e.get("company", ""), e.get("email", ""), e.get("domain", ""),
                          e.get("contact_linkedin_url", ""))

        for r in rows:
            if (r.get("sent_status") or "").lower() == "sent":
                self._record(r.get("company", ""), r.get("email", ""),
                               r.get("domain", ""), r.get("contact_linkedin_url", ""))

    def _record(self, company: str, email: str, domain: str, linkedin: str) -> None:
        ck = normalize_company_key(company)
        if ck:
            self.company_counts[ck] = self.company_counts.get(ck, 0) + 1
        em = normalize_email(email)
        if em:
            self.emails.add(em)
        dom = (domain or domain_from_email(email) or "").lower()
        if dom:
            self.domain_counts[dom] = self.domain_counts.get(dom, 0) + 1
        li = normalize_linkedin_url(linkedin)
        if li and "/in/" in li:
            self.linkedin_urls.add(li)

    def check(self, row: dict) -> Optional[str]:
        ck = normalize_company_key(row.get("company", ""))
        em = normalize_email(row.get("email", ""))
        dom = (row.get("domain") or domain_from_email(em) or "").lower()
        li = normalize_linkedin_url(row.get("contact_linkedin_url", ""))

        if em and em in self.emails:
            return f"email already contacted ({em})"
        if li and "/in/" in li and li in self.linkedin_urls:
            return f"LinkedIn profile already contacted ({li})"
        if ck and self.company_counts.get(ck, 0) >= self.max_per_company:
            return f"company limit reached ({row.get('company')})"
        if dom and self.domain_counts.get(dom, 0) >= self.max_per_domain:
            return f"domain limit reached ({dom})"
        return None


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def score_company(c: dict, config: dict) -> int:
    score = 0
    loc = c.get("all_locations") or ""
    if is_south_bay_priority(loc):
        score += 50
    elif is_bay_area(loc, config):
        score += 35
    if c.get("isHiring") or c.get("is_hiring"):
        score += 40
    team = c.get("team_size") or c.get("teamSize")
    if team and team <= 50:
        score += 25
    text = ((c.get("one_liner") or "") + " " + (c.get("long_description") or "")).lower()
    for kw in config.get("interest_keywords", []):
        if kw.lower() in text:
            score += 8
    return score


def build_linkedin_searches(company: str, school: str) -> dict[str, str]:
    return {
        "linkedin_founder_search": linkedin_search(f"{company} founder cofounder"),
        "linkedin_cto_search": linkedin_search(f"{company} CTO"),
        "linkedin_engineer_search": linkedin_search(f"{company} founding engineer"),
        "linkedin_recruiter_search": linkedin_search(f"{company} recruiter talent"),
        "linkedin_school_alumni_search": linkedin_search(f"{school} {company}"),
    }


def discover(config: dict, limit: int = 500) -> list[dict]:
    print("Discovering Bay Area startups...\n")
    pool: dict[int, dict] = {}
    seen: set[int] = set()

    try:
        for c in requests.get(f"{YC_BASE}/companies/hiring.json", timeout=60).json():
            cid = c.get("id")
            if cid:
                pool[cid] = c
    except Exception as e:
        print(f"  hiring feed: {e}")

    for batch in YC_BATCHES:
        try:
            for c in requests.get(f"{YC_BASE}/batches/{batch}.json", timeout=60).json():
                cid = c.get("id")
                if cid:
                    pool[cid] = c
        except Exception as e:
            print(f"  skip {batch}: {e}")

    school = config.get("linkedin_school") or config.get("your_school") or "School"
    old = {normalize_company_key(r["company"]): r for r in load_targets()} if TARGETS_CSV.exists() else {}
    rows: list[dict] = []

    for c in pool.values():
        if c.get("status") != "Active":
            continue
        loc = c.get("all_locations") or ""
        if not is_bay_area(loc, config):
            continue
        name = c.get("name", "")
        domain = domain_from_website(c.get("website") or "")
        key = normalize_company_key(name)
        searches = build_linkedin_searches(name, school)
        row = {
            "company": name,
            "website": c.get("website") or "",
            "domain": domain,
            "location": loc,
            **searches,
            "contact_name": "",
            "contact_title": "",
            "contact_linkedin_url": "",
            "email": "",
            "email_source": "",
            "email_approved": "no",
            "subject": "",
            "body": "",
            "sent_status": "pending",
            "sent_at": "",
            "notes": f"one_liner:{c.get('one_liner') or ''}",
        }
        if key in old:
            for f in ("contact_name", "contact_title", "contact_linkedin_url",
                      "email", "email_source", "email_approved", "sent_status",
                      "sent_at", "notes", "subject", "body"):
                if old[key].get(f):
                    row[f] = old[key][f]
        rows.append((score_company(c, config), row))

    rows.sort(key=lambda x: x[0], reverse=True)
    out = [r for _, r in rows[:limit]]
    save_targets(out)
    sb = sum(1 for r in out if is_south_bay_priority(r.get("location", "")))
    print(f"Saved {len(out)} Bay Area targets → {TARGETS_CSV}")
    print(f"  South Bay priority: {sb}")
    print(f"  With manual email filled: {sum(1 for r in out if normalize_email(r.get('email','')))}")
    return out


# ---------------------------------------------------------------------------
# LinkedIn plan (manual research — no scraping)
# ---------------------------------------------------------------------------


def linkedin_plan(config: dict, limit: int = 20) -> None:
    rows = load_targets()
    log = load_sent_log()
    guard = DuplicateGuard(log, rows, config)
    plan_rows: list[dict] = []

    for row in sorted(rows, key=lambda r: is_south_bay_priority(r.get("location", "")), reverse=True):
        if row.get("email") and is_approved(row):
            continue
        if (row.get("sent_status") or "").lower() == "sent":
            continue
        if guard.check(row) and row.get("email"):
            continue
        best_url = row["linkedin_school_alumni_search"] if is_south_bay_priority(row.get("location", "")) else row["linkedin_founder_search"]
        plan_rows.append({
            "company": row["company"],
            "location": row["location"],
            "website": row["website"],
            "best_search_url": best_url,
            "founder": row["linkedin_founder_search"],
            "cto": row["linkedin_cto_search"],
            "engineer": row["linkedin_engineer_search"],
            "recruiter": row["linkedin_recruiter_search"],
            "school_alumni": row["linkedin_school_alumni_search"],
            "instructions": "Paste contact_name, contact_title, contact_linkedin_url, email, email_approved=yes into outreach_targets.csv",
        })
        if len(plan_rows) >= limit:
            break

    fields = list(plan_rows[0].keys()) if plan_rows else ["company"]
    with open(LINKEDIN_PLAN_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(plan_rows)

    print(f"=== LinkedIn Research Plan ({len(plan_rows)} companies) ===\n")
    for i, p in enumerate(plan_rows, 1):
        print(f"{i}. {p['company']} ({p['location']})")
        print(f"   Open: {p['best_search_url']}")
        print(f"   Then paste contact + email into outreach_targets.csv\n")
    print(f"Saved → {LINKEDIN_PLAN_CSV}")


# ---------------------------------------------------------------------------
# Preview & send
# ---------------------------------------------------------------------------


def prepare_send(rows: list[dict], config: dict, limit: Optional[int]) -> tuple[list[dict], list[str]]:
    log = load_sent_log()
    guard = DuplicateGuard(log, rows, config)
    selected, skipped = [], []

    for row in rows:
        if not is_approved(row):
            continue
        if (row.get("sent_status") or "").lower() == "sent":
            continue
        if not normalize_email(row.get("email", "")):
            skipped.append(f"{row.get('company')}: no email")
            continue
        reason = guard.check(row)
        if reason:
            skipped.append(f"{row.get('company')}: {reason}")
            continue
        selected.append(row)
        guard._record(row.get("company", ""), row.get("email", ""),
                        row.get("domain", ""), row.get("contact_linkedin_url", ""))
        if limit and len(selected) >= limit:
            break
    return selected, skipped


def send_smtp(config: dict, to: str, subject: str, body: str, resume: Optional[Path]) -> bool:
    msg = MIMEMultipart("mixed" if resume else "alternative")
    msg["Subject"] = subject
    msg["From"] = config["email"]
    msg["To"] = to
    if resume:
        alt = MIMEMultipart("alternative")
        alt.attach(MIMEText(body, "plain"))
        msg.attach(alt)
        with open(resume, "rb") as f:
            part = MIMEBase("application", "pdf")
            part.set_payload(f.read())
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", "attachment", filename=resume.name)
        msg.attach(part)
    else:
        msg.attach(MIMEText(body, "plain"))
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
            s.login(config["email"], config["app_password"])
            s.sendmail(config["email"], to, msg.as_string())
        return True
    except Exception as e:
        print(f"  failed: {e}")
        return False


def sleep_between(config: dict) -> None:
    time.sleep(config.get("seconds_between_emails", 3) + random.uniform(0, config.get("send_jitter_seconds", 2)))


def sync_sent(rows: list[dict], log: dict) -> int:
    by_co = {normalize_company_key(e["company"]): e for e in log.get("sent", [])}
    n = 0
    for row in rows:
        e = by_co.get(normalize_company_key(row["company"]))
        if e and (row.get("sent_status") or "").lower() != "sent":
            row["sent_status"] = "sent"
            row["sent_at"] = e.get("at", "")
            n += 1
    return n


def cmd_discover(args: argparse.Namespace) -> None:
    discover(load_config(), limit=args.limit)


def cmd_linkedin_plan(args: argparse.Namespace) -> None:
    linkedin_plan(load_config(), limit=args.limit or 20)


def cmd_preview(args: argparse.Namespace) -> None:
    config = load_config()
    rows = load_targets()
    selected, skipped = prepare_send(rows, config, args.limit)
    for row in selected:
        sub, body = render_email(row, config)
        row["subject"], row["body"] = sub, body
        for i, r in enumerate(rows):
            if r["company"] == row["company"] and r.get("email") == row.get("email"):
                rows[i] = row
    save_targets(rows)
    with open(PREVIEW_CSV, "w", newline="", encoding="utf-8") as f:
        fields = ["company", "contact_name", "email", "subject", "body"]
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for row in selected:
            sub, body = render_email(row, config)
            w.writerow({**row, "subject": sub, "body": body})
    print(f"Previewed {len(selected)} emails → {PREVIEW_CSV}")
    if skipped:
        print(f"Skipped {len(skipped)}: {skipped[:5]}{'...' if len(skipped)>5 else ''}")


def cmd_import_data(args: argparse.Namespace) -> None:
    config = load_config()
    rows = import_data_targets(config)
    approved = mass_approve(rows) if args.mass else 0
    if approved:
        save_targets(rows)
    print(f"Imported {len(rows)} targets → {TARGETS_CSV}")
    if approved:
        print(f"  Mass-approved {approved} emails")


def cmd_send(args: argparse.Namespace) -> None:
    config = load_config()
    if args.import_data and DATA_TARGETS_CSV.exists():
        rows = import_data_targets(config)
    else:
        rows = load_targets()
    if args.mass:
        n = mass_approve(rows)
        if n:
            save_targets(rows)
            print(f"Mass-approved {n} emails")
    log = load_sent_log()
    n = sync_sent(rows, log)
    if n:
        save_targets(rows)

    max_day = config.get("max_emails_per_day", 500)
    max_run = config.get("max_emails_per_run", 100)
    max_fail = config.get("max_failures_per_run", 3)
    today = sent_today_count(log)
    remaining = max(0, max_day - today)
    if remaining == 0:
        print(f"Daily limit reached ({max_day})")
        return

    run_limit = min(max_run, remaining)
    if args.limit:
        run_limit = min(run_limit, args.limit)

    selected, skipped = prepare_send(rows, config, run_limit)
    if not selected:
        print("No approved emails ready.")
        print("Fill contact + email + email_approved=yes in outreach_targets.csv")
        return

    resume = resolve_resume(config)
    print(f"{'DRY RUN — ' if args.dry_run else ''}{len(selected)} emails ({today}/{max_day} sent today)")

    if args.dry_run:
        for i, row in enumerate(selected, 1):
            sub, body = render_email(row, config)
            print(f"\n[{i}] {row['company']} → {row['email']} ({row.get('contact_name')})")
            print(f"Subject: {sub}\n{body}\n({len(body.split())} words)")
        return

    with open(SEND_LOCK_PATH, "w") as lf:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another send is running.")
            return

        sent = failed = consec = 0
        for i, row in enumerate(selected, 1):
            log = load_sent_log()
            if DuplicateGuard(log, rows, config).check(row):
                print(f"skip {row['company']}: duplicate")
                continue
            to = normalize_email(row["email"])
            sub, body = render_email(row, config)
            print(f"[{i}/{len(selected)}] {row['company']} → {to}")
            entry = {
                "company": row["company"],
                "company_key": normalize_company_key(row["company"]),
                "domain": row.get("domain") or domain_from_email(to),
                "email": to,
                "contact_name": row.get("contact_name", ""),
                "contact_linkedin_url": row.get("contact_linkedin_url", ""),
                "at": datetime.now(timezone.utc).isoformat(),
            }
            log.setdefault("sent", []).append(entry)
            save_sent_log(log)
            if send_smtp(config, to, sub, body, resume):
                row["sent_status"] = "sent"
                row["sent_at"] = entry["at"]
                row["subject"], row["body"] = sub, body
                for j, r in enumerate(rows):
                    if r["company"] == row["company"] and normalize_email(r.get("email")) == to:
                        rows[j] = row
                save_targets(rows)
                sent += 1
                consec = 0
                if i < len(selected):
                    sleep_between(config)
            else:
                log["sent"].pop()
                save_sent_log(log)
                failed += 1
                consec += 1
                if consec >= max_fail:
                    print(f"Stopping after {consec} failures")
                    break
        print(f"\nDone: {sent} sent, {failed} failed")
    try:
        SEND_LOCK_PATH.unlink(missing_ok=True)
    except OSError:
        pass


def cmd_status(_: argparse.Namespace) -> None:
    config = load_config()
    log = load_sent_log()
    rows = load_targets() if TARGETS_CSV.exists() else []
    approved = sum(1 for r in rows if is_approved(r))
    pending = sum(1 for r in rows if is_approved(r) and (r.get("sent_status") or "").lower() != "sent")
    with_contact = sum(1 for r in rows if r.get("contact_linkedin_url"))
    print("=== Outreach Status ===")
    print(f"Targets: {len(rows)}")
    print(f"With LinkedIn contact URL: {with_contact}")
    print(f"Approved emails: {approved} ({pending} pending send)")
    print(f"Sent total: {len(log.get('sent', []))}")
    print(f"Sent today: {sent_today_count(log)} / {config.get('max_emails_per_day', 500)}")
    print("\nRecent sends:")
    for e in log.get("sent", [])[-10:]:
        print(f"  {e['company']} → {e.get('contact_name') or e['email']} ({e['at'][:10]})")


def main() -> None:
    parser = argparse.ArgumentParser(description="Bay Area startup outreach (LinkedIn + Gmail)")
    sub = parser.add_subparsers(dest="command", required=True)

    d = sub.add_parser("discover", help="Discover Bay Area startups")
    d.add_argument("--limit", type=int, default=500)
    d.set_defaults(func=cmd_discover)

    lp = sub.add_parser("linkedin-plan", help="Daily LinkedIn research plan (manual)")
    lp.add_argument("--limit", type=int, default=20)
    lp.set_defaults(func=cmd_linkedin_plan)

    p = sub.add_parser("preview", help="Preview approved emails")
    p.add_argument("--limit", type=int, default=None)
    p.set_defaults(func=cmd_preview)

    idp = sub.add_parser("import-data", help="Import targets from data/outreach_targets.csv")
    idp.add_argument("--mass", action="store_true", help="Auto-approve rows with email")
    idp.set_defaults(func=cmd_import_data)

    s = sub.add_parser("send", help="Send via Gmail SMTP")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--limit", type=int, default=None)
    s.add_argument("--mass", action="store_true", help="Auto-approve unsent rows with email")
    s.add_argument("--import-data", action="store_true", help="Refresh from data/outreach_targets.csv first")
    s.set_defaults(func=cmd_send)

    sub.add_parser("status", help="Outreach status").set_defaults(func=cmd_status)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
