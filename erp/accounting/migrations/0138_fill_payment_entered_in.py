"""The other book's halves written before 0137 learn where they were entered."""
from django.db import migrations


def fill(apps, schema_editor):
    Payment = apps.get_model("accounting", "Payment")
    halves = (Payment.objects.filter(entered_in_book__isnull=True,
                                     posted_movement__mirror_of__isnull=False)
              .select_related("posted_movement__mirror_of", "mirror_of"))
    for payment in halves:
        original = payment.posted_movement.mirror_of
        if payment.mirror_of_id:
            what = payment.mirror_of.number
        else:
            what = (original.reference or original.description
                    or original.get_movement_type_display())
        payment.entered_in_book_id = original.book_id
        payment.entered_as = what[:300]
        payment.save(update_fields=["entered_in_book", "entered_as"])


class Migration(migrations.Migration):

    dependencies = [
        ('accounting', '0137_payment_entered_in'),
    ]

    operations = [
        migrations.RunPython(fill, migrations.RunPython.noop),
    ]
