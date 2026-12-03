"""Put product photos stored before the optimizer through it, and give
every product photo a tidy name.

Every upload is made light on the way in (erp/image_optimizer.py, WEB:
AVIF, 1500 px, 300 KB). Photos brought in before that — the March 2026
import — were stored as they came, PNGs and camera JPEGs of several MB
among them. This shrinks them the same way. A photo that is light already
but badly named ("Generated Image (1).png", "dh6rrtykbtcszpogsmme.avif") is
stored again, unchanged, under the name an upload gets today
("florenza-3fa9c2.avif").

    python manage.py shrink_product_photos                      # dry run: report only
    python manage.py shrink_product_photos --product N1466T     # one product, dry run
    python manage.py shrink_product_photos --product N1466T --apply
    python manage.py shrink_product_photos --apply              # all of them

A dry run downloads and encodes each photo but uploads and changes nothing.
Applied, each lighter photo is stored under a fresh name, the product (and
anything else using it) points at the new file, and the old file is retired:
it keeps working for a week, then delete_expired removes it. A photo that
is already light enough is left as it is, so running this again is safe.

See marketing/product_images.py (shrink).
"""
from django.core.management.base import BaseCommand

from marketing import product_images


class Command(BaseCommand):
    help = "Shrink and tidily rename product photos (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--product", action="append", default=[], metavar="SKU",
                            help="Only this product's photos; may be given more than once.")
        parser.add_argument("--apply", action="store_true",
                            help="Store the lighter photos. Without it nothing is changed.")

    def handle(self, *args, **options):
        apply = options["apply"]
        candidates = product_images.shrink_candidates(options["product"])
        self.stdout.write(f"{len(candidates)} photo(s) to look at"
                          f"{'' if apply else ' — dry run, nothing will change'}")

        shrunk = renamed = kept = failed = 0
        before_total = after_total = 0
        for url, product in sorted(candidates.items(), key=lambda c: (c[1].sku or "", c[0])):
            try:
                before, after, new_url = product_images.shrink(url, product, apply=apply)
            except Exception as exc:
                failed += 1
                self.stderr.write(f"  FAILED  {product.sku}  {url}: {exc}")
                continue
            if after is None:
                kept += 1
                continue
            before_total += before
            after_total += after
            if after == before:
                renamed += 1
                change = "      renamed       "
            else:
                shrunk += 1
                change = f"{before // 1024:6} KB → {after // 1024:4} KB"
            self.stdout.write(f"  {change}  {product.sku}  "
                              f"{url.rsplit('/', 1)[-1]}" + (f"  →  {new_url.rsplit('/', 1)[-1]}" if new_url else ""))

        mb = 1024 * 1024
        self.stdout.write(
            f"{'shrunk' if apply else 'would shrink'} {shrunk}: "
            f"{before_total / mb:.1f} MB → {after_total / mb:.1f} MB "
            f"(including {renamed} {'renamed' if apply else 'to rename'} only); "
            f"left as they are {kept}; failed {failed}"
        )
