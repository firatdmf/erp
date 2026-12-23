# The rest of a postal address on contacts and companies: a second line, a
# state (for countries whose addresses carry one) and a postal code.
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("crm", "0033_names_unique_per_place"),
    ]

    operations = [
        migrations.AddField("company", "address_line2", models.CharField(blank=True, default="", max_length=255)),
        migrations.AddField("company", "state", models.CharField(blank=True, default="", max_length=10)),
        migrations.AddField("company", "postal_code", models.CharField(blank=True, default="", max_length=20)),
        migrations.AddField("contact", "address_line2", models.CharField(blank=True, default="", max_length=255)),
        migrations.AddField("contact", "state", models.CharField(blank=True, default="", max_length=10)),
        migrations.AddField("contact", "postal_code", models.CharField(blank=True, default="", max_length=20)),
        # Django drops each default once the column is filled. Kept in the
        # database, so the code still running while this deploys (which
        # knows none of them) can go on adding records.
        migrations.RunSQL(
            ";".join(f"ALTER TABLE crm_{t} ALTER COLUMN {c} SET DEFAULT ''"
                     for t in ("company", "contact") for c in ("address_line2", "state", "postal_code")),
            ";".join(f"ALTER TABLE crm_{t} ALTER COLUMN {c} DROP DEFAULT"
                     for t in ("company", "contact") for c in ("address_line2", "state", "postal_code")),
        ),
    ]
