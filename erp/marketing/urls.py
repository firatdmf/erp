from django.urls import path, include
from django.views.generic import RedirectView
from . import views
from . import api_stock_update
from . import storefront_prices
from . import views_csv_stock
from . import views_product_groups
from . import views_catalog_wording
from . import views_catalog
from . import views_quotes
from . import views_suppliers
app_name = "marketing"


urlpatterns = [
    # Mail system, moved in from the old `email_automation` app. Mounted here
    # so its names resolve as `marketing:dashboard`, `marketing:my_emails`, ...
    path("email/", include("marketing.urls_email")),

    path("",views.Index.as_view(),name="index"),
    path("product_list/",views.ProductList.as_view(),name="product_list"),
    path("product_detail/<int:pk>/",views.ProductDetail.as_view(),name="product_detail"),
    path("product/<int:pk>/share/", views.share_product, name="share_product"),
    path("product_create/",views.ProductCreate.as_view(),name="product_create"),
    path("product_edit/<int:pk>/",views.ProductEdit.as_view(),name="product_edit"),
    path("product/<int:pk>/variants/", views.product_variants, name="product_variants"),
    path("supplier_item/<int:pk>/", views_suppliers.supplier_item_update, name="supplier_item_update"),
    path("product/<int:pk>/delete/",views.ProductDelete.as_view(),name="product_delete"),
    path("product/bulk-delete/", views.product_bulk_delete, name="product_bulk_delete"),
    # Product groups (ürün grupları) — group settings, margin-based pricing
    # How catalog terms read per language: attribute names and values, and
    # product groups. Its old address keeps working for bookmarks.
    path("catalog-wording/", views_catalog_wording.catalog_wording, name="catalog_wording"),
    path("attribute-wording/", RedirectView.as_view(pattern_name="marketing:catalog_wording", query_string=True)),
    path("api/catalog_wording/", views_catalog_wording.catalog_wording_api, name="catalog_wording_api"),
    path("api/attribute-values/", views_catalog_wording.attribute_value_suggest, name="attribute_value_suggest"),
    path("api/variant-name/", views_catalog_wording.variant_name, name="variant_name"),
    path("api/variant-sku/", views_catalog_wording.variant_sku_read, name="variant_sku_read"),
    path("api/attribute-values/translate/", views_catalog_wording.attribute_value_translate,
         name="attribute_value_translate"),
    path("api/attribute-values/word/", views_catalog_wording.attribute_value_word, name="attribute_value_word"),
    path("product-groups/", views_product_groups.ProductGroupList.as_view(), name="product_group_list"),
    path("product-groups/new/", views_product_groups.ProductGroupCreate.as_view(), name="product_group_create"),
    path("product-groups/<int:pk>/", views_product_groups.ProductGroupDetail.as_view(), name="product_group_detail"),
    # Catalog PDF — same template rendered as HTML (fast to iterate on) and
    # through WeasyPrint. Copy is still hardcoded pending real product data.
    path("catalog/preview/", views_catalog.catalog_preview, name="catalog_preview"),
    path("catalog/pdf/", views_catalog.catalog_download, name="catalog_pdf"),
    # Quotes — a price given before there is an order (views_quotes).
    path("quotes/", views_quotes.quote_list, name="quote_list"),
    path("quotes/new/", views_quotes.QuoteForm.as_view(), name="quote_create"),
    path("quotes/product-search/", views_quotes.quote_product_search, name="quote_product_search"),
    path("quotes/rolls/", views_quotes.quote_roll_list, name="quote_roll_list"),
    path("quotes/<int:pk>/", views_quotes.quote_detail, name="quote_detail"),
    path("quotes/<int:pk>/edit/", views_quotes.QuoteForm.as_view(), name="quote_edit"),
    path("quotes/<int:pk>/print/", views_quotes.quote_print, name="quote_print"),
    path("quotes/<int:pk>/status/", views_quotes.quote_status, name="quote_status"),
    path("quotes/<int:pk>/convert/", views_quotes.quote_convert, name="quote_convert"),
    path("quotes/<int:pk>/share/", views_quotes.quote_share, name="quote_share"),
    # The client's link: open to anyone holding the secret (no sign-in).
    path("quotes/shared/<str:token>/", views_quotes.quote_shared, name="quote_shared"),
    # path("product_file_create/",views.ProductFileCreate.as_view(),name="product_file_create"),
    # below are for api routes
    path("api/get_product_categories",views.get_product_categories,name="get_product_categories"),
    path("api/create_product_category/",views.create_product_category,name="create_product_category"),
    path("api/get_products",views.get_products,name="get_products"),
    path("api/get_product",views.get_product,name="get_product"),
    # Prices, for a signed-in customer only (marketing/storefront_prices.py).
    path("api/storefront/prices/", storefront_prices.prices, name="storefront_prices"),
    path("api/update_product_stock/",api_stock_update.update_product_stock,name="update_product_stock"),
    path("api/product_file_delete/",views.ProductFileDelete.as_view(),name="product_file_delete"),
    path("api/update_variant_image_order/",views.update_variant_image_order,name="update_variant_image_order"),
    path("api/async_delete_cdn_files/",views.async_delete_cdn_files,name="async_delete_cdn_files"),
    path("api/file-info/<int:file_id>/",views.file_info_api,name="file_info_api"),
    path("api/temp_upload_file/",views.temp_upload_file,name="temp_upload_file"),
    path("api/cleanup_temp_files/",views.cleanup_temp_files,name="cleanup_temp_files"),
    path("api/instant_upload_file/",views.instant_upload_file,name="instant_upload_file"),
    path("api/instant_delete_file/",views.instant_delete_file,name="instant_delete_file"),
    path("api/instant_delete_variant/",views.instant_delete_variant,name="instant_delete_variant"),
    path("api/get_product_files/",views.get_product_files,name="get_product_files"),
    path("api/get_variant_files/",views.get_variant_files,name="get_variant_files"),
    path("api/link_files_to_variant/",views.link_files_to_variant,name="link_files_to_variant"),
    path("api/save_product_attributes/",views.save_product_attributes,name="save_product_attributes"),
    # Discount code API endpoints
    path("api/validate_discount_code/",views.validate_discount_code,name="validate_discount_code"),
    path("api/increment_discount_usage/",views.increment_discount_usage,name="increment_discount_usage"),
    
    # CSV Stock Update
    path("api/csv_stock_update/", views_csv_stock.csv_stock_update, name="csv_stock_update"),
    
    # Blog routes
    path("blog_list/",views.BlogList.as_view(),name="blog_list"),
    path("blog_create/",views.BlogCreate.as_view(),name="blog_create"),
    path("blog_edit/<int:pk>/",views.BlogEdit.as_view(),name="blog_edit"),
    path("blog_delete/<int:pk>/",views.BlogDelete.as_view(),name="blog_delete"),
    path("blog_publish/<int:pk>/",views.blog_set_published,name="blog_set_published"),
    path("api/upload_blog_image/",views.upload_blog_image,name="upload_blog_image"),
    path("api/upload_blog_html/",views.upload_blog_html,name="upload_blog_html"),
    path("api/delete_blog_image/",views.delete_blog_image,name="delete_blog_image"),
    path("api/get_blog_posts/",views.get_blog_posts,name="get_blog_posts"),
    path("api/get_blog_post/<slug:slug>/",views.get_blog_post,name="get_blog_post"),
    # Newsletter subscription
    path("api/subscribe/",views.newsletter_subscribe,name="newsletter_subscribe"),
    path("api/unsubscribe/",views.newsletter_unsubscribe,name="newsletter_unsubscribe"),
    path("subscribers/",views.SubscriberList.as_view(),name="subscriber_list"),
    path("api/guest_review/",views.guest_review,name="guest_review"),
    path("api/get_guest_reviews/<str:product_sku>/",views.get_guest_reviews,name="get_guest_reviews"),
]

