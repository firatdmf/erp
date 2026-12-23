# The rest of a warehouse's postal address (it has a city and a country):
# where goods bought for it are delivered.
from django.db import migrations, models

FIELDS = (("address", 255), ("address_line2", 255), ("state", 10), ("postal_code", 20))


class Migration(migrations.Migration):

    dependencies = [
        ("operating", "0138_completion_proposal_withdrawn"),
    ]

    operations = [
        *(migrations.AddField("warehouse", name, models.CharField(blank=True, default="", max_length=size))
          for name, size in FIELDS),
        # Django drops each default once the column is filled. Kept in the
        # database, so the code still running while this deploys (which
        # knows none of them) can go on adding warehouses.
        migrations.RunSQL(
            ";".join(f"ALTER TABLE operating_warehouse ALTER COLUMN {name} SET DEFAULT ''" for name, _ in FIELDS),
            ";".join(f"ALTER TABLE operating_warehouse ALTER COLUMN {name} DROP DEFAULT" for name, _ in FIELDS),
        ),
    ]
