"""Current-account (current account) routes, mounted at /accounting/.

Formerly the standalone ``current_account`` app served from /current account/. The
ledger belongs to accounting, so it lives here and the URLs read in
English: /accounting/accounts/, /accounting/invoices/, and so on.

Namespace is ``accounts`` rather than ``accounting`` so these names stay
separate from the older accounting routes (index, books, sales); reverse
them as ``accounts:list``, ``accounts:invoice_detail``, etc.

Routes come in two shapes.

COLLECTIONS name their book: /accounting/books/5/accounts/. A list, a
report or a create form has to be told which book's money it is about,
and putting that in the path rather than the session makes the page
bookmarkable and lets two tabs sit on two books at once. Each is wrapped
in ``book_scoped``, which resolves the id onto ``request.book`` and 404s
a book the viewer is not assigned.

OBJECTS do not: /accounting/accounts/912/. The row already knows its
book through its own FK, so repeating it in the path would only create
the possibility of the two disagreeing — /books/5/accounts/912/ where
912 belongs to book 2 — a mismatch every view would then have to check
for. These paths are unchanged from before the split.

Legacy unscoped collection URLs (/accounting/accounts/, and the rest as
they were) are kept as redirects to the viewer's working book, so old
bookmarks and links still land somewhere sensible.

Route ordering note: the literal segments that sit alongside an
``<int:pk>`` capture (invoices/settings/, statement/all/) are safe in any
order because ``int`` never matches a word, but they are listed first
anyway so the intent is obvious.
"""
from django.urls import path
from django.views.generic import RedirectView, TemplateView

from erp.roles import label_printers_only

from . import (
    statement_excel,
    views_check,
    views_invoice,
    views_payment,
    views_fx,
    views_purchase,
    views_files,
    views_report,
)
from . import views_accounts as views
from .book_scope import book_guarded, book_scoped
from .models import CheckOrPromissoryNote, EquityExpense, Invoice, Payment
from .models_accounts import CurrentAccount, CurrentAccountTransfer
from .views_accounts import LegacyCollectionRedirect as _Legacy

app_name = "accounts"


def scoped(route, view, name):
    """A collection page, addressed by book."""
    return path(f"books/<int:book_id>/{route}", book_scoped(view), name=name)


def owned(route, view, name, model, book_path="book"):
    """An object page, refused when the row's book is not the viewer's.

    The path still does not name the book — the row's FK does — but the
    row's book is now checked before the view runs. See book_guarded.
    """
    return path(route, book_guarded(view, model, book_path), name=name)


def legacy(route, name):
    """The pre-split URL, redirecting to the same page in the viewer's
    working book so old links keep working."""
    return path(route, _Legacy.as_view(target=f"accounts:{name}"),
                name=f"legacy_{name}")

