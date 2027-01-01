"""The configuration file: what it gives, and that whatever it is not sure of is refused by name."""

from __future__ import annotations

import pytest

from wardowl._config import ConfigError, Settings

SECRET = "s3cr3t-value"  # noqa: S105


def _table(text, environ=None):
    return Settings(f"[store]\n{text}", environ or {}, ["store", "identity"]).table("store")


def test_it_reads_each_kind_of_setting():
    table = _table(
        'kind = "qdrant"\nurl = "https://db.internal:6333/a"\nlimit = 5\ntimeout = 2.5\nhybrid = true\n'
        'fields = ["title", "source"]\napi_key = { env = "QDRANT_KEY" }\nname = { env = "NAME" }',
        {"QDRANT_KEY": SECRET, "NAME": "docs"},
    )
    assert table.choice("kind", ["pgvector", "qdrant"]) == "qdrant"
    assert table.url("url") == "https://db.internal:6333/a"
    assert (table.integer("limit"), table.seconds("timeout"), table.flag("hybrid")) == (5, 2.5, True)
    assert table.texts("fields") == ["title", "source"]
    assert table.secret("api_key") == SECRET
    assert table.text("name") == "docs"
    table.finish()


def test_a_default_is_used_only_when_the_setting_is_absent():
    table = _table("limit = 7")
    assert table.integer("limit", 5) == 7
    assert table.integer("most", 20) == 20
    assert table.text("name", None) is None
    assert table.url("url", None) is None
    assert table.secret("api_key", None) is None
    assert table.texts("fields", ()) == []
    assert table.flag("hybrid", False) is False
    table.finish()


@pytest.mark.parametrize(
    ("text", "read", "message"),
    [
        ("", lambda t: t.text("kind"), r"\[store\] kind: is missing"),
        ('kind = "  "', lambda t: t.text("kind"), "must be a text that is not empty"),
        ("kind = 1", lambda t: t.text("kind"), "must be a text"),
        ('kind = "qdrnt"', lambda t: t.choice("kind", ["pgvector", "qdrant"]), "Did you mean qdrant?"),
        ('kind = "x"', lambda t: t.choice("kind", ["pgvector", "qdrant"]), "Known here: pgvector, qdrant"),
        ("limit = true", lambda t: t.integer("limit"), "a whole number of at least 1"),
        ("limit = 0", lambda t: t.integer("limit"), "a whole number of at least 1"),
        ("limit = 2.0", lambda t: t.integer("limit"), "a whole number"),
        ("timeout = 0", lambda t: t.seconds("timeout"), "above 0"),
        ("timeout = inf", lambda t: t.seconds("timeout"), "above 0"),
        ("timeout = nan", lambda t: t.seconds("timeout"), "above 0"),
        ("timeout = true", lambda t: t.seconds("timeout"), "above 0"),
        ('hybrid = "no"', lambda t: t.flag("hybrid"), "true or false"),
        ('fields = "title"', lambda t: t.texts("fields"), "a list of texts"),
        ('fields = ["title", ""]', lambda t: t.texts("fields"), "a list of texts"),
        ('url = "db.internal:6333"', lambda t: t.url("url"), "https://"),
        ('url = "file:///etc/passwd"', lambda t: t.url("url"), "https://"),
        ('url = "http://[::1"', lambda t: t.url("url"), "https://"),
        ('url = "http://idp.example.com"', lambda t: t.url("url"), "must use https$"),
        ('url = "http://localhost/keys"', lambda t: t.url("url", http="never"), "must use https$"),
        ('url = "http://db.internal"', lambda t: t.url("url", http="asked"), "https, or allow_insecure = true if"),
        ('url = "http://db.internal"\nallow_insecure = true', lambda t: t.url("url"), "must use https$"),
        ('url = "https://a.example.com/v1?version=2"', lambda t: t.url("url"), r"starts with \? or #"),
        ('url = "https://a.example.com/#v1"', lambda t: t.url("url"), r"starts with \? or #"),
        ('name = { env = "ABSENT" }', lambda t: t.text("name"), "the environment variable ABSENT is not set"),
        (
            'name = { env = "EMPTY" }',
            lambda t: t.text("name"),
            "the environment variable EMPTY is not set, or is empty",
        ),
        ('name = { env = "A", or = "b" }', lambda t: t.text("name"), "must be a value or"),
        ('name = { file = "a" }', lambda t: t.text("name"), "must be a value or"),
        ("name = { env = 1 }", lambda t: t.text("name"), "must be a value or"),
    ],
)
def test_an_unclear_setting_is_an_error_that_names_it(text, read, message):
    with pytest.raises(ConfigError, match=message):
        read(_table(text, {"EMPTY": ""}))


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_http_is_accepted_for_this_machine(host):
    assert _table(f'url = "http://{host}:8080/keys"').url("url") == f"http://{host}:8080/keys"


def test_http_to_another_machine_is_accepted_only_where_the_file_says_so():
    table = _table('url = "http://db.internal:6333"\nallow_insecure = true')
    assert table.url("url", http="asked") == "http://db.internal:6333"
    table.finish()


def test_a_setting_nobody_reads_is_refused():
    table = _table('kind = "qdrant"\ncolection = "docs"')
    table.choice("kind", ["qdrant"])
    table.text("collection", None)
    with pytest.raises(ConfigError, match=r"\[store\] colection: is not a setting here. Did you mean collection\?"):
        table.finish()


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[stor]", r"\[stor\] is not a table of this file. Did you mean store\?"),
        ("store = 1", r"store must be a table, written \[store\]"),
        ("[store", "not valid TOML"),
    ],
)
def test_a_file_it_does_not_understand_is_refused(text, message):
    with pytest.raises(ConfigError, match=message):
        Settings(text, {}, ["store", "identity"])


def test_a_missing_table_is_refused_unless_it_is_optional():
    settings = Settings("", {}, ["store"])
    assert not settings.has("store")
    with pytest.raises(ConfigError, match=r"\[store\] is missing"):
        settings.table("store")
    settings.table("store", optional=True).finish()


@pytest.mark.parametrize(
    "read",
    [
        lambda: _table(f'api_key = "{SECRET}"').secret("api_key"),
        lambda: _table(f'api_key = {{ env = "{SECRET}" }}').secret("api_key"),
        lambda: _table(f'url = "https://user:{SECRET}@db.internal"').url("url"),
        lambda: _table(f'kind = "{SECRET}"').choice("kind", ["qdrant"]),
        lambda: _table(f'limit = "{SECRET}"').integer("limit"),
        lambda: _table(f'api_key = "{SECRET}'),
        lambda: _table(f'a = "{SECRET}" b'),
        lambda: _table(f"api_key = {SECRET}"),
        lambda: _table('api_key = { env = "KEY" }', {"KEY": SECRET}).integer("api_key"),
    ],
)
def test_no_message_repeats_a_secret(read):
    with pytest.raises(ConfigError) as caught:
        read()
    assert SECRET not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ or caught.value.__context__ is None
