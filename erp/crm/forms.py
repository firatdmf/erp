from .models import Contact, Note, Company
from todo.models import Task
from datetime import date

# So I can get the django's url name instead of manually typing
from django.urls import reverse

# below is for creating forms
from django.forms import ModelForm
from django import forms
from collections import OrderedDict


class WalledChoicesMixin:
    """Choice lists walled by directory, decided when the form is built.

    A ModelForm makes its choice querysets once, when the form CLASS is
    defined — at import, outside any request — and the directory wall
    (crm.models.DirectoryManager) reads the request's user, so the lists
    came out unwalled: every business's suppliers and products, offered
    to a member of one, and accepted when posted back. Built again here,
    inside the request, each list is the reader's own; an id from
    another directory is then an invalid choice rather than a saved one.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            queryset = getattr(field, "queryset", None)
            if queryset is not None:
                field.queryset = queryset & queryset.model._default_manager.all()

class ContactCreateForm(ModelForm):

    # This is to allow user the enter company name so we can display matching companies in the DB, if it does not exist, we create a new company in the Database
    company_name = forms.CharField(
        required=False,
        label="Company Name",
        widget=forms.TextInput(
            attrs={
                "autocomplete": "off",
                # this will be defined in the init function of this ContactForm class.
                "hx-get": "placeholder",
                "hx-trigger": "keyup changed delay:300ms",
                "hx-target": "#company-suggestions",
                "hx-params": "*",
                "id": "company_name",
            }
        ),
    )

    # Hidden fields to store JSON arrays
    emails_data = forms.CharField(
        required=False,
        widget=forms.HiddenInput(attrs={"id": "contact_emails_data"})
    )
    
    phones_data = forms.CharField(
        required=False,
        widget=forms.HiddenInput(attrs={"id": "contact_phones_data"})
    )

    note_content = forms.CharField(
        label="Initial Note", widget=forms.Textarea, required=False
    )

    task_name = forms.CharField(max_length=200, label="Task Name", required=False)
    task_due_date = forms.DateField(
        label="Task Due Date",
        widget=forms.DateInput(attrs={"type": "date"}),
        required=False,
        initial=date.today(),
    )
    task_description = forms.CharField(
        widget=forms.Textarea, label="Task Description", required=False
    )
    task_member = forms.IntegerField(
        required=False,
        widget=forms.HiddenInput(attrs={"id": "task_member_id"})
    )

    # Multi-item payloads from the Add-Contact sidebar (JSON arrays).
    # notes_data: list of strings.
    # tasks_data: list of {name, due_date, description, member}.
    # Legacy single-task / single-note inputs above remain so older
    # surfaces (create_form.html) keep working unchanged.
    notes_data = forms.CharField(
        required=False,
        widget=forms.HiddenInput(attrs={"id": "mainContactNotesData"})
    )
    tasks_data = forms.CharField(
        required=False,
        widget=forms.HiddenInput(attrs={"id": "mainContactTasksData"})
    )

    def clean_notes_data(self):
        import json
        raw = self.cleaned_data.get("notes_data", "")
        if not raw:
            return []
        try:
            items = json.loads(raw)
            if not isinstance(items, list):
                return []
            return [str(s).strip() for s in items if str(s).strip()]
        except (json.JSONDecodeError, TypeError):
            return []

    def clean_tasks_data(self):
        import json
        from datetime import datetime
        raw = self.cleaned_data.get("tasks_data", "")
        if not raw:
            return []
        try:
            items = json.loads(raw)
            if not isinstance(items, list):
                return []
        except (json.JSONDecodeError, TypeError):
            return []
        cleaned = []
        for it in items:
            if not isinstance(it, dict):
                continue
            name = (it.get("name") or "").strip()
            due = (it.get("due_date") or "").strip()
            if not name or not due:
                continue
            try:
                due_date = datetime.strptime(due, "%Y-%m-%d").date()
            except ValueError:
                continue
            member_raw = it.get("member")
            try:
                member_id = int(member_raw) if member_raw else None
            except (TypeError, ValueError):
                member_id = None
            cleaned.append({
                "name": name[:200],
                "due_date": due_date,
                "description": (it.get("description") or "").strip(),
                "member": member_id,
            })
        return cleaned

    def clean_emails_data(self):
        import json
        emails_str = self.cleaned_data.get("emails_data", "")
        if not emails_str:
            return []
        try:
            emails = json.loads(emails_str)
            from django.core.validators import validate_email
            from django.core.exceptions import ValidationError as DjangoValidationError
            for email in emails:
                try:
                    validate_email(email)
                except DjangoValidationError:
                    raise forms.ValidationError(f"Invalid email: {email}")
            return emails
        except json.JSONDecodeError:
            return []
    
    def clean_phones_data(self):
        import json
        phones_str = self.cleaned_data.get("phones_data", "")
        if not phones_str:
            return []
        try:
            return json.loads(phones_str)
        except json.JSONDecodeError:
            return []

    class Meta:
        model = Contact
        # Bring all fields to the form
        # fields = "__all__"  
        exclude = ("company", "email", "phone")
        widgets = {
            "birthday": forms.DateInput(attrs={"type": "date"}),
            # A code ("TR") picked from the countries, named in the reader's
            # language (erp/js/country_phone.js).
            "country": forms.TextInput(attrs={"data-country-picker": ""}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["company_name"].widget.attrs["hx-get"] = reverse("crm:company_search")
        self.fields["company_name"].widget.attrs["onblur"] = "setTimeout(function(){document.getElementById('company-suggestions').innerHTML='';}, 200);"

        # Move company_name to right after job_title
        fields = list(self.fields.items())
        new_fields = []
        for name, field in fields:
            new_fields.append((name, field))
            if name == "job_title":
                new_fields.append(("company_name", self.fields["company_name"]))
                new_fields.append(("company_suggestions", forms.CharField(required=False)))  # placeholder
        self.fields = OrderedDict(new_fields)

    # when the form is submitted (Saved), do this.
    def save(self, commit=True, request=None):
        from authentication.models import Member
        instance = super().save(commit=False)
        # Set email and phone arrays
        instance.email = self.cleaned_data.get("emails_data", [])
        instance.phone = self.cleaned_data.get("phones_data", [])
        if commit:
            instance.save()

            # ── Multi-note payload from the Add-Contact sidebar ────
            notes_list = self.cleaned_data.get("notes_data", []) or []
            for content in notes_list:
                Note.objects.create(contact=instance, content=content)

            # ── Legacy single-note input (still used by other surfaces).
            #    Skip if multi-list already supplied something so we
            #    don't duplicate.
            if not notes_list and self.cleaned_data.get("note_content"):
                Note.objects.create(
                    contact=instance, content=self.cleaned_data["note_content"]
                )

            # Default member fallback for tasks that didn't ship one.
            default_member = None
            if request and hasattr(request.user, "member"):
                default_member = request.user.member

            # ── Multi-task payload from the sidebar ────────────────
            tasks_list = self.cleaned_data.get("tasks_data", []) or []
            for t in tasks_list:
                member = default_member
                if t.get("member"):
                    try:
                        member = Member.objects.get(pk=t["member"])
                    except Member.DoesNotExist:
                        pass
                if not member:
                    # No member available — skip rather than crash.
                    continue
                Task.objects.create(
                    contact=instance,
                    name=t["name"],
                    due_date=t["due_date"],
                    description=t["description"],
                    member=member,
                )

            # ── Legacy single-task input ───────────────────────────
            if (
                not tasks_list
                and self.cleaned_data.get("task_name")
                and self.cleaned_data.get("task_due_date")
            ):
                task_member_id = self.cleaned_data.get("task_member")
                if task_member_id:
                    task_member = Member.objects.get(pk=task_member_id)
                elif default_member:
                    task_member = default_member
                else:
                    return instance

                Task.objects.create(
                    contact=instance,
                    name=self.cleaned_data["task_name"],
                    due_date=self.cleaned_data["task_due_date"],
                    description=self.cleaned_data["task_description"],
                    member=task_member,
                )
        return instance
    
class KeepUnsentFieldsMixin:
    """On an edit, a field the page did not send keeps what is stored.

    A ModelForm saves an omitted field as empty, and the edit side panels
    show only some fields — every save there used to wipe a contact's
    company, country, group and background info, and a company's group.
    The widget tells "not sent" from "sent empty" (a cleared box, an
    unticked checkbox), so clearing a field still works.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.is_bound and self.instance.pk:
            for name in list(self.fields):
                widget = self.fields[name].widget
                if widget.value_omitted_from_data(self.data, self.files, self.add_prefix(name)):
                    del self.fields[name]


