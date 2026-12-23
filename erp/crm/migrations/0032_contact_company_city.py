# A city on contacts and companies: with the country, what tells two
# records of one name apart (operating/cities.py).
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("crm", "0031_drop_old_attachment_table"),
    ]

    operations = [
        migrations.AddField(
            model_name="company",
            name="city",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
        migrations.AddField(
            model_name="contact",
            name="city",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
        # Django drops the default once the column is filled. Kept in the
        # database, so the code still running while this deploys (which
        # knows no city) can go on adding records.
        migrations.RunSQL(
            "ALTER TABLE crm_company ALTER COLUMN city SET DEFAULT '';"
            "ALTER TABLE crm_contact ALTER COLUMN city SET DEFAULT '';",
            "ALTER TABLE crm_company ALTER COLUMN city DROP DEFAULT;"
            "ALTER TABLE crm_contact ALTER COLUMN city DROP DEFAULT;",
        ),
    ]
