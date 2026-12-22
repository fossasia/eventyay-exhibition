from io import BytesIO

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings
from django.urls import reverse
from django_scopes import scopes_disabled
from eventyay.base.models import Product
from eventyay.base.models.auth import User
from eventyay.consts import SizeKey
from eventyay.helpers.models import Thumbnail
from PIL import Image

from exhibition.forms import ExhibitionProductForm
from exhibition.models import ExhibitionProduct, ExhibitionProductVariation


@pytest.fixture(autouse=True)
def media_root(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


@pytest.fixture
def organizer_client(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        organizer = User.objects.create_user(email="orga@example.com", password="secret")
        team = event.organizer.teams.create(name="Organizer", all_events=True, can_change_event_settings=True)
        team.members.add(organizer)
    client = Client()
    client.force_login(organizer)
    return client


def url(event, name, **kwargs):
    return reverse(
        f"plugins:exhibition:{name}",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, **kwargs},
    )


def picture(filename="booth.png", image_format="PNG", size=(1400, 1000)):
    data = BytesIO()
    Image.new("RGB", size=size, color="red").save(data, format=image_format)
    return SimpleUploadedFile(filename, data.getvalue(), content_type=Image.MIME[image_format])


def form_data(**kwargs):
    return {
        "name_0": "Booth",
        "purpose": "exhibition",
        "includes_booth": "on",
        "price": "100.00",
        "active": "on",
        **kwargs,
    }


def product(event):
    with scopes_disabled():
        return ExhibitionProduct.objects.get(event=event)


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_organizer_uploads_crops_and_publicly_displays_product_picture(event, organizer_client):
    create_url = url(event, "products.add")
    response = organizer_client.get(create_url)
    assert response.status_code == 200
    assert 'enctype="multipart/form-data"' in response.content.decode()
    assert 'id="cropperModal"' in response.content.decode()
    assert 'data-event-settings-image-tools="enabled"' in response.content.decode()
    assert 'accept=".png,.jpg,.gif,.jpeg,.webp"' in response.content.decode()
    assert "event-settings-images.js" in response.content.decode()
    assert (
        organizer_client.post(
            create_url,
            form_data(
                picture=picture(),
                picture_crop_x="100",
                picture_crop_y="100",
                picture_crop_w="1200",
                picture_crop_h="600",
            ),
        ).status_code
        == 302
    )

    booth = product(event)
    assert booth.picture.name.startswith("pub/test-organizer/test-event/exhibition-product-")
    assert booth.picture.name.endswith(".webp")
    with booth.picture.open("rb") as file, Image.open(file) as image:
        assert (image.format, image.size) == ("WEBP", (1000, 500))
    with scopes_disabled():
        assert not Product.objects.filter(event=event).exists()
        ExhibitionProduct.objects.create(event=event, name="Without picture")
    content = Client().get(url(event, "public_call")).content.decode()
    assert booth.picture.url in content
    assert content.count('class="productpicture"') == 1
    assert content.count('class="product-description with-picture"') == 1
    assert "Without picture" in content
    thumbnail = Thumbnail.objects.get(source=booth.picture.name, size="60x60^")
    assert thumbnail.thumb.url in content
    with thumbnail.thumb.open("rb") as file, Image.open(file) as image:
        assert image.size == (60, 60)
    edit_content = organizer_client.get(url(event, "products.edit", pk=booth.pk)).content.decode()
    assert booth.picture.url in edit_content
    assert 'class="thumbnailed-file-preview-container"' in edit_content
    assert 'class="thumbnailed-file-checkbox"' in edit_content
    assert Thumbnail.objects.filter(source=booth.picture.name, size="200x100").exists()


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
@pytest.mark.parametrize("expanded", [True, False])
def test_product_picture_appears_on_variation_headline(event, organizer_client, expanded):
    event.settings.set("show_variations_expanded", expanded)
    assert organizer_client.post(url(event, "products.add"), form_data(picture=picture())).status_code == 302
    booth = product(event)
    with scopes_disabled():
        ExhibitionProductVariation.objects.create(product=booth, value="Large")
    content = Client().get(url(event, "public_call")).content.decode()
    assert booth.picture.url in content
    assert content.count('class="productpicture"') == 1
    assert "Large" in content


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_organizer_keeps_replaces_removes_and_deletes_picture(
    event, organizer_client, django_capture_on_commit_callbacks
):
    assert organizer_client.post(url(event, "products.add"), form_data(picture=picture())).status_code == 302
    booth = product(event)
    storage = booth.picture.storage
    previous = booth.picture.name
    edit_url = url(event, "products.edit", pk=booth.pk)

    assert organizer_client.post(edit_url, form_data()).status_code == 302
    assert product(event).picture.name == previous
    assert storage.exists(previous)
    assert Client().get(url(event, "public_call")).status_code == 200
    assert organizer_client.get(edit_url).status_code == 200
    thumbnails = list(Thumbnail.objects.filter(source=previous).values_list("thumb", flat=True))
    assert len(thumbnails) == 2
    assert all(storage.exists(name) for name in thumbnails)

    with django_capture_on_commit_callbacks(execute=True):
        assert organizer_client.post(edit_url, form_data(picture=picture())).status_code == 302
    replacement = product(event).picture.name
    assert replacement != previous
    assert storage.exists(replacement)
    assert not storage.exists(previous)
    assert not Thumbnail.objects.filter(source=previous).exists()
    assert all(not storage.exists(name) for name in thumbnails)

    with django_capture_on_commit_callbacks(execute=True):
        assert organizer_client.post(edit_url, form_data(**{"picture-clear": "on"})).status_code == 302
    assert not product(event).picture
    assert not storage.exists(replacement)
    assert 'class="productpicture"' not in Client().get(url(event, "public_call")).content.decode()

    assert organizer_client.post(edit_url, form_data(picture=picture())).status_code == 302
    name = product(event).picture.name
    assert Client().get(url(event, "public_call")).status_code == 200
    thumb_name = Thumbnail.objects.get(source=name, size="60x60^").thumb.name
    with django_capture_on_commit_callbacks(execute=True):
        assert organizer_client.post(url(event, "products.delete", pk=booth.pk)).status_code == 302
    assert not storage.exists(name)
    assert not storage.exists(thumb_name)
    assert not Thumbnail.objects.filter(source=name).exists()


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_invalid_edit_keeps_existing_picture(event, organizer_client, django_capture_on_commit_callbacks):
    assert organizer_client.post(url(event, "products.add"), form_data(picture=picture())).status_code == 302
    booth = product(event)
    previous = booth.picture.name
    with django_capture_on_commit_callbacks(execute=True):
        response = organizer_client.post(
            url(event, "products.edit", pk=booth.pk), form_data(price="-1", picture=picture())
        )
    assert response.status_code == 200
    assert product(event).picture.name == previous
    assert booth.picture.storage.exists(previous)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("filename", "image_format"),
    [("booth.bmp", "BMP"), ("booth.png", "BMP"), ("booth.svg", "PNG")],
)
def test_incompatible_picture_type_is_rejected(event, filename, image_format):
    form = ExhibitionProductForm(data=form_data(), files={"picture": picture(filename, image_format)}, event=event)

    assert not form.is_valid()
    assert "picture" in form.errors


