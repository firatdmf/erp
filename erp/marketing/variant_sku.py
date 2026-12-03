"""A variant SKU read back into what the variant is.

A variant SKU is PARENT.VALUES: the main product's SKU, a dot, then the
variant's values in their SKU spelling joined by "-" (1026.V106-320,
2086.GOLD_ECRU-320). Not every SKU spells out every value: an embroidered
N1457.G17 has a colour, fabric, yarn and width, and its SKU names only the
colourway. So a typed SKU is read from the variant it extends, when there
is one: 1026.V106-320-CRYSTAL is 1026.V106-320 with everything it is, plus
whatever CRYSTAL names. Only the parts that are left over are read value by
value, against the values the product's variants have first and the whole
catalog's after. A part with one meaning there is filled in. A part with
more than one (250 a width and a colour) is handed back with its choices,
and a part with none is handed back unread: a person says what each is.
Nothing is decided by counting uses or by attribute names.
"""
import re
from collections import Counter


_CODE_RE = re.compile(r"[^0-9A-ZĞÜŞİÖÇ]")


def sku_part(value):
    """One value in its SKU spelling: capitals with only letters and digits,
    and "_" between the parts of a combination — "silver+off white" →
    SILVER_OFFWHITE, "v-106" → V106. The goods-receipt card writes SKUs
    the same way (npAutoSku)."""
    parts = (_CODE_RE.sub("", p.upper()) for p in str(value or "").split("+"))
    return "_".join(p for p in parts if p)


def split_sku(sku):
    """("1026", ["V106", "320", "CRYSTAL"]) for "1026.V106-320-CRYSTAL";
    a SKU with no dot is all parent and no parts."""
    parent, _, rest = str(sku or "").strip().partition(".")
    return parent.strip(), [p for p in (x.strip().upper() for x in rest.split("-")) if p]


def _values_of(variant_ids):
    """{variant_id: [(name, value)]} in the order they were given."""
    from .models import ProductVariant
    through = ProductVariant.product_variant_attribute_values.through
    out = {vid: [] for vid in variant_ids}
    for vid, name, value in through.objects.filter(productvariant_id__in=variant_ids).values_list(
            "productvariant_id",
            "productvariantattributevalue__product_variant_attribute__name",
            "productvariantattributevalue__product_variant_attribute_value").order_by("pk"):
        out[vid].append((name, value))
    return out


def _catalog_values():
    """{part: [(name, value, uses)]} over every value the catalog has."""
    from django.db.models import Count
    from .models import ProductVariantAttributeValue
    out = {}
    rows = (ProductVariantAttributeValue.objects
            .annotate(uses=Count("variants"))
            .values_list("product_variant_attribute__name", "product_variant_attribute_value", "uses"))
    for name, value, uses in rows:
        part = sku_part(value)
        if part:
            out.setdefault(part, []).append((name, value, uses))
    return out


