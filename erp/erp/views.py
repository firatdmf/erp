from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.shortcuts import render
from django.views import View
from django.views.generic import TemplateView
from django.contrib.auth.decorators import login_required
from django.utils.decorators import method_decorator
from todo.models import Task
from crm.models import Contact, Company
from itertools import chain
from operator import attrgetter
from django.db.models import Value, CharField
from .search_utils import unaccent_icontains

# from django.contrib.auth.decorators import login_required
# from django.utils.decorators import method_decorator

# def index(request):
#     return HttpResponse('<h1>Welcome to the ERP!</h1>')
#     # return render(request,'erp/index.html')


@method_decorator(login_required, name="dispatch")
class index(TemplateView):
    template_name = "index.html"


from authentication.models import GoogleChatCredentials

class user_settings(View):
    template_name = "user_settings.html"

    def get(self, request):
        google_creds = None
        if request.user.is_authenticated:
            google_creds = GoogleChatCredentials.objects.filter(user=request.user).first()

        from authentication.member_roles import board
        from erp.branding import brand, brand_flag
        from operating.views_warehouse import _is_admin
        # The company tab shows the brand profile row: what documents
        # print.
        from erp.models import BrandProfile
        from erp.branding import TEXT_FIELDS
        row = BrandProfile.objects.first()
        brand_fields = [
            {
                "name": field,
                "value": (getattr(row, field, "") or "") if row else "",
                "effective": brand(setting),
            }
            for field, setting in TEXT_FIELDS.items()
        ]
        # WhatsApp, under Integrations: what was typed, with the default
        # as a placeholder. The token itself never goes back to the page.
        from erp.models import WhatsAppSettings
        from operating.order_whatsapp import CONFIG_FIELDS, whatsapp_config
        wa_row = WhatsAppSettings.objects.first()
        wa_cfg = whatsapp_config()
        whatsapp = {
            field: {
                "value": (getattr(wa_row, field, "") or "") if wa_row else "",
                "effective": wa_cfg[field],
            }
            for field in CONFIG_FIELDS if field != "access_token"
        }
        return render(request, self.template_name, {
            "whatsapp": whatsapp,
            "whatsapp_enabled": wa_cfg["enabled"],
            "whatsapp_ready": wa_cfg["ready"],
            "whatsapp_has_token": bool(wa_cfg["access_token"]),
            "google_creds": google_creds,
            "is_google_connected": google_creds is not None,
            "user": request.user,
            "is_brand_admin": _is_admin(request.user),
            "brand_fields": {f["name"]: f for f in brand_fields},
            "brand_nejum_credit": brand_flag("NEJUM_CREDIT", True),
            **({"role_board": board()} if request.user.is_superuser else {}),
        })


