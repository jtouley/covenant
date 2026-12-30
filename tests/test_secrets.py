"""What looks like a key stays on this machine (lake/secrets.py). Every key here is made up, and put
together from pieces, so that no scanner takes this file for a leak."""

import bz2
import gzip
import io
import json
import lzma
import re
import tarfile
import zipfile
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from builds import KEPT, SERVED, land, pushed, served, with_a_note
from conftest import Api
from pydantic import ValidationError

from covenant.build import run
from covenant.cli import main
from covenant.lake import remote, secrets
from covenant.lake.huggingface import HuggingFace
from covenant.lake.secrets import KINDS, SecretFound, refuse
from covenant.project import Dataset, NotSecret, Remote
from covenant.sqltext import literal

LONG = "Ab3dEf6hIj9kLm2nOp5qRs8tUv1wXy4z" * 3
TOKEN = "hf" + "_" + LONG[:34]
MADE_UP = {
    "a private key": "-----BEGIN OPENSSH " + "PRIVATE KEY-----",
    "an AWS key": "AK" + "IA" + "ABCDEFGH23456789",
    "a GitHub token": "gh" + "p_" + LONG[:36],
    "a GitLab token": "glp" + "at-" + LONG[:20],
    "a Google key": "AI" + "za" + LONG[:35],
    "a Hugging Face token": TOKEN,
    "a model provider's key": "sk" + "-ant-" + "api03-" + LONG[:40],
    "a Slack token": "xo" + "xb-" + "1234567890-abcdef",
    "a Stripe key": "sk" + "_live_" + LONG[:24],
    "an npm token": "np" + "m_" + LONG[:36],
    "a PyPI token": "pyp" + "i-AgE" + LONG[:60],
    "a signed web token": ".".join(["ey" + "J" + LONG[:20], "ey" + "J" + LONG[:30], LONG[:43]]),
    "an address with a password": "postgres" + "://shop:" + "hunter22@db.example.invalid/shop",
    "a password by its name": "pass" + "word: " + "hunter22",
}
HARMLESS = [
    "a token of thanks, and the secret is out",
    "Password: Forgot it?",
    "d41d8cd98f00b204e9800998ecf8427e",
    "https://shop.example/p?page=12&next_token=abc12345",
    "risk-" + LONG[:40],
    "the task-ant-list and disk-9 of 12:30@noon",
    "https://shop.example:8080/a@b",
    "AKIAN is a place",
    r"C:\number\token\new\user_secret",
    "http://shop.example, or: ask@shop.example",
]


