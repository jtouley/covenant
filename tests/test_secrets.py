"""What looks like a key stays on this machine (lake/secrets.py). Every key here is made up, and put
together from pieces, so that no scanner takes this file for a leak."""

import bz2
import gzip
import io
import json
import lzma
import zipfile
from pathlib import Path

import duckdb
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


def zipped(body: bytes) -> bytes:
    held = io.BytesIO()
    with zipfile.ZipFile(held, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("one.csv", b"nothing here")
        archive.writestr("two.csv", body)
    return held.getvalue()


@pytest.mark.parametrize(
    "pack",
    [gzip.compress, bz2.compress, lzma.compress, zipped, lambda body: zipped(gzip.compress(body))],
)
def test_a_packed_file_is_looked_into(tmp_path, pack) -> None:
    (tmp_path / "f").write_bytes(pack(b"x," * 5000 + MADE_UP["an AWS key"].encode() + b"\n"))
    assert "raw/f holds what looks like an AWS key" in refused({"raw/f": tmp_path / "f"})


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
