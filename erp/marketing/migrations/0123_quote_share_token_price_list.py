from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("marketing", "0122_storefront_filters_as_before"),
    ]

    operations = [
        migrations.AddField(
            model_name="quote",
            name="share_token",
            field=models.CharField(blank=True, max_length=32, null=True, unique=True),
        ),
        migrations.AddField(
            model_name="quote",
            name="price_list",
            field=models.BooleanField(default=False),
        ),
    ]
