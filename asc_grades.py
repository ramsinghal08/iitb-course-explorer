#!/usr/bin/env python3
"""
ASC course and grading explorer for IIT Bombay.

Pulls from ASC, for every department:
  * running course lists (names, slots, instructors, category) for the
    upcoming semester and the past terms below
  * grading statistics for every course in every past term
  * course details (credits, L T P S, half semester, description)
and merges in prerequisites, equivalents and minor baskets from the bundled
Prerequisite.csv and minors.json.

Outputs go to ./asc_output/
  explorer.html          the web app, open it in any browser
  courses.csv            one row per course
  grades_by_term.csv     one row per course, term and section
  professors.csv         one row per instructor

Everything fetched is cached in ./asc_cache/ so re-runs only fetch what is
missing.

Usage:
  pip3 install beautifulsoup4 lxml
  python3 asc_grades.py --cookie "JSESSIONID=..."
  python3 asc_grades.py --cookie "..." --dept CS,EE,HS
  python3 asc_grades.py --cookie "..." --skip-details   (faster, no credits or descriptions)
"""
import argparse
import csv
import json
import os
import re
import sys
import threading
import time
from statistics import pstdev
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

from bs4 import BeautifulSoup

try:
    import lxml  # noqa: F401  ASC pages have unclosed tags, lxml repairs them
    PARSER = "lxml"
except ImportError:
    PARSER = "html5lib"
    try:
        import html5lib  # noqa: F401
    except ImportError:
        sys.exit("Please run:  pip3 install lxml")

# ------------------------------------------------------------------ config
# ASC terms are (academic year start, semester). Semester 1 is Autumn,
# 2 is Spring. So (2024, 2) is Spring 2024-25, i.e. Jan to Apr 2025.
PAST_TERMS = [("2024", "1"), ("2024", "2"), ("2025", "1"), ("2025", "2")]
TARGET_TERM = ("2026", "2")  # Spring 2026-27, the semester you are choosing for

BASE = "https://asc.iitb.ac.in/academic"
RUNNING_URL = BASE + "/utility/RunningCourses.jsp"
GRADES_URL = BASE + "/Grading/statistics/gradstatforcrse.jsp"
DETAIL_URL = BASE + "/CourseRegistration/Common/crsedetail.jsp"
DEFAULT_GRADES_REFERER = BASE + "/Grading/statistics/gradstatistics.jsp"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")

CACHE = "asc_cache"
OUT = "asc_output"
WORKERS = 4          # parallel requests, kept low to be gentle on ASC
DELAY = 0.3          # seconds each worker waits between requests

DEPTS = [
    ("AE,AES", "Aerospace Engineering"),
    ("BS,BT,BM,BB,BBS", "Biosciences and Bioengineering"),
    ("CE,CES", "Civil Engineering"),
    ("CH,CHS", "Chemistry"),
    ("CL,CLS", "Chemical Engineering"),
    ("CM,CMS", "Centre for Climate Studies"),
    ("CS,CSS", "Computer Science and Engineering"),
    ("DH", "Koita Centre for Digital Health"),
    ("DS", "Centre for Machine Intelligence and Data Science"),
    ("EC", "Economics"),
    ("EE,EES", "Electrical Engineering"),
    ("EN,ENS", "Energy Science and Engineering"),
    ("ENT", "Desai Sethi School of Entrepreneurship"),
    ("ES,ESS", "Environmental Science and Engineering"),
    ("ET,ETS", "Centre for Educational Technology"),
    ("GNR,NR", "Centre of Studies in Resources Engineering"),
    ("GS,GP,GSS", "Earth Sciences"),
    ("HS,HSS", "Humanities and Social Sciences"),
    ("ID,DE,DEP", "IDC School of Design"),
    ("IE,IES", "Industrial Engineering and Operations Research"),
    ("MA,SI,MAS", "Mathematics"),
    ("ME,MES", "Mechanical Engineering"),
    ("MG,MGT,MNG,SOM,IWE,MGS", "SJM School of Management"),
    ("MM,MMS", "Metallurgical Engineering and Materials Science"),
    ("MS", "Makerspace"),
    ("PH,PHS", "Physics"),
    ("PS,PSS", "Ashank Desai Centre for Policy Studies"),
    ("SC,SCS", "Centre for Systems and Control"),
    ("TD,TDE,TDO", "Centre for Technology Alternatives for Rural Areas"),
]

GRADES = ["AP", "AA", "AB", "AC", "AD", "BB", "BC", "BD", "CC", "CD", "DD",
          "FR", "FF", "PP", "NP", "DX", "DR", "II", "W", "AU", "PD", "NC"]
