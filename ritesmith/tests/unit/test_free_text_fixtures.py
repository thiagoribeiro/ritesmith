"""Free-text tool arguments (PromQL, search queries) match any unused fixture of
the same tool; structured arguments still need an exact or case-folded match."""

from collections import Counter
from types import SimpleNamespace

from ritesmith.runtime.validation_session import LuauValidationSession


def session(*fixtures):
    s = LuauValidationSession.__new__(LuauValidationSession)
    s.spec = SimpleNamespace(
        tool_fixtures=[
            SimpleNamespace(tool=t, args=a, output=o, times=1) for t, a, o in fixtures
        ]
    )
    s.used = Counter()
    return s


def test_promql_written_differently_still_gets_the_fixture():
    s = session(("grafana.query_prometheus", {"expr": "avg(nubila_temperature_celsius)"}, {}))
    expr = {"expr": "avg_over_time(nubila_temperature_celsius[24h])"}
    assert s._fixture_for("grafana.query_prometheus", expr) == 0


def test_exact_match_wins_over_order_for_free_text():
    s = session(
        ("web.search", {"query": "gasolina preco"}, {}),
        ("web.search", {"query": "etanol preco"}, {}),
    )
    assert s._fixture_for("web.search", {"query": "etanol preco"}) == 1


def test_used_free_text_fixture_is_not_reused():
    s = session(("grafana.query_prometheus", {"expr": "a"}, {}))
    s.used[0] = 1
    assert s._fixture_for("grafana.query_prometheus", {"expr": "b"}) is None


def test_structured_argument_mismatch_is_still_a_miss():
    s = session(("market.exchange_rate", {"base": "USD", "quote": "BRL"}, {}))
    assert s._fixture_for("market.exchange_rate", {"base": "USD", "quote": "EUR"}) is None
    assert s._fixture_for("market.exchange_rate", {"base": "usd", "quote": "brl"}) == 0
