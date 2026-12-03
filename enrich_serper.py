#!/usr/bin/env python3
"""
Enrich no-website businesses from a CSV with public Email, Instagram, and Facebook
using Serper (google.serper.dev), outputting a clean CSV with only:
Business name, Email, Instagram, Facebook.

Features:
- Checks existing `<city>_email_leads.csv`, `<city>_instagram_leads.csv`, and
  `<city>_facebook_leads.csv` (and optional `--existing-enriched`) before every
  business so already-processed businesses are skipped without spending Serper credits.
- Deduplicates output by normalized Business name and by Email / Instagram / Facebook
  URL, and blocks shared directory emails (e.g., locallyirish.ie).
- If Serper API credits fail or run out (401/402/403/429 or credit errors), saves
  all progress collected so far cleanly and exits with a dedicated exit code (2).
"""

import argparse
import csv
import os
from pathlib import Path
import re
import sys
import time
import unicodedata
from urllib.parse import urlparse

import requests

try:
  from dotenv import load_dotenv

  load_dotenv()
except ImportError:
  pass

SERPER_URL = "https://google.serper.dev/search"
CREDIT_EXIT_CODE = 2

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
IGNORED_EMAIL_DOMAINS = (
    "example.com",
    "domain.com",
    "email.com",
    "sentry.io",
    "wixpress.com",
    "facebook.com",
    "instagram.com",
    "google.com",
    "locallyirish.ie",
    "yelp.com",
    "tripadvisor.com",
    "yellowpages.com",
    "paginasamarillas.es",
    "pagesjaunes.fr",
)

JUNK_SOCIAL_SEGMENTS = {
    "p",
    "reel",
    "reels",
    "stories",
    "explore",
    "accounts",
    "hashtag",
    "sharer",
    "sharer.php",
    "share",
    "share.php",
    "plugins",
    "dialog",
    "login",
    "privacy",
    "policies",
    "help",
    "legal",
    "about",
    "watch",
    "groups",
    "events",
    "permalink.php",
    "photo",
    "photo.php",
    "posts",
    "videos",
    "public",
    "tags",
    "marketplace",
    "search",
}


class SerperCreditError(RuntimeError):
  """Raised when Serper API key is invalid, unauthorized, or out of credits."""


def fold(text: str) -> str:
  normalized = unicodedata.normalize("NFKD", (text or "").casefold())
  return "".join(ch for ch in normalized if not unicodedata.combining(ch))


def norm_business(name: str) -> str:
  return re.sub(r"\s+", " ", fold(name)).strip()


def tokenize(text: str) -> list[str]:
  return re.findall(r"[a-z0-9]+", fold(text))


def normalize_email(val: str) -> str:
  if not val:
    return ""
  s = val.strip().lower()
  if s.startswith("mailto:"):
    s = s[7:].split("?", 1)[0].strip()
  m = EMAIL_RE.search(s)
  return m.group(0).lower() if m else ""


def clean_social_url(url: str, platform: str) -> str | None:
  """Normalize an Instagram or Facebook URL to the main profile/page URL."""
  if not url:
    return None
  s = url.strip()
  if not s.startswith(("http://", "https://")):
    if "instagram.com" in s.lower() or "facebook.com" in s.lower() or "fb.com" in s.lower():
      s = "https://" + s
    else:
      return None

  parsed = urlparse(s)
  host = (parsed.hostname or "").lower()
  segments = [seg for seg in parsed.path.split("/") if seg]
  if not segments:
    return None

  first = segments[0].lower()
  if first in JUNK_SOCIAL_SEGMENTS:
    return None
  if len(segments) >= 2 and segments[1].lower() in JUNK_SOCIAL_SEGMENTS:
    return None

  if platform == "Instagram" and (
      host == "instagram.com" or host.endswith(".instagram.com")
  ):
    handle = segments[0].lstrip("@").lower()
    return f"https://www.instagram.com/{handle}" if handle else None

  if platform == "Facebook" and (
      host in ("facebook.com", "fb.com")
      or host.endswith(".facebook.com")
      or host.endswith(".fb.com")
  ):
    if first == "profile.php" and "id=" in parsed.query:
      fb_id = parsed.query.split("id=")[1].split("&")[0]
      return (
          f"https://www.facebook.com/profile.php?id={fb_id}"
          if fb_id.isdigit()
          else None
      )
    if first == "pages" and len(segments) >= 3:
      return ("https://www.facebook.com/" + "/".join(segments[:3])).lower()
    return f"https://www.facebook.com/{segments[0]}".lower()

  return None


