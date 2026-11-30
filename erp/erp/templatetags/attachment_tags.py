"""{% files_of record as documents %}: a record's files (erp.attachments).
{% filed_of record as filed %}: the same, sorted into the record's folders."""
from django import template

register = template.Library()


@register.simple_tag
def files_of(record):
    from erp.attachments import files_of as _files_of
    return _files_of(record) if record else []


@register.simple_tag
def filed_of(record):
    from erp.attachments import filed
    return filed(record) if record else {"folders": [], "loose": [], "count": 0}
