"""States and provinces, for countries whose postal addresses carry one.

A record keeps the state's code ("CA", "ON") as it keeps a country's
("US"); people read its name in their own language. The list is ISO
3166-2's first-level subdivisions (pycountry), for the countries below;
erp/static/erp/states.json is the same list for the picker
(scripts/build_city_lists.py writes it).
"""
import gettext
from functools import lru_cache

import pycountry
from django.utils.translation import get_language

# Where an address names its state or province.
STATE_COUNTRIES = ("US", "CA", "AU", "BR", "MX", "IN")


@lru_cache(maxsize=None)
def _translate(language):
    try:
        return gettext.translation("iso3166-2", pycountry.LOCALES_DIR, languages=[language]).gettext
    except OSError:
        return lambda name: name


@lru_cache(maxsize=None)
def states(country):
    """(code, English name) of `country`'s states, by name; () for a
    country whose addresses carry none."""
    country = (country or "").strip().upper()
    if country not in STATE_COUNTRIES:
        return ()
    subs = [s for s in pycountry.subdivisions.get(country_code=country) or () if not s.parent_code]
    return tuple(sorted(((s.code.split("-", 1)[1], s.name) for s in subs), key=lambda x: x[1]))


def state_name(code, country):
    """The name of `country`'s state `code`, in the reader's language; any
    other value as it is."""
    code = (code or "").strip()
    for value, name in states(country):
        if value == code.upper():
            return _translate((get_language() or "en").split("-")[0])(name)
    return code


def as_json():
    """{country: [[code, english, turkish, russian], ...]} for the picker."""
    tr, ru = _translate("tr"), _translate("ru")
    return {cc: [[code, name, tr(name) if tr(name) != name else "", ru(name) if ru(name) != name else ""]
                 for code, name in states(cc)]
            for cc in STATE_COUNTRIES}
