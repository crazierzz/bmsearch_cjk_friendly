import asyncio
import io

from bmsearch.pager import Pager


class FakeOut(io.StringIO):
    pass


def run_pager(commands, pages=3):
    stdout = FakeOut()
    stdin = io.StringIO("".join(c + "\n" for c in commands))
    stderr = io.StringIO()
    rendered = []

    def render(page):
        rendered.append(page)
        stdout.write(f"[page {page}]\n")
        return page < pages

    async def main():
        pager = Pager(render, stdin=stdin, stdout=stdout, stderr=stderr)
        return await pager.run()

    asyncio.run(main())
    return rendered, stdout.getvalue(), stderr.getvalue()


def test_pager_next_prev_quit():
    rendered, out, err = run_pager(["n", "n", "p", "q"])
    assert rendered == [1, 2, 3, 2]
    assert "[page 1]" in out


def test_pager_enter_is_next():
    rendered, _, _ = run_pager(["", "q"])
    assert rendered == [1, 2]


def test_pager_stops_at_last_page():
    rendered, _, err = run_pager(["n", "n", "n", "q"])
    assert rendered == [1, 2, 3]
    assert "already on the last page" in err


def test_pager_prev_at_first_page():
    rendered, _, err = run_pager(["p", "q"])
    assert rendered == [1]
    assert "already on the first page" in err


def test_pager_eof_exits():
    stdout = FakeOut()
    stdin = io.StringIO("")
    rendered = []

    async def main():
        pager = Pager(lambda p: rendered.append(p) or True, stdin=stdin, stdout=stdout)
        return await pager.run()

    asyncio.run(main())
    assert rendered == [1]


def test_pager_number_calls_on_detail():
    calls = []
    stdout = FakeOut()
    stdin = io.StringIO("2\nq\n")

    async def on_detail(index):
        calls.append(index)

    async def main():
        pager = Pager(lambda p: True, on_detail=on_detail, stdin=stdin, stdout=stdout)
        return await pager.run()

    asyncio.run(main())
    assert calls == [2]


def test_pager_redraws_page_after_detail():
    """After "回车返回列表" the page the user came from must be printed again."""
    rendered = []
    stdout = FakeOut()
    stdin = io.StringIO("2\nq\n")

    async def on_detail(index):
        rendered.append(f"detail {index}")

    async def main():
        pager = Pager(lambda p: rendered.append(p) or True, on_detail=on_detail,
                      stdin=stdin, stdout=stdout)
        return await pager.run()

    asyncio.run(main())
    assert rendered == [1, "detail 2", 1]


def test_pager_clears_screen_before_each_page():
    from bmsearch.pager import CLEAR

    stdout = FakeOut()
    stdin = io.StringIO("n\nq\n")
    rendered = []

    async def main():
        pager = Pager(lambda p: rendered.append(p) or True, stdin=stdin,
                      stdout=stdout, clear=True)
        return await pager.run()

    asyncio.run(main())
    assert rendered == [1, 2]
    assert stdout.getvalue().count(CLEAR) == 2   # one per page, before the text


def test_pager_does_not_clear_by_default():
    from bmsearch.pager import CLEAR

    stdout = FakeOut()
    stdin = io.StringIO("q\n")

    async def main():
        pager = Pager(lambda p: True, stdin=stdin, stdout=stdout)
        return await pager.run()

    asyncio.run(main())
    assert CLEAR not in stdout.getvalue()
