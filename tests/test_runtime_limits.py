"""covenant's defaults stand in one shipped file (limits.py), and a repository's own values go on
as before."""

import pytest

from covenant import limits
from covenant.project import Build, Ingest

LINE = "- {key: build.shrink_limit, value: 0.01, unit: share, from: 0, to: 1, evidence: why}\n"


def test_the_defaults_are_those_of_the_shipped_file(monkeypatch, tmp_path) -> None:
    assert (Build().shrink_limit, Build().fill_limit, Build().time_limit_s) == (0.01, 0.25, None)
    assert Ingest().row_drop_refuse_fraction == 0.5
    other = tmp_path / "limits.yaml"
    other.write_text(limits.SHIPPED.read_text().replace("value: 0.01", "value: 0.03"))
    monkeypatch.setattr(limits, "SHIPPED", other)
    assert Build().shrink_limit == 0.03
    assert Build(shrink_limit=0.2).shrink_limit == 0.2


@pytest.mark.parametrize(
    ("lines", "said"),
    [
        (LINE.replace("value: 0.01", "value: 2"), "build.shrink_limit: 2.0 is outside 0.0 to 1.0"),
        (LINE.replace(", evidence: why", ""), "evidence"),
        (LINE.replace("unit: share", "unit: share, note: x"), "note"),
        (LINE + LINE, "build.shrink_limit is given twice"),
    ],
)
def test_a_file_of_defaults_that_is_not_sound_is_refused(tmp_path, lines: str, said: str) -> None:
    path = tmp_path / "limits.yaml"
    path.write_text("schema: 1\nlimits:\n" + lines)
    with pytest.raises(ValueError, match=said):
        limits.read_defaults(path)
