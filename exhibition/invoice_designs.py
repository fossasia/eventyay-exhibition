"""Built-in invoice appearances, independent of financial/order data."""

from django.utils.translation import gettext_lazy as _

DEFAULT_INVOICE_DESIGN = "classic"
INVOICE_DESIGNS = {
    "classic": {
        "name": _("Classic ledger"),
        "description": _("Traditional two-column layout with a blue ledger table."),
        "accent": "#245b8f",
        "pale": "#eaf1f8",
        "title": 22,
    },
    "modern": {
        "name": _("Modern teal"),
        "description": _("Bold teal headline, dark table header and contemporary buyer details."),
        "accent": "#087e85",
        "pale": "#e6f5f3",
        "title": 28,
    },
    "heritage": {
        "name": _("Heritage"),
        "description": _("Warm burgundy and gold, centered title and an elegant framed page."),
        "accent": "#7c2943",
        "pale": "#fbf1e4",
        "title": 24,
    },
    "minimal": {
        "name": _("Minimal ink"),
        "description": _("Monochrome, generous whitespace and a clean editorial layout."),
        "accent": "#222222",
        "pale": "#f4f4f4",
        "title": 30,
    },
}


def invoice_design(value):
    """Unknown legacy or programmatically supplied values use the default."""
    return value if isinstance(value, str) and value in INVOICE_DESIGNS else DEFAULT_INVOICE_DESIGN