@method_decorator(login_required, name="dispatch")
class RoleBoardUpdate(View):
    """Settings → Members & permissions: the role board's every change,
    one POST each, answered in JSON.

    action=move        member, role   — put a member in a role, or in or out of
                                        Superadmin (role=superadmin); answers
                                        with their card, redrawn
    action=books       member, book, assigned=on|off — the books they work in
    action=permission  role, permission, granted=on|off
    action=create      name           — a new, empty role; answers with its card
    action=rename      role, name
    action=delete      role           — only an empty one

    Superusers only. A permission decides what someone may see and do
    across every book on the install, so handing them out belongs to
    whoever runs the whole install — not to a book's admin, who could
    otherwise widen their own reach. See authentication.member_roles.
    """

    def post(self, request):
        from django.db import IntegrityError, transaction
        from django.http import JsonResponse
        from django.utils.translation import gettext as _
        from django.template.loader import render_to_string
        from accounting.models import Book
        from authentication.member_roles import (
            SUPERADMIN, Refused, board, leave_superadmin, make_superadmin, put_in_role,
            role_card, set_member_book, set_role_permission)
        from authentication.models import GRANTS, Member, Role

        def refuse(text):
            return JsonResponse({"ok": False, "error": text}, status=400)

        if not request.user.is_superuser:
            return JsonResponse({"ok": False, "error": _("Only a superuser can change permissions.")},
                                status=403)
        action = request.POST.get("action") or ""
        name = (request.POST.get("name") or "").strip()[:60]
        member = None
        if action in ("move", "books"):
            member = (Member.objects.filter(pk=request.POST.get("member") or 0,
                                            user__isnull=False, user__is_active=True)
                      .select_related("user").first())
            if member is None:
                return refuse(_("Member not found."))
        if action == "books":
            book = Book.objects.filter(pk=request.POST.get("book") or 0).first()
            if book is None:
                return refuse(_("Book not found."))
            set_member_book(member, book, request.POST.get("assigned") == "on")
            return JsonResponse({"ok": True})

        to_superadmin = action == "move" and request.POST.get("role") == SUPERADMIN
        role = None
        if action != "create" and not to_superadmin:
            role = Role.objects.filter(pk=request.POST.get("role") or 0).first()
            if role is None:
                return refuse(_("Role not found."))

        if action == "move":
            try:
                if to_superadmin:
                    make_superadmin(member)
                elif member.user.is_superuser:
                    leave_superadmin(member, role, request.user)
                else:
                    put_in_role(member, role)
            except Refused as why:
                return refuse(str(why))
            # Their card, redrawn: a superadmin's shows all books, anyone
            # else's the books they work in.
            now = board()
            mine = next(m for m in (now["superadmin"]["members"]
                                    + [p for r in now["roles"] for p in r["members"]])
                        if m.pk == member.pk)
            html = render_to_string("partials/role_member_card.html",
                                    {"m": mine, "role_board": now}, request=request)
            return JsonResponse({"ok": True, "html": html})
        if action == "permission":
            perm = request.POST.get("permission") or ""
            if perm not in GRANTS:
                return refuse(_("Unknown permission."))
            set_role_permission(role, perm, request.POST.get("granted") == "on")
            return JsonResponse({"ok": True})
        if action in ("create", "rename"):
            if not name:
                return refuse(_("Give the role a name."))
            try:
                with transaction.atomic():
                    if action == "create":
                        role = Role.objects.create(name=name)
                    else:
                        role.name = name
                        role.save(update_fields=["name"])
            except IntegrityError:
                return refuse(_("There is already a role called “%(name)s”.") % {"name": name})
            out = {"ok": True, "role": role.pk, "name": role.name}
            if action == "create":
                # The new card, drawn as the board draws its others, for
                # the page to put in place without reloading.
                out["html"] = render_to_string("partials/role_card.html",
                                               {"r": role_card(role)}, request=request)
            return JsonResponse(out)
        if action == "delete":
            if role.members.exists():
                return refuse(_("Move everyone out of the role before deleting it."))
            role.delete()
            return JsonResponse({"ok": True})
        return refuse(_("Unknown action."))


@method_decorator(login_required, name="dispatch")
class BrandProfileUpdate(View):
    """Save the company's own identity — what its documents print.

    Admin only: this is the name, address and tax number every customer
    document signs with, not a personal preference. Answers with the
    same inline banner the other Settings forms use (htmx swaps it in).
    """

    def post(self, request):
        from django.utils.translation import gettext as _
        from erp.branding import TEXT_FIELDS
        from erp.models import BrandProfile
        from erp.ownership import is_install_admin as _is_admin

        def banner(ok, text):
            colour = ("#d1fae5", "#065f46") if ok else ("#fee2e2", "#991b1b")
            icon = "check-circle" if ok else "exclamation-circle"
            return HttpResponse(
                f'<div class="alert" role="alert" style="padding:1rem;'
                f'background-color:{colour[0]};color:{colour[1]};'
                f'border-radius:0.5rem;margin-bottom:1rem;">'
                f'<i class="fas fa-{icon}"></i> {text}</div>')

        if not _is_admin(request.user):
            return banner(False, _("Only an administrator can change the company profile."))

        row = BrandProfile.get()
        for field in TEXT_FIELDS:
            if field in request.POST:
                setattr(row, field, (request.POST.get(field) or "").strip())
        row.nejum_credit = request.POST.get("nejum_credit") == "on"
        row.updated_by = request.user
        try:
            row.full_clean()
        except ValidationError as exc:
            return banner(False, "; ".join(
                f"{f}: {' '.join(m)}" for f, m in exc.message_dict.items()))
        row.save()
        return banner(True, _("Company profile updated."))


