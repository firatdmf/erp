"""Build the city lists behind the CRM city picker from GeoNames.

    python scripts/build_city_lists.py <folder with cities5000.txt and alternateNamesV2.txt>
    python scripts/build_city_lists.py --states      # the state lists only

Writes erp/static/erp/cities/<CC>.json, one per country: a list of
[english, turkish, russian] for every town of about 5,000 people or more,
biggest first. Turkish and Russian are "" where they match the English.
The English name is what a record stores; the other two are only for
showing it in the reader's language. Data: GeoNames (CC BY 4.0).
"""
import collections
import json
import os
import sys

LANGS = ("en", "tr", "ru")


def main(src):
    out = os.path.join(os.path.dirname(__file__), "..", "erp", "static", "erp", "cities")
    os.makedirs(out, exist_ok=True)
    cities = {}
    with open(os.path.join(src, "cities5000.txt"), encoding="utf-8") as fh:
        for line in fh:
            f = line.rstrip("\n").split("\t")
            cities[f[0]] = {"name": f[1], "cc": f[8], "pop": int(f[14] or 0)}
    # Best name per language: preferred, then plain, never colloquial or historic.
    best = collections.defaultdict(dict)
    with open(os.path.join(src, "alternateNamesV2.txt"), encoding="utf-8") as fh:
        for line in fh:
            f = line.rstrip("\n").split("\t")
            gid, lang = f[1], f[2]
            if lang not in LANGS or gid not in cities:
                continue
            f += [""] * (10 - len(f))
            if f[6] == "1" or f[7] == "1":
                continue
            rank = (f[4] == "1", f[5] != "1")
            cur = best[gid].get(lang)
            if cur is None or rank > cur[0]:
                best[gid][lang] = (rank, f[3])
    by_country = collections.defaultdict(list)
    for gid, c in cities.items():
        names = {lang: v[1] for lang, v in best[gid].items()}
        en = names.get("en") or c["name"]
        tr = names.get("tr", "")
        ru = names.get("ru", "")
        by_country[c["cc"]].append((c["pop"], en, "" if tr == en else tr, "" if ru == en else ru))
    for cc, rows in by_country.items():
        rows.sort(key=lambda r: -r[0])
        seen, keep = set(), []
        for _, en, tr, ru in rows:
            if en.lower() in seen:
                continue
            seen.add(en.lower())
            keep.append([en, tr, ru])
        with open(os.path.join(out, f"{cc}.json"), "w", encoding="utf-8") as fh:
            json.dump(keep, fh, ensure_ascii=False, separators=(",", ":"))
    print(len(by_country), "countries,", sum(len(v) for v in by_country.values()), "towns")


def build_states():
    """erp/static/erp/states.json: the state lists of operating/states.py."""
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
    from operating.states import as_json
    out = os.path.join(os.path.dirname(__file__), "..", "erp", "static", "erp", "states.json")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(as_json(), fh, ensure_ascii=False, separators=(",", ":"))


if __name__ == "__main__":
    if sys.argv[1:] == ["--states"]:
        build_states()
    else:
        main(sys.argv[1])
        build_states()
