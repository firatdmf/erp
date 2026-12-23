"""Cities, as the CRM city picker offers them (erp/js/country_phone.js).

A record keeps a city's English name ("Makhachkala"); people read it in
their own language ("Махачкала", "Mahaçkale"), as they read countries.
The lists are GeoNames' towns of about 5,000 people or more, one file per
country in erp/static/erp/cities/ (built by scripts/build_city_lists.py).
A city typed that is not on its country's list is kept, and shown, as
typed.
"""
import json
import unicodedata
from functools import lru_cache
from pathlib import Path

from django.utils.translation import get_language

CITIES_DIR = Path(__file__).resolve().parent.parent / "erp" / "static" / "erp" / "cities"
# Columns of a list row after the English name.
_COLUMN = {"tr": 1, "ru": 2}


def _key(text):
    """Case- and accent-blind, with Turkish dotted/dotless i as plain i."""
    text = (text or "").strip().replace("İ", "I").replace("ı", "i").casefold()
    text = unicodedata.normalize("NFD", text)
    return "".join(ch for ch in text if not unicodedata.combining(ch))


@lru_cache(maxsize=64)
def _rows(country):
    code = (country or "").strip().upper()
    if len(code) != 2 or not code.isalpha():
        return ()
    try:
        with open(CITIES_DIR / f"{code}.json", encoding="utf-8") as fh:
            return tuple(tuple(row) for row in json.load(fh))
    except (OSError, ValueError):
        return ()


@lru_cache(maxsize=64)
def _by_english(country):
    return {_key(row[0]): row for row in _rows(country)}


@lru_cache(maxsize=64)
def _by_any_name(country):
    found = {}
    for row in _rows(country):
        for name in row:
            if name:
                found.setdefault(_key(name), row[0])
    return found


def city_name(city, country):
    """`city` (stored in English) in the reader's language; a city not on
    its country's list, as it is."""
    city = (city or "").strip()
    row = _by_english(country).get(_key(city)) if city else None
    if row is None:
        return city
    column = _COLUMN.get((get_language() or "en").split("-")[0])
    return (column and row[column]) or row[0]


def find_city(text, country):
    """The English name of the city `text` names in `country`, in any of
    the languages the list has ("Харьков", "Kharkov" → "Kharkiv"); None
    when the list has no such city."""
    return _by_any_name(country).get(_key(text)) if text else None


def place_text(city, country):
    """"Makhachkala, Russia" in the reader's language; either part alone
    when only one is known; "" for neither."""
    from operating.countries import country_name
    parts = [city_name(city, country), country_name(country)]
    return ", ".join(part for part in parts if part)


def address_lines(record, with_country=True):
    """A CRM record's postal address as the lines it is written in:
    line 1, line 2, the town line, the country (left off with
    with_country=False, for a page that prints the country itself). The town line reads
    "Irvine, CA 92614" where addresses carry a state, "45879 Gelsenkirchen"
    elsewhere. Empty parts drop out; no address at all is []."""
    from operating.countries import country_name
    from operating.states import STATE_COUNTRIES

    get = lambda field: (getattr(record, field, "") or "").strip()
    country = get("country")
    city, state, postal = city_name(get("city"), country), get("state"), get("postal_code")
    if country.upper() in STATE_COUNTRIES:
        # As posted there: the state's code ("CA"), then the postal code.
        town = ", ".join(p for p in (city, " ".join(p for p in (state.upper(), postal) if p)) if p)
    else:
        town = " ".join(p for p in (postal, city) if p)
    lines = [get("address"), get("address_line2"), town]
    if with_country:
        lines.append(country_name(country))
    return [line for line in lines if line]