@method_decorator(login_required, name="dispatch")
class WhatsAppSettingsUpdate(View):
    """Save the WhatsApp connection, and optionally try it.

    Admin only — it holds the token that sends messages in the company's
    name. "Save & send test" saves first, then sends the shipped template
    to the number typed beside it and reports what Meta answered, since a
    refused order message is otherwise only a line in the server log.
    """

    def post(self, request):
        from django.utils.html import escape
        from django.utils.translation import gettext as _
        from erp.models import WhatsAppSettings
        from operating.order_whatsapp import CONFIG_FIELDS, send_test_whatsapp
        from erp.ownership import is_install_admin as _is_admin

        def banner(ok, text):
            colour = ("#d1fae5", "#065f46") if ok else ("#fee2e2", "#991b1b")
            icon = "check-circle" if ok else "exclamation-circle"
            return HttpResponse(
                f'<div class="alert" role="alert" style="padding:1rem;'
                f'background-color:{colour[0]};color:{colour[1]};'
                f'border-radius:0.5rem;margin-bottom:1rem;">'
                f'<i class="fas fa-{icon}"></i> {escape(text)}</div>')

        if not _is_admin(request.user):
            return banner(False, _("Only an administrator can change the WhatsApp settings."))

        row = WhatsAppSettings.get()
        for field in CONFIG_FIELDS:
            if field not in request.POST:
                continue
            value = (request.POST.get(field) or "").strip()
            # The token box is always empty on the page: leaving it so
            # keeps the token already saved.
            if field == "access_token" and not value:
                continue
            if field == "default_country_code":
                value = value.lstrip("+")
            setattr(row, field, value)
        row.enabled = request.POST.get("enabled") == "on"
        row.updated_by = request.user
        try:
            row.full_clean()
        except ValidationError as exc:
            return banner(False, "; ".join(
                f"{f}: {' '.join(m)}" for f, m in exc.message_dict.items()))
        row.save()

        if request.POST.get("action") == "test":
            sent, detail = send_test_whatsapp(request.POST.get("test_phone"))
            if sent:
                return banner(True, _("Saved. Meta accepted a test message to %(phone)s.")
                              % {"phone": detail})
            return banner(False, _("Saved, but the test message was not sent: %(reason)s")
                          % {"reason": detail})
        return banner(True, _("WhatsApp settings saved."))


class test_page(TemplateView):
    template_name = "test_page.html"

class test_page2(TemplateView):
    template_name = "test_page2.html"


# ------------------- Dashboard ------------------- below things do exactly the same thing.  Leaving this for your future reference

# def dashboard(request):
#     return render(request, "dashboard.html", {"title": "Dashboarsssd"})

# class Dashboard(TemplateView):
#     template_name = "dashboard.html"

#     def get_context_data(self, **kwargs):
#         context = super().get_context_data(**kwargs)
#         context["title"] = "Dashboasadszortzortadsadrd"
#         return context

