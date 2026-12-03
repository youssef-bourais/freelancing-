#!/usr/bin/env python3
"""
Fully Automated City Lead Pipeline (Single Command):
1. Starts google-maps-scraper-kit engine (`scripts/engine.py start`).
2. Asks local Ollama (`qwen2.5:7b`) for the primary spoken language and 2-letter
   language/country codes of the target city, plus local business category
   keywords in that city's language so we scrape maximum/all no-website
   businesses across the city.
3. Runs `scripts/scrape.py --no-website` (with `--grid` / `--deep-scan` and
   multi-category queries) to collect all no-website businesses in the city.
4. Before enriching any business with Serper, checks if it (or its contact) is
   already present in `<city>_email_leads.csv`, `<city>_instagram_leads.csv`, or
   `<city>_facebook_leads.csv` (and prior enriched runs) and skips duplicates.
5. If Serper API credits fail or run out, saves all leads collected so far into
   the 3 deduplicated city CSVs before exiting:
   - `<city>_email_leads.csv`
   - `<city>_instagram_leads.csv`
   - `<city>_facebook_leads.csv`
6. Stops the scraper engine (`scripts/engine.py stop`) on exit.
"""

import argparse
import csv
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import unicodedata

import requests

import urllib.request
import urllib.error
import json


try:
  from dotenv import load_dotenv

  load_dotenv()
except ImportError:
  pass

OLLAMA_CHAT_URL = "http://localhost:11434/api/chat"
SERPER_CREDIT_EXIT_CODE = 2

DEFAULT_CATEGORIES_EN = [
    "businesses",
    "restaurants",
    "cafes",
    "shops",
    "salons",
    "barbers",
    "auto repair",
    "plumbers",
    "electricians",
    "clinics",
    "gyms",
    "bakeries",
    "hotels",
    "real estate",
    "hardware stores",
]


def slugify(text: str) -> str:
  norm = unicodedata.normalize("NFKD", (text or "").casefold())
  stripped = "".join(ch for ch in norm if not unicodedata.combining(ch))
  return re.sub(r"[^a-z0-9]+", "_", stripped).strip("_")


def fold_name(text: str) -> str:
  norm = unicodedata.normalize("NFKD", (text or "").casefold())
  stripped = "".join(ch for ch in norm if not unicodedata.combining(ch))
  return re.sub(r"\s+", " ", stripped).strip()


def strip_thinking_blocks(text: str) -> str:
  cleaned = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL).strip()
  if "</think>" in cleaned:
    cleaned = cleaned.split("</think>")[-1].strip()
  return cleaned


def start_scraper_engine(scraper_dir: Path) -> None:
  """Automatically start google-maps-scraper-kit background engine."""
  engine_py = scraper_dir / "scripts" / "engine.py"
  if not engine_py.exists():
    sys.exit(f"Error: Could not find {engine_py}. Check --scraper-dir.")

  print("[Engine] Starting Google Maps scraper engine...")
  res = subprocess.run(
      [sys.executable, str(engine_py), "start"],
      cwd=str(scraper_dir),
      capture_output=True,
      text=True,
  )
  if res.stdout.strip():
    print(f"[Engine] {res.stdout.strip()}")
  if res.returncode != 0:
    err = res.stderr.strip() or res.stdout.strip()
    sys.exit(f"Error starting scraper engine (code {res.returncode}): {err}")
  time.sleep(2)


def stop_scraper_engine(scraper_dir: Path) -> None:
  """Best-effort stop of the scraper engine when the pipeline finishes."""
  engine_py = scraper_dir / "scripts" / "engine.py"
  if engine_py.exists():
    print("\n[Engine] Stopping Google Maps scraper engine...")
    subprocess.run(
        [sys.executable, str(engine_py), "stop"],
        cwd=str(scraper_dir),
        capture_output=True,
        text=True,
    )


