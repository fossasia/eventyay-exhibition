from pathlib import Path


TEMPLATES_DIR = Path(__file__).resolve().parents[1] / 'exhibition' / 'templates' / 'exhibitors'
TEMPLATES_USING_SHARED_HANDLE = [
    'product_categories.html',
    'products.html',
    'order_form.html',
    'call_questions.html',
    '_organization_row.html',
    'settings.html',
]


def test_exhibition_templates_reuse_core_drag_handle():
    assert not (TEMPLATES_DIR / '_drag_handle.html').exists()
    for name in TEMPLATES_USING_SHARED_HANDLE:
        content = (TEMPLATES_DIR / name).read_text(encoding='utf-8')
        assert "common/includes/drag_handle.html" in content, f'{name} must reuse core drag_handle.html'
        assert 'fa-arrows' not in content, f'{name} still contains legacy fa-arrows icon'
        assert 'dragsort-handle-column' in content, f'{name} must render leading dragsort-handle-column'


def test_exhibition_table_headers_include_leading_handle_column():
    for name in ('product_categories.html', 'products.html', 'order_form.html', 'call_questions.html', 'exhibitor_info.html', 'settings.html'):
        content = (TEMPLATES_DIR / name).read_text(encoding='utf-8')
        assert '<th class="dragsort-handle-column">' in content, f'{name} header missing handle column'
