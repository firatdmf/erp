# Each book's country from where its own warehouses stand: the country
# most of them are in. A book with no warehouse in a country is left blank.
from collections import Counter

from django.db import migrations


def fill(apps, schema_editor):
    Book = apps.get_model("accounting", "Book")
    Warehouse = apps.get_model("operating", "Warehouse")
    for book in Book.objects.filter(country=""):
        counts = Counter(
            code.strip().upper()
            for code in Warehouse.objects.filter(accounting_book=book).values_list("country", flat=True)
            if code and len(code.strip()) == 2)
        if counts:
            book.country = counts.most_common(1)[0][0]
            book.save(update_fields=["country"])


class Migration(migrations.Migration):

    dependencies = [
        ("accounting", "0141_book_country"),
        # Warehouses have had a country since this one.
        ("operating", "0116_warehouse_city_and_country"),
    ]

    operations = [
        migrations.RunPython(fill, migrations.RunPython.noop),
    ]
