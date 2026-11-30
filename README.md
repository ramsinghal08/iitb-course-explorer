# IITB course explorer

A course-picking tool for IIT Bombay students. It pulls course lists, grading
statistics and course details from ASC, merges in prerequisites, equivalent
courses and minor baskets, and builds a single-page explorer you open in a
browser.

## What you get

`asc_output/explorer_v2.html` (new design) and `asc_output/explorer.html`
(original), each a self-contained page with:

- **Courses**: filter by department, level, slot, credits, grade data, next
  semester, minor basket and prerequisites; sort by average grade, % AA,
  % fail, trend and more; open any course for term-by-term grading,
  instructors, description and prerequisites.
- **Professors**: grading stats per instructor.
- **Shortlist**: star courses to compare them and spot slot clashes.
- **My courses** (new design only): add the courses you have done and your
  programme, then filter to courses whose prerequisites you meet. Equivalent
  courses listed by ASC count as done.
- Light, dark and paper themes (new design).

Also written: `courses.csv`, `grades_by_term.csv` and `professors.csv`.

## Running it

```
pip3 install beautifulsoup4 lxml
python3 asc_grades.py --cookie "JSESSIONID=..."
```

Copy the `JSESSIONID` cookie whose Path is `/academic` from your browser after
logging in to ASC and opening Running Courses. Fetched pages are cached in
`asc_cache/` (not in this repo), so re-runs only fetch what is new.

Options: `--dept CS,EE` for some departments only, `--skip-details` to skip
credits and descriptions.

To add a new semester's grades or the next semester's course list, follow
[UPDATE_GUIDE.pdf](UPDATE_GUIDE.pdf).

## Data sources

- Course lists, grading statistics and course details: ASC (login required).
- `Prerequisite.csv`: prerequisites and equivalent courses from ASC.
- `minors.json`: minor baskets, each with its source link (department pages,
  or student sites where noted).

Grade statistics count AP and AA as 10, AB 9, BB 8, BC 7, CC 6, CD 5, DD 4,
FR and FF 0; pass/fail, audit, II, W and DX grades are left out.
