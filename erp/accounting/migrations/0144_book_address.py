# A book's postal address, as a CRM record's (it already has a country):
# what its documents print under its name.
from django.db import migrations, models

FIELDS = (("address", 255), ("address_line2", 255), ("city", 100), ("state", 10), ("postal_code", 20))


class Migration(migrations.Migration):

    dependencies = [
        ("accounting", "0143_drop_payment_paid_on_behalf"),
    ]

    operations = [
        *(migrations.AddField("book", name, models.CharField(blank=True, default="", max_length=size))
          for name, size in FIELDS),
        # Django drops each default once the column is filled. Kept in the
        # database, so the code still running while this deploys (which
        # knows none of them) can go on adding books.
        migrations.RunSQL(
            ";".join(f"ALTER TABLE accounting_book ALTER COLUMN {name} SET DEFAULT ''" for name, _ in FIELDS),
            ";".join(f"ALTER TABLE accounting_book ALTER COLUMN {name} DROP DEFAULT" for name, _ in FIELDS),
        ),
    ]
