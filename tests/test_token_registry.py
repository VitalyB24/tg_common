"""Tests for tg_common.token_registry.TokenRegistry: token format, collision-retry
minting, peek-vs-pop, oldest-first eviction at a lazily read cap, and the
dict-style get / pop(default) / discard / token_factory additions."""
import os
import secrets
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.token_registry import TokenRegistry


# ---- characterization of the class as it lived in its first bot ----

def test_register_returns_hex_of_expected_length():
    r3 = TokenRegistry(3)
    r4 = TokenRegistry(4)
    t3 = r3.register("v")
    t4 = r4.register("v")
    assert len(t3) == 6 and all(c in "0123456789abcdef" for c in t3)
    assert len(t4) == 8 and all(c in "0123456789abcdef" for c in t4)


def test_register_collision_retry(monkeypatch):
    r = TokenRegistry(4)
    r["dead"] = ("old",)
    seq = iter(["dead", "fresh"])
    monkeypatch.setattr("tg_common.token_registry.secrets.token_hex", lambda n: next(seq))
    tok = r.register(("new",))
    assert tok == "fresh"
    assert r["dead"] == ("old",)   # not clobbered
    assert r["fresh"] == ("new",)


def test_peek_keeps_token_pop_consumes():
    r = TokenRegistry(4)
    tok = r.register({"x": 1})
    assert r.peek(tok) == {"x": 1}
    assert tok in r                 # peek did not remove
    assert r.peek(tok) == {"x": 1}  # still resolvable
    assert r.pop(tok) == {"x": 1}
    assert tok not in r             # pop removed it
    assert r.pop(tok) is None       # already gone
    assert r.peek("nope") is None   # unknown token


def test_uncapped_registry_grows_unbounded():
    r = TokenRegistry(4, cap_getter=None)
    for i in range(50):
        r.register(i)
    assert len(r) == 50


def test_capped_evicts_oldest_first():
    cap = {"n": 3}
    r = TokenRegistry(4, cap_getter=lambda: cap["n"])
    toks = [r.register(i) for i in range(6)]
    assert len(r) == 3
    assert toks[-1] in r
    assert toks[0] not in r
    # cap is read lazily each register() - shrinking it takes effect on next add
    cap["n"] = 1
    r.register(99)
    assert len(r) == 1


# ---- additions for the consumers that kept a bare dict ----

def test_get_is_a_peek_with_default():
    r = TokenRegistry(4)
    tok = r.register("v")
    assert r.get(tok) == "v"
    assert r.get(tok) == "v"          # not consumed
    assert r.get("nope") is None
    assert r.get("nope", "dflt") == "dflt"


def test_pop_honours_default():
    r = TokenRegistry(4)
    assert r.pop("nope", "dflt") == "dflt"
    tok = r.register("v")
    assert r.pop(tok, "dflt") == "v"
    assert r.pop(tok, "dflt") == "dflt"


def test_discard_drops_silently():
    r = TokenRegistry(4)
    tok = r.register("v")
    r.discard(tok)
    assert tok not in r
    r.discard("never-there")          # no error


def test_token_factory_replaces_hex_and_still_retries():
    seq = iter(["dup", "dup", "uniq"])
    r = TokenRegistry(4, token_factory=lambda: next(seq))
    r["dup"] = "old"
    tok = r.register("new")
    assert tok == "uniq"
    assert r["dup"] == "old"


def test_token_factory_urlsafe_shape():
    r = TokenRegistry(4, token_factory=lambda: secrets.token_urlsafe(6))
    tok = r.register("v")
    assert len(tok) == 8              # 6 bytes -> 8 urlsafe chars
    assert r.peek(tok) == "v"