class ContactUpdateForm(KeepUnsentFieldsMixin, ModelForm):
    # Hidden fields to store JSON arrays
    emails_data = forms.CharField(
        required=False,
        widget=forms.HiddenInput(attrs={"id": "contact_emails_data"})
    )
    
    phones_data = forms.CharField(
        required=False,
        widget=forms.HiddenInput(attrs={"id": "contact_phones_data"})
    )
    
    def clean_emails_data(self):
        import json
        emails_str = self.cleaned_data.get("emails_data", "")
        if not emails_str:
            return []
        try:
            emails = json.loads(emails_str)
            from django.core.validators import validate_email
            from django.core.exceptions import ValidationError as DjangoValidationError
            for email in emails:
                try:
                    validate_email(email)
                except DjangoValidationError:
                    raise forms.ValidationError(f"Invalid email: {email}")
            return emails
        except json.JSONDecodeError:
            return []
    
    def clean_phones_data(self):
        import json
        phones_str = self.cleaned_data.get("phones_data", "")
        if not phones_str:
            return []
        try:
            return json.loads(phones_str)
        except json.JSONDecodeError:
            return []
    
    def save(self, commit=True):
        instance = super().save(commit=False)
        # Set email and phone arrays
        if "emails_data" in self.fields:
            instance.email = self.cleaned_data.get("emails_data", [])
        if "phones_data" in self.fields:
            instance.phone = self.cleaned_data.get("phones_data", [])
        if commit:
            instance.save()
        return instance

    class Meta:
        model = Contact
        exclude = ["email", "phone"]
        widgets = {"country": forms.TextInput(attrs={"data-country-picker": ""})}