GRADE_POINTS = {"AP": 10, "AA": 10, "AB": 9, "BB": 8, "BC": 7, "CC": 6,
                "CD": 5, "DD": 4, "FR": 0, "FF": 0}
FAIL = {"FR", "FF"}
GRADE_RE = re.compile(r"\b(" + "|".join(GRADES) + r")\b\s+(\d+)")


def join_names(values):
    """Merge instructor strings from several sections without repeats."""
    out = []
    for v in values:
        for n in v.split(", "):
            if n and n not in out:
                out.append(n)
    return ", ".join(out)


def term_label(year, sem):
    y = int(year)
    name = {"1": "Autumn", "2": "Spring", "3": "Summer"}.get(sem, "Sem" + sem)
    return f"{name} {y}-{str(y + 1)[2:]}"


# ------------------------------------------------------------------ http
class ASC:
    """Small HTTP helper with a disk cache. A single "invalid access" page can
    happen for an odd course code, so the run only stops when several bad
    pages arrive in a row, which means the session really expired."""
    MAX_BAD_IN_A_ROW = 8

    def __init__(self, cookie, referer):
        self.cookie = cookie
        self.referer = referer
        self.bad_streak = 0
        self.lock = threading.Lock()

    def get(self, url, params, referer, cache_file, valid=None, refresh=False):
        """refresh=True always asks ASC again (used for the upcoming
        semester's course list, which keeps changing) and falls back to the
        saved copy only if the new fetch fails."""
        path = os.path.join(CACHE, cache_file)
        cached = None
        if os.path.exists(path) and os.path.getsize(path) > 0:
            with open(path, encoding="utf-8", errors="replace") as f:
                cached = f.read()
            if not refresh:
                return cached
        full = url + "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(full, headers={
            "Cookie": self.cookie, "User-Agent": UA, "Referer": referer,
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        })
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                html = r.read().decode("utf-8", "replace")
        except Exception:
            if cached is not None:
                return cached
            raise
        time.sleep(DELAY)
        if looks_logged_out(html):
            with self.lock:
                self.bad_streak += 1
                if self.bad_streak >= self.MAX_BAD_IN_A_ROW:
                    raise SessionError("ASC keeps returning invalid access")
            return cached or ""
        with self.lock:
            self.bad_streak = 0
        if valid and not valid(html):
            with open(os.path.join(CACHE, "_debug_last_bad_page.html"), "w",
                      encoding="utf-8") as f:
                f.write(html)
            return cached if cached is not None else html
        with open(path, "w", encoding="utf-8") as f:
            f.write(html)
        return html


class SessionError(Exception):
    pass


def looks_logged_out(html):
    low = html.lower()
    return ("invalid access" in low or "sso.iitb.ac.in" in low
            or "session expired" in low or "name=\"password\"" in low
            or ("http-equiv=\"refresh\"" in low and "acadmenu" in low))


def safe(s):
    return re.sub(r"[^A-Za-z0-9]", "_", s)


def norm_code(code):
    return re.sub(r"\s+", "", code).upper()


# ------------------------------------------------------------------ running courses
def clean_instr(raw):
    if not raw:
        return ""
    out = []
    for p in re.split(r"\s(?=[IAC]\s*-\s)", raw):
        p = re.sub(r"^[IAC]\s*-\s*", "", p).strip()
        p = re.sub(r"\s+", " ", p)
        if p and p not in out:
            out.append(p)
    return ", ".join(out)


RUN_FIELDS = {
    "type": ["type"], "code": ["course code"], "name": ["course name"],
    "ctype": ["course type"], "category": ["content category", "category"],
    "instructors": ["instructor"], "slot": ["slot"], "division": ["division"],
}


