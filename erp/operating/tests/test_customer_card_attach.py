"""The order's customer card offers "Attach an item", as the contact and
company pages do (components/attach_menu.html): a note, a task, a file
or a quote, filed on the customer the card shows."""
import json

from django.test import override_settings
from django.urls import reverse

from operating.tests.test_order_charge_to import ChargeToBase


class AttachOnTheCustomerCard(ChargeToBase):
    def test_a_contact_order_attaches_to_the_contact(self):
        walk_in = self.fadime.__class__.objects.create(name="Ayse Yilmaz")
        order = self._create(walk_in)
        page = self.client.get(reverse("operating:order_detail", args=[order.pk])).content.decode()
        self.assertIn("data-attach-menu", page)
        self.assertIn(reverse("crm:upload_attachments", args=["contact", walk_in.pk]), page)
        self.assertIn(f'{reverse("marketing:quote_create")}?contact={walk_in.pk}', page)
        self.assertIn(f'action="{reverse("crm:contact_detail", args=[walk_in.pk])}"', page)

    def test_a_note_from_the_card_lands_on_the_contact(self):
        """The menu's note box posts as the contact page's composer does."""
        resp = self.client.post(reverse("crm:contact_detail", args=[self.fadime.pk]),
                                {"content": "Wants the samples by Friday"}, HTTP_HX_REQUEST="true")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.fadime.notes.get().content, "Wants the samples by Friday")

    def test_a_new_contact_starts_from_a_search_with_no_match(self):
        """No header button makes a contact blind: the search's own
        "create" row, shown only when nothing matches, opens the form."""
        order = self._create(self.fadime)
        page = self.client.get(reverse("operating:order_detail", args=[order.pk])).content.decode()
        self.assertNotIn('data-od-cust-mode="create"', page)
        self.assertIn(".customer-ac-create", page)
        search = reverse("crm:customer_autocomplete")
        self.assertNotIn("customer-ac-create",
                         self.client.get(search, {"customer": "Fadime"}).content.decode())
        self.assertIn("customer-ac-create",
                      self.client.get(search, {"customer": "Nobody Here"}).content.decode())

    @override_settings(USE_BUNNY_CDN=True)  # the test runner stubs the CDN
    def test_a_file_from_the_card_lands_in_the_contacts_files(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        resp = self.client.post(
            reverse("crm:upload_attachments", args=["contact", self.fadime.pk]),
            {"files": SimpleUploadedFile("po.pdf", b"%PDF-1.4 test", content_type="application/pdf")})
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("HX-Trigger", resp)
        self.assertEqual(self.fadime.attachments.count(), 1)


class PickerLikeTheOrderForm(ChargeToBase):
    """The card picks a customer the way the order form does: one CRM
    search, the customer as a chip, and the form's "create new" panel."""

    def test_no_source_picker_and_the_customer_as_a_chip(self):
        order = self._create(self.fadime)
        page = self.client.get(reverse("operating:order_detail", args=[order.pk])).content.decode()
        self.assertNotIn("od_cust_source", page)
        self.assertNotIn("webclient_q", page)
        self.assertIn("data-od-cust-chip", page)

    def test_a_new_person_comes_with_the_company_they_work_for(self):
        order = self._create(self.fadime)
        self._card(order, action="create_customer", kind="contact", name="Mehmet Kaya",
                   company="Akdas Gardinen", phone="+90 555", email="m@k.com", address="Bursa")
        order.refresh_from_db()
        self.assertEqual(order.contact.name, "Mehmet Kaya")
        self.assertEqual(order.contact.company, self.company)  # found, not made again
        self.assertEqual(order.contact.phone, ["+90 555"])
        self.assertIsNone(order.company)

    def test_a_new_company(self):
        order = self._create(self.fadime)
        self._card(order, action="create_customer", kind="company", name="Lale Perde")
        order.refresh_from_db()
        self.assertIsNone(order.contact)
        self.assertEqual(order.company.name, "Lale Perde")

    def test_a_name_crm_has_is_refused_with_what_was_typed(self):
        order = self._create(self.fadime)
        resp = self._card(order, action="create_customer", kind="company",
                          name="akdas gardinen", phone="123")
        html = resp.content.decode()
        self.assertIn("already exists", html)
        self.assertIn('value="123"', html)
        order.refresh_from_db()
        self.assertEqual(order.contact, self.fadime)

    def test_picking_shows_the_customer(self):
        order = self._create(self.fadime)
        other = self.fadime.__class__.objects.create(name="Ayse Yilmaz")
        resp = self._card(order, action="switch", customer_type="contact", customer_pk=other.pk)
        self.assertNotIn("od-card editing", resp.content.decode())
        order.refresh_from_db()
        self.assertEqual(order.contact, other)


class ChangingTheCustomerIsDeliberate(ChargeToBase):
    """A pick is only staged: Save asks "from X to Y?", and the order's
    history keeps who it went from and to."""

    def test_save_asks_from_whom_to_whom(self):
        order = self._create(self.fadime)
        page = self.client.get(reverse("operating:order_detail", args=[order.pk])).content.decode()
        self.assertIn("data-od-cust-pick-actions", page)
        self.assertIn("data-t-change=", page)
        self.assertIn('data-current="Fadime Akdas"', page)

    def test_the_history_names_both_customers(self):
        from operating.models import OrderChange
        order = self._create(self.fadime)
        other = self.fadime.__class__.objects.create(name="Ayse Yilmaz")
        self._card(order, action="switch", customer_type="contact", customer_pk=other.pk)
        change = OrderChange.objects.filter(order=order, field="customer").latest("pk")
        self.assertEqual(change.old_value, "Fadime Akdas (Contact)")
        self.assertEqual(change.new_value, "Ayse Yilmaz (Contact)")

    def test_attach_sits_beside_the_name(self):
        order = self._create(self.fadime)
        page = self.client.get(reverse("operating:order_detail", args=[order.pk])).content.decode()
        name_at = page.index('class="od-cust-n">Fadime Akdas')
        self.assertLess(name_at, page.index("data-attach-toggle"))
        self.assertLess(page.index("data-attach-toggle"), page.index("</div>", name_at + 30) + 2000)


class AWebOrderKeepsItsCustomer(ChargeToBase):
    """A web order came from the customer themselves: neither the card nor
    the edit form can give it to someone else."""

    def setUp(self):
        super().setUp()
        from authentication.models import WebClient
        self.order = self._create(self.fadime)
        self.order.web_client = WebClient.objects.create(
            username="fadime", email="f@example.com", name="Fadime", password="x", is_active=True)
        self.order.save(update_fields=["web_client"])
        self.other = self.fadime.__class__.objects.create(name="Ayse Yilmaz")

    def test_the_card_offers_no_picker(self):
        page = self.client.get(reverse("operating:order_detail", args=[self.order.pk])).content.decode()
        self.assertIn("od-cust-locked", page)
        self.assertNotIn('class="od-cust-pick"', page)
        self.assertNotIn('value="create_customer"', page)

    def test_the_card_refuses_a_switch_or_a_new_customer(self):
        for data in ({"action": "switch", "customer_type": "contact", "customer_pk": self.other.pk},
                     {"action": "create_customer", "kind": "contact", "name": "Someone New"},
                     {"action": "clear"}):
            self.assertEqual(self._card(self.order, **data).status_code, 403)
        self.order.refresh_from_db()
        self.assertEqual(self.order.contact, self.fadime)

    def test_the_edit_form_keeps_the_customer(self):
        page = self.client.get(reverse("operating:edit_order", args=[self.order.pk])).content.decode()
        self.assertIn('data-locked="1"', page)
        line = {"item_no": 1, "product": {"sku": "KRP.WHITE", "variant": True},
                "description": "", "quantity": 10, "outsourced": 0,
                "price": 2, "is_custom_curtain": False, "rolls": []}
        self.client.post(reverse("operating:edit_order", args=[self.order.pk]), {
            "customer_type": "contact", "customer_pk": self.other.pk, "book": self.book.pk,
            "notes": "", "product_json_input": json.dumps([line]), "deleted_items": "[]"})
        self.order.refresh_from_db()
        self.assertEqual(self.order.contact, self.fadime)


    def test_no_charge_to_and_none_accepted(self):
        """Who pays stays too: the person (create_web_order)."""
        page = self.client.get(reverse("operating:order_detail", args=[self.order.pk])).content.decode()
        self.assertNotIn('name="charge_to"', page)
        self.assertEqual(self._card(self.order, action="charge_to", charge_to="contact").status_code, 403)
