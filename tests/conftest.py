import base64

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils.timezone import now
from eventyay.base.models import Event, Organizer

_PNG_BYTES = base64.b64decode(
    b"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

STORED_IMAGES = {"logo": "exhibitors/logos/Acme/logo.png", "banner": "exhibitors/banners/Acme/banner.png"}


@pytest.fixture
def event(db):
    """Create a test event with an organizer."""
    organizer = Organizer.objects.create(name="Test Organizer", slug="test-organizer")
    event = Event.objects.create(
        organizer=organizer,
        name="Test Event",
        slug="test-event",
        live=True,
        date_from=now(),
    )
    return event


@pytest.fixture
def logo_upload():
    """The logo alone: the banner is optional, so this is a complete upload set for a valid post."""

    def make():
        return {"logo": SimpleUploadedFile("logo.png", _PNG_BYTES, content_type="image/png")}

    return make


@pytest.fixture
def image_uploads():
    """The logo is locked-required, so give both images where a test wants a complete profile."""

    def make():
        return {
            "logo": SimpleUploadedFile("logo.png", _PNG_BYTES, content_type="image/png"),
            "banner": SimpleUploadedFile("banner.png", _PNG_BYTES, content_type="image/png"),
        }

    return make