def parse_running(html):
    """Finds the table whose header row has Course Code and Course Name and
    reads rows by column name, so small layout changes do not break it."""
    soup = BeautifulSoup(html, PARSER)
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        header, idx = None, {}
        for i, tr in enumerate(rows):
            cells = [c.get_text(" ", strip=True).lower()
                     for c in tr.find_all(["td", "th"], recursive=False)]
            if "course code" in cells and "course name" in cells:
                header = i
                for field, keys in RUN_FIELDS.items():
                    for j, c in enumerate(cells):
                        if any(c == k or (k != "type" and k in c) for k in keys):
                            idx.setdefault(field, j)
                break
        if header is None or "code" not in idx:
            continue
        out = []
        for tr in rows[header + 1:]:
            t = [c.get_text(" ", strip=True)
                 for c in tr.find_all(["td", "th"], recursive=False)]
            if len(t) <= idx["code"] or not re.match(r"^[A-Z]{2,4}\s?\d", t[idx["code"]]):
                continue
            g = lambda f: t[idx[f]] if f in idx and idx[f] < len(t) else ""
            out.append({
                "type": g("type").lower() or "timetable", "code": g("code"),
                "name": g("name"), "ctype": g("ctype"),
                "category": g("category").rstrip("."),
                "instructors": clean_instr(g("instructors")),
                "slot": g("slot").split(" ")[0] if g("slot") else "",
                "division": g("division") or "ALL",
            })
        if out:
            return out
    return []


def fetch_running(asc, year, sem, depts, refresh=False, published=None):
    """Returns {code_norm: info} where info has name, dept, category, slot and
    a per-division instructor map. If `published` is a set, the names of the
    departments whose list is out are added to it."""
    courses = {}
    for deptcd, dname in depts:
        try:
            html = asc.get(RUNNING_URL,
                           {"deptcd": deptcd, "year": year, "semester": sem},
                           BASE + "/utility/allDept.jsp",
                           f"running_{safe(deptcd)}_{year}_{sem}.html",
                           valid=lambda h: bool(parse_running(h)),
                           refresh=refresh)
        except SessionError:
            raise
        except Exception as e:
            print(f"   ! {deptcd} {term_label(year, sem)} failed: {e}",
                  file=sys.stderr)
            continue
        rows = parse_running(html)
        if rows and published is not None:
            published.add(dname)
        for r in rows:
            if r["type"] not in ("timetable", ""):
                continue
            k = norm_code(r["code"])
            c = courses.setdefault(k, {
                "code": r["code"], "name": r["name"], "dept": dname,
                "category": r["category"], "ctype": r["ctype"],
                "slots": [], "instructors": {},
            })
            if r["slot"] and r["slot"] not in c["slots"]:
                c["slots"].append(r["slot"])
            if r["instructors"]:
                c["instructors"][r["division"]] = r["instructors"]
    return courses


# ------------------------------------------------------------------ grades
def parse_grades(html):
    txt = re.sub(r"\s+", " ",
                 BeautifulSoup(html, PARSER).get_text(" ", strip=True))
    if "Total Grades Given" not in txt:
        if re.search(r"is NOT offered", txt):
            return "NOT_OFFERED", []
        return "NO_DATA", []
    parts = re.split(r"Total Grades Given for(?: section)?\s*"
                     r"([A-Za-z0-9]*)\s*are\s+(\d+)", txt)
    out, seen, i = [], set(), 1
    while i + 1 < len(parts):
        sec = parts[i].strip() or "ALL"
        total = int(parts[i + 1])
        body = parts[i + 2] if i + 2 < len(parts) else ""
        counts = {g: int(n) for g, n in GRADE_RE.findall(body)}
        if (sec, total) not in seen:
            seen.add((sec, total))
            out.append((sec, total, counts))
        i += 3
    # The unlabelled block usually holds the students with no section, so it
    # is kept alongside the sections. Only when it equals the sum of the
    # sections is it an overall total, and then it is dropped so students
    # are not double counted.
    sections = [s for s in out if s[0] != "ALL"]
    unlabelled = [s for s in out if s[0] == "ALL"]
    if sections and unlabelled and \
            sum(s[1] for s in unlabelled) == sum(s[1] for s in sections):
        out = sections
    return "HAS_DATA", out


def stats(counts):
    graded = sum(counts.get(g, 0) for g in GRADE_POINTS)
    if graded == 0:
        return {"graded": 0, "avg_gp": None, "pct_AA": None,
                "pct_AB_plus": None, "pct_fail": None}
    pts = sum(GRADE_POINTS[g] * counts.get(g, 0) for g in GRADE_POINTS)
    aa = counts.get("AA", 0) + counts.get("AP", 0)
    return {
        "graded": graded,
        "avg_gp": round(pts / graded, 2),
        "pct_AA": round(100 * aa / graded, 1),
        "pct_AB_plus": round(100 * (aa + counts.get("AB", 0)) / graded, 1),
        "pct_fail": round(100 * sum(counts.get(g, 0) for g in FAIL) / graded, 1),
    }


# ------------------------------------------------------------------ course details
DETAIL_KEYS = ["Total Credits", "Type", "Lecture", "Tutorial", "Practical",
               "Selfstudy", "Half Semester", "Description"]


