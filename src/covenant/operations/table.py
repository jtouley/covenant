"""Every operation, once.

A row is `name takes gives empty`. `takes` is a letter for each argument, `?` where it may be left
out and `*` where it repeats: T text, N number, I whole number, B true or false, L list, D date or
timestamp, S structure, M map, J JSON or text, F a lambda, K a constant, A any, X any, and every X
of one operation of one family; `-` for none. `gives` is a letter of the same, or A. `empty` says
when the value may be empty: `any` where an argument may be, `all` where all may be, `never`, or
`maybe`, whatever it is given. The exact type is DuckDB's for those arguments, and `gives` holds it
to the row.

What the names do not say:

- empty: a scalar operation on an empty value is empty. A total skips empty values; of no rows,
  `count` is 0 and every other is empty.
- order and ties: `ORDERED` rows of a group need an order that no two rows can tie in.
- errors: `/` stops on a zero divisor, a cast to a whole number stops where it would drop a
  fraction, and an unreadable value stops `cast` and is empty from `try_cast`.
- trim takes spaces only, `round` goes half away from zero and never rounds a DOUBLE to decimals,
  `regexp_replace` says 'g' or 'first', `case` takes the first branch that is true.
"""

from dataclasses import dataclass

_ROWS = """
# logic and comparison
and XX* B any
or XX* B any
not B B any
is_null A B never
is_not_null A B never
equal XX B any
unequal XX B any
less XX B any
greater XX B any
at_most XX B any
at_least XX B any
same XX B never
differs XX B never
between XXX B any
within_open XXX B maybe
in XX* B any
case A* A branches
coalesce XX* X all
nullif XX X maybe
error T A never
# numbers
+ AA? A any
- AA? A any
* NN N any
/ NN N any
// NN N any
% NN N any
abs N N any
exp N N any
ln N N any
sqrt N N any
trunc N N any
floor N N any
ceil N N any
round NK? N any
isfinite A B any
greatest_present XX* X all
greatest_all XX* X any
greatest XX* X any
least XX* X any
cast A A any
try_cast A A maybe
# texts
|| XX* X any
concat XX* X all
concat_ws TA* T first
join_present TA* T maybe
lower T T any
upper T T any
trim TT? T any
ltrim TT? T any
rtrim TT? T any
strip_accents T T any
nfc_normalize T T any
length A I any
len A I any
chr I T any
left TI T any
right TI T any
substring TII? T any
substr TII? T any
strpos TT I any
position TT I any
contains AA B any
starts_with TT B any
ends_with TT B any
~~ TT B any
!~~ TT B any
replace TTT T any
repeat TI T any
lpad TIT T any
regexp_escape T T any
regexp_matches TKK? B any
regexp_full_match TKK? B any
regexp_extract TKK? T maybe
regexp_extract_all TKK? L any
regexp_replace TKTK T any
regexp_split_to_array TK L any
string_split TT L any
string_split_regex TK L any
split_part TTI T maybe
part TTI T maybe
capture TKK? T maybe
replace_listed TK T any
to_hex A T any
md5 T T any
sha256 T T any
jaro_winkler_similarity TT N any
# lists, structures, maps and JSON
list_value A* L never
flatten L L any
list_concat LL* L all
list_append LA L maybe
list_contains LA B any
list_position LA I maybe
list_has_all LL B any
list_has_any LL B any
list_distinct L L any
list_sort LK?K? L any
list_filter LF L any
list_transform LF L any
list_where LL L any
list_bool_and L B maybe
list_bool_or L B maybe
list_max L A maybe
list_min L A maybe
list_median L A maybe
array_cosine_similarity LL N any
generate_series II?I? L any
range II?I? L any
item LI A maybe
slice LII L any
struct_pack A* S never
struct_update SA* S maybe
field SK A maybe
map A?A? M maybe
map_from_entries L M any
map_extract_value MA A maybe
map_keys M L any
map_values M L any
map_contains MA B any
to_json A J any
from_json JK A maybe
json_transform JK A maybe
json_extract_string JK T maybe
json_array_length JK? I maybe
# dates and times
date_trunc KD D any
date_part KA N any
date_diff KDD I any
year D I any
month D I any
day D I any
isodow D I any
dayofweek D I any
last_day D D any
make_date III D any
strftime DK T any
strptime TK D any
try_strptime TK D maybe
to_timestamp N D any
timezone TD D any
to_days I A any
to_hours I A any
to_months I A any
"""

# Figures of the rows of a group, and of a window.
_GROUPS = """
count A? I never
count_star - I never
sum N N maybe
min A A maybe
max A A maybe
avg N N maybe
median A A maybe
stddev_samp N N maybe
quantile_cont NK A maybe
quantile_disc AK A maybe
bool_and B B maybe
bool_or B B maybe
string_agg TK? T maybe
list A L maybe
"""

_WINDOWS = """
rank - I never
dense_rank - I never
row_number - I never
lag AI?A? A maybe
lead AI?A? A maybe
first_value A A maybe
last_value A A maybe
"""

# Which of several rows comes first changes what these give.
ORDERED = frozenset(
    {"string_agg", "list", "row_number", "lag", "lead", "first_value", "last_value"}
)
# Any row of several: refused, with what to write.
ANY_ROW = frozenset({"first", "last", "any_value", "arbitrary", "arg_max", "arg_min", "max_by",
                     "min_by", "mode"})  # fmt: skip


@dataclass(frozen=True)
class Operation:
    takes: str
    gives: str
    empty: str
    of: str  # "row", "group" or "window"


def _rows(rows: str, of: str) -> dict[str, Operation]:
    held = {}
    for line in filter(None, rows.strip().splitlines()):
        if not line.startswith("# "):
            name, takes, gives, empty = line.split()
            held[name] = Operation(takes.strip("-"), gives, empty, of)
    return held


OPERATIONS = {**_rows(_ROWS, "row"), **_rows(_GROUPS, "group"), **_rows(_WINDOWS, "window")}
