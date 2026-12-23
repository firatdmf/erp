# Where a book's business is, as an ISO code: a phone number typed in the
# book with no country of its own starts on its calling code.
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("accounting", "0140_transfer_mirror_target"),
    ]

    operations = [
        migrations.AddField(
            model_name="book",
            name="country",
            field=models.CharField(
                blank=True, default="", max_length=2,
                help_text="Where this business is. A new phone number starts on its calling code."),
        ),
        # Django drops the default once the column is filled. Kept in the
        # database, so the code still running while this deploys (which
        # does not know the column) can go on adding books.
        migrations.RunSQL(
            "ALTER TABLE accounting_book ALTER COLUMN country SET DEFAULT ''",
            "ALTER TABLE accounting_book ALTER COLUMN country DROP DEFAULT",
        ),
    ]