def ask_qwen_city_info(
    city_label: str,
    model: str,
    ollama_url: str,
) -> dict:
  """
  Ask local Qwen model for:
  - spoken language name of the city
  - 2-letter ISO language code (for Google Maps / Serper `hl`)
  - 2-letter ISO country code (for Google Maps / Serper `gl`)
  - localized search queries covering major business categories in that city
  """
  prompt = (
      f"Target city: {city_label}\n"
      "Return ONLY valid JSON (no markdown, no explanation) with exact keys:\n"
      '{\n'
      '  "language": "<primary spoken language in English, e.g. Spanish, French, English, Arabic>",\n'
      '  "lang_code": "<2-letter ISO 639-1 language code, e.g. es, fr, en, ar>",\n'
      '  "country_code": "<2-letter ISO 3166-1 country code, e.g. es, fr, ie, ma, us>",\n'
      '  "queries": [\n'
      '    "<15 to 20 Google Maps search queries in the city\'s local language covering '
      'different business types in this city, e.g. restaurants, cafes, shops, salons, '
      'barbers, mechanics, plumbers, electricians, bakeries, gyms, clinics, hotels, '
      'stores, services — each including the city name>"\n'
      '  ]\n'
      '}'
  )

  payload = {
      "model": model,
      "stream": False,
      "think": False,
      "messages": [
          {
              "role": "system",
              "content": (
                  "You are a precise geographic and local-SEO assistant. "
                  "Output strictly valid JSON and nothing else."
              ),
          },
          {"role": "user", "content": prompt},
      ],
      "options": {"temperature": 0.15},
  }

  print(f"[Ollama] Detecting language & generating category queries for '{city_label}' via '{model}'...")
  try:
    resp = requests.post(ollama_url, json=payload, timeout=180)
    resp.raise_for_status()
    raw = strip_thinking_blocks((resp.json().get("message") or {}).get("content", ""))
  except requests.RequestException as exc:
    sys.exit(
        f"Error connecting to Ollama at {ollama_url}: {exc}\n"
        "Make sure Ollama is running (`ollama serve` or `systemctl start ollama`)."
    )

  fenced = re.search(r"```(?:json)?\s*(.*?)\s*```", raw, flags=re.DOTALL | re.IGNORECASE)
  if fenced:
    raw = fenced.group(1).strip()

  parsed: dict = {}
  try:
    parsed = json.loads(raw)
  except json.JSONDecodeError:
    m = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    if m:
      try:
        parsed = json.loads(m.group(0))
      except json.JSONDecodeError:
        parsed = {}

  city_short = city_label.split(",")[0].strip()
  language = str(parsed.get("language") or "English").strip()
  lang_code = re.sub(r"[^a-zA-Z]", "", str(parsed.get("lang_code") or "en")).lower()[:2] or "en"
  country_code = re.sub(r"[^a-zA-Z]", "", str(parsed.get("country_code") or "")).lower()[:2]

  raw_queries = parsed.get("queries") if isinstance(parsed.get("queries"), list) else []
  queries: list[str] = []
  seen_q: set[str] = set()
  for q in raw_queries:
    qs = str(q).strip().strip('"')
    if not qs:
      continue
    if city_short.casefold() not in qs.casefold():
      qs = f"{qs} {city_short}"
    key = qs.casefold()
    if key not in seen_q:
      seen_q.add(key)
      queries.append(qs)

  if not queries:
    queries = [f"{cat} in {city_short}" for cat in DEFAULT_CATEGORIES_EN]

  print(
      f"[Ollama] City: {city_label} | Language: {language} ({lang_code})"
      + (f" | Country code: {country_code}" if country_code else "")
      + f" | Queries: {len(queries)}"
  )
  return {
      "language": language,
      "lang_code": lang_code,
      "country_code": country_code,
      "queries": queries,
  }


def newest_scraped_csv(before_files: set[Path], scraper_dir: Path) -> Path | None:
  candidates = [
      p
      for p in scraper_dir.rglob("*.csv")
      if p.is_file()
      and p.resolve() not in before_files
      and "enriched" not in p.name
      and "_leads.csv" not in p.name
  ]
  if not candidates:
    return None
  return max(candidates, key=lambda p: p.stat().st_mtime)