def parquet(path: Path, sql: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    duckdb.sql(f"COPY ({sql}) TO '{path}' (FORMAT parquet)")
    return path


def refused(files, *excused) -> str:
    with pytest.raises(SecretFound) as said:
        refuse(files, excused)
    assert not any(value in str(said.value) for value in (*MADE_UP.values(), LONG[:12], "hunter"))
    return str(said.value)


def test_every_kind_has_a_made_up_one_here() -> None:
    assert MADE_UP.keys() == KINDS.keys()


@pytest.mark.parametrize("kind", KINDS)
def test_each_kind_is_found_in_a_table_and_in_a_text(tmp_path, kind) -> None:
    rows = (
        f"select 1 as id, 'as told: ' || {literal(MADE_UP[kind])} as body union all select 2, 'x'"
    )
    table = parquet(tmp_path / "marts.notes.parquet", rows)
    assert f"marts.notes.body holds what looks like {kind} in 1 row." in refused(
        {"served/marts/notes/build_date=2026-03-01/build=b/data.parquet": table}
    )
    text = tmp_path / "answer.json"
    text.write_text(json.dumps({"said": [f"as told: {MADE_UP[kind]} "]}))
    assert f"raw/1 holds what looks like {kind}." in refused({"raw/1": text})


def test_what_only_resembles_a_key_goes(tmp_path) -> None:
    listed = ", ".join(map(literal, HARMLESS))
    table = parquet(tmp_path / "marts.notes.parquet", f"select unnest([{listed}]) as body")
    (tmp_path / "notes.txt").write_text("\n".join(HARMLESS))
    refuse({"a.parquet": table, "notes.txt": tmp_path / "notes.txt"})


@pytest.mark.parametrize(
    ("column", "kind"),
    [
        ("[{key}, 'x']", "a Hugging Face token"),
        ("{{'a': 1, 'b': {{'c': {key}}}}}", "a Hugging Face token"),
        ("map {{'x': {key}}}", "a Hugging Face token"),
        ("json_object('a', {key})", "a Hugging Face token"),
        ("{key}::blob", "a Hugging Face token"),
        ("{{'api_key': 'abc' || 12345678}}", "a password by its name"),
        ("""'{{"clientSecret": 1, "secret": "' || 'abc12345678"}}'""", "a password by its name"),
    ],
)
def test_text_inside_a_column_is_looked_at(tmp_path, column, kind) -> None:
    rows = f"select {column.format(key=literal(TOKEN))} as held, 1 as n"
    table = parquet(tmp_path / "marts.notes.parquet", rows)
    assert f"marts.notes.held holds what looks like {kind} in 1 row" in refused({"x": table})


# What stands before a key that begins a line, inside a text of JSON or one that shows bytes.
BEFORE = ["\\n", "\\t", "\\r\\n", "\\u201c", "\\\\n", "\\x0A"]


@pytest.mark.parametrize("kind", [kind for kind in KINDS if "address" not in kind])
def test_a_key_that_begins_a_line_inside_json_is_found(tmp_path, kind) -> None:
    for n, before in enumerate(BEFORE):
        body = f'{{"body": "my own{before}{MADE_UP[kind]}"}}'
        (tmp_path / "a.json").write_text(body)
        assert f"a.json holds what looks like {kind}" in refused({"a.json": tmp_path / "a.json"})
        table = parquet(tmp_path / f"marts.n{n}.parquet", f"select {literal(body)} as body")
        assert f"marts.n{n}.body holds what looks like {kind} in" in refused({"x": table})


def test_a_password_that_begins_a_line_inside_json_is_found(tmp_path) -> None:
    text = json.dumps({"body": "as told:\n" + "pass" + "word=" + "hunter22", "n": "a\number 22"})
    rows = f"select {literal(text)}::json as held, {literal('{}')} as other"
    table = parquet(tmp_path / "marts.notes.parquet", rows)
    said = refused({"x": table})
    assert "marts.notes.held holds what looks like a password by its name in 1 row" in said


@pytest.mark.parametrize(
    "body",
    [
        json.dumps({"pass" + "word": "hunter22"}),
        "it's\n" + TOKEN,
        "pass" + "word:\t'hunter22'",
        "pass" + "word=hüntér-22-hunter",
        "\xff" + TOKEN,
    ],
)
def test_bytes_are_read_as_a_file_is(tmp_path, body) -> None:
    """DuckDB shows a quote among bytes as \\x22, and a new line as \\x0A."""
    (tmp_path / "f").write_text(body)
    kind = refused({"f": tmp_path / "f"}).split("looks like ")[1].split(".")[0]
    con = duckdb.connect()
    table = tmp_path / "marts.notes.parquet"
    con.execute(f"copy (select $1::blob as raw) to '{table}' (format parquet)", [body.encode()])
    assert f"marts.notes.raw holds what looks like {kind} in 1 row" in refused({"x": table})


@pytest.mark.parametrize(
    "address", ["redis" + "://:{}@db.example", "postgres:\\/\\/bob:{}@db.example"]
)
def test_an_address_without_a_user_or_with_escaped_slashes_is_found(tmp_path, address) -> None:
    (tmp_path / "f").write_text(address.format("hunter22"))
    assert "an address with a password" in refused({"f": tmp_path / "f"})


def test_the_names_of_columns_are_looked_at_and_not_told(tmp_path) -> None:
    rows = f"""select 1 as "{TOKEN}", {{'{MADE_UP["an AWS key"]}': 'x'}} as held"""
    files = {"x": parquet(tmp_path / "marts.notes.parquet", rows)}
    said = refused(files)
    assert "marts.notes has a column whose name holds what looks like a Hugging Face token" in said
    assert "marts.notes has a column whose name holds what looks like an AWS key" in said
    rows = f"""select {literal(TOKEN)} as "{TOKEN}" """
    said = refused({"x": parquet(tmp_path / "marts.notes.parquet", rows)})
    assert "marts.notes.column 1 holds what looks like a Hugging Face token in 1 row" in said


def test_a_table_beside_a_pattern_of_its_name_is_looked_at_itself(tmp_path) -> None:
    clean = parquet(tmp_path / "shop1/marts.notes.parquet", "select 'plain' as body")
    table = parquet(tmp_path / "shop[1]/marts.notes.parquet", f"select {literal(TOKEN)} as body")
    refuse({"x": clean})
    assert "marts.notes.body holds" in refused({"x": table})


def zipped(body: bytes) -> bytes:
    held = io.BytesIO()
    with zipfile.ZipFile(held, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("one.csv", b"nothing here")
        archive.writestr("two.csv", body)
    return held.getvalue()


def tarred(body: bytes, kind: int = tarfile.PAX_FORMAT) -> bytes:
    held = io.BytesIO()
    with tarfile.open(fileobj=held, mode="w", format=kind) as archive:
        for name, inside in (("one.csv", b"nothing here"), ("two", body), ("three.csv", b"nor")):
            member = tarfile.TarInfo(name)
            member.size = len(inside)
            archive.addfile(member, io.BytesIO(inside))
    return held.getvalue()


@pytest.mark.parametrize(
    "pack",
    [
        *(gzip.compress, bz2.compress, lzma.compress, zipped, tarred),
        lambda body: zipped(gzip.compress(body)),
        lambda body: tarred(gzip.compress(body)),
        lambda body: gzip.compress(tarred(gzip.compress(body))),
        lambda body: tarred(zipped(body), tarfile.GNU_FORMAT),
        lambda body: tarred(b"nothing") + tarred(tarred(bz2.compress(body))),
        lambda body: body.decode().encode("utf-16"),
        lambda body: body.decode().encode("utf-16-le"),
        lambda body: body.decode().encode("utf-16-be"),
        lambda body: body.decode().encode("utf-32"),
        lambda body: zipped(body.decode().encode("utf-16-le")),
        lambda body: tarred(body.decode().encode("utf-16")),
    ],
)
def test_a_packed_file_is_looked_into(tmp_path, pack) -> None:
    (tmp_path / "f").write_bytes(pack(b"x," * 5000 + MADE_UP["an AWS key"].encode() + b"\n"))
    assert "raw/f holds what looks like an AWS key" in refused({"raw/f": tmp_path / "f"})


@pytest.mark.parametrize("coded", ["utf-16", "utf-16-le", "utf-16-be"])
def test_a_key_alone_in_a_file_of_a_tar_is_found(tmp_path, coded) -> None:
    """Read as part of the whole, it ran on into what stands before and after the file."""
    key = MADE_UP["an AWS key"]
    for text in (f"{key}\n{'x,' * 99}", f"{'x,' * 99}{key}", f"{'x' * (254 - len(key))}\n{key}"):
        (tmp_path / "f").write_bytes(tarred(text.encode(coded)))
        assert "f holds what looks like an AWS key" in refused({"f": tmp_path / "f"})


@pytest.mark.parametrize("name", ["keys.csv.gz", "orders.odcs.yaml", "report.2026.csv"])
def test_an_excuse_for_a_file_is_none_for_its_namesake(tmp_path, name) -> None:
    files = {}
    for folder in ("test", "live"):
        (tmp_path / folder).mkdir()
        files[f"files/{folder}/{name}"] = tmp_path / folder / name
        (tmp_path / folder / name).write_bytes(MADE_UP["an AWS key"].encode())
    one = NotSecret(place=f"files/test/{name}", kind="an AWS key", reason="a key made up for tests")
    with pytest.raises(SecretFound) as told:
        refuse(files, [one])
    assert f"since files/live/{name} holds" in str(told.value)
    assert f"files/test/{name}" not in str(told.value)


def test_so_is_one_for_a_table_file_of_the_projects_own(tmp_path) -> None:
    rows = f"select {literal(TOKEN)} as body"
    files = {
        name: parquet(tmp_path / name, rows)
        for name in ("own/a/report.2026.parquet", "own/b/report.2026.parquet")
    }
    place = "own/a/report.2026.parquet.body"
    one = NotSecret(place=place, kind="a Hugging Face token", reason="a key made up for tests")
    with pytest.raises(SecretFound, match="since own/b/report.2026.parquet.body holds") as told:
        refuse(files, [one])
    assert place not in str(told.value)


def test_what_an_archive_calls_its_files_is_looked_at(tmp_path) -> None:
    def named(path: Path, name: str = "a", said: str = "", of_all: str = "") -> Path:
        with zipfile.ZipFile(path, "w") as archive:
            member = zipfile.ZipInfo(f"{name}.txt")
            member.comment, archive.comment = said.encode(), of_all.encode()
            archive.writestr(member, b"x")
        return path

    for said in ({"name": TOKEN}, {"said": TOKEN}, {"of_all": TOKEN}):
        assert "f.zip holds what looks like a Hugging Face token" in refused(
            {"f.zip": named(tmp_path / "f.zip", **said)}
        )
    with gzip.GzipFile(tmp_path / f"{TOKEN}.gz", "wb") as packed:
        packed.write(b"x")
    assert "f.gz holds what looks like a Hugging" in refused({"f.gz": tmp_path / f"{TOKEN}.gz"})


@pytest.mark.parametrize("coded", ["utf-16-le", "utf-16-be"])
@pytest.mark.parametrize("before", ["\u4e41", "\u414e", "\U0001f377"])
@pytest.mark.parametrize("odd", [b"", b"\1"])
def test_a_key_beside_a_letter_of_any_other_script_is_found(tmp_path, coded, before, odd) -> None:
    (tmp_path / "f").write_bytes(odd + f"{before}{TOKEN}{before}".encode(coded))
    assert "f holds what looks like a Hugging Face token" in refused({"f": tmp_path / "f"})


def test_a_hidden_password_has_no_mark_to_try_a_guess_against(tmp_path) -> None:
    (tmp_path / "f").write_text("nothing")
    for name in ("pass" + "word=Summer2026", "pass" + f"word=Summer2026 {TOKEN}"):
        assert "raw/<hidden>/f has a name" in refused({f"raw/{name}/f": tmp_path / "f"})


def test_an_excuse_for_a_hidden_name_is_none_for_the_next(tmp_path) -> None:
    (tmp_path / "f").write_text("nothing")
    one, other = ({f"raw/{key}/f": tmp_path / "f"} for key in (TOKEN, f"{TOKEN}B"))
    place = re.search(r"raw/<hidden \w{4}>/f", refused(one))[0]
    refuse(one, [excuse(place)])
    with pytest.raises(secrets.SecretFound, match="has a name that holds"):
        refuse(other, [excuse(place)])


HF = "a Hugging Face token"


def test_a_files_own_name_is_looked_at_and_not_told(tmp_path) -> None:
    (tmp_path / "f").write_text(MADE_UP["an AWS key"])
    files = {f"raw/{TOKEN}/f.txt": tmp_path / "f"}
    said = refused(files)
    place = f"raw/{secrets._hide(TOKEN, [HF])}/f.txt"
    assert f"{place} has a name that holds what looks like a Hugging Face token" in said
    assert f"{place} holds what looks like an AWS key" in said
    refuse(files, [excuse(place), excuse(place, "an AWS key")])
    table = parquet(tmp_path / f"marts.{TOKEN}.parquet", f"select {literal(TOKEN)} as body")
    said = refused({"x": table})
    assert re.search(r"<hidden \w{4}> has a name that holds what looks like a Hugging Face", said)
    assert re.search(
        r"<hidden \w{4}>\.body holds what looks like a Hugging Face token in 1 row", said
    )


def test_a_hidden_name_is_not_told_where_a_file_can_not_be_looked_into(tmp_path, capsys) -> None:
    (tmp_path / "f").write_bytes(b"%PDF-1.7")
    refused({f"raw/{TOKEN}.pdf": tmp_path / "f"})
    assert capsys.readouterr().err.endswith(
        f"could not be looked into for secrets: raw/{secrets._hide(f'{TOKEN}.pdf', [HF])}\n"
    )
    broken = tmp_path / "x.parquet"
    broken.write_bytes(b"PAR1 and no more")
    with pytest.raises(ValueError, match="can't be read") as said:
        refuse({f"raw/{TOKEN}.parquet": broken})
    assert TOKEN not in str(said.value)


@pytest.mark.parametrize("deep", [False, True])
def test_what_a_table_says_of_itself_is_looked_at(tmp_path, deep) -> None:
    """A Parquet file has room for notes, on itself and on each field, also one in a struct."""
    noted = pa.field("a", pa.string(), metadata={"note": TOKEN} if deep else None)
    shape = pa.schema([pa.field("held", pa.struct([noted]))], None if deep else {"note": TOKEN})
    path = tmp_path / "marts.notes.parquet"
    pq.write_table(pa.table({"held": [{"a": "x"}]}, schema=shape), path)
    said = refused({"x": path})
    assert "marts.notes holds in its metadata what looks like a Hugging Face token" in said
    refuse({"x": path}, [excuse("marts.notes")])


@pytest.mark.parametrize("before", [secrets.PIECE - 10, 2 * secrets.PIECE - 20, 40 * secrets.PIECE])
def test_a_key_is_found_wherever_a_long_file_is_cut(tmp_path, before) -> None:
    (tmp_path / "f").write_bytes(b"\xff" * (before - 1) + b" " + TOKEN.encode() + b" " * 9999)
    assert "a Hugging Face token" in refused({"f": tmp_path / "f"})


def test_what_can_not_be_looked_into_goes_and_is_named(tmp_path, capsys) -> None:
    with duckdb.connect(str(tmp_path / "a.duckdb")) as con:
        con.execute("create table t as select 1 as x")
    (tmp_path / "b.gz").write_bytes(gzip.compress(b"abc" * 100)[:20])
    (tmp_path / "c.pdf").write_bytes(b"%PDF-1.7")
    refuse({name: tmp_path / name for name in ("a.duckdb", "b.gz", "c.pdf")})
    said = "3 file(s) could not be looked into for secrets: a.duckdb, b.gz, c.pdf\n"
    assert capsys.readouterr().err == said


def deep(body: bytes) -> bytes:
    return gzip.compress(gzip.compress(gzip.compress(gzip.compress(body))))


@pytest.mark.parametrize(
    "pack",
    [
        deep,
        lambda body: gzip.compress(gzip.compress(gzip.compress(zipped(body)))),
        lambda body: b"\x04\x22\x4d\x18" + body,
        lambda body: b"\x02\x21\x4c\x18" + body,
        lambda body: tarred(b"\x28\xb5\x2f\xfd" + body),
        lambda body: tarred(gzip.compress(body)[:20]),
        lambda body: gzip.compress(gzip.compress(gzip.compress(tarred(gzip.compress(body))))),
    ],
)
def test_what_is_packed_in_another_way_is_named(tmp_path, capsys, pack) -> None:
    (tmp_path / "f").write_bytes(pack(b"id,body\n1,x\n"))
    refuse({"f": tmp_path / "f"})
    assert capsys.readouterr().err == "1 file(s) could not be looked into for secrets: f\n"


@pytest.mark.parametrize("pack", [gzip.compress, zipped])
def test_a_table_inside_an_archive_is_named(tmp_path, capsys, pack) -> None:
    rows = f"select if(i = 5000, {literal(TOKEN)}, 'x' || i) as body from range(9999) t(i)"
    table = tmp_path / "x.parquet"
    duckdb.sql(f"COPY ({rows}) TO '{table}' (FORMAT parquet, COMPRESSION zstd)")
    (tmp_path / "f").write_bytes(pack(table.read_bytes()))
    refuse({"f": tmp_path / "f"})
    assert "could not be looked into for secrets: f" in capsys.readouterr().err


CUT = gzip.compress(b"abc" * 100)[:20]  # it holds the time, so it can't name a test


@pytest.mark.parametrize("closed", [b"%PDF-1.7", CUT], ids=["pdf", "gzip"])
def test_what_is_beside_a_closed_file_in_an_archive_is_looked_at(tmp_path, closed) -> None:
    with zipfile.ZipFile(tmp_path / "f.zip", "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("a.pdf", closed)
        archive.writestr("b.csv", TOKEN)
    assert "f.zip holds what looks like a Hugging Face" in refused({"f.zip": tmp_path / "f.zip"})


def test_a_table_that_can_not_be_read_is_not_sent(tmp_path) -> None:
    whole = parquet(tmp_path / "x.parquet", "select 'a' as body from range(99)").read_bytes()
    (tmp_path / "x.parquet").write_bytes(whole[:-30])
    with pytest.raises(ValueError, match="x.parquet can't be read .*nothing was sent"):
        refuse({"x.parquet": tmp_path / "x.parquet"})


def excuse(place: str, kind: str = "a Hugging Face token") -> NotSecret:
    return NotSecret(place=place, kind=kind, reason="the shop's own example")


def test_an_excuse_covers_its_place_and_kind_and_no_other(tmp_path, capsys) -> None:
    both = f"{TOKEN} {MADE_UP['an AWS key']}"
    rows = f"select {literal(TOKEN)} as body, {literal(both)} as title"
    files = {"x": parquet(tmp_path / "marts.notes.parquet", rows)}
    said = refused(files, excuse("marts.notes.body"))
    assert "notes.body" not in said and "marts.notes.title" in said
    said = refused(files, excuse("marts.notes.*"))
    assert "Hugging Face" not in said and "an AWS key" in said
    refuse(files, [excuse("marts.notes.*"), excuse("marts.notes.title", "an AWS key")])
    assert capsys.readouterr().err == ""


def test_an_excuse_that_excuses_nothing_is_named_once_its_place_was_looked_at(
    tmp_path, capsys
) -> None:
    files = {"x": parquet(tmp_path / "marts.notes.parquet", "select 'plain' as body")}
    refuse(files, [excuse("marts.notes.body"), excuse("marts.other.body")])
    said = (
        "not_secret: marts.notes.body holds nothing that looks like a Hugging Face token any more"
    )
    assert capsys.readouterr().err == said + "\n"


@pytest.mark.parametrize(
    "wrong",
    [{"place": "*"}, {"kind": "a secret"}, {"reason": "no"}, {"value": "x"}],
)
def test_an_excuse_names_a_place_a_kind_and_a_reason(wrong) -> None:
    given = {"place": "marts.notes.body", "kind": "an AWS key", "reason": "an example in a text"}
    config = {"store": "huggingface", "datasets": {"a": {"files": ["x"]}}}
    Remote(**config, not_secret=[given])
    with pytest.raises(ValueError, match=next(iter(wrong))):
        Remote(**config, not_secret=[given | wrong])


# ----------------------------------------------------------------- in a push


def test_a_push_that_finds_one_sends_nothing(tmp_path) -> None:
    there = HuggingFace(Api())
    (tmp_path / "eval").mkdir()
    (tmp_path / "eval/one.json").write_text("{}")
    (tmp_path / "eval/two.json").write_text(json.dumps({"note": TOKEN}))
    files = Dataset(files=["eval/*"])
    with pytest.raises(SecretFound, match="^owner/x: nothing was sent, since eval/two.json holds"):
        remote.push(there, tmp_path, "owner/x", files)
    assert there.api.commits == []
    # What an earlier push sent is not looked at again.
    remote.push(there, tmp_path, "owner/x", files, not_secret=[excuse("eval/two.json")])
    assert remote.push(there, tmp_path, "owner/x", Dataset(fixed=["eval/*"])) == 0


def test_a_table_with_a_key_is_not_pushed_and_the_mended_one_is(built, monkeypatch, capsys) -> None:
    there = pushed(built)
    monkeypatch.setattr(remote, "open_store", lambda config: there)
    exports = [{"path": "marts/{table}.parquet", "tables": ["marts.*"]}]
    datasets = {"shop-lake-served": {"served": True, "exports": exports}}
    config = {"store": "huggingface", "owner": "owner", "datasets": datasets}
    built.edit("covenant.yaml", lambda d: d.update(remote=config))
    before = len(there.api.commits)
    mart = built.root / "contracts/models/fct_daily_sales.odcs.yaml"
    plain = mart.read_text()
    with_a_note(built, f"max(CASE WHEN status = 'placed' THEN '{TOKEN}' END)")
    bad = run.build(built.project).build_id
    push = ["--root", str(built.root), "push"]
    assert main(push) == 1
    said = capsys.readouterr().err
    assert "marts.fct_daily_sales.note holds what looks like a Hugging Face token in" in said
    assert TOKEN not in said and len(there.api.commits) == before
    # Mended, the next push goes, and the build with the key stays here.
    mart.write_text(plain)
    built.sync()
    land(built, built.sample + b"9001,2026-03-01,placed,5.00,2026-03-01 10:00:00\n")
    run.build(built.project)
    assert main(push) == 0
    held = there.api.repos[KEPT]
    assert held["builds/LATEST"].decode().strip() == served(built)
    assert "marts/fct_daily_sales.parquet" in held
    assert not [name for name in held if bad in name]


def test_a_served_table_goes_with_an_excuse(built) -> None:
    with_a_note(built, f"max(CASE WHEN status = 'placed' THEN '{TOKEN}' END)")
    run.build(built.project)
    there, lake = HuggingFace(Api()), built.project.lake()
    run.keep_served(built.project, lake)
    excused = [
        excuse("marts.fct_daily_sales.note"),
        excuse("builds/*/dbt/manifest.json"),
    ]
    remote.push(there, lake, KEPT, SERVED, not_secret=excused)
    assert there.api.commits


OWN_KIND = "a till's key"
OWN = {"kind": OWN_KIND, "shape": r"\btill-[0-9a-f]{8}\b"}
OF_THE_TILL = "till-" + "0a1b2c3d"


def config(**more) -> Remote:
    return Remote(store="huggingface", datasets={"x": Dataset(files=["*"])}, **more)


def test_a_projects_own_shape_is_looked_for_beside_the_others(tmp_path) -> None:
    table = parquet(
        tmp_path / "marts.notes.parquet", f"select 'see {OF_THE_TILL}' AS body, '{TOKEN}' AS key"
    )
    (tmp_path / "log.txt").write_text(f"sent {OF_THE_TILL}\n")
    files = {"notes.parquet": table, "log.txt": tmp_path / "log.txt"}
    own = config(secret_shapes=[OWN]).secret_shapes
    with pytest.raises(SecretFound) as found:
        refuse(files, shapes=own)
    said = str(found.value)
    assert f"marts.notes.body holds what looks like {OWN_KIND} in 1 row" in said
    assert f"log.txt holds what looks like {OWN_KIND}" in said
    assert "marts.notes.key holds what looks like a Hugging Face token" in said
    assert OF_THE_TILL not in said


def test_a_projects_own_shape_is_found_where_a_line_begins_inside_json(tmp_path) -> None:
    (tmp_path / "log.json").write_text(json.dumps({"said": f"sent\n{OF_THE_TILL}"}))
    own = config(secret_shapes=[OWN]).secret_shapes
    with pytest.raises(SecretFound, match="log.json holds what looks like a till's key"):
        refuse({"log.json": tmp_path / "log.json"}, shapes=own)


def test_an_own_kind_is_excused_as_any_other(tmp_path) -> None:
    given = {"place": "log.txt", "kind": OWN_KIND, "reason": "the example in the manual"}
    held = config(secret_shapes=[OWN], not_secret=[given])
    (tmp_path / "log.txt").write_text(OF_THE_TILL)
    refuse({"log.txt": tmp_path / "log.txt"}, held.not_secret, held.secret_shapes)
    with pytest.raises(ValidationError, match="is no kind of secret"):
        config(not_secret=[given])


@pytest.mark.parametrize(
    ("wrong", "said"),
    [
        ({"shape": "till-(?=[0-9])"}, "is no regular expression that DuckDB reads"),
        ({"shape": "till-("}, "is no regular expression that DuckDB reads"),
        ({"shape": "(till-)?[0-9]*"}, "fits a text without a letter"),
        ({"shape": ""}, "fits a text without a letter"),
        ({"shape": "clé-[0-9]{8}"}, "plain letters"),
        ({"kind": "a Slack token"}, "is a kind that covenant looks for already"),
        ({"kind": ""}, "kind"),
        ({"kind": "a: b"}, "kind"),
        ({"word": "till"}, "word"),
    ],
)
def test_a_shape_that_would_find_nothing_or_everything_is_refused(wrong, said) -> None:
    with pytest.raises(ValidationError, match=said):
        config(secret_shapes=[OWN | wrong])


def test_two_shapes_of_one_kind_are_refused() -> None:
    with pytest.raises(ValidationError, match="given twice"):
        config(secret_shapes=[OWN, OWN])


def test_a_push_takes_the_shapes_from_the_project(built, monkeypatch, capsys) -> None:
    there = pushed(built)
    monkeypatch.setattr(remote, "open_store", lambda config: there)
    held = {"store": "huggingface", "owner": "owner", "secret_shapes": [OWN]}
    held["datasets"] = {"shop-lake-served": {"served": True}}
    built.edit("covenant.yaml", lambda d: d.update(remote=held))
    with_a_note(built, f"max(CASE WHEN status = 'placed' THEN '{OF_THE_TILL}' END)")
    run.build(built.project)
    assert main(["--root", str(built.root), "push"]) == 1
    said = capsys.readouterr().err
    assert f"marts.fct_daily_sales.note holds what looks like {OWN_KIND}" in said
