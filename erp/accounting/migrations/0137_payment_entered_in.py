from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('accounting', '0136_paid_by_account_cash'),
    ]

    operations = [
        migrations.AddField(
            model_name='payment',
            name='entered_in_book',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='accounting.book'),
        ),
        migrations.AddField(
            model_name='payment',
            name='entered_as',
            field=models.CharField(blank=True, default='', max_length=300),
        ),
        # The code still running while this deploys inserts payments
        # without the column.
        migrations.RunSQL(
            "ALTER TABLE accounting_payment ALTER COLUMN entered_as SET DEFAULT ''",
            migrations.RunSQL.noop,
        ),
    ]
