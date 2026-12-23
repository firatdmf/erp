"""Every list of CRM records shows the record's country — flag, then name,
faded — on a line right under its name (.rec-label / .rec-country in
base.css)."""
from html import unescape

from django.contrib.auth.models import User
from django.test import TestCase

from accounting.models import Book, CurrencyCategory
from accounting.models_accounts import CurrentAccount
from crm.models import Company, Contact
from accounting.forms import CurrentAccountTransferForm
from operating.countries import name_with_country

FLAG = '<img class="rec-flag" src="/static/erp/flags/KZ.svg" alt="" width="16" height="12">'


class CountryUnderNameTests(TestCase):
    def test_label_puts_the_country_name_under_the_name(self):
        self.assertHTMLEqual(
            name_with_country("Heda", "KZ"),
            f'<span class="rec-label">Heda<span class="rec-country">{FLAG}Kazakhstan</span></span>')
        # No country: the name alone, still escaped.
        self.assertHTMLEqual(name_with_country("<b>", ""), '<span class="rec-label">&lt;b&gt;</span>')
        # A name typed before codes: shown as it is, with no flag to show.
        self.assertHTMLEqual(
            name_with_country("Heda", "Kazakistan"),
            '<span class="rec-label">Heda<span class="rec-country">Kazakistan</span></span>')

    def test_customer_picker_rows_carry_the_country(self):
        user = User.objects.create_superuser("boss", password="pw")
        self.client.force_login(user)
        Contact.objects.create(name="Heda Geriyeva", country="KZ")
        Company.objects.create(name="Heda Textiles", country="")
        html = self.client.get("/crm/customer_autocomplete/?customer=heda").content.decode()
        self.assertInHTML(f'<span class="rec-country">{FLAG}Kazakhstan</span>', html)
        # The pick still reads the bare name.
        self.assertIn('data-name="Heda Geriyeva"', html)
        self.assertIn('<span class="rec-label">Heda Textiles</span>', html)

    def test_account_country_is_its_crm_records_only(self):
        book = Book.objects.create(name="Laleli Fabric")
        usd = CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        linked = CurrentAccount.objects.create(
            book=book, code="01054", name="Heda Geriyeva", type="customer",
            default_currency=usd, billing_country="TR",
            contact=Contact.objects.create(name="Heda Geriyeva", country="KZ"))
        unlinked = CurrentAccount.objects.create(
            book=book, code="91070", name="Heda", type="customer",
            default_currency=usd, billing_country="TR")
        self.assertEqual(linked.country, "KZ")
        # The account's own billing copy is not read: the CRM keeps it.
        self.assertEqual(unlinked.country, "")

    def test_transfer_picker_options_carry_the_line_escaped_once(self):
        book = Book.objects.create(name="Laleli Fabric")
        usd = CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        CurrentAccount.objects.create(
            book=book, code="01054", name="Heda Geriyeva", type="customer",
            default_currency=usd,
            contact=Contact.objects.create(name="Heda Geriyeva", country="KZ"))
        html = str(CurrentAccountTransferForm(book=book)["from_current_account"])
        # The attribute holds the line as text; the page's picker reads it
        # back (getAttribute unescapes) and inserts it as HTML.
        self.assertIn('data-country-line="&lt;span class=&quot;rec-country&quot;&gt;', html)
        start = html.index('data-country-line="') + len('data-country-line="')
        line = unescape(html[start:html.index('"', start)])
        self.assertHTMLEqual(line, f'<span class="rec-country">{FLAG}Kazakhstan</span>')
