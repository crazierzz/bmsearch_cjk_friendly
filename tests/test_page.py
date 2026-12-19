from bmsearch import page


def test_offset():
    assert page.offset(1, 10) == 0
    assert page.offset(3, 20) == 40


def test_total_pages():
    assert page.total_pages(0, 10) == 0
    assert page.total_pages(1, 10) == 1
    assert page.total_pages(248, 10) == 25


def test_slice_window():
    items = list(range(25))
    window, has_next = page.slice_window(items, 3, 10)
    assert window == list(range(20, 25))
    assert has_next is False
    window, has_next = page.slice_window(items, 2, 10)
    assert window == list(range(10, 20))
    assert has_next is True


def test_pages_do_not_overlap():
    items = list(range(25))
    seen = []
    for p in (1, 2, 3):
        window, _ = page.slice_window(items, p, 10)
        seen.extend(window)
    assert seen == items
