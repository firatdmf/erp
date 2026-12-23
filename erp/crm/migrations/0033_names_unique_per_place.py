# A name is unique per directory, country and city, no longer per
# directory alone. The new rule is laid down before the old one goes, so
# no moment is without one.
from django.db import migrations, models
import django.db.models.functions.text


class Migration(migrations.Migration):

    dependencies = [
        ("crm", "0032_contact_company_city"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="company",
            constraint=models.UniqueConstraint(
                django.db.models.functions.text.Lower("name"), models.F("directory"), models.F("country"),
                django.db.models.functions.text.Lower("city"), name="uniq_company_name_place_ci",
                violation_error_message="A company with this name, city and country already exists."),
        ),
        migrations.AddConstraint(
            model_name="contact",
            constraint=models.UniqueConstraint(
                django.db.models.functions.text.Lower("name"), models.F("directory"), models.F("country"),
                django.db.models.functions.text.Lower("city"), name="uniq_contact_name_place_ci",
                violation_error_message="A contact with this name, city and country already exists."),
        ),
        migrations.RemoveConstraint(model_name="company", name="uniq_company_name_ci"),
        migrations.RemoveConstraint(model_name="contact", name="uniq_contact_name_ci"),
    ]