@pytest.mark.django_db
def test_oversized_picture_is_rejected(event, settings):
    settings.MAX_SIZE_CONFIG = {**settings.MAX_SIZE_CONFIG, SizeKey.UPLOAD_SIZE_IMAGE: 100}
    form = ExhibitionProductForm(data=form_data(), files={"picture": picture()}, event=event)

    assert not form.is_valid()
    assert "larger than" in str(form.errors["picture"]).lower()


@pytest.mark.django_db
def test_invalid_crop_coordinates_do_not_crash_form(event):
    form = ExhibitionProductForm(
        data=form_data(picture_crop_x="inf", picture_crop_y="1", picture_crop_w="1", picture_crop_h="1"),
        files={"picture": picture()},
        event=event,
    )
    assert form.is_valid(), form.errors


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_animated_gif_supported_like_ticket_products(event, organizer_client):
    data = BytesIO()
    frames = [Image.new("RGB", size=(80, 80), color=color) for color in ("red", "blue")]
    frames[0].save(data, format="GIF", save_all=True, append_images=frames[1:])
    upload = SimpleUploadedFile("booth.gif", data.getvalue(), content_type="image/gif")

    assert organizer_client.post(url(event, "products.add"), form_data(picture=upload)).status_code == 302
    booth = product(event)
    assert booth.picture.name.endswith(".gif")
    with booth.picture.open("rb") as file, Image.open(file) as image:
        assert image.is_animated
        assert image.n_frames == 2
    content = Client().get(url(event, "public_call")).content.decode()
    assert booth.picture.url in content
    assert Thumbnail.objects.filter(source=booth.picture.name, size="60x60^").exists()


@pytest.mark.django_db
def test_public_picture_must_be_a_valid_image(event):
    form = ExhibitionProductForm(
        data=form_data(),
        files={"picture": SimpleUploadedFile("booth.png", b"not an image")},
        event=event,
    )
    assert not form.is_valid()
    assert "picture" in form.errors
