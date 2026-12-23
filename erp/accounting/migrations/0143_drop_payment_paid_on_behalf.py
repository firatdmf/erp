# Payment.paid_on_behalf left the model in 0135 (state only); no row ever
# held True. The column itself goes now, a release later, so no running
# code was still writing it.
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("accounting", "0142_fill_book_country"),
    ]

    operations = [
        migrations.RunSQL(
            "ALTER TABLE accounting_payment DROP COLUMN IF EXISTS paid_on_behalf;",
            "ALTER TABLE accounting_payment ADD COLUMN paid_on_behalf boolean NOT NULL DEFAULT false;",
        ),
    ]