def parse_detail(html):
    if not html:
        return None
    soup = BeautifulSoup(html, PARSER)
    kv, extra = {}, {}
    for tr in soup.find_all("tr"):
        cells = tr.find_all(["td", "th"])
        if len(cells) != 2:
            continue
        k = cells[0].get_text(" ", strip=True)
        v = cells[1].get_text("\n" if k == "Description" else " ", strip=True)
        if k in DETAIL_KEYS:
            kv[k] = v
        elif re.search(r"pre-?req|equivalen", k, re.I) and v:
            extra[k] = v
    if "Total Credits" not in kv:
        return None

    def num(key):
        x = (kv.get(key) or "").strip()
        return float(x) if re.fullmatch(r"\d+(\.\d+)?", x) else None

    desc = (kv.get("Description") or "").replace("\ufffd", "")
    desc = re.sub(r"[ \t]+", " ", desc)
    desc = re.sub(r"\n\s*\n+", "\n\n", desc).strip()
    return {"credits": num("Total Credits"), "ctype": kv.get("Type", "").strip(),
            "L": num("Lecture"), "T": num("Tutorial"), "P": num("Practical"),
            "S": num("Selfstudy"),
            "half": kv.get("Half Semester", "").strip().upper() in ("Y", "YES"),
            "desc": desc, "detail_prereq": extra}


# ------------------------------------------------------------------ bundled data
def clean_expr(raw):
    expr = " ".join((raw or "").split())
    expr = re.sub(r"(\d)(OR|AND)\b", r"\1 \2", expr)
    return re.sub(r"\b(OR|AND)([A-Z]{2,4}\s?\d)", r"\1 \2", expr)


def split_programs(raw):
    return [p.strip(" -\t") for p in (raw or "").splitlines() if p.strip(" -\t")]


def dept_scope(raw):
    low = (raw or "").lower()
    if low.startswith("other than"):
        return "other"
    if low.startswith("self"):
        return "self"
    return "all"


def load_equivalents(path):
    """Equivalent-course table for the explorer, read literally, one row at a
    time: "X = A OR B" means X counts as done if A or B was done ("any");
    "X = A AND B" means A and B together count as X ("all"). Rows are not
    chained, so courses listed for the same X are not made equivalent to each
    other. ASC lists the reverse direction as its own row when it applies."""
    rows = []
    if not os.path.exists(path):
        return {"rows": rows}
    code_re = r"[A-Z]{2,4}\s?\d{3,4}[A-Z]?"
    with open(path, encoding="utf-8", errors="replace") as f:
        for r in csv.DictReader(f):
            if not (r.get("Type") or "").strip().lower().startswith("equiv"):
                continue
            x = norm_code(r.get("CourseCode", ""))
            expr = clean_expr(r.get("Courses"))
            # only clean "A OR B" / "A AND B" lists are used; garbled rows
            # (codes run together, stray text) are skipped, not guessed at
            toks = re.findall(code_re + r"|\bAND\b|\bOR\b|\S+", expr)
            if not toks or any(t not in ("AND", "OR") and not re.fullmatch(code_re, t)
                               for t in toks[0::2]) \
                    or any(t not in ("AND", "OR") for t in toks[1::2]) \
                    or len(toks) % 2 == 0:
                continue
            others = [norm_code(c) for c in toks[0::2]]
            if not x or not others:
                continue
            ops = set(toks[1::2])
            if ops == {"AND"}:
                row = {"code": x, "all": others}
            elif ops <= {"OR"}:
                row = {"code": x, "any": [o for o in others if o != x]}
            else:
                continue  # mixed AND/OR equivalences are not guessed at
            if row not in rows:
                rows.append(row)
    return {"rows": rows}


def load_prereqs(path):
    out = {}
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8", errors="replace") as f:
        for r in csv.DictReader(f):
            code = norm_code(r.get("CourseCode", ""))
            if not code:
                continue
            e = out.setdefault(code, {"prereq": [], "equiv": [], "consent": "",
                                      "remarks": [], "rules": []})
            typ = (r.get("Type") or "").strip().lower()
            expr = clean_expr(r.get("Courses"))
            consent = (r.get("InstructorConsent") or "").strip()
            remark = " ".join((r.get("Remark") or "").split())
            key = "prereq" if typ.startswith("prereq") else (
                "equiv" if typ.startswith("equiv") else None)
            if key and expr and expr not in e[key]:
                e[key].append(expr)
            if typ.startswith("prereq"):
                # each ASC row applies to particular programmes and to the
                # offering department, other departments, or everyone
                rule = {"expr": expr, "programs": split_programs(
                            r.get("Applicable forprogram(s)")),
                        "depts": dept_scope(r.get("Applicable forDepartment(s)")),
                        "consent": consent}
                if rule not in e["rules"]:
                    e["rules"].append(rule)
            if typ.startswith("prereq") and consent:
                rank = {"Required": 2, "Conditional": 1}.get(consent, 0)
                cur = {"Required": 2, "Conditional": 1}.get(e["consent"], 0)
                if rank >= cur:
                    e["consent"] = consent
            if remark and remark not in e["remarks"]:
                e["remarks"].append(remark)
    return out


