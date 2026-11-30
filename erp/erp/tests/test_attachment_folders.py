"""Folders among a record's files (erp.models.AttachmentFolder).

A record's paperwork piles up — contracts, price lists, photos the
customer sent — and a flat list of thirty files stops being findable. A
folder is the record's own, named by whoever made it, one level deep. It is
made, renamed, deleted and filled through the record's existing files
route, so every place with a files box has folders without wiring of its
own. Deleting a folder never deletes a file: its files stay on the record.
"""
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from crm.models import Contact
from crm.tests import works_in_a_book
from erp.attachments import filed, record_file_views
from erp.models import Attachment, AttachmentFolder

User = get_user_model()


@override_settings(USE_BUNNY_CDN=False, DEBUG=True)
class CrmRecordFolders(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("dilek", password="x")
        works_in_a_book(self.user)
        self.client.force_login(self.user)
        self.contact = Contact.objects.create(name="Abbie Braker")
        self.url = reverse("crm:upload_attachments", args=["contact", self.contact.pk])

    def post(self, **data):
        return self.client.post(self.url, data)

    def upload(self, name, folder=None):
        data = {"files": [SimpleUploadedFile(name, b"x", "text/plain")]}
        if folder is not None:
            data["folder"] = folder.pk
        return self.client.post(self.url, data)

    def folders(self):
        return list(AttachmentFolder.objects.filter(record_id=self.contact.pk).values_list("name", flat=True))

    def test_a_folder_is_made_empty_and_shown(self):
        res = self.post(action="new_folder", name="  Contracts  ")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.folders(), ["Contracts"])
        self.assertContains(res, "Contracts")
        self.assertContains(res, 'data-af-folder="')

    def test_the_same_name_twice_is_one_folder(self):
        self.post(action="new_folder", name="Contracts")
        self.post(action="new_folder", name="contracts")
        self.assertEqual(self.folders(), ["Contracts"])

    def test_a_file_uploaded_into_a_folder_sits_in_it(self):
        self.post(action="new_folder", name="Contracts")
        folder = AttachmentFolder.objects.get()
        self.upload("signed.txt", folder)
        self.assertEqual(Attachment.objects.get().folder, folder)
        sorted_ = filed(self.contact)
        self.assertEqual([d.name for d in sorted_["folders"][0].files], ["signed.txt"])
        self.assertEqual(sorted_["loose"], [])

    def test_a_file_moves_into_a_folder_and_back_out(self):
        self.post(action="new_folder", name="Contracts")
        folder = AttachmentFolder.objects.get()
        self.upload("signed.txt")
        doc = Attachment.objects.get()
        self.assertIsNone(doc.folder)

        self.post(action="move", file=doc.pk, folder=folder.pk)
        doc.refresh_from_db()
        self.assertEqual(doc.folder, folder)

        self.post(action="move", file=doc.pk, folder="")
        doc.refresh_from_db()
        self.assertIsNone(doc.folder)

    def test_several_ticked_files_move_together(self):
        self.post(action="new_folder", name="Contracts")
        folder = AttachmentFolder.objects.get()
        for name in ("a.txt", "b.txt", "c.txt"):
            self.upload(name)
        a, b, c = Attachment.objects.order_by("name")

        self.client.post(self.url, {"action": "move", "file": [a.pk, b.pk], "folder": folder.pk})
        self.assertEqual(
            sorted(Attachment.objects.filter(folder=folder).values_list("name", flat=True)), ["a.txt", "b.txt"])
        self.assertIsNone(Attachment.objects.get(pk=c.pk).folder)

        # "0" — the bar's "No folder" — takes them back out.
        self.client.post(self.url, {"action": "move", "file": [a.pk, b.pk], "folder": "0"})
        self.assertFalse(Attachment.objects.filter(folder__isnull=False).exists())

    def test_several_ticked_files_delete_together(self):
        for name in ("a.txt", "b.txt", "c.txt"):
            self.upload(name)
        a, b, c = Attachment.objects.order_by("name")
        other = Contact.objects.create(name="Someone Else")
        theirs = Attachment.objects.create(record=other, name="theirs.txt")

        self.client.post(self.url, {"action": "delete_files", "file": [a.pk, b.pk, theirs.pk]})
        self.assertEqual(list(Attachment.objects.order_by("name").values_list("name", flat=True)),
                         ["c.txt", "theirs.txt"])

    def test_a_file_is_renamed_and_keeps_its_ending(self):
        self.upload("scan 0012.txt")
        doc = Attachment.objects.get()

        self.post(action="rename_file", file=doc.pk, name="  Signed   contract ")
        doc.refresh_from_db()
        self.assertEqual(doc.name, "Signed contract.txt")

        # Typing the ending is fine; typing another one doesn't change it.
        self.post(action="rename_file", file=doc.pk, name="Contract.TXT")
        doc.refresh_from_db()
        self.assertEqual(doc.name, "Contract.txt")
        self.post(action="rename_file", file=doc.pk, name="contract.exe")
        doc.refresh_from_db()
        self.assertEqual(doc.name, "contract.exe.txt")

    def test_a_file_needs_a_name(self):
        self.upload("scan.txt")
        doc = Attachment.objects.get()
        res = self.post(action="rename_file", file=doc.pk, name=" .txt ")
        self.assertIn("attachmentError", res.headers.get("HX-Trigger", ""))
        doc.refresh_from_db()
        self.assertEqual(doc.name, "scan.txt")

    def test_rename_refuses_a_name_already_used(self):
        self.post(action="new_folder", name="Contracts")
        self.post(action="new_folder", name="Photos")
        photos = AttachmentFolder.objects.get(name="Photos")

        res = self.post(action="rename_folder", folder=photos.pk, name="CONTRACTS")
        self.assertIn("attachmentError", res.headers.get("HX-Trigger", ""))
        self.assertCountEqual(self.folders(), ["Contracts", "Photos"])

        self.post(action="rename_folder", folder=photos.pk, name="Customer photos")
        self.assertCountEqual(self.folders(), ["Contracts", "Customer photos"])

    def test_deleting_a_folder_keeps_its_files(self):
        self.post(action="new_folder", name="Contracts")
        folder = AttachmentFolder.objects.get()
        self.upload("signed.txt", folder)

        self.post(action="delete_folder", folder=folder.pk)
        self.assertEqual(self.folders(), [])
        self.assertIsNone(Attachment.objects.get().folder)

    def folder(self, name):
        return AttachmentFolder.objects.get(name=name)

    def test_a_folder_inside_a_folder(self):
        self.post(action="new_folder", name="Quotes")
        quotes = self.folder("Quotes")
        self.post(action="new_folder", name="2026", parent=quotes.pk)
        self.post(action="new_folder", name="2026")  # the same name, at the top
        self.assertEqual(AttachmentFolder.objects.filter(name="2026").count(), 2)
        inner = AttachmentFolder.objects.get(name="2026", parent=quotes)
        self.upload("march.txt", inner)

        tree = filed(self.contact)
        top = {f.name: f for f in tree["folders"]}
        self.assertEqual(set(top), {"Quotes", "2026"})
        self.assertEqual([c.name for c in top["Quotes"].subfolders], ["2026"])
        self.assertEqual(top["Quotes"].total, 1)
        self.assertIn("Quotes / 2026", [f.path for f in tree["all_folders"]])

    def test_a_folder_moves_into_another_and_back_to_the_top(self):
        self.post(action="new_folder", name="Quotes")
        self.post(action="new_folder", name="Old")
        quotes, old = self.folder("Quotes"), self.folder("Old")

        self.post(action="move_folder", folder=old.pk, parent=quotes.pk)
        old.refresh_from_db()
        self.assertEqual(old.parent, quotes)

        self.post(action="move_folder", folder=old.pk, parent="")
        old.refresh_from_db()
        self.assertIsNone(old.parent)

    def test_a_folder_cannot_go_inside_itself(self):
        self.post(action="new_folder", name="Quotes")
        quotes = self.folder("Quotes")
        self.post(action="new_folder", name="2026", parent=quotes.pk)
        inner = self.folder("2026")

        for into in (quotes, inner):
            res = self.post(action="move_folder", folder=quotes.pk, parent=into.pk)
            self.assertIn("attachmentError", res.headers.get("HX-Trigger", ""))
        quotes.refresh_from_db()
        self.assertIsNone(quotes.parent)

    def test_a_folder_does_not_move_onto_a_name_already_there(self):
        self.post(action="new_folder", name="Quotes")
        quotes = self.folder("Quotes")
        self.post(action="new_folder", name="2026", parent=quotes.pk)
        self.post(action="new_folder", name="2026")
        top_2026 = AttachmentFolder.objects.get(name="2026", parent=None)

        res = self.post(action="move_folder", folder=top_2026.pk, parent=quotes.pk)
        self.assertIn("attachmentError", res.headers.get("HX-Trigger", ""))
        top_2026.refresh_from_db()
        self.assertIsNone(top_2026.parent)

    def test_deleting_a_folder_lifts_what_it_held_a_level_up(self):
        self.post(action="new_folder", name="Quotes")
        quotes = self.folder("Quotes")
        self.post(action="new_folder", name="2026", parent=quotes.pk)
        inner = self.folder("2026")
        # A folder inside called what its parent is called.
        self.post(action="new_folder", name="Archive", parent=inner.pk)
        self.post(action="new_folder", name="2026", parent=inner.pk)
        self.upload("march.txt", inner)

        self.post(action="delete_folder", folder=inner.pk)
        self.assertFalse(AttachmentFolder.objects.filter(pk=inner.pk).exists())
        self.assertEqual(
            sorted(AttachmentFolder.objects.filter(parent=quotes).values_list("name", flat=True)),
            ["2026", "Archive"])
        self.assertEqual(Attachment.objects.get().folder, quotes)

    def test_deleting_a_folder_refuses_to_lift_onto_a_name_there(self):
        self.post(action="new_folder", name="Archive")
        self.post(action="new_folder", name="Quotes")
        quotes = self.folder("Quotes")
        self.post(action="new_folder", name="Archive", parent=quotes.pk)

        res = self.post(action="delete_folder", folder=quotes.pk)
        self.assertIn("attachmentError", res.headers.get("HX-Trigger", ""))
        self.assertTrue(AttachmentFolder.objects.filter(pk=quotes.pk).exists())

    def test_another_records_folder_is_out_of_reach(self):
        other = Contact.objects.create(name="Someone Else")
        theirs = AttachmentFolder.objects.create(record=other, name="Theirs")

        self.assertEqual(self.post(action="delete_folder", folder=theirs.pk).status_code, 404)
        self.assertTrue(AttachmentFolder.objects.filter(pk=theirs.pk).exists())
        # An upload naming it lands on this record, in no folder.
        self.upload("mine.txt", theirs)
        self.assertIsNone(Attachment.objects.get().folder)

    def test_deleting_the_record_takes_its_folders(self):
        self.post(action="new_folder", name="Contracts")
        other = Contact.objects.create(name="Someone Else")
        AttachmentFolder.objects.create(record=other, name="Keep")

        self.contact.delete()
        self.assertEqual(list(AttachmentFolder.objects.values_list("name", flat=True)), ["Keep"])


