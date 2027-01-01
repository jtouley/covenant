"""How many digits a decimal keeps in DuckDB, in Arrow and in a Parquet file. Those are three
limits, and only the first is DuckDB's own. covenant works with 38 digits; the first test here fails
in the DuckDB that has more, and jtouley/covenant#90 says what is to be done then."""

from decimal import Decimal
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from covenant import parquet
from covenant.arrow import as_read
from covenant.column_types import duckdb_type
from covenant.lake import formats
from covenant.sqltext import DIGITS, UnsupportedPrecision
from covenant.transform import _spelled


def apart(digits: int) -> list[Decimal]:
    """Two amounts of that many digits, a cent apart."""
    whole = ("1234567890" * 8)[: digits - 2]
    return [Decimal(f"{whole}.{cents}") for cents in (89, 90)]


def file_of(path: Path, digits: int, **more: pa.Array) -> Path:
    kind = pa.decimal128(digits, 2) if digits <= 38 else pa.decimal256(digits, 2)
    pq.write_table(pa.table({"price": pa.array(apart(digits), kind), **more}), path)
    return path


def test_covenant_works_with_the_digits_that_this_duckdb_has(tmp_path) -> None:
    with duckdb.connect() as con:

        def kind_of(value: str) -> str:
            return con.execute(f"select typeof({value})").fetchone()[0]

        assert kind_of(f"1::decimal({DIGITS}, 2)") == f"DECIMAL({DIGITS},2)"
        assert kind_of(f"1::decimal({DIGITS}, 2) + 1::decimal({DIGITS}, 2)") == "DECIMAL(38,2)"
        with pytest.raises(duckdb.Error, match="between 1 and 38"):
            kind_of(f"1::decimal({DIGITS + 1}, 2)")
        assert kind_of("9" * 38 + ".5") == "DOUBLE"  # one digit too many, and it says nothing
        path = file_of(tmp_path / "wide.parquet", 39)
        assert con.execute(f"select distinct typeof(price) from '{path}'").fetchall() == [
            ("DOUBLE",)
        ]
    assert pq.read_table(path)["price"].to_pylist() == apart(39)  # which Arrow keeps


@pytest.mark.parametrize("digits", [38, 39, 76, 77])
def test_a_contract_may_ask_for_the_decimals_that_duckdb_has(digits) -> None:
    doc = {"logicalType": "number", "physicalType": f"DECIMAL({digits},2)"}
    if digits <= DIGITS:
        assert duckdb_type(doc) == f"DECIMAL({digits},2)"
    else:
        with pytest.raises(ValueError, match="is not a DuckDB type"):
            duckdb_type(doc)


@pytest.mark.parametrize(
    "kind", [pa.decimal128(38, 2), pa.decimal256(38, 2), pa.decimal256(39, 2), pa.decimal256(76, 2)]
)
def test_generated_code_names_a_decimal_of_arrow_as_wide_as_it_is(kind) -> None:
    code = _spelled(kind, {})
    assert eval(code, {"pa": pa}) == kind  # noqa: S307
    read = as_read(kind)
    assert (read == "DECIMAL(38,2)") if kind == pa.decimal128(38, 2) else "does not read" in read


def test_arrow_has_no_decimal_of_77_digits() -> None:
    with pytest.raises(ValueError, match="between 1 and 76"):
        pa.decimal256(77, 2)


def rounded(*paths: Path) -> dict[tuple[str, str], str]:
    with duckdb.connect() as con:
        return {(p.name, column): said for (p, column), said in parquet.rounded(con, paths).items()}


@pytest.mark.parametrize("digits", [38, 39, 76])
@pytest.mark.parametrize("name", ["a.parquet", "shop's [1]*.data"])
def test_a_decimal_that_duckdb_would_round_is_found_in_its_file(tmp_path, digits, name) -> None:
    found = rounded(file_of(tmp_path / name, digits), file_of(tmp_path / "b.parquet", 38))
    if digits == 38:
        assert found == {}
    else:
        assert found.keys() == {(name, "price")}
        assert f"price holds a decimal of {digits} digits, 2 of them behind" in found[name, "price"]
        assert "would read it as DOUBLE and round it" in found[name, "price"]


def test_the_column_is_named_that_a_part_with_such_a_decimal_is_in(tmp_path) -> None:
    kind, one = pa.decimal256(39, 2), Decimal("1.5")
    inner = pa.struct([("name", pa.string()), ("due", pa.list_(kind))])
    held = {
        "first": pa.array(["a", "b"]),
        "bill": pa.array([{"name": "x", "due": [one]}] * 2, inner),
        "paid": pa.array([[("a", one)]] * 2, pa.map_(pa.string(), kind)),
        "plain": pa.array([{"name": "x"}] * 2, pa.struct([("name", pa.string())])),
        "last": pa.array([1, 2]),
    }
    path = file_of(tmp_path / "a.parquet", 38, **held)
    assert rounded(path).keys() == {("a.parquet", "bill"), ("a.parquet", "paid")}