def load_minors(path):
    """Each minor has a basket of codes, optional compulsory codes, and
    optional patterns for open rules such as "any IE course" or "any MM
    course at 3xx level or above". A minor with status "na" has no verified
    basket; it is listed but tags no course."""
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for m in json.load(f):
            codes = []
            for entry in m.get("basket", []):
                c = norm_code(entry.split(":", 1)[0])
                if c and c not in codes:
                    codes.append(c)
            patterns = [{**p, "prefix": p["prefix"].upper(),
                         "exclude": {norm_code(x) for x in p.get("exclude", [])}}
                        for p in m.get("patterns", [])]
            out.append({"label": m.get("label") or m["department"]["name"],
                        "status": m.get("status", "official"),
                        "codes": codes,
                        "compulsory": [norm_code(c) for c in m.get("compulsory", [])],
                        "patterns": patterns,
                        "rules": m.get("rules", ""),
                        "sources": m.get("sources", []),
                        "updated": m.get("updated", "")})
    out.sort(key=lambda x: x["label"].lower())
    return out


def minor_match(minor, code):
    """How a course counts towards a minor: "compulsory", "basket", "rule"
    (only through an open pattern), or None."""
    if minor["status"] == "na":
        return None
    k = norm_code(code)
    if k in minor["compulsory"]:
        return "compulsory"
    if k in minor["codes"]:
        return "basket"
    lvl = level_of(k)
    for p in minor["patterns"]:
        if prefix_of(k) != p["prefix"] or k in p["exclude"]:
            continue
        if p.get("minLevel") and (lvl is None or lvl < p["minLevel"]):
            continue
        if p.get("maxLevel") and (lvl is None or lvl > p["maxLevel"]):
            continue
        return "rule"
    return None


# ------------------------------------------------------------------ helpers
def run_pool(jobs, fn, label):
    results, failed = {}, 0
    if not jobs:
        return results
    print(f"{label}: {len(jobs)} pages (cached ones are instant)")
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(fn, j): j for j in jobs}
        done = 0
        for f in as_completed(futs):
            j = futs[f]
            try:
                results[j] = f.result()
            except SessionError:
                ex.shutdown(cancel_futures=True)
                sys.exit("\nASC stopped accepting the session. Log in again, copy "
                         "a fresh /academic JSESSIONID and re-run. Everything "
                         "fetched so far is cached.")
            except Exception as e:
                failed += 1
                if failed <= 5:
                    print(f"   ! {j}: {e}", file=sys.stderr)
            done += 1
            if done % 200 == 0 or done == len(jobs):
                print(f"   {done}/{len(jobs)}")
    if failed:
        print(f"   {failed} failed, re-run later to retry just those")
    return results