@override_settings(USE_BUNNY_CDN=False, DEBUG=True)
class FilesBoxFolders(TestCase):
    """The shared files box (record_file_views) takes the same actions."""

    def setUp(self):
        self.user = User.objects.create_user("dilek", password="x")
        self.contact = Contact.objects.create(name="Abbie Braker")
        files, _file, _delete = record_file_views(
            "Test", lambda pk: Contact.objects.get(pk=pk), "operating:order_files")
        self.files = files

    def post(self, data):
        import json
        request = RequestFactory().post("/", data)
        request.user = self.user
        return json.loads(self.files(request, self.contact.pk).content)

    def test_folder_actions_answer_with_the_list(self):
        self.assertIn("Price lists", self.post({"action": "new_folder", "name": "Price lists"})["html"])

        folder = AttachmentFolder.objects.get()
        self.post({"files": [SimpleUploadedFile("2026.txt", b"x", "text/plain")], "folder": folder.pk})
        html = self.post({"action": "rename_folder", "folder": folder.pk, "name": "Prices"})["html"]
        self.assertIn("Prices", html)
        self.assertIn("2026.txt", html)
        self.assertEqual(Attachment.objects.get().folder, folder)

    def test_an_empty_name_is_refused(self):
        answer = self.post({"action": "new_folder", "name": "   "})
        self.assertFalse(answer["success"])
        self.assertFalse(AttachmentFolder.objects.exists())