class Dashboard(View):
    template_name = "dashboard.html"

    def get(self, request, *args, **kwargs):
        from django.http import HttpResponse
        from django.template.loader import render_to_string
        from datetime import datetime, timedelta, time
        from django.utils import timezone
        from team.models import TeamMeeting
        from team.models import TeamMember
        from django.db.models import Q, Subquery, OuterRef, Value
        from django.utils.timezone import make_aware

        # Check if this is an AJAX request for tasks by date
        selected_date = request.GET.get('date')
        task_tab = request.GET.get('tab', 'myTasks')  # Default to myTasks
        
        if selected_date:
            try:
                # Convert string to date object
                date_obj = datetime.strptime(selected_date, '%Y-%m-%d').date()
                today = timezone.localdate()
                
                # Calculate start and end of the selected day for index-friendly range query
                # This allow DB to use specific datetime index instead of casting column to date
                day_start = make_aware(datetime.combine(date_obj, time.min))
                day_end = make_aware(datetime.combine(date_obj, time.max))

                # Get current user's member
                current_member = request.user.member if hasattr(request.user, 'member') else None
                current_user = request.user
                
                print(f"\n=== Dashboard AJAX Debug ===")
                print(f"Date: {date_obj}, Tab: {task_tab}")
                
                # Base query - date filtering
                if date_obj == today:
                    # If selected date is today, show all tasks up to and including today
                    # For index usage: due_date <= today
                    base_query = Task.objects.filter(completed=False, due_date__lte=today)
                else:
                    # For other dates, show range of that day
                    # Task.due_date is DateField, so exact match is fine and indexed
                    base_query = Task.objects.filter(completed=False, due_date=date_obj)
                
                # Apply tab filter - only show myTasks for calendar
                if task_tab == 'myTasks':
                    # Include tasks where user is the member, in assignees, OR is the creator
                    tasks = list(base_query.filter(
                        Q(member=current_member) | Q(assignees=current_member) | Q(created_by=current_member)
                    ).distinct().select_related('contact', 'company', 'member', 'member__user', 'created_by', 'created_by__user').order_by('-due_date'))
                    # Annotate deletion permission so the template can hide
                    # the trash icon on tasks the current user isn't allowed to
                    # remove (e.g. someone else assigned the task to me).
                    for _t in tasks:
                        _t.can_be_deleted_by_user = _t.can_be_deleted_by(current_user)

                    # ─── DEBUG: log Python/Django/server info + each task's contact/company ───
                    import sys, socket, os
                    from django.conf import settings
                    try:
                        from django import get_version as _dj_ver
                        dj_v = _dj_ver()
                    except Exception:
                        dj_v = '?'
                    print(f"\n{'='*60}")
                    print(f"🐍 [DASHBOARD DEBUG] Server={socket.gethostname()} Port={request.META.get('SERVER_PORT')} PID={os.getpid()}")
                    print(f"   Python={sys.version.split()[0]}  Django={dj_v}")
                    print(f"   DB={settings.DATABASES['default'].get('NAME')} HOST={settings.DATABASES['default'].get('HOST')}")
                    print(f"   user={current_user} member={current_member}")
                    print(f"   My Tasks count: {len(tasks)}")
                    for t in tasks[:30]:
                        cname = (getattr(getattr(t, 'contact', None), 'name', None) if t.contact_id else None)
                        coname = (getattr(getattr(t, 'company', None), 'name', None) if t.company_id else None)
                        print(f"   • Task#{t.id} {t.name!r} | contact_id={t.contact_id}({cname!r}) company_id={t.company_id}({coname!r})")
                    print(f"{'='*60}\n")
                    
                    # Fetch Team Meetings using Range for DatetimeField (Index Optimized)
                    meetings_query = TeamMeeting.objects.filter(
                        Q(team__members=current_user) | 
                        Q(participants=current_user) |
                        Q(organizer=current_user),
                        scheduled_at__range=(day_start, day_end)
                    ).select_related('organizer', 'team').prefetch_related('participants').order_by('scheduled_at').distinct()
                    
                    meetings = list(meetings_query)
                    print(f"Meetings count: {len(meetings)}")

                else:  # assignedTasks
                    tasks = list(base_query.filter(created_by=current_member).exclude(member=current_member).select_related('contact', 'company', 'member', 'member__user', 'created_by', 'created_by__user').order_by('-due_date'))
                    for _t in tasks:
                        _t.can_be_deleted_by_user = _t.can_be_deleted_by(current_user)
                    meetings = []
                    print(f"Assigned Tasks count: {len(tasks)}")
                    for t in tasks:
                        print(f"  - Task ID {t.id}: {t.name} -> {t.member}")
                print(f"========================\n")
                
                # Render tasks using the same template
                html = render_to_string('todo/components/tasks.html', {
                    'tasks': tasks,
                    'meetings': meetings,
                    'sort_type': 'dictsortreversed',
                    'page_type': 'dashboard_calendar',
                    'csrf_token': request.META.get('CSRF_COOKIE'),
                    'path': request.path,
                    'member': request.user.member if hasattr(request.user, 'member') else None,
                    'request': request,
                })
                
                return HttpResponse(html)
            except ValueError:
                return HttpResponse('<div class="tasks_component"><ul><li style="color: red;">Invalid date format</li></ul></div>')
        
        # Sync Google Tasks on full page load
        if request.user.is_authenticated:
            try:
                from todo.google_tasks import sync_from_google
                sync_from_google(request.user)
            except Exception as e:
                print(f"Error syncing from Google Tasks on dashboard load: {e}")
                
        return render(request, self.template_name, {"title": "Dashboard"})
    

    


