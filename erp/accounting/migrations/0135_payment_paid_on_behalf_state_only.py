"""Payment.paid_on_behalf leaves the model; its column stays one release.

A payment on an inter-company account is always money handed over: paying
something of the other book's is recorded there, as an expense paid by the
account or a transfer from its supplier's account. So the "on its behalf"
choice went, a day after 0134 added it, unused (no row on prod said True).

State-only, so code that no longer knows the column can still insert
payments while the old release is running: the column gets a database
default of false first. Drop the column in a later release.
"""
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("accounting", "0134_payment_mirror_cash"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    "ALTER TABLE accounting_payment ALTER COLUMN paid_on_behalf SET DEFAULT false",
                    reverse_sql="ALTER TABLE accounting_payment ALTER COLUMN paid_on_behalf DROP DEFAULT",
                ),
            ],
            state_operations=[
                migrations.RemoveField(model_name="payment", name="paid_on_behalf"),
            ],
        ),
    ]