def merge_raw_scraped_csvs(raw_csvs: list[Path], merged_raw_path: Path) -> int:
  """Merge multiple category/grid scraped CSVs into one deduplicated no-website CSV."""
  seen_places: set[str] = set()
  merged_rows: list[dict[str, str]] = []
  fieldnames: list[str] = []

  for path in raw_csvs:
    if not path or not path.exists():
      continue
    with open(path, mode="r", encoding="utf-8-sig", newline="") as f:
      reader = csv.DictReader(f)
      if not reader.fieldnames:
        continue
      if not fieldnames:
        fieldnames = list(reader.fieldnames)
      for row in reader:
        website = (row.get("website") or row.get("Website") or "").strip()
        if website:
          continue
        title = (row.get("title") or row.get("Business name") or row.get("name") or "").strip()
        if not title:
          continue
        pid = (row.get("place_id") or "").strip()
        addr = (row.get("address") or "").strip()
        dedupe_key = pid if pid else f"{fold_name(title)}|{fold_name(addr)}"
        if dedupe_key in seen_places:
          continue
        seen_places.add(dedupe_key)
        merged_rows.append(row)

  if not fieldnames:
    fieldnames = ["title", "phone", "emails", "website", "category", "address", "review_rating", "review_count"]

  merged_raw_path.parent.mkdir(parents=True, exist_ok=True)
  with open(merged_raw_path, mode="w", encoding="utf-8", newline="") as f:
    writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(merged_rows)

  return len(merged_rows)


def write_channel_csv(
    out_path: Path, field_name: str, rows: list[dict[str, str]]
) -> None:
  """
  Write a strictly deduplicated CSV containing only Business name and one channel column.
  Deduplicates BOTH by normalized Business name AND by normalized channel value
  (Email / Instagram URL / Facebook URL), preserving existing rows in `out_path`.
  """
  seen_names: set[str] = set()
  seen_values: set[str] = set()
  deduped: list[dict[str, str]] = []

  def add_record(name: str, val: str) -> None:
    clean_name = (name or "").strip()
    clean_val = (val or "").strip()
    if not clean_name or not clean_val:
      return
    if clean_val.casefold() in ("none", "not found", "n/a"):
      return
    n_key = fold_name(clean_name)
    v_key = clean_val.casefold().rstrip("/")
    if not n_key or not v_key:
      return
    if n_key in seen_names or v_key in seen_values:
      return
    seen_names.add(n_key)
    seen_values.add(v_key)
    deduped.append({"Business name": clean_name, field_name: clean_val})

  # 1. Load existing file first so previously saved leads are never lost or duplicated
  if out_path.exists():
    with open(out_path, mode="r", encoding="utf-8-sig", newline="") as f:
      for row in csv.DictReader(f):
        add_record(row.get("Business name") or "", row.get(field_name) or "")

  # 2. Add newly enriched rows
  for r in rows:
    add_record(r.get("Business name") or "", r.get(field_name) or "")

  out_path.parent.mkdir(parents=True, exist_ok=True)
  with open(out_path, mode="w", encoding="utf-8", newline="") as f:
    writer = csv.DictWriter(f, fieldnames=["Business name", field_name])
    writer.writeheader()
    writer.writerows(deduped)

  print(f"[Export] Wrote {len(deduped)} unique rows to '{out_path}'.")


def export_three_channel_csvs(
    enriched_csvs: list[Path], city_slug: str, out_dir: Path
) -> None:
  """Collect all enriched rows and export strictly deduplicated Email, Instagram, and Facebook CSVs."""
  all_rows: list[dict[str, str]] = []

  for path in enriched_csvs:
    if not path.exists():
      continue
    with open(path, mode="r", encoding="utf-8-sig", newline="") as f:
      for row in csv.DictReader(f):
        name = (row.get("Business name") or "").strip()
        if not name:
          continue
        all_rows.append({
            "Business name": name,
            "Email": (row.get("Email") or "").strip(),
            "Instagram": (row.get("Instagram") or "").strip(),
            "Facebook": (row.get("Facebook") or "").strip(),
        })

  print("\n[Summary] Exporting strictly deduplicated files by contact channel...")
  write_channel_csv(
      out_dir / f"{city_slug}_email_leads.csv", "Email", all_rows
  )
  write_channel_csv(
      out_dir / f"{city_slug}_instagram_leads.csv", "Instagram", all_rows
  )
  write_channel_csv(
      out_dir / f"{city_slug}_facebook_leads.csv", "Facebook", all_rows
  )



def check_serper_key_or_exit(api_key: str) -> None:
  req = urllib.request.Request(
      "https://google.serper.dev/search",
      data=json.dumps({"q": "test"}).encode("utf-8"),
      headers={
          "X-API-KEY": api_key,
          "Content-Type": "application/json",
      },
      method="POST",
  )
  try:
    with urllib.request.urlopen(req, timeout=15) as resp:
      if resp.status != 200:
        print(f"[ERROR] SERPER_API_KEY check failed with HTTP {resp.status}.")
        sys.exit(2)
  except urllib.error.HTTPError as exc:
    body = exc.read().decode("utf-8", errors="replace")[:300]
    print(
        f"[ERROR] SERPER_API_KEY is invalid or out of credits (HTTP"
        f" {exc.code}): {body}"
    )
    sys.exit(2)
  except Exception as exc:
    print(f"[ERROR] Failed to verify SERPER_API_KEY: {exc}")
    sys.exit(2)

