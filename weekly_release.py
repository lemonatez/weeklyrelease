#!/usr/bin/env python3
"""Fetch the weekly Thai comic/novel release schedule from kartoon-discovery.com.

Each book is labelled comic or novel. Limited/special-only editions are dropped.
Writes output/release_<week-start>.json (and prints it) and rebuilds output/index.json. Stdlib only.

Cron (site updates Wednesdays; run Tuesday night to catch the final version of the week):
    0 23 * * 2  cd /path/to/weeklyrelease && python3 weekly_release.py >> cron.log 2>&1
Windows Task Scheduler:
    schtasks /Create /SC WEEKLY /D TUE /ST 23:00 /TN WeeklyRelease /TR "python C:\\...\\weekly_release.py"
"""
import html
import json
import re
import sys
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

URL = "https://www.kartoon-discovery.com/sch_cartoon.php"
OUT_DIR = Path(__file__).parent / "output"

DATE_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")
RANGE_RE = re.compile(r"^(\d{1,2}/\d{1,2}/\d{4})\s*-\s*(\d{1,2}/\d{1,2}/\d{4})$")
NOVEL_RE = re.compile(r"^(นิยาย|novel|light novel)\b[\s:]*", re.I)
SPECIAL_RE = re.compile(r"limited|special|ลิมิเต็ด|สเปเชียล|box\s*set", re.I)
REMARK_RE = re.compile(r"^\(.*(regular|limited|special|edition|set).*\)$", re.I)
# A title line normally ends with a volume / completion / tag marker. One that does
# not is a title the site wrapped onto the next line with <br>.
END_RE = re.compile(
    r"(เล่ม\s*[\d\-–]+|เล่มปลาย|จบ\)?|edition>?|[\(\[]?(BL|GL)[\)\]]?|>"
    r"|\([^()]*(เล่ม|จบ|BL|GL|edition)[^()]*\))\s*$",
    re.I,
)
TRAIL_BRACKET_RE = re.compile(r"\s*[\(\[]([^()\[\]]*)[\)\]]\s*$")
EDITION_BRACKET_RE = re.compile(r"\s*[<(\[]\s*([^<>()\[\]]*edition[^<>()\[\]]*?)\s*[>)\]]", re.I)
EDITION_TRAIL_RE = re.compile(r"\s+([\w&]+(?:\s[\w&]+){0,2}\sEdition)\s*$", re.I)
VOLUME_RE = re.compile(r"\s*(เล่ม\s*[\d\-–]+|เล่มต้น\s*&\s*เล่มปลาย)\s*$")


def fetch() -> str:
    req = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0 weeklyrelease"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", errors="replace")


def iso(d: int, m: int, y: int) -> str:
    return date(y - 543 if y > 2400 else y, m, d).isoformat()  # Buddhist era -> CE


def to_lines(page: str) -> list[str]:
    """Flatten HTML to lines. Only tags break lines, so wrapped titles stay whole."""
    body = page[page.upper().find("<BODY") :]
    body = re.sub(r"<!--.*?-->|<script.*?</script>", "", body, flags=re.S | re.I)
    body = re.sub(r"\s+", " ", body)
    body = re.sub(r"<u>(.*?)</u>", lambda m: "\n@@" + re.sub(r"<[^>]+>", "", m.group(1)) + "\n", body, flags=re.I)
    body = re.sub(r"<(br|/?p|/?h\d|/?div)\b[^>]*>", "\n", body, flags=re.I)
    body = html.unescape(re.sub(r"<[^>]+>", "", body)).replace("\xa0", " ")
    lines = [re.sub(r"\s+", " ", l).strip() for l in body.split("\n")]
    return [l for l in lines if l]