class CompanyForm(KeepUnsentFieldsMixin, ModelForm):
    # Contact selector field. `contact_ids` is what the sidebar posts now —
    # a company has many contacts, so it attaches several at once, as a
    # comma-separated list of pks. `contact_id` stays for a stale tab
    # still posting one.
    contact_id = forms.IntegerField(
        required=False,
        widget=forms.HiddenInput(attrs={"id": "selected_contact_id"})
    )
    contact_ids = forms.CharField(
        required=False,
        widget=forms.HiddenInput(attrs={"id": "selected_contact_ids"})
    )

    def clean_name(self):
        """One company per name, whatever its case. The column's unique
        constraint only stops an exact repeat, so "WOODLINE" beside
        "Woodline" got through and the list filled with doubles."""
        from django.utils.translation import gettext as _
        name = (self.cleaned_data.get("name") or "").strip()
        # Among its own directory's companies when it has one, else among
        # those of the directory a new one would be filed in.
        if self.instance.pk:
            taken = self.instance.unique_name_scope()
        else:
            taken = Company.objects.here()
        taken = taken.filter(name__iexact=name)
        if self.instance.pk:
            taken = taken.exclude(pk=self.instance.pk)
        if name and taken.exists():
            raise forms.ValidationError(_("A company with this name already exists."))
        return name

    def clean_contact_ids(self):
        raw = self.cleaned_data.get("contact_ids") or ""
        return [int(x) for x in raw.split(",") if x.strip().isdigit()]

    # Contacts typed into the sidebar who are not in CRM yet: made with
    # the company, so a sidebar closed halfway leaves nothing behind.
    new_contacts_json = forms.CharField(
        required=False,
        widget=forms.HiddenInput(attrs={"id": "new_contacts_json"})
    )

    def clean_new_contacts_json(self):
        import json
        raw = self.cleaned_data.get("new_contacts_json") or ""
        try:
            rows = json.loads(raw) if raw else []
        except ValueError:
            return []
        from django.utils.translation import gettext as _
        people, seen = [], set()
        for row in rows if isinstance(rows, list) else []:
            name = (row.get("name") or "").strip() if isinstance(row, dict) else ""
            if not name:
                continue
            # One contact per name — said here, on the form, rather than
            # as a failed save after the company has been half made.
            if name.lower() in seen or Contact.objects.here().filter(name__iexact=name).exists():
                raise forms.ValidationError(
                    _("A contact named %(name)s already exists — pick them from "
                      "the search instead.") % {"name": name})
            seen.add(name.lower())
            people.append({"name": name,
                           "email": (row.get("email") or "").strip(),
                           "phone": (row.get("phone") or "").strip()})
        return people
    
    # Hidden fields to store JSON arrays
    emails_data = forms.CharField(
        required=False,
        widget=forms.HiddenInput(attrs={"id": "emails_data"})
    )
    
    phones_data = forms.CharField(
        required=False,
        widget=forms.HiddenInput(attrs={"id": "phones_data"})
    )
    
    note_content = forms.CharField(
        label="Initial Note", widget=forms.Textarea, required=False
    )
    task_name = forms.CharField(max_length=200, label="Task Name", required=False)
    task_due_date = forms.DateField(
        label="Task Due Date",
        widget=forms.DateInput(attrs={"type": "date"}),
        required=False,
    )
    task_description = forms.CharField(
        widget=forms.Textarea, label="Task Description", required=False
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "task_due_date" in self.fields:
            self.fields["task_due_date"].initial = date.today()

    def clean_emails_data(self):
        import json
        emails_str = self.cleaned_data.get("emails_data", "")
        if not emails_str:
            return []
        try:
            emails = json.loads(emails_str)
            # Validate each email
            from django.core.validators import validate_email
            from django.core.exceptions import ValidationError as DjangoValidationError
            for email in emails:
                try:
                    validate_email(email)
                except DjangoValidationError:
                    raise forms.ValidationError(f"Invalid email: {email}")
            return emails
        except json.JSONDecodeError:
            return []
    
    def clean_phones_data(self):
        import json
        phones_str = self.cleaned_data.get("phones_data", "")
        if not phones_str:
            return []
        try:
            return json.loads(phones_str)
        except json.JSONDecodeError:
            return []
    
    def save(self, commit=True):
        instance = super().save(commit=False)
        # Set email and phone arrays
        if "emails_data" in self.fields:
            instance.email = self.cleaned_data.get("emails_data", [])
        if "phones_data" in self.fields:
            instance.phone = self.cleaned_data.get("phones_data", [])
        if commit:
            instance.save()
        return instance

    class Meta:
        model = Company
        exclude = ["email", "phone"]  # Exclude ArrayFields, we'll handle them manually
        widgets = {"country": forms.TextInput(attrs={"data-country-picker": ""})}


class NoteForm(ModelForm):
    class Meta:
        model = Note
        fields = ["content"]
        # Below is the give the form text area a class so I can adjust the css later manually.
        widgets = {"content": forms.Textarea(attrs={"class": "note_form_text_input"})}