def serper_query(
    api_key: str, query: str, country: str = "", lang: str = "", num: int = 8
) -> list[dict]:
  """Run a Google search via Serper with retries and credit-failure detection."""
  headers = {"X-API-KEY": api_key, "Content-Type": "application/json"}
  payload: dict = {"q": query, "num": num}
  if country and len(country.strip()) == 2:
    payload["gl"] = country.strip().lower()
  if lang and len(lang.strip()) == 2:
    payload["hl"] = lang.strip().lower()

  for attempt in range(4):
    try:
      resp = requests.post(
          SERPER_URL, headers=headers, json=payload, timeout=25
      )
      if resp.ok:
        return resp.json().get("organic", [])

      body_low = (resp.text or "").lower()
      if resp.status_code in (401, 402, 403) or any(
          k in body_low
          for k in ("credit", "quota", "insufficient", "unauthorized", "limit exceeded")
      ):
        raise SerperCreditError(
            f"Serper API credit/auth failure ({resp.status_code}): {resp.text[:300]}"
        )

      if resp.status_code == 429:
        if attempt == 3:
          raise SerperCreditError(
              f"Serper API rate/credit limit ({resp.status_code}): {resp.text[:300]}"
          )
        time.sleep(2 ** (attempt + 1))
        continue

      if resp.status_code not in (500, 502, 503, 504):
        return []
    except SerperCreditError:
      raise
    except requests.RequestException:
      pass
    time.sleep(2**attempt)
  return []


def name_matches(business_name: str, text: str) -> bool:
  """Check if meaningful words from the business name appear in the search result."""
  name_tokens = [w for w in tokenize(business_name) if len(w) > 2]
  if not name_tokens:
    return False
  result_tokens = set(tokenize(text))
  compact = "".join(tokenize(text))
  hits = sum(
      1
      for w in name_tokens
      if w in result_tokens or (len(w) >= 4 and w in compact)
  )
  return (hits / len(name_tokens)) >= 0.5


def find_social(
    api_key: str,
    business_name: str,
    city: str,
    platform: str,
    country: str,
    lang: str,
) -> str:
  domain = "instagram.com" if platform == "Instagram" else "facebook.com"
  results = serper_query(
      api_key, f'"{business_name}" {city} site:{domain}', country, lang
  )
  for item in results:
    profile = clean_social_url(item.get("link", ""), platform)
    if not profile:
      continue
    combined = (
        f"{item.get('title', '')} {item.get('snippet', '')}"
        f" {urlparse(profile).path}"
    )
    if name_matches(business_name, combined):
      return profile
  return ""


def find_email(
    api_key: str, business_name: str, city: str, country: str, lang: str
) -> str:
  """Search public Google snippets for an email associated with the business."""
  query = (
      f'"{business_name}" {city} (email OR correo OR contacto OR contact OR '
      '"@gmail.com" OR "@hotmail.com" OR "@outlook.com")'
  )
  results = serper_query(api_key, query, country, lang)
  for item in results:
    combined = f"{item.get('title', '')} {item.get('snippet', '')}"
    if not name_matches(business_name, combined):
      continue
    for match in EMAIL_RE.findall(combined):
      email = match.lower()
      if not any(email.endswith(bad) for bad in IGNORED_EMAIL_DOMAINS):
        return email
  return ""


def detect_column(
    fieldnames: list[str], candidates: tuple[str, ...]
) -> str | None:
  lowered = {f.lower().strip(): f for f in fieldnames}
  for cand in candidates:
    if cand in lowered:
      return lowered[cand]
  return None


