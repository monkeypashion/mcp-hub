"""The suite does not keep a database open after the test that used it."""

from mcp_hub import server

_opened = []


def _open_one(path):
    conn = server._get_db(path)
    conn.execute("SELECT 1")
    _opened.append(str(path))


def test_first_opens_a_database(tmp_path):
    _open_one(tmp_path / "hub.db")
    assert _opened[-1] in server._local.conns


def test_second_finds_it_closed():
    assert _opened, "run the whole file: the first test opens it"
    assert not set(_opened) & set(server._local.conns)
