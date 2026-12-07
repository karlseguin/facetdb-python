import gc
import json
import os
import shutil
import tempfile
import threading
import unittest

import facetdb


def values(panel):
    return " ".join(f"{v.value}:{v.count}{'+' if v.has_children else ''}" for v in panel.values)


class FacetdbTest(unittest.TestCase):
    def path(self):
        d = tempfile.mkdtemp(prefix="facetdb-")
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        return os.path.join(d, "db")

    def open(self, **config):
        db = facetdb.open(self.path(), **config)
        self.addCleanup(db.close)
        return db

    def assertCode(self, code):
        test = self

        class Context:
            def __enter__(self):
                self.cm = test.assertRaises(facetdb.Error)
                self.cm.__enter__()

            def __exit__(self, *exc):
                self.cm.__exit__(*exc)
                test.assertEqual(self.cm.exception.code, code)
                return True

        return Context()

    def test_round_trip(self):
        db = self.open(hierarchy_sep="/", sort_fields=["price"])

        db.insert(1, {"category": "tea/green", "brand": "a", "price": 5})
        db.insert(2, {"category": "tea/black", "brand": "b", "price": "3"})
        db.insert(3, [("category", "tea/green"), ("brand", "b"), ("price", 9.0)])
        db.insert(4, {"category": "coffee", "brand": "a", "price": 1})
        db.update()

        r = db.query(
            limit=10,
            sort="price",
            desc=True,
            clauses={"category": "tea"},
            facets=[
                facetdb.FacetRequest("category", min_count=1),
                {"name": "category", "parent": "tea", "min_count": 1},
                facetdb.FacetRequest("brand", min_count=1, by_count=True),
            ],
        )
        self.assertEqual(r.total, 3)
        self.assertEqual(r.docs, [3, 1, 2])
        self.assertIsNone(r.keys)
        self.assertIsNone(r.payloads)
        self.assertIsNone(r.json)
        self.assertEqual(r.generation, 1)
        self.assertEqual(
            r.panels,
            [
                facetdb.Panel("category", "", [facetdb.Value("coffee", 1, False), facetdb.Value("tea", 3, True)]),
                facetdb.Panel("category", "tea", [facetdb.Value("tea/black", 1, False), facetdb.Value("tea/green", 2, False)]),
                facetdb.Panel("brand", "", [facetdb.Value("b", 2, False), facetdb.Value("a", 1, False)]),
            ],
        )

        self.assertEqual(
            db.children("category", "tea"),
            [facetdb.Child("category", "tea/black", 1), facetdb.Child("category", "tea/green", 2)],
        )
        self.assertEqual([c.value for c in db.children("category")], ["coffee", "tea"])

        db.delete(3)
        db.update()
        r = db.query(limit=10)
        self.assertEqual((r.total, r.docs), (3, [1, 2, 4]))

    def test_query_options(self):
        db = self.open()
        for i in range(10):
            db.insert(i, {"color": ["red", "blue"][i % 2], "size": i % 3})
        db.update()

        r = db.query(
            limit=2,
            offset=1,
            clauses={"color": "red", "size": [0, "1"]},
            facets=["color", facetdb.FacetRequest("color", conjunctive=True), facetdb.FacetRequest("size", limit=1, by_count=True)],
        )
        # red: 0 2 4 6 8, of which size 0 or 1: 0 4 6
        self.assertEqual((r.total, r.docs), (3, [4, 6]))
        self.assertEqual([values(p) for p in r.panels], ["blue:4 red:3", "blue:0 red:3", "0:2"])

        # totals and facets only
        r = db.query(facets=["color"])
        self.assertEqual((r.total, r.docs, len(r.panels)), (10, [], 1))
        self.assertEqual(db.query().total, 10)

    def test_multiple_values_and_repeated_clauses(self):
        db = self.open()
        db.insert(1, {"tag": ["organic", "sale"]})
        db.insert(2, {"tag": "organic"})
        db.insert(3, [("tag", "sale"), ("tag", "new")])
        db.update()

        # values of a clause are OR'd
        self.assertEqual(db.query(limit=10, clauses={"tag": ["organic", "new"]}).docs, [1, 2, 3])
        # clauses are AND'd, and pairs can have two for one facet
        self.assertEqual(db.query(limit=10, clauses=[("tag", "organic"), ("tag", "sale")]).docs, [1])

    def test_patch(self):
        db = self.open(sort_fields=["price"])
        db.insert(1, {"tag": ["a", "b"], "price": 5})
        db.patch(1, add={"tag": "c", "price": 7}, remove={"tag": "a"})
        db.patch(2, add={"tag": "c"})  # creates it
        db.update()

        r = db.query(limit=10, sort="price", facets=[facetdb.FacetRequest("tag", min_count=1)])
        self.assertEqual(r.docs, [1, 2])
        self.assertEqual(values(r.panels[0]), "b:1 c:2")

        # an empty value removes every value, no facets left deletes
        db.patch(1, remove={"tag": "", "price": ""})
        db.update()
        self.assertEqual(db.query(limit=10).docs, [2])

    def test_keys(self):
        path = self.path()
        db = facetdb.open(path, id_mode="mapped", sort_fields=["rank"])

        db.insert("sku-b", {"color": "red", "rank": 2})
        db.insert("sku-a", {"color": "red", "rank": 1})
        db.insert("sku-c", {"color": "blue", "rank": 3})
        db.patch("sku-c", add={"color": "red"}, remove={"color": "blue"})
        db.delete("sku-b")
        db.update()

        r = db.query(limit=10, sort="rank", desc=True, clauses={"color": "red"})
        self.assertEqual((r.total, r.keys, r.docs), (2, ["sku-c", "sku-a"], None))

        with self.assertCode("InvalidKey"):
            db.insert("", {"a": "b"})
        with self.assertCode("KeyTooLong"):
            db.insert("k" * (facetdb.MAX_KEY_LEN + 1), {"a": "b"})
        with self.assertCode("WrongIdMode"):
            db.insert(1, {"a": "b"})
        db.insert("k" * facetdb.MAX_KEY_LEN, {"a": "b"})

        db.close()
        with self.assertCode("IdModeMismatch"):
            facetdb.open(path)

    def test_changes(self):
        db = self.open(sync="full", sort_fields=["n"])
        db.insert(9, {"color": "red"})
        db.update()

        changes = db.changes()
        for i in range(5):
            changes.insert(i, {"color": "red", "n": i})
        changes.patch(0, add={"color": "blue"}, remove={"color": "red"})
        changes.delete(9)
        # a failed change isn't added, the others still are
        with self.assertCode("InvalidSortValue"):
            changes.insert(5, {"n": "x"})
        with self.assertCode("WrongIdMode"):
            changes.insert("k", {"a": "b"})

        # nothing until committed and updated
        db.update()
        self.assertEqual(db.query(limit=10).docs, [9])
        changes.commit()
        db.update()
        self.assertEqual(db.query(limit=10, clauses={"color": "red"}).docs, [1, 2, 3, 4])

        # reusable after a commit
        changes.delete(1)
        changes.commit()
        db.update()
        self.assertEqual(db.query().total, 4)

        changes.close()
        changes.close()
        with self.assertCode("Closed"):
            changes.commit()
        with self.assertCode("Closed"):
            changes.insert(1, {"a": "b"})

    def test_changes_context_manager(self):
        db = self.open(id_mode="mapped")
        with db.changes() as changes:
            changes.insert("a", {"x": 1})
            changes.insert("b", {"x": 1})
            changes.patch("a", add={"x": 2}, remove={"x": ""})
            changes.delete("b")
            with self.assertCode("WrongIdMode"):
                changes.insert(1, {"x": 1})
        with self.assertCode("Closed"):
            changes.commit()
        db.update()
        r = db.query(limit=10, facets=[facetdb.FacetRequest("x", min_count=1)])
        self.assertEqual(r.keys, ["a"])
        self.assertEqual(values(r.panels[0]), "2:1")

        # an exception discards them
        with self.assertRaises(ZeroDivisionError):
            with db.changes() as changes:
                changes.insert("c", {"x": 1})
                1 / 0
        db.update()
        self.assertEqual(db.query().total, 1)

    def test_closing_the_database_closes_its_changes(self):
        db = facetdb.open(self.path())
        a, b, c = db.changes(), db.changes(), db.changes()
        b.close()
        a.insert(1, {"x": 1})
        db.close()
        with self.assertCode("Closed"):
            a.commit()
        with self.assertCode("Closed"):
            c.insert(1, {"x": 1})
        a.close()

    def test_errors(self):
        db = self.open(sort_fields=["price"])
        with self.assertRaises(facetdb.Error) as cm:
            db.query(limit=1, sort="nope")
        self.assertEqual(cm.exception.code, "UnknownSortField")
        self.assertEqual(str(cm.exception), "facetdb: UnknownSortField")
        with self.assertCode("InvalidSortValue"):
            db.insert(1, {"price": "abc"})
        with self.assertCode("FacetTooLong"):
            db.insert(1, {"a": "v" * 70000})

    def test_invalid_arguments(self):
        db = self.open()
        for kwargs in ({"id_mode": "nope"}, {"sync": 1}, {"payload_mode": "JSON"}, {"hierarchy_sep": "//"}):
            with self.assertRaises(ValueError, msg=kwargs):
                facetdb.open(self.path(), **kwargs)
        with self.assertRaises(TypeError):
            facetdb.open(self.path(), sort_fields="price")
        for id in (-1, 2**32):
            with self.assertRaises(ValueError, msg=id):
                db.insert(id, {"a": "b"})
        for id in (1.5, None, True, b"key"):
            with self.assertRaises(TypeError, msg=id):
                db.insert(id, {"a": "b"})
        for facets in ({"a": {}}, {"a": None}, {"a": True}, {1: "a"}, [("a",)], "a", 5):
            with self.assertRaises(TypeError, msg=facets):
                db.insert(1, facets)
        with self.assertRaises(ValueError):
            db.insert(1, {"a": float("nan")})
        with self.assertRaises(TypeError):
            db.insert(1, {"a": "b"}, 12)
        with self.assertRaises(ValueError):
            db.query(limit=-1)
        with self.assertRaises(TypeError):
            db.query(sort=1)
        with self.assertRaises(TypeError):
            db.query(facets=[1])
        with self.assertRaises(TypeError):
            db.query(clauses="a")
        # nothing was queued
        db.update()
        self.assertEqual(db.query().total, 0)

    def test_closed(self):
        db = facetdb.open(self.path())
        db.close()
        db.close()
        for fn in (
            lambda: db.insert(1, {"a": "b"}),
            lambda: db.patch(1, add={"a": "b"}),
            lambda: db.delete(1),
            db.update,
            db.query,
            lambda: db.children("a"),
            db.changes,
        ):
            with self.assertCode("Closed"):
                fn()

    def test_context_manager(self):
        with facetdb.open(self.path()) as db:
            db.insert(1, {"a": "b"})
        with self.assertCode("Closed"):
            db.update()

    def test_isolated(self):
        path = self.path()
        with self.assertCode("InvalidIsolatedPattern"):
            facetdb.open(path, isolated=["a*b"])

        db = facetdb.open(path, hierarchy_sep="/", isolated=["fav:*"])
        self.addCleanup(db.close)
        db.insert(1, {"origin": "china", "fav:9001": "tea/green"})
        db.insert(2, {"origin": "japan", "fav:9001": "tea/green"})
        db.insert(3, {"origin": "china"})
        db.update()

        r = db.query(limit=10, clauses={"fav:9001": "tea", "origin": "china"})
        self.assertEqual(r.docs, [1])
        with self.assertCode("IsolatedFacet"):
            db.query(facets=["fav:9001"])

    def test_text(self):
        path = self.path()
        with self.assertCode("InvalidHierarchySep"):
            facetdb.open(path, hierarchy_sep="a", text_fields=["title"])
        with self.assertCode("InvalidTextFields"):
            facetdb.open(path, text_fields=["title"], sort_fields=["title"])

        db = facetdb.open(
            path,
            hierarchy_sep="/",
            sort_fields=["price"],
            text_fields=["title"],
            text_categories=["category"],
        )
        self.addCleanup(db.close)
        with self.assertCode("InvalidFacetName"):
            db.insert(9, {"": "x"})
        db.insert(1, {"title": "Heineken Lager", "category": "alcohol/beer", "price": 2})
        db.insert(2, {"title": "Non-Alcoholic Beer", "category": "beverages/alcohol-free", "price": 3})
        db.insert(3, {"title": "Root Beer", "category": "beverages/soda", "price": 1})
        db.insert(4, {"title": "Chicken Noodle Soup", "category": "pantry/soup", "price": 4})
        db.insert(5, {"title": "Chicken Nuggets", "category": "frozen", "price": 5})
        db.update()

        expected = {
            "alcohol": [1],
            "beer": [1, 3, 2],
            "root beer": [3],
            "chiken soup": [4],
            "sans alcohol": [2],
            "zero": [],
        }
        for text, docs in expected.items():
            r = db.query(text=text, limit=10)
            self.assertEqual((r.docs, r.partial), (docs, False), text)

        r = db.query(text="chicken", sort="price", desc=True, limit=10, facets=[facetdb.FacetRequest("category", min_count=1)])
        self.assertEqual(r.docs, [5, 4])
        self.assertEqual(values(r.panels[0]), "frozen:1 pantry:1+")

        r = db.query(text="the", limit=10)
        self.assertEqual((r.total, r.text_ignored, r.partial), (5, True, False))
        self.assertFalse(db.query(text="beer").text_ignored)

        with self.assertCode("NoTextFields"):
            self.open().query(text="beer")

        r = db.query(text="soup nuggets", limit=10)
        self.assertEqual((r.total, r.partial), (2, True))

    def test_payloads(self):
        db = self.open(payload_mode="json_checked")

        db.insert(1, {"color": "red"}, '{"id":1}')
        db.insert(2, {"color": "red"}, payload=b'{"id":2}')
        db.insert(3, {"color": "blue"})
        with self.assertCode("InvalidJson"):
            db.insert(4, {"color": "red"}, "{nope")
        db.update()

        r = db.query(limit=10, payloads=True)
        self.assertEqual(r.payloads, [b'{"id":1}', b'{"id":2}', None])
        self.assertEqual(json.loads(r.payloads[0]), {"id": 1})

        # None keeps it, empty removes it
        db.patch(1, add={"color": "blue"}, remove={"color": "red"})
        db.patch(2, payload=b"")
        db.patch(3, payload=bytearray(b"[3]"))
        db.update()

        r = db.query(limit=10, payloads=True, json=True, facets=[facetdb.FacetRequest("color", min_count=1)])
        self.assertEqual(
            r.json,
            b'{"total":3,"generation":2,"partial":false,"text_ignored":false,"results":[{"id":1},null,[3]],'
            b'"facets":[{"name":"color","parent":"","values":[{"value":"blue","count":2,"has_children":false},'
            b'{"value":"red","count":1,"has_children":false}]}]}',
        )

        r = db.query(limit=10, json=True)
        self.assertIn(b'"results":[1,2,3]', r.json)
        self.assertIsNone(r.payloads)

    def test_payloads_with_keys(self):
        db = self.open(id_mode="mapped")
        payload = bytes([0, 1, 2, 0xFF])
        db.insert('a"b', {"x": 1}, payload)
        db.insert("c", {"x": 1}, memoryview(b"\x09\x00\x01\x02\xff\x09")[1:5])
        db.update()

        r = db.query(limit=10, payloads=True)
        # in the order of the internal ids, not the keys'
        self.assertEqual(sorted(r.keys), ['a"b', "c"])
        self.assertEqual(r.payloads, [payload, payload])
        with self.assertCode("PayloadsNotJson"):
            db.query(limit=10, payloads=True, json=True)

        r = db.query(limit=10, json=True)
        self.assertEqual(sorted(json.loads(r.json)["results"]), ['a"b', "c"])

        with self.assertCode("PayloadTooLong"):
            db.insert("big", {"x": 1}, bytes(facetdb.MAX_PAYLOAD_LEN + 1))

    def test_unicode(self):
        db = self.open(id_mode="mapped")
        db.insert("clé-日本", {"catégorie": "thé 🍵"})
        db.update()
        r = db.query(limit=10, clauses={"catégorie": "thé 🍵"}, facets=["catégorie"])
        self.assertEqual(r.keys, ["clé-日本"])
        self.assertEqual(values(r.panels[0]), "thé 🍵:1")

    def test_path_like(self):
        import pathlib

        path = pathlib.Path(self.path())
        with facetdb.open(path) as db:
            db.insert(1, {"a": "b"})
        self.assertTrue(path.exists())

    def test_arguments_survive_collection(self):
        # What's passed to facetdb is built from temporaries: nothing may be
        # freed before the call.
        db = self.open(sort_fields=["n"])
        gc.collect()
        old = gc.get_threshold()
        gc.set_threshold(1)
        try:
            for i in range(200):
                db.insert(i, {"tag": [f"t{i % 5}", f"u{i % 3}"], "n": i / 2}, payload=f"p{i}")
            db.update()
            r = db.query(limit=3, sort="n", desc=True, clauses={"tag": ["t1", "t2"], "n": []}, payloads=True)
        finally:
            gc.set_threshold(*old)
        self.assertEqual(r.total, 0)
        r = db.query(limit=3, sort="n", desc=True, clauses={"tag": [f"t{n}" for n in (1, 2)]}, payloads=True)
        self.assertEqual((r.total, r.docs, r.payloads), (80, [197, 196, 192], [b"p197", b"p196", b"p192"]))

    def test_concurrent(self):
        db = self.open()
        errors = []

        def run(g):
            try:
                for i in range(200):
                    if g == 0:
                        db.insert(i, {"n": i % 7})
                        db.update()
                    else:
                        db.query(limit=5, clauses={"n": [1, 2]}, facets=["n"])
            except Exception as err:
                errors.append(err)

        threads = [threading.Thread(target=run, args=(g,)) for g in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(db.query().total, 200)

    def test_collected_without_being_closed(self):
        path = self.path()

        def leak():
            db = facetdb.open(path)
            changes = db.changes()
            changes.insert(1, {"a": "b"})
            return changes

        changes = leak()
        gc.collect()
        # the changes keep their database open
        changes.commit()
        del changes
        gc.collect()
        with facetdb.open(path) as db:
            db.update()
            self.assertEqual(db.query().total, 1)


if __name__ == "__main__":
    unittest.main()