def load_existing_records(
    paths: list[Path],
) -> tuple[set[str], set[str], set[str], set[str], dict[str, dict[str, str]]]:
  """
  Load already-processed businesses and contacts from existing CSVs
  (such as `<city>_email_leads.csv`, `<city>_instagram_leads.csv`,
  `<city>_facebook_leads.csv`, and prior enriched files).
  """
  known_businesses: set[str] = set()
  known_emails: set[str] = set()
  known_instagrams: set[str] = set()
  known_facebooks: set[str] = set()
  prior_rows_by_biz: dict[str, dict[str, str]] = {}

  for path in paths:
    if not path or not path.exists():
      continue
    with open(path, mode="r", encoding="utf-8-sig", newline="") as f:
      reader = csv.DictReader(f)
      if not reader.fieldnames:
        continue
      b_col = detect_column(
          reader.fieldnames, ("business name", "name", "title", "business_name")
      )
      e_col = detect_column(reader.fieldnames, ("email", "emails", "mail"))
      ig_col = detect_column(reader.fieldnames, ("instagram", "ig"))
      fb_col = detect_column(reader.fieldnames, ("facebook", "fb"))

      for row in reader:
        raw_name = (row.get(b_col) or "").strip() if b_col else ""
        b_key = norm_business(raw_name)
        em = normalize_email(row.get(e_col) or "") if e_col else ""
        ig = (
            clean_social_url(row.get(ig_col) or "", "Instagram") or ""
            if ig_col
            else ""
        )
        fb = (
            clean_social_url(row.get(fb_col) or "", "Facebook") or ""
            if fb_col
            else ""
        )

        if b_key:
          known_businesses.add(b_key)
          existing = prior_rows_by_biz.setdefault(
              b_key,
              {
                  "Business name": raw_name,
                  "Email": "",
                  "Instagram": "",
                  "Facebook": "",
              },
          )
          if em and not existing["Email"]:
            existing["Email"] = em
          if ig and not existing["Instagram"]:
            existing["Instagram"] = ig
          if fb and not existing["Facebook"]:
            existing["Facebook"] = fb

        if em:
          known_emails.add(em)
        if ig:
          known_instagrams.add(ig.casefold())
        if fb:
          known_facebooks.add(fb.casefold())

  return (
      known_businesses,
      known_emails,
      known_instagrams,
      known_facebooks,
      prior_rows_by_biz,
  )


def write_output_csv(output_path: Path, rows: list[dict[str, str]]) -> None:
  headers = ["Business name", "Email", "Instagram", "Facebook"]
  output_path.parent.mkdir(parents=True, exist_ok=True)
  with open(output_path, mode="w", encoding="utf-8", newline="") as f:
    writer = csv.DictWriter(f, fieldnames=headers)
    writer.writeheader()
    writer.writerows(rows)