# ------------------- Search Redesign -------------------

from django.db.models import Q
from django.http import JsonResponse
from django.urls import reverse

class GlobalSearch(View):
    """The top-bar command palette's backend.

    Every row it returns is a door, so every row has to open. A result
    the viewer may not reach is worse than no result: it looks like the
    thing was found and then refuses on click. `_visible` therefore runs
    each result's own URL through the same gate the middleware enforces
    (erp.roles.may_read) rather than through a second hand-written list
    of what a role may search — the same reasoning as
    erp.roles.may_use_nav_item. A result type added here tomorrow is
    filtered correctly without anyone remembering to come back.
    """

    def _product_url(self, product, restricted):
        """Where a product result goes.

        The read-only detail page, for everyone. A search result is a way
        to LOOK something up; the detail page links on to the edit form
        for anyone who may change the product.
        """
        try:
            return reverse("marketing:product_detail", args=[product.id])
        except Exception:
            return '#'

    def _visible(self, results, restricted):
        if not restricted:
            return results
        from erp.roles import (is_accounts_path, is_operations_manager, is_order_path,
                               is_sales_rep, may_read, sees_accounts)
        user = self.request.user
        if is_sales_rep(user):
            results = [r for r in results if may_read(r.get('url') or '')]
        if is_operations_manager(user):
            results = [r for r in results if not is_order_path(r.get('url') or '')]
        if not sees_accounts(user):
            results = [r for r in results if not is_accounts_path(r.get('url') or '')]
        return results

    def _orders(self):
        """The orders this viewer may open: those of their books. One with
        no book yet (a web order not given an account) is an install
        admin's, as on its own page (accounting.book_scope.order_book_guarded)."""
        from accounting.services_accounts import member_books
        from erp.ownership import is_install_admin
        from operating.models import Order

        user = self.request.user
        if is_install_admin(user):
            return Order.objects.all()
        return Order.objects.filter(
            current_account__book__in=member_books(getattr(user, "member", None)))

    def _ranked(self, model, query):
        """Contacts or companies matching `query`, best first.

        A name that IS the query comes first, then names that start with
        it, then the rest; inside each, whoever we last dealt with — their
        newest order or account entry — comes first. A short list cut at
        five showed the oldest records otherwise, so a customer typed by
        name was hidden behind namesakes we no longer trade with.
        """
        from django.db.models import Case, F, IntegerField, OuterRef, Subquery, TextField, When
        from django.db.models.functions import Cast, Greatest
        from accounting.models_accounts import CurrentAccountMovement
        from operating.models import Order
        from .search_utils import fold_search_term

        matches = model.objects.here().annotate(
            email_text=Cast('email', TextField()),
            phone_text=Cast('phone', TextField()),
        ).filter(
            # Notes too: a cargo code or city taken out of a legacy
            # name went into the record's note (CR21).
            unaccent_icontains(query, 'name', 'notes__content') |
            Q(email_text__icontains=query) |
            Q(phone_text__icontains=query)
        )
        owner = 'contact' if model is Contact else 'company'
        last_order = (Order.objects.filter(**{owner: OuterRef('pk')})
                      .order_by('-created_at').values('created_at')[:1])
        last_entry = (CurrentAccountMovement.objects
                      .filter(**{f'current_account__{owner}': OuterRef('pk')})
                      .order_by('-created_at').values('created_at')[:1])
        folded = fold_search_term(query).strip()
        return model.objects.filter(pk__in=matches.values('pk')).annotate(
            name_rank=Case(
                When(name__unaccent__iexact=folded, then=0),
                When(name__unaccent__istartswith=folded, then=1),
                default=2, output_field=IntegerField()),
            # Postgres GREATEST skips NULLs: one side is enough.
            last_seen=Greatest(Subquery(last_order), Subquery(last_entry)),
        ).order_by('name_rank', F('last_seen').desc(nulls_last=True), 'name', 'pk')

    # The kinds the All tab cuts short, and the search that holds each.
    KIND_TABS = {'Contact': 'contacts', 'Company': 'contacts',
                 'Product': 'products', 'Order': 'orders'}

    def _show_all(self, results, totals):
        """For the All tab: each kind cut short and how many there are —
        only for kinds the viewer still sees."""
        from django.utils.translation import ngettext

        labels = {
            'Contact': lambda n: ngettext(
                "Show all %(count)s contact", "Show all %(count)s contacts", n),
            'Company': lambda n: ngettext(
                "Show all %(count)s company", "Show all %(count)s companies", n),
            'Product': lambda n: ngettext(
                "Show all %(count)s product", "Show all %(count)s products", n),
            'Order': lambda n: ngettext(
                "Show all %(count)s order", "Show all %(count)s orders", n),
        }
        shown = {}
        for r in results:
            shown[r['type']] = shown.get(r['type'], 0) + 1
        more = {}
        for kind, total in totals.items():
            if shown.get(kind) and total > shown[kind]:
                more[kind] = {'count': total,
                              'label': labels[kind](total) % {'count': total}}
        return more

    def get(self, request, *args, **kwargs):
        from erp.roles import is_operations_manager, is_sales_rep, sees_accounts

        query = request.GET.get('q', '').strip()
        search_type = request.GET.get('type', 'all')
        # "Show all 13 contacts" on the All tab: that one kind, in full,
        # for this search alone — the tab that holds it does the search.
        kind = request.GET.get('kind')
        if kind in self.KIND_TABS:
            search_type = self.KIND_TABS[kind]
        else:
            kind = None
        # Whether this viewer's reach is narrower than the search's.
        restricted = (is_sales_rep(request.user) or is_operations_manager(request.user)
                      or not sees_accounts(request.user))
        results = []

        # If query is empty, we might want to return "Recent" items for specific tabs
        if not query or len(query) < 2:
            if search_type == 'products':
                from marketing.models import Product
                # Return last 50 products
                recent_products = (
                    Product.objects.all()
                    .select_related('primary_image')
                    .order_by('-id')[:50]
                )
                for p in recent_products:
                    url = self._product_url(p, restricted)
                    pi = p.card_photo
                    image = (
                        getattr(pi, 'thumbnail_url', None)
                        or getattr(pi, 'file_url', None)
                        or None
                    )
                    results.append({
                        'type': 'Product',
                        'name': p.title,
                        'detail': p.sku,
                        'url': url,
                        'icon': 'fa-box',
                        'image': image,
                    })
                return JsonResponse({'results': self._visible(results, restricted)})
            
            elif search_type == 'orders':
                from operating.models import Order
                # Return last 50 orders
                recent_orders = self._orders().order_by('-id')[:50]
                for o in recent_orders:
                     try:
                        url = reverse('operating:order_detail', args=[o.id])
                     except:
                        url = '#'
                     results.append({
                        'type': 'Order',
                        'name': o.order_number or f"Order #{o.id}",
                        'detail': o.get_status_display(),
                        'url': url,
                        'icon': 'fa-shopping-cart'
                    })
                return JsonResponse({'results': self._visible(results, restricted)})
            
            # For other cases (all, contacts, etc.) return empty or let frontend handle defaults
            return JsonResponse({'results': []})

        limit = 50 if search_type != 'all' else 5
        # The All tab shows a few of each kind; how many there are in all
        # lets it offer the tab that lists the rest.
        totals = {}
        count_all = search_type == 'all'

        # 1. Contacts (email and phone are ArrayFields, so we need special handling)
        # The second line is the city and country, in the reader's language.
        from operating.cities import place_text
        if search_type in ['all', 'contacts']:
            ranked = self._ranked(Contact, query)
            contacts = ranked[:limit]
            if count_all:
                totals['Contact'] = ranked.count()
            for c in contacts:
                try:
                    url = reverse('crm:contact_detail', args=[c.id])
                except:
                    url = '#'
                results.append({
                    'type': 'Contact',
                    'name': c.name,
                    'detail': place_text(c.city, c.country) or (c.email[0] if c.email else ''),
                    'url': url,
                    'icon': 'fa-user'
                })

        # 2. Companies (email and phone are also ArrayFields)
        if search_type in ['all', 'contacts']:
            ranked = self._ranked(Company, query)
            companies = ranked[:limit]
            if count_all:
                totals['Company'] = ranked.count()
            for c in companies:
                try:
                    url = reverse('crm:company_detail', args=[c.id])
                except:
                    url = '#'
                results.append({
                    'type': 'Company',
                    'name': c.name,
                    'detail': place_text(c.city, c.country) or c.status,
                    'url': url,
                    'icon': 'fa-building'
                })

        # 3. Products
        if search_type in ['all', 'products']:
            from marketing.models import Product
            matching = Product.objects.filter(unaccent_icontains(query, 'title', 'sku'))
            products = matching.select_related('primary_image')[:limit]
            if count_all:
                totals['Product'] = matching.count()
            for p in products:
                url = self._product_url(p, restricted)
                # Prefer the small thumbnail; fall back to full file_url.
                pi = p.card_photo
                image = (
                    getattr(pi, 'thumbnail_url', None)
                    or getattr(pi, 'file_url', None)
                    or None
                )
                results.append({
                    'type': 'Product',
                    'name': p.title,
                    'detail': p.sku,
                    'url': url,
                    'icon': 'fa-box',
                    'image': image,
                })
            
        # 4. Tasks (Todo) -- Mapped to 'orders' tab? No, maybe 'all' only or add 'tasks' tab. 
        # User didn't ask for task tab specifically but we have it.
        # Let's include in 'all' or if we add a 'search-tasks' tab. 
        # For now 'all' only unless user asks.
        if search_type == 'all':
            tasks = Task.objects.filter(
                unaccent_icontains(query, 'name', 'description')
            )[:5]
            for t in tasks:
                try:
                    url = reverse('todo:task_detail', args=[t.id])
                except:
                    url = '#'
                results.append({
                    'type': 'Task',
                    'name': t.name,
                    'detail': t.priority,
                    'url': url,
                    'icon': 'fa-check-circle'
                })
            
        # 5. Orders
        if search_type in ['all', 'orders']:
            from operating.models import Order
            order_filter = unaccent_icontains(query, 'order_number')
            # Only add id filter if query is numeric
            if query.isdigit():
                order_filter |= Q(id=int(query))
            matching = self._orders().filter(order_filter)
            orders = matching[:limit]
            if count_all:
                totals['Order'] = matching.count()
            for o in orders:
                 try:
                    url = reverse('operating:order_detail', args=[o.id])
                 except:
                    url = '#'
                 results.append({
                    'type': 'Order',
                    'name': o.order_number or f"Order #{o.id}",
                    'detail': o.get_status_display(),
                    'url': url,
                    'icon': 'fa-shopping-cart'
                })

        if kind:
            results = [r for r in results if r['type'] == kind]
        results = self._visible(results, restricted)
        return JsonResponse({'results': results, 'more': self._show_all(results, totals)})