@override_settings(USE_BUNNY_CDN=False, DEBUG=True)
class CompanyPageShowsFolders(TestCase):
    def test_company_page_renders_its_folders(self):
        from crm.models import Company
        user = User.objects.create_superuser("boss", password="x")
        works_in_a_book(user)
        self.client.force_login(user)
        company = Company.objects.create(name="Acme")
        AttachmentFolder.objects.create(record=company, name="Contracts")
        res = self.client.get(reverse("crm:company_detail", args=[company.pk]))
        self.assertContains(res, 'class="af-folder"')
        self.assertContains(res, "attachment_folders.js")


@override_settings(USE_BUNNY_CDN=False, DEBUG=True)
class ZipDownload(TestCase):
    """A record's files, or one folder's, as a zip laid out like the folders
    and named as they are now — storage itself keeps no folders."""

    def setUp(self):
        import shutil
        import tempfile
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, True)
        self.settings_media = override_settings(MEDIA_ROOT=self.media)
        self.settings_media.enable()
        self.addCleanup(self.settings_media.disable)

        self.user = User.objects.create_user("dilek", password="x")
        works_in_a_book(self.user)
        self.client.force_login(self.user)
        self.contact = Contact.objects.create(name="Abbie Braker")
        self.url = reverse("crm:upload_attachments", args=["contact", self.contact.pk])

    def add(self, name, body, folder=None):
        data = {"files": [SimpleUploadedFile(name, body, "text/plain")]}
        if folder:
            data["folder"] = folder.pk
        self.client.post(self.url, data)
        return Attachment.objects.latest("pk")

    def zip_of(self, **params):
        import io
        import zipfile
        res = self.client.get(self.url, {"zip": 1, **params})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res["Content-Type"], "application/zip")
        archive = zipfile.ZipFile(io.BytesIO(b"".join(res.streaming_content)))
        return res, {n: archive.read(n) for n in archive.namelist()}

    def test_the_zip_is_laid_out_like_the_folders(self):
        quotes = AttachmentFolder.objects.create(record=self.contact, name="Quotes")
        AttachmentFolder.objects.create(record=self.contact, name="2026", parent=quotes)
        AttachmentFolder.objects.create(record=self.contact, name="Empty")
        inner = AttachmentFolder.objects.get(name="2026")
        self.add("loose.txt", b"L")
        doc = self.add("scan.txt", b"S", inner)
        self.client.post(self.url, {"action": "rename_file", "file": doc.pk, "name": "March quote"})
        self.add("same.txt", b"1", quotes)
        self.add("same.txt", b"2", quotes)

        res, files = self.zip_of()
        self.assertIn('filename="Abbie Braker.zip"', res["Content-Disposition"])
        self.assertEqual(files["Abbie Braker/loose.txt"], b"L")
        self.assertEqual(files["Abbie Braker/Quotes/2026/March quote.txt"], b"S")
        self.assertEqual(sorted(files[n] for n in files if n.startswith("Abbie Braker/Quotes/same")),
                         [b"1", b"2"])
        self.assertIn("Abbie Braker/Quotes/same (2).txt", files)
        self.assertIn("Abbie Braker/Empty/", files)

    def test_one_folder_alone(self):
        quotes = AttachmentFolder.objects.create(record=self.contact, name="Quotes")
        self.add("in.txt", b"I", quotes)
        self.add("out.txt", b"O")

        res, files = self.zip_of(folder=quotes.pk)
        self.assertIn('filename="Quotes.zip"', res["Content-Disposition"])
        self.assertEqual(set(files), {"Quotes/", "Quotes/in.txt"})

    def test_another_records_folder_is_not_found(self):
        other = Contact.objects.create(name="Someone Else")
        theirs = AttachmentFolder.objects.create(record=other, name="Theirs")
        self.assertEqual(self.client.get(self.url, {"zip": 1, "folder": theirs.pk}).status_code, 404)

    def test_an_unreadable_file_is_listed_not_fatal(self):
        self.add("fine.txt", b"F")
        gone = self.add("gone.txt", b"G")
        gone.file.delete(save=True)

        _res, files = self.zip_of()
        self.assertEqual(files["Abbie Braker/fine.txt"], b"F")
        self.assertNotIn("Abbie Braker/gone.txt", files)
        self.assertIn(b"Abbie Braker/gone.txt", files["Abbie Braker/Files not included.txt"])