def read_variant_sku(sku):
    """What a typed variant SKU says the variant is:

        {"sku", "parent", "product": {id, title, sku} or None,
         "exists": the SKU is a variant already,
         "from": the SKU of the variant it extends, or None,
         "values": [{"attribute", "value", "part", "source", "choices"}],
         "unread": [parts nothing names],
         "ask": [parts with more than one meaning]}

    `source` is where a value came from: "variant" (the one it extends,
    or itself), "product" (another variant of the same product),
    "catalog" (any product). An unread part is also in `values`, with the
    attribute its position has on the product's other variants when they
    all agree, and its own spelling as the value, for a person to check.
    A part with more than one meaning has no attribute and lists its
    `choices` ([{"attribute", "value", "uses"}]) for a person to pick
    from; every other row has choices [].

    Rows come in the order of the typed SKU's parts; values it doesn't
    spell keep the order the variant they come from has them in."""
    from .models import Product, ProductVariant

    sku = str(sku or "").strip()
    parent, parts = split_sku(sku)
    out = {"sku": sku, "parent": parent, "product": None, "exists": False,
           "from": None, "values": [], "unread": [], "ask": []}
    if not parent:
        return out
    product = Product.objects.filter(sku__iexact=parent).order_by("id").first()
    if product is not None:
        out["product"] = {"id": product.pk, "title": product.title, "sku": product.sku}

    siblings = list(ProductVariant.objects.filter(product=product)
                    .exclude(variant_sku__isnull=True)
                    .values_list("pk", "variant_sku")) if product else []
    values = _values_of([pk for pk, _ in siblings])

    # The SKU is a variant already: it is what it is.
    same = next((pk for pk, s in siblings if s.strip().upper() == sku.upper()), None)
    if same is not None:
        out["exists"] = True
        out["from"] = sku
        out["values"] = [{"attribute": n, "value": v, "part": None, "source": "variant", "choices": []}
                         for n, v in values[same]]
        return out
    if not parts:
        return out

    # The variant it is a change of: the one sharing the most parts with
    # the typed SKU (then the one with fewest others). It lends everything
    # it is except the values its other parts spell, which the typed parts
    # replace: N1457.G17-PEARL is N1457.G17-CRYSTAL in pearl. A variant
    # with a part no value spells (a colourway code like G17) can't say
    # what that part was, so it lends nothing; two that fit equally well
    # leave the choice open.
    wanted = Counter(parts)
    best, best_key, tie = None, None, False
    spelled = []  # (variant_id, parts) of the siblings written PARENT.VALUES
    for pk, s in siblings:
        p_parent, p_parts = split_sku(s)
        if p_parent.upper() != parent.upper() or not p_parts:
            continue
        spelled.append((pk, p_parts))
        mine = Counter(p_parts)
        shared = sum((mine & wanted).values())
        others = list((mine - wanted).elements())
        spelt = {sku_part(v) for _, v in values[pk]}
        if not shared or any(p not in spelt for p in others):
            continue
        key = (shared, -len(others))
        if best_key is None or key > best_key:
            best, best_key, tie = (pk, s, p_parts, others), key, False
        elif key == best_key:
            tie = True
    chosen = {}  # attribute → row
    left = list(parts)
    if best and not tie:
        pk, s, p_parts, others = best
        out["from"] = s
        shared_parts = set((Counter(p_parts) & wanted).elements())
        for n, v in values[pk]:
            part = sku_part(v)
            if part not in others:
                chosen[n] = {"attribute": n, "value": v, "source": "variant", "choices": [],
                             "part": part if part in shared_parts else None}
        for p in (Counter(p_parts) & wanted).elements():
            left.remove(p)

    # Each part left over, by the values this product's variants have,
    # then any product's. An attribute the typed SKU already spells with
    # another part is not open to it; of what is left, one attribute is
    # the answer and more than one is a question.
    own = {}
    for pk, _ in siblings:
        for n, v in values[pk]:
            own.setdefault(sku_part(v), Counter())[(n, v)] += 1
    catalog = None
    position = {}  # index → {attributes the siblings' part there is}
    for pk, p_parts in spelled:
        by_part = {sku_part(v): n for n, v in values[pk]}
        for i, p in enumerate(p_parts):
            if p in by_part:
                position.setdefault(i, set()).add(by_part[p])

    asked = []
    for part in left:
        found, source = None, None
        if part in own:
            found, source = [(n, v, c) for (n, v), c in own[part].items()], "product"
        else:
            if catalog is None:
                catalog = _catalog_values()
            if part in catalog:
                found, source = catalog[part], "catalog"
        if found:
            spelt = {n for n, r in chosen.items() if r["part"]}
            open_ = [f for f in found if f[0] not in spelt] or found
            if len({f[0] for f in open_}) == 1:
                name, value, _ = open_[0]
                chosen[name] = {"attribute": name, "value": value, "part": part,
                                "source": source, "choices": []}
            else:
                out["ask"].append(part)
                choices = sorted(({"attribute": n, "value": v, "uses": c} for n, v, c in open_),
                                 key=lambda c: c["attribute"])
                asked.append({"attribute": "", "value": choices[0]["value"], "part": part,
                              "source": source, "choices": choices})
            continue
        out["unread"].append(part)
        at = position.get(parts.index(part), set())
        guess = next(iter(at)) if len(at) == 1 else ""
        key = guess if guess and guess not in chosen else f"?{part}"
        chosen[key] = {"attribute": guess if key == guess else "", "value": part.lower(),
                       "part": part, "source": None, "choices": []}

    rows = list(chosen.values()) + asked
    end = len(parts)
    out["values"] = sorted(rows, key=lambda r: parts.index(r["part"]) if r["part"] in parts else end)
    return out