def main() -> None:
  parser = argparse.ArgumentParser(
      description=(
          "All-in-one city automation: start engine -> detect city language &"
          " categories via Ollama -> scrape ALL no-website businesses in the"
          " city -> enrich via Serper (skipping existing leads & saving on"
          " credit errors) -> export deduplicated <city>_email_leads.csv,"
          " <city>_instagram_leads.csv, and <city>_facebook_leads.csv."
      )
  )
  parser.add_argument(
      "--city",
      required=True,
      help="Target city name (e.g., 'Dublin', 'Sevilla, Spain', 'Lyon, France').",
  )
  parser.add_argument(
      "--country-code",
      default="",
      help="Optional 2-letter country code override for Google/Serper (auto-detected if omitted).",
  )
  parser.add_argument(
      "--lang",
      default="",
      help="Optional 2-letter language code override (auto-detected via Qwen if omitted).",
  )
  parser.add_argument(
      "--depth",
      type=int,
      default=20,
      help="Scroll depth per search in scripts/scrape.py (default: 20 for maximum coverage).",
  )
  parser.add_argument(
      "--grid",
      type=int,
      default=3,
      help="Split city into N x N map tiles to bypass Google's ~120 cap (default: 3; 0 disables grid).",
  )
  parser.add_argument(
      "--no-deep-scan",
      action="store_true",
      help="Disable automatic 2x2 sub-tile splitting on saturated grid tiles.",
  )
  parser.add_argument(
      "--delay",
      type=float,
      default=0.8,
      help="Delay in seconds between Serper requests (default: 0.8).",
  )
  parser.add_argument(
      "--model",
      default="qwen2.5:7b",
      help="Local Ollama model name (default: qwen2.5:7b).",
  )
  parser.add_argument(
      "--ollama-url",
      default=OLLAMA_CHAT_URL,
      help=f"Local Ollama chat endpoint (default: {OLLAMA_CHAT_URL}).",
  )
  parser.add_argument(
      "--scraper-dir",
      default=".",
      help="Path to google-maps-scraper-kit directory (default: .).",
  )
  parser.add_argument(
      "--enrich-script",
      default="enrich_serper.py",
      help="Path to enrich_serper.py (default: enrich_serper.py).",
  )
  parser.add_argument(
      "--keep-engine",
      action="store_true",
      help="Leave the scraper engine running after the script finishes.",
  )
  parser.add_argument(
      "--output-dir",
      default=".",
      help=(
          "Directory where <city>_email_leads.csv, <city>_instagram_leads.csv,"
          " and <city>_facebook_leads.csv are saved (default: current directory)."
      ),
  )
  args = parser.parse_args()

  if not os.getenv("SERPER_API_KEY", "").strip():
    sys.exit("Error: SERPER_API_KEY is not set in environment or .env.")

  check_serper_key_or_exit(os.getenv("SERPER_API_KEY", "").strip())
  scraper_dir = Path(args.scraper_dir).resolve()
  scrape_py = scraper_dir / "scripts" / "scrape.py"
  enrich_script = Path(args.enrich_script).resolve()

  if not scrape_py.exists():
    sys.exit(f"Error: Missing {scrape_py}. Check --scraper-dir.")
  if not enrich_script.exists():
    sys.exit(f"Error: Missing {enrich_script}. Check --enrich-script.")

  city_label = args.city.strip()
  city_short = city_label.split(",")[0].strip()
  city_slug = slugify(city_short)

  work_dir = Path("pipeline_runs") / city_slug
  raw_dir = work_dir / "raw_scrapes"
  raw_dir.mkdir(parents=True, exist_ok=True)

  final_out_dir = Path(args.output_dir).resolve()
  final_out_dir.mkdir(parents=True, exist_ok=True)

  email_leads_csv = final_out_dir / f"{city_slug}_email_leads.csv"
  ig_leads_csv = final_out_dir / f"{city_slug}_instagram_leads.csv"
  fb_leads_csv = final_out_dir / f"{city_slug}_facebook_leads.csv"
  enriched_path = work_dir / f"{city_slug}_enriched.csv"
  merged_raw_csv = work_dir / f"{city_slug}_all_no_website_raw.csv"

  # 1. Ask Qwen for the city's spoken language, codes, and local category keywords
  city_info = ask_qwen_city_info(
      city_label=city_label,
      model=args.model,
      ollama_url=args.ollama_url,
  )
  lang_code = (args.lang or city_info["lang_code"] or "en").strip().lower()[:2]
  country_code = (args.country_code or city_info["country_code"] or "").strip().lower()[:2]
  queries = city_info["queries"]

  # 2. Start engine -> Scrape all categories across city grid -> Merge raw -> Enrich -> Export 3 CSVs
  start_scraper_engine(scraper_dir)
  collected_raw_csvs: list[Path] = []

  try:
    for q_idx, query in enumerate(queries, 1):
      q_slug = slugify(query)[:50]
      cached_raw = raw_dir / f"{q_idx:02d}_{q_slug}.csv"
      if cached_raw.exists() and cached_raw.stat().st_size > 0:
        print(f"[SCRAPE {q_idx}/{len(queries)}] Reusing cached '{cached_raw.name}'.")
        collected_raw_csvs.append(cached_raw)
        continue

      before_csvs = {p.resolve() for p in scraper_dir.rglob("*.csv")}
      scrape_cmd = [
          sys.executable,
          str(scrape_py),
          query,
          "--city",
          city_label,
          "--depth",
          str(args.depth),
          "--lang",
          lang_code,
          "--no-website",
          "--no-email",
          "--no-socials",
          "--out",
          str(cached_raw),
      ]
      if country_code:
        scrape_cmd.extend(["--country", country_code])
      if args.grid and args.grid > 0:
        scrape_cmd.extend(["--grid", str(args.grid)])
        if not args.no_deep_scan:
          scrape_cmd.append("--deep-scan")

      print(f"\n[SCRAPE {q_idx}/{len(queries)}] {' '.join(scrape_cmd)}")
      rc = subprocess.run(scrape_cmd, cwd=str(scraper_dir)).returncode

      if cached_raw.exists() and cached_raw.stat().st_size > 0:
        collected_raw_csvs.append(cached_raw)
      else:
        fallback_csv = newest_scraped_csv(before_csvs, scraper_dir)
        if fallback_csv and fallback_csv.exists():
          collected_raw_csvs.append(fallback_csv)
        elif rc != 0:
          print(
              f"[WARN] Scraper returned status {rc} and 0 rows for query '{query}', continuing..."
          )
          time.sleep(3)

    total_no_website = merge_raw_scraped_csvs(collected_raw_csvs, merged_raw_csv)
    print(
        f"\n[Merge] Total unique businesses WITHOUT a website in '{city_label}': {total_no_website}"
    )

    if total_no_website == 0:
      print("[WARN] No businesses without a website found to enrich.")
      export_three_channel_csvs([enriched_path], city_slug, final_out_dir)
      return

    enrich_cmd = [
        sys.executable,
        str(enrich_script),
        str(merged_raw_csv),
        "--city",
        city_short,
        "--delay",
        str(args.delay),
        "--output",
        str(enriched_path),
        "--check-csv",
        str(email_leads_csv),
        "--check-csv",
        str(ig_leads_csv),
        "--check-csv",
        str(fb_leads_csv),
    ]
    if country_code:
      enrich_cmd.extend(["--country", country_code])
    if lang_code:
      enrich_cmd.extend(["--lang", lang_code])

    print(f"\n[ENRICH] {' '.join(enrich_cmd)}")
    rc = subprocess.run(enrich_cmd).returncode

    # Always export whatever was enriched so far, even if Serper credits ran out (rc == 2)
    export_three_channel_csvs([enriched_path], city_slug, final_out_dir)

    if rc == SERPER_CREDIT_EXIT_CODE:
      sys.exit(
          "\n[STOPPED] Serper API credits ran out or failed. All leads scraped"
          " so far were saved safely. Re-run the exact same command once"
          " credits are topped up—existing businesses will be skipped automatically."
      )
    elif rc != 0:
      sys.exit(f"\n[ERROR] enrich_serper.py exited with status {rc}.")

  finally:
    if not args.keep_engine:
      stop_scraper_engine(scraper_dir)


if __name__ == "__main__":
  main()
