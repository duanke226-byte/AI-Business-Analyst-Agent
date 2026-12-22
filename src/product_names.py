"""Resolve names against authorized, read-only source tables."""
from collections import defaultdict
import re
import unicodedata

from src.exceptions import ProductScopeError
from src.business_semantics import match_field
from src.query_engine import quote_identifier
from src.query_semantics import confirmed_aliases, semantic_columns

MAX_CATALOG_ROWS = 25_000
NICKNAME_SEPARATOR = re.compile(r"[,，、;；|\n]+")


def name_key(value):
    comparable = unicodedata.normalize("NFKD", value).casefold()
    return "".join(c for c in comparable if not (c.isspace() or unicodedata.combining(c)))


def product_tables(sources, schema):
    for source, info in zip(sources, schema):
        for table, columns in info["tables"].items():
            fields = semantic_columns(source, table, columns)
            keys = {concept: match_field(concept, fields).actual_column
                    for concept in ("brand", "product", "product_line", "product_nickname")}
            if keys["brand"] and keys["product"]:
                yield source, info, table, keys, fields


def relation(info, table):
    return quote_identifier(info["alias"]) + "." + quote_identifier(table)


def product_profile(source, table, revision):
    profile = source.get("business_profiles", {}).get(table, {})
    saved_revision = profile.get("product_scope_revision", source.get("product_history_revisions", {}).get(table))
    return profile if saved_revision == revision else {}


def catalog(conn, info, table, keys):
    columns = [quote_identifier(keys[k]) if keys[k] else "NULL"
               for k in ("brand", "product", "product_nickname", "product_line")]
    sql = ("SELECT " + ", ".join(columns) + ", count(*) FROM " + relation(info, table)
           + f" WHERE {columns[0]} IS NOT NULL AND {columns[1]} IS NOT NULL GROUP BY 1,2,3,4")
    return conn.execute(sql).fetchmany(MAX_CATALOG_ROWS + 1)


def _brand_terms(rows, aliases):
    actual = {name_key(brand) for brand, *_ in rows if isinstance(brand, str)}
    terms = defaultdict(set, {key: {key} for key in actual})
    for alias, value in aliases.items():
        if name_key(value) in actual:
            terms[name_key(alias)].add(name_key(value))
    return {key: next(iter(values)) for key, values in terms.items() if len(values) == 1}


def resolve_name(original, rows, aliases, *, remembered=None):
    """Return evidenced candidates, retaining raw Brand and Product for SQL."""
    reply = name_key(original)
    brand_terms = _brand_terms(rows, aliases)
    prefix = max((key for key in brand_terms if reply.startswith(key)), key=len, default="")
    brand = brand_terms.get(prefix)
    product = reply[len(prefix):].strip(":-/")
    if brand and not product:
        return None
    search = defaultdict(lambda: {"records": 0, "basis": set(), "pairs": set()})
    known = {}
    for raw_brand, raw_product, nicknames, line, count in rows:
        if not (isinstance(raw_brand, str) and isinstance(raw_product, str) and raw_product.strip()):
            continue
        key = name_key(raw_brand), name_key(raw_product)
        pair = raw_brand, raw_product
        known[pair] = key
        if brand and key[0] != brand:
            continue
        candidate = search[key]
        candidate["pairs"].add(pair)
        candidate["records"] += count
        names = [(key[1], "Product"), *((name_key(n), "产品昵称")
                 for n in NICKNAME_SEPARATOR.split(nicknames if isinstance(nicknames, str) else "") if n.strip())]
        if line and isinstance(line, str):
            names.append((name_key(line), "Product Line"))
        for term, evidence in names:
            if term and (product == term or (not brand and reply.endswith(term) and len(term) >= 2)):
                candidate["basis"].add((term, evidence))
    if not brand and not any(c["basis"] for c in search.values()):
        return None
    direct_terms = {term for c in search.values() for term, basis in c["basis"] if basis != "Product Line"}
    longest = len(product) if brand else max(map(len, direct_terms), default=0)
    matches = []
    for candidate in search.values():
        basis = sorted({e for term, e in candidate["basis"] if len(term) == longest})
        if not basis:
            continue
        matches.append({"pairs": sorted(candidate["pairs"]), "records": candidate["records"], "basis": basis})
    precise = [c for c in matches if set(c["basis"]) & {"Product", "产品昵称"}]
    matches = precise or matches
    matches.sort(key=lambda c: (not ("Product" in c["basis"]), -c["records"], c["pairs"]))
    # A product-line hit can be shown as a suggestion but never selected automatically.
    auto = (brand is not None and len(matches) == 1 and
            any(b in matches[0]["basis"] for b in ("Product", "产品昵称")))
    stored = remembered or []
    if stored and all(tuple(pair) in known for pair in stored):
        saved = {tuple(pair) for pair in stored}
        choice = [i for i, c in enumerate(matches) if set(map(tuple, c["pairs"])) <= saved]
        if {tuple(p) for i in choice for p in matches[i]["pairs"]} != saved:
            choice = [len(matches)]
            matches.append({"pairs": sorted(saved), "basis": ["已确认映射"],
                            "records": sum(row[-1] for row in rows if tuple(row[:2]) in saved)})
    else:
        choice = [0] if auto else []
    split_at = len(prefix) or (len(reply) - longest if longest else 0)
    cut = next((i for i in range(1, len(original) + 1)
                if split_at and len(name_key(original[:i])) == split_at), 0)
    return {"original": original, "brand_term": original[:cut],
            "candidates": matches[:40], "selected": choice if all(i < 40 for i in choice) else [],
            "product_term": original[cut:].strip(" :-/")}


def find_products(conn, sources, schema, names):
    from src.query_confirmation import source_revision

    aliases = confirmed_aliases(sources, schema)
    results = []
    for source, info, table, keys, fields in product_tables(sources, schema):
        rows = catalog(conn, info, table, keys)
        if len(rows) > MAX_CATALOG_ROWS:
            raise ProductScopeError("产品目录超过当前匹配预算，请先指定更小的授权数据表。")
        brand_aliases = aliases.get((info["alias"], table, keys["brand"]), {})
        remembered = product_profile(source, table, source_revision([source], [info])).get("product_mappings", {})
        groups = [resolve_name(name, rows, brand_aliases, remembered=remembered.get(name_key(name)))
                  for name in names]
        groups = [group or {"original": name, "candidates": [], "selected": []}
                  for name, group in zip(names, groups)]
        results.append((source, info, table, keys, fields, groups))
    return results