def parse(lines: list[str]):
    """Return (week_start, week_end, raw books). Each book: date, publisher, raw title, remark."""
    week = (None, None)
    books, day, pub, note, last = [], None, None, "", None
    for line in lines:
        if line.startswith(("ข้อมูลจาก", ": ข้อมูลจาก")):
            break
        if m := RANGE_RE.match(line):
            week = tuple(iso(*map(int, x.split("/"))) for x in m.groups())
        elif m := DATE_RE.match(line):
            day, pub, note, last = iso(*map(int, m.groups())), None, "", None
        elif day is None or set(line) <= {"*", "-", " "}:
            continue
        elif line.startswith("@@"):
            pub, note, last = line[2:].strip(), "", None
        elif pub is None:
            continue
        elif last is None and line.startswith("("):
            note = line.strip("() ")  # e.g. "Luckpim" + "(ร้านทั่วไป)": a publisher note
        elif REMARK_RE.match(line):
            if last:
                last["remark"] += " " + line
        elif (
            last
            and not last["remark"]
            and not END_RE.search(last["title"])
            and (END_RE.search(line) or line[0] in "~-")
        ):
            last["title"] += " " + line  # title wrapped over two lines
        else:
            last = {"date": day, "publisher": pub, "note": note, "title": line, "remark": ""}
            books.append(last)
    return week[0], week[1], books


def is_special_only(book: dict) -> bool:
    """Drop limited/special editions; 'Regular & Special Set' still has a regular edition, so keep."""
    if SPECIAL_RE.search(book["title"]):
        return True
    r = book["remark"]
    return bool(SPECIAL_RE.search(r)) and not re.search(r"regular", r, re.I)


def volumes(text: str) -> list[int]:
    """'เล่ม 6-7' -> [6, 7]; 'เล่ม 3' -> [3]; 'เล่มต้น & เล่มปลาย' -> [1, 2]; none -> [1]."""
    if m := re.search(r"(\d+)\s*[-–]\s*(\d+)", text):
        a, b = int(m[1]), int(m[2])
        if a <= b < a + 100:
            return list(range(a, b + 1))
    if m := re.search(r"\d+", text):
        return [int(m[0])]
    return [1, 2] if "ปลาย" in text else [1]


def finish(book: dict) -> list[dict]:
    """Split a raw title into title / volume rows / tags / final, dropping trailing brackets."""
    raw = book["title"]
    novel = bool(NOVEL_RE.match(raw))
    raw = NOVEL_RE.sub("", raw)
    tags, final = [], False
    while m := TRAIL_BRACKET_RE.search(raw):
        note = m.group(1).strip()
        if note.upper() in ("BL", "GL"):
            tags.append(note.upper())
        elif "จบ" in note:
            final = True
        raw = raw[: m.start()]
    vol_text = ""
    if m := VOLUME_RE.search(raw):
        vol_text, raw = m.group(1), raw[: m.start()]
    vols = volumes(vol_text)
    editions = EDITION_BRACKET_RE.findall(raw)  # "<Bunko Edition>" -> title_remark
    raw = EDITION_BRACKET_RE.sub("", raw)
    if m := EDITION_TRAIL_RE.search(raw):
        editions.append(m.group(1))
        raw = raw[: m.start()]
    return [
        {
            "date": book["date"],
            "publisher": book["publisher"],
            "type": "novel" if novel else "comic",
            "title": raw.strip(),
            "title_remark": ", ".join(editions),
            "volume": v,
            "final": final and v == vols[-1],
            "tags": tags[::-1],
            "remark": book["note"],
        }
        for v in vols
    ]


def write_index() -> None:
    """Rebuild output/index.json: every week collected so far, with its release dates."""
    weeks = []
    for f in sorted(OUT_DIR.glob("release_*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        weeks.append(
            {
                "week_start": d["week_start"],
                "week_end": d["week_end"],
                "file": f.name,
                "dates": sorted({b["date"] for b in d["books"]}),
                "count": len(d["books"]),
            }
        )
    (OUT_DIR / "index.json").write_text(json.dumps({"weeks": weeks}, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    start, end, raw = parse(to_lines(fetch()))
    books = [row for b in raw if not is_special_only(b) for row in finish(b)]
    if not books:
        print("no books parsed: site layout changed?", file=sys.stderr)
        return 1
    data = {
        "source": URL,
        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "week_start": start or min(b["date"] for b in books),
        "week_end": end,
        "books": books,
    }
    text = json.dumps(data, ensure_ascii=False, indent=2)
    OUT_DIR.mkdir(exist_ok=True)
    (OUT_DIR / f"release_{data['week_start']}.json").write_text(text, encoding="utf-8")
    write_index()
    sys.stdout.reconfigure(encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
