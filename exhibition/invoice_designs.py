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
    "event_showcase": {
        "name": _("Event showcase"),
        "description": _("Your event image or header as a wide photographic banner, with slate blue details."),
        "accent": "#183c70",
        "pale": "#e8effa",
        "title": 28,
    },
    "botanical": {
        "name": _("Botanical studio"),
        "description": _("Soft sage stationery, hand-drawn leaves and a balanced two-column layout."),
        "accent": "#315c45",
        "pale": "#e5efe6",
        "title": 27,
    },
    "aurora": {
        "name": _("Aurora creative"),
        "description": _("Lavender and ocean-blue abstract shapes, with bright editorial details."),
        "accent": "#573ca0",
        "pale": "#eee9fa",
        "title": 29,
    },
    "expo_grid": {
        "name": _("Expo architecture"),
        "description": _("Illustrated exhibition booths, structured orange and navy details and a lined margin."),
        "accent": "#a34415",
        "pale": "#fff0dc",
        "title": 27,
    },
}


def invoice_design(value):
    """Unknown legacy or programmatically supplied values use the default."""
    return value if isinstance(value, str) and value in INVOICE_DESIGNS else DEFAULT_INVOICE_DESIGN
