# facetdb-python

Python binding for [facetdb](https://www.github.com/karlseguin/facetdb), a faceted search index.Documentation at https://www.facetdb.net/library/python/.

```python
import facetdb

db = facetdb.open("shop.db", hierarchy_sep="/", sort_fields=["price"])

db.insert(1, {"category": "tea/green", "brand": "acme", "tag": ["organic", "loose"], "price": 12.5})
db.update()  # changes are visible to queries once applied

r = db.query(
    limit=20,
    sort="price",
    clauses={"category": "tea"},
    facets=[facetdb.FacetRequest("brand", min_count=1, by_count=True)],
)
# r.total, r.docs, r.panels

db.close()
```

Facets are a dict (`{name: value}`, or `{name: [value, ...]}` for several
values) or `(name, value)` pairs. An int or a float is written as text, for
sort fields.

### Full text search

Text to search is added like any other facet: `text_fields` names the facets
that hold it. The first is the title, what the document is called, which ranks
higher than the other fields. The values of `text_categories` and
`text_attributes` are searched as words that say what a document is, or
describe it:

```python
db = facetdb.open(
    "shop.db",
    hierarchy_sep="/",
    text_fields=["name"],
    text_categories=["category"],
    text_attributes=["diet", "ingredient"],
)

db.insert(1, {"name": "Heineken Lager", "category": "alcohol/beer"})
db.insert(2, {"name": "Non-Alcoholic Beer", "category": "beverages/alcohol-free"})
db.update()

# [1]: lager is alcohol (its category says so), non-alcoholic beer isn't
db.query(text="alcohol", limit=20).docs
```

`text` works with clauses, facets, sorting and paging. Results that match
every word come first, then those that are what the query names, then the best
matches (or, with `sort`, its order). When no document has every word, the
result has those that match some and `partial` is set.

### Payloads

A document can have a payload: bytes stored with it (the last argument of
`insert` and `patch`), which queries return instead of only ids. With a JSON
`payload_mode`, a query can also return the whole result as one JSON object, to
send as it is:

```python
db = facetdb.open("shop.db", payload_mode="json")

db.insert(1, {"category": "tea"}, json.dumps({"name": "Sencha", "price": 12.5}))
db.update()

r = db.query(limit=20, payloads=True)
# r.payloads[0] is b'{"name": "Sencha", "price": 12.5}'

r = db.query(limit=20, payloads=True, json=True)
# r.json is b'{"total":1,...,"results":[{"name": "Sencha", "price": 12.5}],"facets":[]}'
```

A payload is `bytes` or a `str`. A `patch` with `payload=None` keeps the
document's, and an empty one (`b""`) removes it. `"json_checked"` rejects a
payload that isn't JSON (`InvalidJson`). Payloads are read after the query, so
one can be newer than `generation`, or missing (`None`) when the document was
deleted since.

### The rest

- `with db.changes() as changes:` commits many changes at once: `insert`,
  `patch` and `delete` on it. It commits when the block ends without an
  exception.
- `id_mode="mapped"` identifies documents by a `str` key instead of an `int`:
  pass the key where the id goes. Results have `keys` instead of `docs`.
- A `DB` can be shared between threads, and calls release the GIL.
- Errors are `facetdb.Error`s with a `code`: `err.code == "UnknownSortField"`.

## Building

The package loads `libfacetdb` with ctypes, so it needs no compiler and has no
dependencies. The library comes from the facetdb release named in
`FACETDB_VERSION`:

```sh
scripts/build-lib                    # download FACETDB_VERSION's release (needs curl)
scripts/build-lib --local            # build ../facetdb, ReleaseFast (needs zig and llvm-objcopy)
scripts/build-lib --local ~/src/facetdb -Doptimize=Debug
PLATFORMS=linux-x86_64 scripts/build-lib
```

It goes in `facetdb/lib/<system>-<machine>/` (not committed), and a wheel has
all of them. The library only exports `facetdb_*` symbols, so its SQLite
doesn't clash with Python's `sqlite3`. `FACETDB_LIBRARY=/path/to/libfacetdb.so`
loads another build instead.

It's built for linux (glibc) and macOS, on x86_64 and arm64. Python 3.10 and
up.

```sh
python -m unittest discover -s tests
```
