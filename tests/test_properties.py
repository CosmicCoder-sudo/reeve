"""Property-based tests (hypothesis): invariants of the pure core.

These run a moderate number of examples to keep the whole suite fast;
raise max_examples locally when hunting for parser bugs.
"""

from __future__ import annotations

import string
from datetime import timedelta

from hypothesis import given, settings
from hypothesis import strategies as st

from reeve.config import parse_env_file
from reeve.scheduler.cron import matches, next_run, parse_cron
from reeve.skills.loader import parse_front_matter
from reeve.tools.files import _is_inside, _resolve

# ------------------------------------------------------------------ cron

FIELD_STRATEGIES = [
    st.sampled_from(["*", "*/2", "*/5", "*/10", "*/15"]),
    st.integers(0, 59).map(str),
    st.lists(st.integers(0, 59), min_size=1, max_size=4).map(
        lambda xs: ",".join(str(x) for x in sorted(set(xs)))
    ),
    st.lists(st.integers(0, 59), min_size=2, max_size=5).map(
        lambda xs: f"{min(xs)}-{max(xs)}"
    ),
]

MINUTE = st.one_of(*FIELD_STRATEGIES)
HOUR = st.one_of(
    st.sampled_from(["*", "*/3", "*/6", "*/12"]),
    st.integers(0, 23).map(str),
    st.lists(st.integers(0, 23), min_size=1, max_size=4).map(
        lambda xs: ",".join(str(x) for x in sorted(set(xs)))
    ),
)
DOM = st.one_of(st.just("*"), st.integers(1, 28).map(str))
MONTH = st.one_of(st.just("*"), st.integers(1, 12).map(str))
DOW = st.one_of(st.just("*"), st.integers(0, 7).map(str))


@settings(max_examples=50, deadline=None)
@given(
    minute=MINUTE,
    hour=HOUR,
    dom=DOM,
    month=MONTH,
    dow=DOW,
    data=st.datetimes(),
)
def test_next_run_is_matching_and_strictly_after(minute, hour, dom, month, dow, data):
    expr = parse_cron(f"{minute} {hour} {dom} {month} {dow}")
    found = next_run(expr, data, horizon_days=370)
    assert found is None or (found > data and matches(expr, found))


@settings(max_examples=50, deadline=None)
@given(data=st.datetimes())
def test_every_minute_cron_matches_any_moment(data):
    expr = parse_cron("* * * * *")
    assert matches(expr, data)
    assert next_run(expr, data) == data.replace(second=0, microsecond=0) + timedelta(minutes=1)


# ------------------------------------------------------------------- .env

KEY_ALPHABET = string.ascii_uppercase + "_"
VALUE_ALPHABET = string.ascii_letters + string.digits + "._-"


@settings(max_examples=50)
@given(
    st.lists(
        st.tuples(
            st.text(KEY_ALPHABET, min_size=1, max_size=8).filter(
                lambda s: not s.startswith("_")
            ),
            st.text(VALUE_ALPHABET, min_size=1, max_size=12),
        ),
        min_size=1,
        max_size=6,
    ).map(lambda pairs: dict(pairs))
)
def test_parse_env_file_roundtrip_plain_pairs(pairs):
    text = "\n".join(f"{key}={value}" for key, value in pairs.items())
    assert parse_env_file(text) == pairs


# ------------------------------------------------------- front-matter

DESCRIPTION_LINES = st.lists(
    st.text(alphabet=string.ascii_letters + " ,.-", min_size=1, max_size=20),
    min_size=1,
    max_size=4,
)


@settings(max_examples=50)
@given(name=st.text(string.ascii_lowercase + "-", min_size=1, max_size=12), lines=DESCRIPTION_LINES)
def test_folded_description_is_single_line(name, lines):
    body = "\n".join(f"  {line}" for line in lines)
    text = f"---\nname: {name}\ndescription: >\n{body}\n---\n\nТело.\n"
    meta, parsed_body = parse_front_matter(text)
    assert "\n" not in meta["description"]
    assert meta["name"] == name
    assert parsed_body.startswith("Тело.")


# -------------------------------------------------------- path scoping

@settings(max_examples=50)
@given(
    relative=st.lists(st.text(string.ascii_lowercase, min_size=1, max_size=6), min_size=0, max_size=4).map(
        lambda parts: "/".join(parts)
    ),
)
def test_paths_inside_workdir_stay_inside(tmp_path_factory, relative):
    workdir = tmp_path_factory.mktemp("work")
    resolved = _resolve(workdir, relative or ".")
    assert _is_inside(workdir, resolved)


@settings(max_examples=30)
@given(depth=st.integers(1, 4))
def test_parent_paths_are_outside(tmp_path_factory, depth):
    workdir = tmp_path_factory.mktemp("work")
    escaped = _resolve(workdir, "/".join([".."] * depth))
    assert not _is_inside(workdir, escaped)
