# ruff: noqa: E701, E702
"""Synthetic cases: test the supplied ranking, snapshots and compact UI."""
import itertools
import json
import unittest
from dataclasses import dataclass, field

from commune_secretary.ui.whois_order import (
    PAGE_SIZE,
    Candidate,
    action_is_visible,
    candidate_page,
    damerau_levenshtein,
    normalize_name,
    rank_candidates,
    restore_snapshot,
)
from commune_secretary.ui.whois_ui import render_optional_username, render_whois


@dataclass
class Member:
    tg_user_id: int
    display_name: str
    name_variants: list[str] = field(default_factory=list)
    membership_state: str = "active"
    username: str = ""


def sample(n):
    return tuple(Candidate(i + 1, f"Имя {i+1}", i, i % 4) for i in range(n))


class DistanceTests(unittest.TestCase):
    def test_equal_empty(self):
        self.assertEqual(damerau_levenshtein("", ""), 0)
        self.assertEqual(damerau_levenshtein("", "имя"), 3)
        self.assertEqual(damerau_levenshtein("имя", ""), 3)
        self.assertEqual(damerau_levenshtein("имя", "имя"), 0)

    def test_transpose(self):
        self.assertEqual(damerau_levenshtein("лёша", "лёаш"), 1)
        self.assertEqual(damerau_levenshtein("ab", "ba"), 1)

    def test_unrestricted_not_osa(self):
        self.assertEqual(damerau_levenshtein("CA", "ABC"), 2)
        self.assertEqual(damerau_levenshtein("ABC", "CA"), 2)

    def test_edit_operations(self):
        for a,b,want in [("abc","abcd",1),("abc","ab",1),("abc","axc",1),("abc","xyz",3)]:
            self.assertEqual(damerau_levenshtein(a,b),want)

    def test_symmetric(self):
        names = ["", "а", "аб", "ба", "аба", "авб", "абва", "бба"]
        for a,b in itertools.product(names,repeat=2):
            self.assertEqual(damerau_levenshtein(a,b),damerau_levenshtein(b,a))

    def test_normalization(self):
        self.assertEqual(normalize_name("  ЛЕ\u0308ША!  "), "леша")
        self.assertEqual(normalize_name("Илья,  С."), "илья с")


class RankingTests(unittest.TestCase):
    def test_alias_best_distance(self):
        members = [Member(1,"Алексей",["Лёша"]),Member(2,"Лешаев"),Member(3,"Влад")]
        got = rank_candidates("Лёаш",members)
        self.assertEqual(got[0].tg_user_id,1)
        self.assertEqual(got[0].distance,1)

    def test_only_real_active(self):
        members = [Member(1,"А"), Member(2,"А",membership_state="pending"),
                   Member(3,"А",membership_state="archived"),Member(-1,"А"),
                   Member(0,"А"),Member(True,"А"),Member(4,"")]
        self.assertEqual([x.tg_user_id for x in rank_candidates("А",members)], [1])

    def test_alias_count(self):
        got = rank_candidates("Леша", [Member(1,"Лёша",["леша","ЛЕША", "", "Лешенька", "Лешенька!"])])[0]
        self.assertEqual(got.variant_count,1)
        self.assertEqual(got.distance,0)

    def test_unconfirmed_username_not_used(self):
        got = rank_candidates("Аня", [Member(1,"Роман",username="Аня")])[0]
        self.assertGreater(got.distance,0)

    def test_first_four_distance_then_fewest_variants(self):
        members = [Member(1,"abcd",["a1","a2","a3"]), Member(2,"abce",["b1","b2"]),
                   Member(3,"abcf",["c1"]),Member(4,"abcg",["d1","d2","d3","d4"]),
                   Member(5,"abxx",["e1","e2","e3"]),Member(6,"zzzz"),
                   Member(7,"yyyy",["f1"])]
        got=rank_candidates("abcd",members)
        self.assertEqual([c.tg_user_id for c in got], [1,3,2,4,6,7,5])

    def test_ties_deterministic(self):
        members=[Member(12,"Боб"),Member(3,"Боб"),Member(8,"Боб",["Вася"])]
        self.assertEqual(rank_candidates("Боб",members),rank_candidates("Боб",reversed(members)))
        self.assertEqual([c.tg_user_id for c in rank_candidates("Боб",members)],[3,12,8])

    def test_empty_roster(self):
        self.assertEqual(rank_candidates("Никто",[]),())

    def test_empty_name(self):
        with self.assertRaises(ValueError): rank_candidates("!",[])

    def test_duplicate_roster_id(self):
        with self.assertRaises(ValueError): rank_candidates("А",[Member(1,"А"),Member(1,"Б")])

    def test_snapshot_roundtrip(self):
        got=rank_candidates("Леша",[Member(1,"Леша"),Member(2,"Влад")])
        self.assertEqual(restore_snapshot(json.loads(json.dumps([c.to_record() for c in got]))),got)

    def test_snapshot_invalid(self):
        row=Candidate(1,"А",0,0).to_record()
        for bad in [{**row,"tg_user_id":True},{**row,"distance":-1},{**row,"label":""}]:
            with self.assertRaises(ValueError): restore_snapshot([bad])
        with self.assertRaises(ValueError): restore_snapshot([row,row])