def main() -> None:
  parser = argparse.ArgumentParser(
      description=(
          "Enrich no-website businesses with Email, Instagram, and Facebook via"
          " Serper."
      )
  )
  parser.add_argument(
      "input_csv", help="Path to CSV from google-maps-scraper-kit"
  )
  parser.add_argument("--city", required=True, help="City name (e.g., Dublin)")
  parser.add_argument(
      "--country", default="", help="Optional 2-letter country code for Serper gl"
  )
  parser.add_argument(
      "--lang", default="", help="Optional 2-letter language code for Serper hl"
  )
  parser.add_argument(
      "--delay",
      type=float,
      default=0.8,
      help="Delay between API calls (seconds)",
  )
  parser.add_argument(
      "--output",
      default="enriched_no_website_leads.csv",
      help="Output CSV filename",
  )
  parser.add_argument(
      "--check-csv",
      action="append",
      default=[],
      help=(
          "Existing lead CSV(s) to check before scraping (e.g."
          " <city>_email_leads.csv). Repeatable."
      ),
  )
  args = parser.parse_args()

  api_key = os.getenv("SERPER_API_KEY", "").strip()
  if not api_key:
    sys.exit("Error: SERPER_API_KEY not found in environment or .env file.")

  output_path = Path(args.output)
  check_paths = [Path(p) for p in args.check_csv]
  if output_path.exists():
    check_paths.append(output_path)

  (
      known_businesses,
      known_emails,
      known_instagrams,
      known_facebooks,
      prior_rows_by_biz,
  ) = load_existing_records(check_paths)

  if known_businesses:
    print(
        f"Loaded {len(known_businesses)} existing businesses from check files"
        " (will skip duplicates without spending Serper credits)."
    )

  with open(args.input_csv, mode="r", encoding="utf-8-sig", newline="") as f:
    reader = csv.DictReader(f)
    if not reader.fieldnames:
      sys.exit("Error: Empty CSV file.")

    name_col = detect_column(
        reader.fieldnames, ("name", "title", "business name", "business_name")
    )
    web_col = detect_column(
        reader.fieldnames, ("website", "site", "url", "website_url")
    )

    if not name_col:
      sys.exit(
          f"Error: Could not find business name column in {reader.fieldnames}"
      )

    rows_to_process: list[dict[str, str]] = []
    seen_in_batch: set[str] = set()
    skipped_existing = 0

    for row in reader:
      website = (row.get(web_col) or "").strip() if web_col else ""
      if website:
        continue
      name = (row.get(name_col) or "").strip()
      if not name:
        continue
      b_key = norm_business(name)
      if not b_key or b_key in seen_in_batch:
        continue
      seen_in_batch.add(b_key)

      if b_key in known_businesses:
        skipped_existing += 1
        continue

      rows_to_process.append({
          "Business name": name,
          "Email": "",
          "Instagram": "",
          "Facebook": "",
      })

  print(
      f"Loaded {len(rows_to_process)} NEW businesses without a website"
      f" (skipped {skipped_existing} already in existing files)."
  )

  # Keep any prior rows from output_path so resuming never erases earlier rows
  saved_rows: list[dict[str, str]] = []
  if output_path.exists():
    for b_key, r in prior_rows_by_biz.items():
      saved_rows.append(r)

  credit_failed = False

  for idx, lead in enumerate(rows_to_process, 1):
    bname = lead["Business name"]
    b_key = norm_business(bname)
    print(f"[{idx}/{len(rows_to_process)}] Searching: {bname}")

    try:
      em = find_email(api_key, bname, args.city, args.country, args.lang)
      if em and em not in known_emails:
        lead["Email"] = em
        known_emails.add(em)
      time.sleep(args.delay)

      if not lead["Email"]:
        ig = find_social(
            api_key, bname, args.city, "Instagram", args.country, args.lang
        )
        if ig and ig.casefold() not in known_instagrams:
          lead["Instagram"] = ig
          known_instagrams.add(ig.casefold())
        time.sleep(args.delay)

      if not lead["Email"] and not lead["Instagram"]:
        fb = find_social(
            api_key, bname, args.city, "Facebook", args.country, args.lang
        )
        if fb and fb.casefold() not in known_facebooks:
          lead["Facebook"] = fb
          known_facebooks.add(fb.casefold())
        time.sleep(args.delay)

      known_businesses.add(b_key)
      saved_rows.append(lead)

      print(
          f"   -> Email: {lead['Email'] or 'None'} | "
          f"IG: {lead['Instagram'] or 'None'} | "
          f"FB: {lead['Facebook'] or 'None'}"
      )

      # Flush incrementally so progress is never lost
      write_output_csv(output_path, saved_rows)

    except SerperCreditError as exc:
      print(f"\n[STOP - SERPER CREDITS] {exc}")
      print("Saving all enriched leads collected so far before exiting...")
      credit_failed = True
      break

  write_output_csv(output_path, saved_rows)
  print(f"\nSaved {len(saved_rows)} leads to '{output_path}'.")

  if credit_failed:
    sys.exit(CREDIT_EXIT_CODE)


if __name__ == "__main__":
  main()