def test_a_file_is_told_by_how_it_begins(tmp_path) -> None:
    assert parquet._named([Path("a.parquet"), Path("b*.x")]) == "['a.parquet', 'b[*].x']"
    wide, text = file_of(tmp_path / "a.data", 39), tmp_path / "b.parquet"
    text.write_bytes(b"id,n\n1,2\n")
    parquet.check_whole({text: "text", file_of(tmp_path / "c.parquet", 38): "narrow"})
    with pytest.raises(UnsupportedPrecision, match="^orders, a: price holds a decimal of 39"):
        parquet.check_whole({text: "text", wide: "orders, a"})


def test_a_file_whose_columns_can_not_be_told_is_refused_and_hides_no_other(tmp_path) -> None:
    broken, wide = tmp_path / "broken.parquet", file_of(tmp_path / "a.parquet", 39)
    for begins in (b"PAR1", b"PARE"):  # the second is an encrypted one
        broken.write_bytes(begins + b" and no more")
        with pytest.raises(
            UnsupportedPrecision, match="^it: DuckDB can't list its columns.*without encryption$"
        ):
            parquet.check_whole({broken: "it"})
    assert rounded(broken, wide).keys() == {("broken.parquet", ""), ("a.parquet", "price")}
    assert rounded() == {}


def test_a_path_is_no_shorthand(tmp_path, monkeypatch) -> None:
    """DuckDB reads ~x as a home, and would find no file there."""
    monkeypatch.chdir(tmp_path)
    Path("~x").mkdir()
    with pytest.raises(UnsupportedPrecision, match="it: price holds"):
        parquet.check_whole({file_of(Path("~x/a.parquet"), 39): "it"})


def test_a_column_goes_by_the_name_that_duckdb_gives_it(tmp_path) -> None:
    path = file_of(tmp_path / "a.parquet", 39, PRICE=pa.array([1, 2]))
    table = pq.read_table(path).select(["PRICE", "price"])
    pq.write_table(table, path)
    with duckdb.connect() as con:
        names = [row[0] for row in con.execute(f"describe from '{path}'").fetchall()]
    assert names[0] == "PRICE" and names[1] != "price"
    assert rounded(path).keys() == {("a.parquet", names[1])}


@pytest.mark.parametrize(
    ("kind", "written", "held"),
    [
        ("VARCHAR", b"caf\xc3\xa9", None),
        ("VARCHAR", b"tea", "tea"),
        ("BLOB", b"caf\xc3\xa9", "caf\\xC3\\xA9"),
    ],
)
def test_bytes_that_a_file_does_not_call_text_are_no_text(tmp_path, kind, written, held) -> None:
    """Old writers leave it out, and a cast made caf\\xC3\\xA9 of a café."""
    pq.write_table(pa.table({"name": [written]}), tmp_path / "a.parquet")
    wanted = formats.Wanted("file", {"name": "name"}, texts=frozenset(["name"][: kind != "BLOB"]))
    raw = (tmp_path / "a.parquet").read_bytes()
    with duckdb.connect() as con:
        if held is None:
            with pytest.raises(formats.Unreadable, match="name holds bytes that the file does not"):
                formats.read(con, raw, formats.Format(format="parquet"), wanted, tmp_path / "raw")
            return
        sql = formats.read(con, raw, formats.Format(format="parquet"), wanted, tmp_path / "raw")
        assert con.execute(sql).fetchall() == [(held,)]


def test_a_response_with_a_decimal_that_would_be_rounded_is_refused(tmp_path) -> None:
    """Its rows are kept as text, and it was the text of the DOUBLE."""

    def read(digits: int, *fields: str) -> list[tuple]:
        raw = file_of(tmp_path / f"{digits}.parquet", digits, id=pa.array([1, 2])).read_bytes()
        wanted = formats.Wanted("file", {name: name for name in fields})
        with duckdb.connect() as con:
            sql = formats.read(con, raw, formats.Format(format="parquet"), wanted, tmp_path / "raw")
            return con.execute(sql).fetchall()

    assert read(38, "price") == [(str(price),) for price in apart(38)]
    with pytest.raises(formats.Unreadable, match="file: price holds a decimal of 39 digits"):
        read(39, "id", "price")
    assert read(39, "id") == [("1",), ("2",)]  # what no contract asks for says nothing