class LayoutTests(unittest.TestCase):
    def test_first_page_exact_shape(self):
        view=render_whois(1,"Илья",sample(9))
        self.assertEqual([len(r) for r in view.rows],[2,2,1])
        self.assertEqual(view.rows[-1][0].text,"Другой")
        self.assertEqual(view.rows[-1][0].data,"r1:pg:1")
        self.assertNotIn("зарегистр",str(view).lower())
        self.assertNotIn("Не знаю",str(view))
        self.assertEqual(view.text,"Кто такой «Илья»?")

    def test_second_page_other(self):
        view=render_whois(1,"Илья",sample(9),1)
        self.assertEqual([b.text for row in view.rows[:-1] for b in row],[f"Имя {i}" for i in range(5,9)])
        self.assertEqual(view.rows[-1][0].data,"r1:pg:2")

    def test_final_page(self):
        view=render_whois(1,"Илья",sample(9),2)
        self.assertEqual([len(r) for r in view.rows],[1,1])
        self.assertEqual(view.rows[-1][0].text,"Не знаю / никого из списка")
        self.assertEqual(view.rows[-1][0].data,"r1:na")
        self.assertNotIn("Другой",str(view))

    def test_all_sizes_no_repeat_or_wrap(self):
        for n in range(26):
            snapshot=sample(n)
            got=[]
            for i in range(max(1,(n+PAGE_SIZE-1)//PAGE_SIZE)):
                page=candidate_page(snapshot,i)
                got.extend(page.candidates)
                self.assertLessEqual(len(page.candidates),4)
                self.assertEqual(page.has_other,len(got)<n)
            self.assertEqual(tuple(got),snapshot)

    def test_empty_page(self):
        view=render_whois(1,"Илья",[])
        self.assertEqual(len(view.rows),1)
        self.assertEqual(view.rows[0][0].data,"r1:na")

    def test_out_of_range(self):
        for idx in [-1,1,True]:
            with self.assertRaises(ValueError): candidate_page(sample(4),idx)

    def test_visible_action_checks(self):
        first=candidate_page(sample(9),0)
        self.assertTrue(action_is_visible(first,"pk","4"))
        self.assertFalse(action_is_visible(first,"pk","5"))
        self.assertTrue(action_is_visible(first,"pg","1"))
        self.assertFalse(action_is_visible(first,"pg","2"))
        self.assertFalse(action_is_visible(first,"na",None))
        last=candidate_page(sample(9),2)
        self.assertTrue(action_is_visible(last,"na",None))
        self.assertFalse(action_is_visible(last,"na","1"))
        self.assertFalse(action_is_visible(last,"pg","0"))
        self.assertFalse(action_is_visible(last,"pk","1"))

    def test_optional_username(self):
        view=render_optional_username(1)
        self.assertEqual(len(view.rows),1)
        self.assertEqual(view.rows[0][0].data,"r1:nk")
        self.assertIn("@username",view.text)

    def test_callback_byte_limit(self):
        with self.assertRaises(ValueError): render_whois(10**65,"А",sample(4))
        view=render_whois(10**18,"А",[Candidate(10**15,"А",0,0)])
        self.assertTrue(all(len(b.data.encode())<=64 for row in view.rows for b in row))

    def test_injected_existing_codec(self):
        calls=[]
        def enc(r,a,arg):
            calls.append((r,a,arg));return str((r,a,arg))
        render_whois(1,"А",sample(5),encode=enc)
        self.assertEqual(calls,[(1,"pk",str(i)) for i in range(1,5)]+[(1,"pg","1")])


if __name__ == "__main__":
    unittest.main()