urlpatterns = [
    # ------------------------------------------------------------------
    # Collections — one book's worth, named in the path.
    # ------------------------------------------------------------------
    scoped("accounts/",                  views.CurrentAccountList.as_view(),           "list"),
    scoped("accounts/new/",              views.CurrentAccountCreate.as_view(),         "create"),
    scoped("accounts/new/crm-search/",   views.CurrentAccountCreateCrmSearch.as_view(), "create_crm_search"),
    scoped("accounts/statement/",        views.CurrentAccountStatementAll.as_view(),   "statement_all"),
    scoped("accounts/fx/",               views_fx.FxReport.as_view(),                  "fx_report"),
    scoped("accounts/retail/",           views.RetailCurrentAccountRedirect.as_view(), "retail"),

    scoped("purchases/",                 views_purchase.PurchaseOrderList.as_view(), "purchase_order_list"),
    scoped("purchases/new/",             views_purchase.GoodsReceipt.as_view(),      "goods_receipt"),
    scoped("purchases/order/",           views_purchase.PurchaseOrderSave.as_view(), "purchase_order_save"),

    scoped("payments/",                  views_payment.PaymentList.as_view(),   "payment_list"),
    scoped("payments/new/",              views_payment.PaymentCreate.as_view(), "payment_create"),

    scoped("reports/",                   views_report.ReportIndex.as_view(),       "report_index"),
    scoped("reports/balance-sheet/",     views_report.BalanceSheet.as_view(),      "report_balance_sheet"),
    scoped("reports/trial-balance/",     views_report.TrialBalance.as_view(),      "report_trial_balance"),
    scoped("reports/credit-limit/",      views_report.CreditLimitReport.as_view(), "report_credit_limit"),
    scoped("reports/chart-of-accounts/", views_report.ChartOfAccounts.as_view(),   "report_chart_of_accounts"),
    scoped("reports/chart-of-accounts/<str:code>/", views_report.LedgerAccount.as_view(), "report_ledger_account"),
    scoped("reports/journal/",           views_report.Journal.as_view(),           "report_journal"),

    scoped("checks/",                    views_check.CheckList.as_view(),   "check_list"),
    scoped("checks/new/",                views_check.CheckCreate.as_view(), "check_create"),

    # ------------------------------------------------------------------
    # Spans books on purpose — neither scoped nor owned.
    # ------------------------------------------------------------------
    # A customer's accounts in several books read as one statement. Not
    # book-scoped, because the whole point is that it crosses books, and
    # not `owned`, because there is no single row whose FK could answer.
    # It guards itself instead, per account — see
    # views_accounts.select_combined_accounts.
    # One account or several: ?ids=139 or ?ids=139,1125.
    path("accounts/statement/print/",
         views.CurrentAccountStatementPrintCombined.as_view(),
         name="statement_print"),
    path("accounts/statement/excel/",
         statement_excel.combined_statement_excel,
         name="statement_excel"),
    # The old addresses, from when the page was named for the several-
    # account case. Links already sent keep working, query string and all.
    path("accounts/statement/combined/",
         RedirectView.as_view(pattern_name="accounts:statement_print",
                              query_string=True, permanent=True)),
    path("accounts/statement/combined/excel/",
         RedirectView.as_view(pattern_name="accounts:statement_excel",
                              query_string=True, permanent=True)),

    # ------------------------------------------------------------------
    # Objects — the row names its own book, so the path does not.
    # ------------------------------------------------------------------
    owned("accounts/<int:pk>/", views.CurrentAccountDetail.as_view(), "detail", CurrentAccount),
    # The statement is the account page's ledger now; old links land there
    # with their filters.
    owned("accounts/<int:pk>/statement/",
          RedirectView.as_view(pattern_name="accounts:detail", query_string=True, permanent=True),
          None, CurrentAccount),
    owned("accounts/<int:pk>/statement/orders/<int:order_pk>/lines/",
          views.CurrentAccountStatementOrderLines.as_view(), "statement_order_lines", CurrentAccount),
    owned("accounts/<int:pk>/statement/purchases/<int:invoice_pk>/lines/",
          views.CurrentAccountStatementPurchaseLines.as_view(), "statement_purchase_lines", CurrentAccount),
    owned("accounts/<int:pk>/edit/", views.CurrentAccountEdit.as_view(), "edit", CurrentAccount),
    owned("accounts/<int:pk>/crm-link/", views.CurrentAccountCrmLink.as_view(), "crm_link", CurrentAccount),
    owned("accounts/<int:pk>/crm-search/", views.CurrentAccountCrmSearch.as_view(), "crm_search", CurrentAccount),
    owned("accounts/<int:pk>/delete/", views.CurrentAccountDelete.as_view(), "delete", CurrentAccount),
    owned("accounts/<int:pk>/movements/new/", views.CurrentAccountMovementCreate.as_view(), "movement_create", CurrentAccount),
    owned("accounts/<int:pk>/movements/<int:mv_pk>/", views.CurrentAccountMovementDetail.as_view(), "movement_detail", CurrentAccount),
    owned("accounts/<int:pk>/movements/<int:mv_pk>/edit/", views.CurrentAccountMovementEdit.as_view(), "movement_edit", CurrentAccount),
    owned("accounts/<int:pk>/movements/<int:mv_pk>/credit-note/", views_invoice.CreditNote.as_view(), "credit_note", CurrentAccount),
    owned("accounts/<int:pk>/movements/<int:mv_pk>/credit-note/excel/", views_invoice.credit_note_excel, "credit_note_excel", CurrentAccount),
    owned("accounts/<int:pk>/movements/<int:mv_pk>/delete/", views.CurrentAccountMovementDelete.as_view(), "movement_delete", CurrentAccount),

    # A transfer belongs to two accounts, so it is not nested under either.
    # Every route below that names a row by id is `owned`, the POST-only
    # ones included: an action nobody can reach from a page they may open
    # is still an action anybody can post to.
    owned("accounts/transfers/<int:pk>/", views.CurrentAccountTransferDetail.as_view(), "transfer_detail", CurrentAccountTransfer),
    owned("accounts/transfers/<int:pk>/edit/", views.CurrentAccountTransferEdit.as_view(), "transfer_edit", CurrentAccountTransfer),
    owned("accounts/transfers/<int:pk>/undo/", views.CurrentAccountTransferUndo.as_view(), "transfer_undo", CurrentAccountTransfer),

    # Invoices are printouts of an order or a purchase (views_invoice); the
    # old invoice page only redirects to what it mirrored.
    owned("accounts/invoices/<int:pk>/", views_invoice.InvoiceRedirect.as_view(), "invoice_detail", Invoice),

    owned("accounts/purchases/<int:pk>/order/", views_purchase.PurchaseOrderSave.as_view(), "purchase_order_update", Invoice),
    owned("accounts/purchases/<int:pk>/confirm/", views_purchase.PurchaseOrderConfirm.as_view(), "purchase_order_confirm", Invoice),
    owned("accounts/purchases/<int:pk>/print/", views_purchase.PurchaseOrderPrint.as_view(), "purchase_order_print", Invoice),
    # Its documents (views_files): walled with the purchase.
    owned("accounts/purchases/<int:pk>/documents/", views_files.purchase_files, "purchase_documents", Invoice),
    owned("accounts/purchases/<int:pk>/documents/<int:doc_pk>/", views_files.purchase_file, "purchase_documents_file", Invoice),
    owned("accounts/purchases/<int:pk>/documents/<int:doc_pk>/delete/", views_files.purchase_file_delete, "purchase_documents_delete", Invoice),
    owned("accounts/purchases/<int:pk>/items/<int:item_pk>/labels/", label_printers_only(views_purchase.PurchaseItemLabels.as_view()), "purchase_item_labels", Invoice),
    owned("accounts/purchases/<int:pk>/", views_purchase.PurchaseOrderDetail.as_view(), "purchase_order_detail", Invoice),
    owned("accounts/purchases/<int:pk>/invoice/", views_invoice.PurchaseInvoice.as_view(), "purchase_invoice", Invoice),
    owned("accounts/purchases/<int:pk>/invoice/excel/", views_invoice.purchase_invoice_excel, "purchase_invoice_excel", Invoice),
    owned("accounts/purchases/<int:pk>/edit/", views_purchase.GoodsReceipt.as_view(), "goods_receipt_edit", Invoice),
    owned("accounts/purchases/<int:pk>/cancel/", views_purchase.PurchaseCancel.as_view(), "purchase_cancel", Invoice),
    owned("accounts/purchases/<int:pk>/detach/", views_purchase.PurchaseDetach.as_view(), "purchase_detach", Invoice),
    owned("accounts/purchases/<int:pk>/undo-receipt/", views_purchase.PurchaseUndoReceipt.as_view(), "purchase_undo_receipt", Invoice),
    owned("accounts/<int:pk>/processing-roll/", views_purchase.ProcessingRoll.as_view(), "processing_roll", CurrentAccount),
    owned("accounts/<int:pk>/fx/post/", views_fx.FxPost.as_view(), "fx_post", CurrentAccount),

    owned("accounts/payments/<int:pk>/", views_payment.PaymentDetail.as_view(), "payment_detail", Payment),
    owned("accounts/payments/<int:pk>/edit/", views_payment.PaymentEdit.as_view(), "payment_edit", Payment),
    owned("accounts/payments/<int:pk>/confirm/", views_payment.PaymentConfirm.as_view(), "payment_confirm", Payment),
    owned("accounts/payments/<int:pk>/cancel/", views_payment.PaymentCancel.as_view(), "payment_cancel", Payment),
    owned("accounts/payments/<int:pk>/delete/", views_payment.PaymentDelete.as_view(), "payment_delete", Payment),
    # Its papers — the bank slip, the card slip (views_files): walled with the payment.
    owned("accounts/payments/<int:pk>/files/", views_files.payment_files, "payment_files", Payment),
    owned("accounts/payments/<int:pk>/files/<int:doc_pk>/", views_files.payment_file, "payment_files_file", Payment),
    owned("accounts/payments/<int:pk>/files/<int:doc_pk>/delete/", views_files.payment_file_delete, "payment_files_delete", Payment),
    # An expense's receipt, walled with the expense's book.
    owned("accounts/expenses/<int:pk>/files/", views_files.expense_files, "expense_files", EquityExpense),
    owned("accounts/expenses/<int:pk>/files/<int:doc_pk>/", views_files.expense_file, "expense_files_file", EquityExpense),
    owned("accounts/expenses/<int:pk>/files/<int:doc_pk>/delete/", views_files.expense_file_delete, "expense_files_delete", EquityExpense),

    owned("accounts/checks/<int:pk>/", views_check.CheckDetail.as_view(), "check_detail", CheckOrPromissoryNote),
    owned("accounts/checks/<int:pk>/endorse/", views_check.CheckEndorse.as_view(), "check_endorse", CheckOrPromissoryNote),
    owned("accounts/checks/<int:pk>/deposit/", views_check.CheckDeposit.as_view(), "check_deposit", CheckOrPromissoryNote),
    owned("accounts/checks/<int:pk>/clear/", views_check.CheckClear.as_view(), "check_clear", CheckOrPromissoryNote),
    owned("accounts/checks/<int:pk>/bounce/", views_check.CheckBounce.as_view(), "check_bounce", CheckOrPromissoryNote),
    owned("accounts/checks/<int:pk>/cancel/", views_check.CheckCancel.as_view(), "check_cancel", CheckOrPromissoryNote),

    # ------------------------------------------------------------------
    # Book-independent.
    # ------------------------------------------------------------------
    # An FX rate is a fact about two currencies on a date; no book owns it.
    path("accounts/payments/fx-rate/", views_payment.fx_rate_lookup, name="fx_rate_lookup"),
    path("accounts/help/", TemplateView.as_view(
        template_name="accounts/help.html"), name="help"),

    # ------------------------------------------------------------------
    # Pre-split URLs, redirected to the same page in the working book.
    # ------------------------------------------------------------------
    legacy("accounts/",           "list"),
    legacy("accounts/new/",       "create"),
    legacy("accounts/statement/all/", "statement_all"),
    legacy("accounts/retail/",    "retail"),
    legacy("accounts/purchases/", "purchase_order_list"),
    legacy("accounts/purchases/new/", "goods_receipt"),
    legacy("accounts/payments/",  "payment_list"),
    legacy("accounts/payments/new/", "payment_create"),
    legacy("accounts/reports/",   "report_index"),
    legacy("accounts/reports/trial-balance/", "report_trial_balance"),
    legacy("accounts/reports/chart-of-accounts/", "report_chart_of_accounts"),
    legacy("accounts/reports/journal/",       "report_journal"),
    legacy("accounts/reports/credit-limit/",  "report_credit_limit"),
    legacy("accounts/checks/",    "check_list"),
    legacy("accounts/checks/new/", "check_create"),
]