def median_gp(counts):
    vals = []
    for g, p in GRADE_POINTS.items():
        vals += [p] * counts.get(g, 0)
    if not vals:
        return None
    vals.sort()
    n = len(vals)
    return float(vals[n // 2]) if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2


def level_of(code):
    m = re.search(r"(\d)\d\d", code)
    return int(m.group(1)) * 100 if m else None


def prefix_of(code):
    m = re.match(r"[A-Z]+", norm_code(code))
    return m.group(0) if m else ""


def split_names(s):
    return [n.strip() for n in s.split(",") if n.strip()] if s else []


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(description="IITB ASC course explorer")
    ap.add_argument("--cookie", default=os.environ.get("ASC_COOKIE"),
                    help='e.g. "JSESSIONID=ABC123" (or set ASC_COOKIE)')
    ap.add_argument("--referer", default=DEFAULT_GRADES_REFERER,
                    help="full URL of the ASC grading statistics page, only if "
                         "grade lookups come back as invalid access")
    ap.add_argument("--dept", help="only these department prefixes, e.g. CS,EE,HS")
    ap.add_argument("--codes", help='only these codes, e.g. "CS 335,HS 301"')
    ap.add_argument("--skip-details", action="store_true",
                    help="skip credits and descriptions (fewer requests)")
    args = ap.parse_args()

    if not args.cookie:
        sys.exit('Missing cookie. Pass --cookie "JSESSIONID=..." (see README.md).')
    if "=" not in args.cookie:
        args.cookie = "JSESSIONID=" + args.cookie.strip()

    os.makedirs(CACHE, exist_ok=True)
    os.makedirs(OUT, exist_ok=True)
    asc = ASC(args.cookie, args.referer)

    depts = DEPTS
    if args.dept:
        wanted = {d.strip().upper() for d in args.dept.split(",")}
        depts = [d for d in DEPTS if wanted & set(d[0].split(","))]
        if not depts:
            sys.exit("No department matched " + args.dept)

    # 1. running course lists
    try:
        print(f"Running courses, {term_label(*TARGET_TERM)}")
        # The upcoming semester's list is fetched fresh on every run, because
        # ASC publishes it department by department and keeps editing it.
        target_depts = set()
        target = fetch_running(asc, *TARGET_TERM, depts, refresh=True,
                               published=target_depts)
        past_running = {}
        for t in PAST_TERMS:
            print(f"Running courses, {term_label(*t)}")
            past_running[t] = fetch_running(asc, *t, depts)
    except SessionError:
        sys.exit("ASC did not accept the cookie. Copy the JSESSIONID whose Path "
                 "is /academic, right after opening Running Courses in ASC.")

    if not any(past_running.values()) and not target:
        dbg = os.path.join(CACHE, "_debug_last_bad_page.html")
        snippet = ""
        if os.path.exists(dbg):
            snippet = open(dbg, encoding="utf-8").read()[:400]
        sys.exit("No courses could be read from any Running Courses page.\n"
                 + (snippet or "(empty page)") +
                 "\nGrab a fresh /academic cookie, or send asc_cache/"
                 "_debug_last_bad_page.html.")

    target_published = bool(target_depts)
    if not target_published:
        print(f"\n  {term_label(*TARGET_TERM)} is not on ASC yet. Courses that ran "
              "in the same semester before are flagged as likely to run.\n")
    else:
        print(f"\n  {term_label(*TARGET_TERM)} list is out for {len(target_depts)} of "
              f"{len(depts)} departments, {len(target)} courses.\n")

    if args.codes:
        codes = {norm_code(c) for c in args.codes.split(",") if c.strip()}
    else:
        codes = set(target) | {c for r in past_running.values() for c in r}

    meta = {}
    for src in [past_running[t] for t in PAST_TERMS] + [target]:
        for k, v in src.items():
            if k in codes:
                meta[k] = {**meta.get(k, {}), **{x: v[x] for x in
                           ("code", "name", "dept", "category", "ctype")}}
    for k in codes:
        meta.setdefault(k, {"code": k, "name": "", "dept": "", "category": "",
                            "ctype": ""})

    # 2. grade statistics
    def grade_job(job):
        k, (year, sem) = job
        html = asc.get(GRADES_URL,
                       {"year": year, "semester": sem,
                        "txtcrsecode": meta[k]["code"].replace(" ", ""),
                        "submit": "SUBMIT"},
                       args.referer, f"grades_{safe(k)}_{year}_{sem}.html")
        return parse_grades(html) if html else ("NO_DATA", [])

    grades = run_pool([(k, t) for k in sorted(codes) for t in PAST_TERMS],
                      grade_job, "Grading statistics")

    # 3. course details
    details = {}
    if not args.skip_details:
        def detail_job(k):
            html = asc.get(DETAIL_URL, {"ccd": meta[k]["code"], "view": ""},
                           BASE + "/utility/RunningCourses.jsp",
                           f"detail_{safe(k)}.html")
            return parse_detail(html)
        details = run_pool(sorted(codes), detail_job, "Course details")

    here = os.path.dirname(os.path.abspath(__file__))
    prereqs = load_prereqs(os.path.join(here, "Prerequisite.csv"))
    equivalents = load_equivalents(os.path.join(here, "Prerequisite.csv"))
    program_count = {}
    for pr in prereqs.values():
        for rule in pr["rules"]:
            for prog in rule["programs"]:
                program_count[prog] = program_count.get(prog, 0) + 1
    minors = load_minors(os.path.join(here, "minors.json"))

    # 4. assemble
    terms = [term_label(*t) for t in PAST_TERMS]
    target_sem = TARGET_TERM[1]
    courses, long_rows, profs = [], [], {}
    for k in sorted(codes):
        m = meta[k]
        per_term, all_counts, term_avgs = [], {}, []
        for t in PAST_TERMS:
            status, secs = grades.get((k, t), ("NOT_FETCHED", []))
            run = past_running[t].get(k, {})
            instr_map = run.get("instructors", {})
            term_counts, sections = {}, []
            for sec, total, counts in secs:
                instr = instr_map.get(sec) or join_names(instr_map.values())
                s = stats(counts)
                sections.append({"section": sec, "instructor": instr,
                                 "total": total, "counts": counts, **s})
                long_rows.append({
                    "Course Code": m["code"], "Course Name": m["name"],
                    "Department": m["dept"], "Term": term_label(*t),
                    "Section": sec, "Instructor(s)": instr, "Total": total,
                    "Avg GP": s["avg_gp"], "% AA": s["pct_AA"],
                    "% AB or better": s["pct_AB_plus"], "% Fail": s["pct_fail"],
                    **{g: counts.get(g, "") for g in GRADES}})
                for g, n in counts.items():
                    term_counts[g] = term_counts.get(g, 0) + n
                    all_counts[g] = all_counts.get(g, 0) + n
                for name in split_names(instr):
                    p = profs.setdefault(name, {"name": name, "counts": {},
                                                "teach": []})
                    for g, n in counts.items():
                        p["counts"][g] = p["counts"].get(g, 0) + n
                    p["teach"].append({"code": m["code"], "name": m["name"],
                                       "term": term_label(*t), "section": sec,
                                       "graded": s["graded"], "avg_gp": s["avg_gp"],
                                       "pct_AA": s["pct_AA"],
                                       "pct_fail": s["pct_fail"],
                                       "counts": counts})
            ts = stats(term_counts)
            if ts["avg_gp"] is not None:
                term_avgs.append(ts["avg_gp"])
            per_term.append({"term": term_label(*t), "status": status,
                             "ran": bool(run),
                             "instructors": join_names(instr_map.values()),
                             "slots": run.get("slots", []),
                             "sections": sections, "counts": term_counts, **ts})

        overall = stats(all_counts)
        tgt = target.get(k, {})
        ran_same_sem = any(t[1] == target_sem and k in past_running[t]
                           for t in PAST_TERMS)
        # "No" only when the course's own department has published its list;
        # otherwise fall back to whether it ran in the same semester before.
        if k in target:
            nxt = "Yes"
        elif m["dept"] in target_depts:
            nxt = "No"
        else:
            nxt = "Likely" if ran_same_sem else "Unknown"
        d = details.get(k) or {}
        pr = prereqs.get(k, {})
        minor_via = {mi["label"]: how for mi in minors
                     if (how := minor_match(mi, m["code"]))}
        last_slots = next((p["slots"] for p in reversed(per_term) if p["slots"]), [])
        course = {
            "code": m["code"], "name": m["name"], "dept": m["dept"],
            "prefix": prefix_of(m["code"]), "level": level_of(m["code"]),
            "category": m["category"],
            "ctype": d.get("ctype") or m["ctype"],
            "credits": d.get("credits"), "L": d.get("L"), "T": d.get("T"),
            "P": d.get("P"), "S": d.get("S"), "half": d.get("half", False),
            "desc": d.get("desc", ""),
            "prereq": pr.get("prereq", []), "equiv": pr.get("equiv", []),
            "consent": pr.get("consent", ""), "remarks": pr.get("remarks", []),
            "prereqRules": pr.get("rules", []),
            "detailPrereq": d.get("detail_prereq", {}),
            "minors": list(minor_via), "minorVia": minor_via,
            "next": nxt, "nextSlots": tgt.get("slots", []),
            "nextInstr": join_names(tgt.get("instructors", {}).values()),
            "lastSlots": last_slots,
            "termsRun": sum(1 for p in per_term if p["ran"]),
            "termsData": len(term_avgs),
            "graded": overall["graded"], "avg": overall["avg_gp"],
            "median": median_gp(all_counts), "pctAA": overall["pct_AA"],
            "pctAB": overall["pct_AB_plus"], "pctFail": overall["pct_fail"],
            "sd": round(pstdev(term_avgs), 2) if len(term_avgs) > 1 else None,
            "trend": round(term_avgs[-1] - term_avgs[0], 2) if len(term_avgs) > 1 else None,
            "latest": term_avgs[-1] if term_avgs else None,
            "counts": all_counts, "terms": per_term,
        }
        courses.append(course)

    prof_list = []
    for p in profs.values():
        s = stats(p["counts"])
        codes_taught = sorted({x["code"] for x in p["teach"]})
        prof_list.append({"name": p["name"], "courses": codes_taught,
                          "nCourses": len(codes_taught),
                          "nTerms": len({x["term"] for x in p["teach"]}),
                          "graded": s["graded"], "avg": s["avg_gp"],
                          "pctAA": s["pct_AA"], "pctFail": s["pct_fail"],
                          "median": median_gp(p["counts"]),
                          "counts": p["counts"], "teach": p["teach"]})

    # 5. outputs
    write_csv(os.path.join(OUT, "grades_by_term.csv"),
              sorted(long_rows, key=lambda r: (r["Course Code"], r["Term"], r["Section"])))
    write_csv(os.path.join(OUT, "courses.csv"), [{
        "Course Code": c["code"], "Course Name": c["name"], "Department": c["dept"],
        "Category": c["category"], "Type": c["ctype"], "Credits": c["credits"],
        "L-T-P-S": "-".join("0" if c[x] is None else f"{c[x]:g}" for x in "LTPS"),
        "Half semester": "Yes" if c["half"] else "",
        "Next sem": c["next"], "Next sem slot": ", ".join(c["nextSlots"]),
        "Next sem instructor(s)": c["nextInstr"],
        "Prerequisites": " AND ".join(c["prereq"]),
        "Equivalents": ", ".join(c["equiv"]),
        "Instructor consent": c["consent"],
        "Minors": ", ".join(lbl + {"compulsory": " (compulsory)", "rule": " (by rule)"}
                            .get(how, "") for lbl, how in c["minorVia"].items()),
        "Students graded": c["graded"], "Avg GP": c["avg"], "Median GP": c["median"],
        "% AA": c["pctAA"], "% AB or better": c["pctAB"], "% Fail": c["pctFail"],
        "Spread across terms": c["sd"], "Trend": c["trend"],
        **{p["term"] + " avg GP": p["avg_gp"] for p in c["terms"]},
    } for c in sorted(courses, key=lambda c: c["code"])])
    write_csv(os.path.join(OUT, "professors.csv"), [{
        "Instructor": p["name"], "Courses": ", ".join(p["courses"]),
        "Terms taught": p["nTerms"], "Students graded": p["graded"],
        "Avg GP given": p["avg"], "Median GP": p["median"], "% AA": p["pctAA"],
        "% Fail": p["pctFail"]} for p in sorted(prof_list, key=lambda p: p["name"])])

    build_explorer({
        "courses": courses, "profs": prof_list, "terms": terms,
        "target": term_label(*TARGET_TERM), "targetPublished": target_published,
        "targetDepts": len(target_depts), "nDepts": len(depts),
        "equiv": equivalents,
        "programs": sorted(program_count, key=lambda p: -program_count[p]),
        "deptNames": [d[1] for d in DEPTS],
        "minors": [{"label": m["label"], "status": m["status"], "rules": m["rules"],
                    "sources": m["sources"], "updated": m["updated"],
                    "nBasket": len(m["codes"]), "hasRule": bool(m["patterns"])}
                   for m in minors],
        "generated": time.strftime("%d %b %Y, %H:%M"),
    })

    with_data = sum(1 for c in courses if c["graded"])
    print(f"\nDone. {len(courses)} courses, {with_data} with grade data, "
          f"{len(prof_list)} instructors, {sum(1 for c in courses if c['credits'] is not None)} "
          f"with course details.")
    print(f"Open {OUT}/explorer.html in your browser.")


def write_csv(path, rows):
    if not rows:
        open(path, "w").close()
        return
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def build_explorer(payload):
    """Writes explorer.html from explorer_template.html, and explorer_v2.html
    from explorer_template_v2.html (the redesigned page) when it exists."""
    here = os.path.dirname(os.path.abspath(__file__))
    blob = json.dumps(payload, separators=(",", ":")).replace("</", "<\\/")
    for tpl_name, out_name in [("explorer_template.html", "explorer.html"),
                               ("explorer_template_v2.html", "explorer_v2.html")]:
        tpl_path = os.path.join(here, tpl_name)
        if not os.path.exists(tpl_path):
            continue
        with open(tpl_path, encoding="utf-8") as f:
            tpl = f.read()
        with open(os.path.join(OUT, out_name), "w", encoding="utf-8") as f:
            f.write(tpl.replace("/*__DATA__*/null", blob))


if __name__ == "__main__":
    main()
