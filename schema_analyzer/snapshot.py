from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from arango.exceptions import ArangoServerError

if TYPE_CHECKING:
    from arango.database import StandardDatabase

    from .consent import ConsentPolicy


from ._arango import (
    aql_execute,
    collection_count,
    collection_indexes,
    collection_properties,
    database_graphs,
    graph_properties,
    is_edge_type,
)
from .allowed_values import BY_TYPE_KEY, WHOLE_KEY, qualifies, valid_limit
from .allowed_values import entry as allowed_entry
from .consent import (
    AMBIGUOUS,
    FOLD_UNVERIFIED,
    RAW_DOC,
    ConsentError,
    fold_parity_blocks,
    safe_error,
    unsafe_characters,
)
from .defaults import (
    FULL_LABEL_SET_HARD_CAP,
    MAX_TYPE_VALUE_LENGTH,
    PROPERTY_SAMPLE_LIMIT,
    PROPERTY_SAMPLE_PER_UNREACHED_TYPE,
    SAMPLE_VALUE_OVERFLOW_K,
    SAMPLE_VALUE_TOP_K,
    SNAPSHOT_FORMAT_VERSION,
    TYPE_FIELD_PROBE_DOCS,
)
from .errors import SchemaAnalyzerError
from .field_types import DATE_PATTERN, DATETIME_PATTERN, KINDS, LIST_ELEMENTS_SAMPLED, merge_kinds
from .nested_fields import nested_depth, summarize_documents
from .sampling import Sampler
from .type_detection import (
    EDGE_FROM_TYPE_FIELDS,
    EDGE_TO_TYPE_FIELDS,
    _detect_candidate_type_fields,
    _pick_best_type_field,
    _type_values_for_field,
    infer_entity_type_from_collection_name,
    infer_relationship_type_from_collection_name,
    type_field_max_distinct,
)
from .utils import SYSTEM_FIELDS, graph_collections, sha256_hex, stable_dumps

logger = logging.getLogger(__name__)

#: Documents per collection (or per type value) walked whole for nested paths when
#: ``nested_field_depth`` > 0. Top-level attributes are counted over the larger
#: ``property_sample_limit`` sample (:data:`_COUNT_ATTRIBUTES`).
_NESTED_SAMPLE_LIMIT = 10


@dataclass(frozen=True)
class _Reads:
    """How every query over one collection reads its documents under a consent policy.

    ``head(var)`` replaces a query's ``FOR var IN @@c`` (issue #70). For an edge
    collection, edges into a withheld collection are filtered out first (provisional
    U3); then, when the policy withholds attributes of this collection, the offered
    part of each document is projected inside the database and bound to ``var``, so
    a withheld value never leaves it. Without a policy (:data:`_NO_READS`) the head is
    the plain ``FOR`` and every query is unchanged.
    """

    consent: ConsentPolicy | None = None
    endpoints: tuple[str, ...] | None = None
    projection: str = ""
    projection_binds: Mapping[str, Any] = field(default_factory=dict)

    def head(self, var: str, collection: str = "@@c") -> str:
        loop = RAW_DOC if self.projection else var
        head = f"FOR {loop} IN {collection} "
        if self.endpoints is not None:
            head += (
                f"FILTER PARSE_IDENTIFIER({loop}._from).collection IN @consentEndpoints "
                f"AND PARSE_IDENTIFIER({loop}._to).collection IN @consentEndpoints "
            )
        if self.projection:
            head += f"LET {var} = {self.projection} "
        return head

    @property
    def binds(self) -> dict[str, Any]:
        out = dict(self.projection_binds)
        if self.endpoints is not None:
            out["consentEndpoints"] = list(self.endpoints)
        return out

    def describe(self, exc: BaseException) -> str:
        """An error as logs and output may show it: by type only under a policy."""
        return safe_error(exc, self.consent)


_NO_READS = _Reads()


def _reads_for(
    consent: ConsentPolicy | None, name: str, is_edge: bool, offered: Iterable[str], unsafe: Iterable[str] = ()
) -> _Reads:
    if consent is None:
        return _NO_READS
    projected = consent.projection(name, unsafe=unsafe)
    expr, binds = projected if projected is not None else ("", {})
    return _Reads(consent, tuple(sorted(offered)) if is_edge else None, expr, binds)


#: AQL for a type field's *primary* value. A labelled-property-graph node may carry its
#: labels as an array (r2g's LPG layout: ``labels: ["Account", "Customer"]``); grouping by
#: the whole array makes every value a list, which no discriminator check accepts, so the
#: collection collapsed to one entity (issue #28). The first label is the node's identity —
#: r2g builds the ``_key`` namespace and the CSI ``typeValue`` on it — so an array groups by
#: its first element. Scalar fields are unchanged.
_PRIMARY = "(IS_ARRAY({x}) ? FIRST({x}) : {x})"

#: A random per-type-value read's order (PRD §3.4, "Which documents are read"): a
#: repeatable random choice rather than the oldest. The seed goes first with a
#: separator; ``FNV64(seed + key)`` returned 100 consecutive keys in testing.
_SEEDED_ORDER = 'SORT MD5(CONCAT(@seed, "/", d._key)) '


def _source(
    bind: dict[str, Any],
    *,
    limit: int,
    keys: list[str] | None = None,
    where: str = "",
    seed: str | None = None,
    lim: str = "lim",
    reads: _Reads = _NO_READS,
) -> str:
    """The ``FOR d IN @@c …`` that opens a sampled read, its bind values added to *bind*.

    Opened by ``reads.head("d")`` (issue #70), so under a consent policy ``d`` is the
    offered part of each document and the filters below see nothing withheld.

    With *keys* (a prefix of the collection's random draw) the documents they name;
    with *seed* (one type value's read under random sampling, narrowed by *where*) up
    to *limit* of them in :data:`_SEEDED_ORDER`; otherwise the first *limit* documents,
    exactly the read every query made before sampling existed.
    """
    bind[lim] = limit
    bind.update(reads.binds)
    head = reads.head("d")
    if keys is not None:
        bind["keys"] = keys
        return f"{head}FILTER d._key IN @keys {where}LIMIT @{lim} "
    if seed is not None:
        bind["seed"] = seed
        return f"{head}{where}{_SEEDED_ORDER}LIMIT @{lim} "
    return f"{head}{where}LIMIT @{lim} "


#: An AQL expression for the kind of one value ``{x}`` (:data:`.field_types.KINDS`). A
#: date or date-time string must also pass ``IS_DATESTRING``: a value the database's date
#: functions read.
_KIND_OF = (
    '({x} == null ? "null" : IS_BOOL({x}) ? "boolean" : '
    'IS_NUMBER({x}) ? ({x} == FLOOR({x}) ? "integer" : "decimal") : '
    'IS_STRING({x}) ? ((REGEX_TEST({x}, @dateRe) AND IS_DATESTRING({x})) ? "date" : '
    '(REGEX_TEST({x}, @datetimeRe) AND IS_DATESTRING({x})) ? "datetime" : "string") : '
    'IS_ARRAY({x}) ? "array" : "object")'
)

#: The attribute-counting pass (PRD §3.4, issue #92; kinds §3.2, issue #21). Over the
#: documents ``{src}`` reads (:func:`_source`: the first ``@lim``, the random sample, or
#: one type value's read on its own), grouped by type value (``{t}``; ``null`` without a
#: type field): how many documents were read (the ``null`` name, which ``ATTRIBUTES``
#: never returns) and, per attribute, how many hold it, hold it as a list, hold it as a
#: list containing an object or a list, and how many values of each kind it holds (a
#: list's first ``@elems`` elements stand for the list). One pass, so every count comes
#: from the same documents.
_COUNT_ATTRIBUTES = (
    "{src}"
    "LET t = {t} "
    "FOR k IN PUSH(ATTRIBUTES(d), null) "
    "LET v = k == null ? null : d[k] "
    "LET deep = IS_ARRAY(v) AND LENGTH("
    "FOR x IN (IS_ARRAY(v) ? v : []) FILTER IS_OBJECT(x) OR IS_ARRAY(x) LIMIT 1 RETURN 1) > 0 "
    "LET vs = k == null ? [] : (IS_ARRAY(v) ? SLICE(v, 0, @elems) : [v]) "
    "LET kc = MERGE(FOR x IN vs COLLECT kind = " + _KIND_OF.format(x="x") + " WITH COUNT INTO c "
    "RETURN {{[kind]: c}}) "
    "COLLECT tv = t, name = k "
    "AGGREGATE n = LENGTH(1), lists = SUM(IS_ARRAY(v) ? 1 : 0), nested = SUM(deep ? 1 : 0), "
    + ", ".join(f'k_{kind} = SUM(kc["{kind}"])' for kind in KINDS)
    + " RETURN {{tv, name, n, lists, nested, kinds: {{"
    + ", ".join(f'"{kind}": k_{kind}' for kind in KINDS)
    + "}}}}"
)


#: The allowed-values pass (PRD §3.2, issue #93), run only when the caller sets
#: ``allowed_value_limit``. Over the same documents as :data:`_COUNT_ATTRIBUTES`, per
#: type value and top-level attribute (not ``@skip``): each distinct text value and how
#: often it was read (a list's first ``@elems`` elements stand for the list). An
#: attribute with more than ``@maxValues`` distinct values returns nothing.
_ALLOWED_VALUES = (
    "{src}"
    "LET t = {t} "
    "FOR k IN ATTRIBUTES(d) "
    "FILTER k NOT IN @skip "
    "LET v = d[k] "
    "FOR x IN (IS_ARRAY(v) ? SLICE(v, 0, @elems) : [v]) "
    "FILTER IS_STRING(x) "
    "COLLECT tv = t, name = k, val = x WITH COUNT INTO n "
    "COLLECT tv2 = tv, name2 = name INTO g = {{v: val, n}} "
    "FILTER LENGTH(g) <= @maxValues "
    "RETURN {{tv: tv2, name: name2, values: g}}"
)


def _count_allowed_values(
    db: StandardDatabase,
    collection_name: str,
    exclude: set[str],
    *,
    type_field: str | None,
    limit: int,
    max_values: int,
    value: Any = None,
    keys: list[str] | None = None,
    seed: str | None = None,
    reads: _Reads = _NO_READS,
) -> dict[str | None, dict[str, dict[str, int]]]:
    """Run :data:`_ALLOWED_VALUES`: ``{type value: {attribute: {value: count}}}``.

    Keys as :func:`_count_attributes`'s buckets, so each list comes from the documents
    its bucket counted.
    """
    bind: dict[str, Any] = {
        "@c": collection_name,
        "elems": LIST_ELEMENTS_SAMPLED,
        "skip": sorted(exclude),
        "maxValues": max_values,
    }
    t = _PRIMARY.format(x="d[@field]") if type_field else "null"
    where = ""
    if type_field:
        bind["field"] = type_field
        if value is not None:
            bind["val"] = value
            where = "FILTER " + _PRIMARY.format(x="d[@field]") + " == @val "
    out: dict[str | None, dict[str, dict[str, int]]] = {}
    src = _source(bind, limit=limit, keys=keys, where=where, seed=seed if value is not None else None, reads=reads)
    for row in aql_execute(db, _ALLOWED_VALUES.format(t=t, src=src), bind_vars=bind):
        if not isinstance(row, dict) or not isinstance(row.get("name"), str) or not isinstance(row.get("values"), list):
            continue
        tv = row.get("tv")
        counts = {
            g["v"]: g["n"]
            for g in row["values"]
            if isinstance(g, dict) and isinstance(g.get("v"), str) and isinstance(g.get("n"), int)
        }
        out.setdefault(None if tv is None else str(tv), {})[row["name"]] = counts
    return out


def _value_counts(entry: dict[str, Any], field: str | None) -> dict[str, int]:
    """``{type value: documents}`` over the whole collection, from the type detection."""
    items = (entry.get("sample_field_value_counts") or {}).get(field) if field else None
    return {
        str(i["value"]): i["count"]
        for i in items or []
        if isinstance(i, dict) and "value" in i and isinstance(i.get("count"), int)
    }


def _allowed_lists(
    values: dict[str, dict[str, int]], bucket: _Bucket, max_values: int, *, documents: Any
) -> dict[str, Any]:
    """The qualifying lists of one bucket; complete when it read all *documents*."""
    complete = isinstance(documents, int) and bucket.sampled == documents
    return {
        name: allowed_entry(counts, complete=complete)
        for name, counts in sorted(values.items())
        if qualifies(counts, bucket.kinds.get(name), max_values)
    }


class _Bucket:
    """Attribute counts for one type value (or a whole collection without one)."""

    __slots__ = ("counts", "kinds", "sampled")

    def __init__(self) -> None:
        self.sampled = 0
        self.counts: dict[str, int] = {}
        self.kinds: dict[str, dict[str, int]] = {}

    def add(self, name: str, n: int, kinds: Any) -> None:
        self.counts[name] = self.counts.get(name, 0) + n
        self.kinds[name] = merge_kinds([self.kinds.get(name), kinds])

    def observed(self) -> dict[str, Any]:
        return {
            "fields": sorted(self.counts),
            "field_counts": dict(sorted(self.counts.items())),
            "field_kinds": dict(sorted(self.kinds.items())),
        }


def _count_attributes(
    db: StandardDatabase,
    collection_name: str,
    exclude: set[str],
    *,
    type_field: str | None,
    limit: int,
    value: Any = None,
    keys: list[str] | None = None,
    seed: str | None = None,
    reads: _Reads = _NO_READS,
) -> tuple[dict[str | None, _Bucket], set[str], set[str]]:
    """Run :data:`_COUNT_ATTRIBUTES`: ``(buckets by type value, list names, deep-list names)``.

    A bucket's key is the type value as text, ``None`` for documents without one. With
    *value*, only that type value's documents are read (one :func:`_attribute_profile`
    did not reach).
    """
    t = _PRIMARY.format(x="d[@field]") if type_field else "null"
    bind: dict[str, Any] = {
        "@c": collection_name,
        "elems": LIST_ELEMENTS_SAMPLED,
        "dateRe": DATE_PATTERN,
        "datetimeRe": DATETIME_PATTERN,
    }
    where = ""
    if type_field:
        bind["field"] = type_field
        if value is not None:
            bind["val"] = value
            where = "FILTER " + _PRIMARY.format(x="d[@field]") + " == @val "
    buckets: dict[str | None, _Bucket] = {}
    lists: set[str] = set()
    nested: set[str] = set()
    src = _source(bind, limit=limit, keys=keys, where=where, seed=seed if value is not None else None, reads=reads)
    for row in aql_execute(db, _COUNT_ATTRIBUTES.format(t=t, src=src), bind_vars=bind):
        if not isinstance(row, dict) or not isinstance(row.get("n"), int):
            continue
        tv = row.get("tv")
        bucket = buckets.setdefault(None if tv is None else str(tv), _Bucket())
        name = row.get("name")
        if name is None:
            bucket.sampled += row["n"]
            continue
        if not isinstance(name, str) or not name or name in exclude:
            continue
        bucket.add(name, row["n"], row.get("kinds"))
        if row.get("lists"):
            lists.add(name)
        if row.get("nested"):
            nested.add(name)
    return buckets, lists, nested


def _needs_own_read(bucket: _Bucket | None, total: Any, *, random: bool) -> bool:
    """Whether one type value is read on its own instead of from the main pass.

    Always when the pass did not reach it. Under random sampling also when the sample
    holds fewer than ``PROPERTY_SAMPLE_PER_UNREACHED_TYPE`` of its documents and the
    collection holds more than the sample did (*total*, from type detection; unknown
    counts as more): a sample holds each value in proportion to its size, so a rare
    value would otherwise rest on a handful of documents.
    """
    if bucket is None or not bucket.sampled:
        return True
    if not random or bucket.sampled >= PROPERTY_SAMPLE_PER_UNREACHED_TYPE:
        return False
    return not isinstance(total, int) or total > bucket.sampled


def _attribute_profile(
    db: StandardDatabase,
    collection_name: str,
    exclude: set[str],
    *,
    type_field: str | None,
    type_values: list[str] | None,
    limit: int,
    allowed_value_limit: int | None = None,
    documents: Any = None,
    type_counts: dict[str, Any] | None = None,
    sampler: Sampler | None = None,
    reads: _Reads = _NO_READS,
) -> dict[str, Any]:
    """``observed_fields`` from the counting pass: names, counts, and lists of scalars.

    With *allowed_value_limit*, also each text attribute's observed allowed values
    (:data:`_ALLOWED_VALUES`); a list is complete when its bucket read every one of the
    collection's *documents* (or of a type value's *type_counts*).

    The pass reads the first *limit* documents, or, when *sampler* draws this
    collection at random (PRD §3.4, "Which documents are read"), the first *limit* of
    its draw. With a type field, every type value gets a bucket: one the pass did not
    reach (it sits past the first *limit* documents) is read on its own. Under random
    sampling, so is one the sample holds fewer than ``PROPERTY_SAMPLE_PER_UNREACHED_TYPE``
    of when the collection holds more, in a seeded random order; that read replaces the
    sample's documents of the value, so each value's counts come from one read. Lists
    are judged collection-wide, as nested conflicts are: one attribute is one property
    mapping per entity, and reading a scalar as a one-element list is harmless.
    """
    keys = sampler.keys(db, collection_name, limit) if sampler is not None else None
    seed = sampler.seed if sampler is not None and keys is not None else None
    by_field = type_field if type_values else None
    buckets, lists, nested = _count_attributes(
        db, collection_name, exclude, type_field=by_field, limit=limit, keys=keys, reads=reads
    )
    allowed: dict[str | None, dict[str, dict[str, int]]] = {}
    if allowed_value_limit:
        try:
            allowed = _count_allowed_values(
                db,
                collection_name,
                exclude,
                type_field=by_field,
                limit=limit,
                max_values=allowed_value_limit,
                keys=keys,
                reads=reads,
            )
        except Exception as exc:  # the counts stand without the lists
            logger.warning("could not read the allowed values of %s: %s", collection_name, reads.describe(exc))
    out: dict[str, Any]
    if type_field and type_values:
        by_type: dict[str, list[str]] = {}
        counts_by_type: dict[str, dict[str, int]] = {}
        kinds_by_type: dict[str, dict[str, dict[str, int]]] = {}
        sampled_by_type: dict[str, int] = {}
        allowed_by_type: dict[str, Any] = {}
        for tv in type_values:
            bucket = buckets.get(str(tv))
            if _needs_own_read(bucket, (type_counts or {}).get(str(tv)), random=seed is not None):
                try:
                    alone, more_lists, more_nested = _count_attributes(
                        db,
                        collection_name,
                        exclude,
                        type_field=type_field,
                        limit=PROPERTY_SAMPLE_PER_UNREACHED_TYPE,
                        value=tv,
                        seed=seed,
                        reads=reads,
                    )
                except Exception:
                    if bucket is None or not bucket.sampled:
                        continue
                    alone = {}  # the sample's documents of the value stand
                if alone:
                    bucket = alone.get(str(tv)) or _Bucket()
                    lists |= more_lists
                    nested |= more_nested
                if alone and allowed_value_limit:
                    allowed.pop(str(tv), None)  # its lists come from the same read
                    with contextlib.suppress(Exception):  # no list is the safe outcome
                        allowed.update(
                            _count_allowed_values(
                                db,
                                collection_name,
                                exclude,
                                type_field=type_field,
                                limit=PROPERTY_SAMPLE_PER_UNREACHED_TYPE,
                                max_values=allowed_value_limit,
                                value=tv,
                                seed=seed,
                                reads=reads,
                            )
                        )
            bucket = bucket or _Bucket()
            observed = bucket.observed()
            by_type[str(tv)] = observed["fields"]
            counts_by_type[str(tv)] = observed["field_counts"]
            kinds_by_type[str(tv)] = observed["field_kinds"]
            sampled_by_type[str(tv)] = bucket.sampled
            if allowed_value_limit:
                found = _allowed_lists(
                    allowed.get(str(tv)) or {},
                    bucket,
                    allowed_value_limit,
                    documents=(type_counts or {}).get(str(tv)),
                )
                if found:
                    allowed_by_type[str(tv)] = found
        out = {
            "by_type": by_type,
            "field_counts_by_type": counts_by_type,
            "field_kinds_by_type": kinds_by_type,
            "sampled_by_type": sampled_by_type,
        }
        if allowed_value_limit:
            out[BY_TYPE_KEY] = allowed_by_type
    else:
        whole = _Bucket()
        for bucket in buckets.values():
            whole.sampled += bucket.sampled
            for k, n in bucket.counts.items():
                whole.add(k, n, bucket.kinds.get(k))
        out = {**whole.observed(), "sampled": whole.sampled}
        if allowed_value_limit:
            values = allowed.get(None) or {}
            out[WHOLE_KEY] = _allowed_lists(values, whole, allowed_value_limit, documents=documents)
    list_fields = sorted(lists - nested)
    if list_fields:
        out["list_fields"] = list_fields
    return out


def _detect_label_cooccurrence(
    db: StandardDatabase, collection_name: str, field: str, *, reads: _Reads = _NO_READS
) -> dict[str, dict[str, int]]:
    """For an array-valued type field, count the secondary labels riding on each primary.

    Returns ``{primary: {label: count}}``; empty when the field is not array-valued. A label
    on *every* node of a primary is an alias of it; one on only some is a subtype candidate.
    """
    try:
        cursor = aql_execute(
            db,
            reads.head("d") + "FILTER IS_ARRAY(d[@field]) AND LENGTH(d[@field]) > 1 "
            "LET p = FIRST(d[@field]) "
            "FOR l IN UNIQUE(SLICE(d[@field], 1)) "
            "FILTER IS_STRING(l) AND l != p "
            "COLLECT primary = p, label = l WITH COUNT INTO cnt "
            'RETURN {"primary": primary, "label": label, "count": cnt}',
            bind_vars={"@c": collection_name, "field": field, **reads.binds},
        )
        out: dict[str, dict[str, int]] = {}
        for row in cursor:
            if isinstance(row, dict) and isinstance(row.get("primary"), str) and isinstance(row.get("label"), str):
                out.setdefault(row["primary"], {})[row["label"]] = int(row.get("count") or 0)
        return out
    except Exception as exc:
        logger.debug("label co-occurrence failed for %s.%s: %s", collection_name, field, reads.describe(exc))
        return {}


def _holds_lists(db: StandardDatabase, collection_name: str, field: str, reads: _Reads = _NO_READS) -> bool:
    """Whether any document holds an array in ``field``, over the whole collection.

    Not read from the sample: a mapping that misses it matches none of those
    documents (PRD §3.3), so a collection whose newer documents alone hold arrays
    must be found too.
    """
    try:
        cursor = aql_execute(
            db,
            reads.head("d") + "FILTER IS_ARRAY(d[@field]) LIMIT 1 RETURN true",
            bind_vars={"@c": collection_name, "field": field, **reads.binds},
        )
        return list(cursor) == [True]
    except Exception as exc:
        logger.warning("could not check %s.%s for label lists: %s", collection_name, field, reads.describe(exc))
        return False


def _detect_type_fields_via_collect(
    db: StandardDatabase,
    collection_name: str,
    *,
    top_k: int = SAMPLE_VALUE_TOP_K,
    floor: int = 0,
    hard_cap: int = FULL_LABEL_SET_HARD_CAP,
    sampler: Sampler | None = None,
    reads: _Reads = _NO_READS,
) -> tuple[list[str], dict[str, list[dict[str, Any]]], dict[str, int], dict[str, list[dict[str, Any]]], dict[str, int]]:
    """
    Detect type discriminator fields using AQL COLLECT for accurate counting.
    Unlike LIMIT-based sampling, this scans all documents and finds every distinct value.
    The candidate fields themselves come from the first ``TYPE_FIELD_PROBE_DOCS``
    documents, or of the random draw (:func:`_probe_type_field_sample`); the value
    counts below still read every document.

    Returns ``(candidates, value_counts, distinct_counts, overflow, present_counts)``:
    ``value_counts`` keeps the top ``top_k`` values per field (unchanged
    contract), ``distinct_counts`` records each field's TRUE non-null distinct
    total, and ``overflow`` keeps up to ``SAMPLE_VALUE_OVERFLOW_K`` values
    ranked past the top-K — so a dropped discriminator value (e.g. a class
    ranked 24th under a top-20 cap) is reportable instead of silently absent.

    ``floor`` > 0 switches to LPG full-label-set mode: ``value_counts`` then
    keeps EVERY value whose count is >= ``floor`` and whose text looks like a
    label (dropping sub-floor and free-text junk), unbounded by ``top_k`` and
    ceilinged by ``hard_cap``; ``overflow`` samples the genuine sub-floor drops.
    ``floor`` == 0 preserves the exact top-K behaviour.

    ``reads`` (:class:`_Reads`) applies a consent policy: edges into withheld
    collections and withheld attributes never reach the counts.

    ``present_counts`` is each field's count of documents with a non-null value
    (the primary label of a label array), so the baseline can report the documents
    a chosen type field leaves out of every entity (PRD §3.4).
    """
    try:
        sample = _probe_type_field_sample(db, collection_name, sampler, reads)
    except ArangoServerError as exc:
        logger.warning("could not sample %s for discriminator detection: %s", collection_name, reads.describe(exc))
        return [], {}, {}, {}, {}
    except Exception as exc:
        logger.warning(
            "unexpected error sampling %s for discriminator detection: %s", collection_name, reads.describe(exc)
        )
        return [], {}, {}, {}, {}

    candidates = _detect_candidate_type_fields(sample)
    if not candidates:
        return [], {}, {}, {}, {}

    value_counts: dict[str, list[dict[str, Any]]] = {}
    distinct_counts: dict[str, int] = {}
    overflow: dict[str, list[dict[str, Any]]] = {}
    present_counts: dict[str, int] = {}
    failures = 0
    for key in candidates:
        try:
            if floor and floor > 0:
                # Full-label-set mode: keep EVERY value clearing the floor that
                # looks like a label; report a sample of the sub-floor drops.
                cursor = aql_execute(
                    db,
                    "LET groups = ("
                    + reads.head("d", "@@c")
                    + "COLLECT val = "
                    + _PRIMARY.format(x="d[@field]")
                    + " WITH COUNT INTO cnt "
                    "FILTER val != null "
                    "SORT cnt DESC "
                    "RETURN {value: val, count: cnt}"
                    ") "
                    "LET kept = ("
                    "FOR g IN groups "
                    "FILTER g.count >= @floor "
                    "FILTER IS_STRING(g.value) AND LENGTH(g.value) <= @maxLen "
                    "AND REGEX_TEST(g.value, @labelRe) AND REGEX_TEST(g.value, @letterRe) "
                    "LIMIT @hardCap RETURN g"
                    ") "
                    # ``distinct`` is an AQL reserved word — quote reserved-word
                    # object keys or ArangoDB rejects the query (ERR 1501).
                    'RETURN {"distinct": LENGTH(groups), "present": SUM(groups[*].count), "top": kept, '
                    '"overflow": SLICE('
                    "(FOR g IN groups FILTER g.count < @floor RETURN g), 0, @overflowLen)}",
                    bind_vars={
                        "@c": collection_name,
                        **reads.binds,
                        "field": key,
                        "floor": floor,
                        "maxLen": MAX_TYPE_VALUE_LENGTH,
                        "labelRe": "^[A-Za-z0-9_-]+$",
                        "letterRe": "[A-Za-z]",
                        "hardCap": hard_cap,
                        "overflowLen": SAMPLE_VALUE_OVERFLOW_K,
                    },
                )
            else:
                cursor = aql_execute(
                    db,
                    "LET groups = ("
                    + reads.head("d", "@@c")
                    + "COLLECT val = "
                    + _PRIMARY.format(x="d[@field]")
                    + " WITH COUNT INTO cnt "
                    "FILTER val != null "
                    "SORT cnt DESC "
                    "RETURN {value: val, count: cnt}"
                    ") "
                    # ``distinct`` is an AQL reserved word — quote reserved-word
                    # object keys or ArangoDB rejects the query (ERR 1501).
                    'RETURN {"distinct": LENGTH(groups), "present": SUM(groups[*].count), '
                    '"top": SLICE(groups, 0, @top), '
                    '"overflow": SLICE(groups, @top, @overflowLen)}',
                    bind_vars={
                        "@c": collection_name,
                        **reads.binds,
                        "field": key,
                        "top": top_k,
                        "overflowLen": SAMPLE_VALUE_OVERFLOW_K,
                    },
                )
            rows = list(cursor)
            row = rows[0] if rows and isinstance(rows[0], dict) else {}
            items = row.get("top")
            if isinstance(items, list) and items:
                value_counts[key] = items
                if isinstance(row.get("distinct"), int):
                    distinct_counts[key] = row["distinct"]
                if isinstance(row.get("present"), int):
                    present_counts[key] = row["present"]
                extra = row.get("overflow")
                if isinstance(extra, list) and extra:
                    overflow[key] = extra
        except ArangoServerError as exc:
            # A swallowed query error previously made an AQL reserved-word bug
            # (ERR 1501) indistinguishable from "this field has no values",
            # disabling LPG discriminator detection for a whole release. Catch the
            # server error we actually expect and log it at WARNING so degradation
            # is visible instead of silent.
            failures += 1
            logger.warning(
                "discriminator value query failed for %s.%s — detection degraded, "
                "treating field as having no values: %s",
                collection_name,
                key,
                reads.describe(exc),
            )
            continue
        except Exception as exc:
            # Resilience fallback (non-server / fake-DB / unexpected errors): never
            # let one field abort the whole snapshot — but log it, so it is not
            # silent either. This is the tier that keeps graceful degradation.
            failures += 1
            logger.warning(
                "unexpected error sampling discriminator %s.%s — treating field as having no values: %s",
                collection_name,
                key,
                reads.describe(exc),
            )
            continue

    if failures:
        logger.warning(
            "%d of %d candidate discriminator field(s) failed to sample in %s; type detection may be incomplete",
            failures,
            len(candidates),
            collection_name,
        )
    return candidates, value_counts, distinct_counts, overflow, present_counts


#: Each probed document's attribute names, each with its value when that is a short
#: string (all :func:`_detect_candidate_type_fields` reads of a value), else ``null``.
_PROBE_ATTRIBUTES = (
    "{head}{keys}LIMIT @n RETURN "
    "(FOR k IN ATTRIBUTES(d) RETURN [k, IS_STRING(d[k]) AND LENGTH(d[k]) <= @maxLen ? d[k] : null])"
)
#: :data:`_PROBE_ATTRIBUTES` over a prefix of the collection's random draw.
_PROBE_SAMPLED = "FILTER d._key IN @keys "


def _probe_type_field_sample(
    db: StandardDatabase, collection_name: str, sampler: Sampler | None = None, reads: _Reads = _NO_READS
) -> dict[str, Any]:
    """One document's worth of attributes, merged from the first ``TYPE_FIELD_PROBE_DOCS``
    (of the collection, or of its random draw when *sampler* has one).

    Each attribute keeps its value from the first document that holds it, in the order
    first seen, so a type field missing from the first document is still a candidate
    (issue #92: one untyped document stored first made a whole Person/Company
    collection one entity). A value is the same test input it was when the sample was
    one document; only the documents read changed.
    """
    merged: dict[str, Any] = {}
    bind: dict[str, Any] = {
        "@c": collection_name,
        "n": TYPE_FIELD_PROBE_DOCS,
        "maxLen": MAX_TYPE_VALUE_LENGTH,
        **reads.binds,
    }
    keys = sampler.keys(db, collection_name, TYPE_FIELD_PROBE_DOCS) if sampler is not None else None
    if keys is not None:
        bind["keys"] = keys
    rows = aql_execute(
        db,
        _PROBE_ATTRIBUTES.format(head=reads.head("d"), keys="" if keys is None else _PROBE_SAMPLED),
        bind_vars=bind,
    )
    for row in rows:
        if not isinstance(row, list):
            continue
        for pair in row:
            if isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str) and pair[0] not in merged:
                merged[pair[0]] = pair[1]
    return merged


def _detect_observed_fields(
    db: StandardDatabase,
    collection_name: str,
    *,
    type_field: str | None = None,
    type_values: list[str] | None = None,
    nested_field_depth: int = 0,
    property_sample_limit: int = PROPERTY_SAMPLE_LIMIT,
    allowed_value_limit: int | None = None,
    documents: Any = None,
    type_counts: dict[str, Any] | None = None,
    sampler: Sampler | None = None,
    reads: _Reads = _NO_READS,
) -> dict[str, Any]:
    """
    Detect property fields for a collection, per type value when it has a type field.

    With *allowed_value_limit* (issue #93), ``allowed_values`` (or
    ``allowed_values_by_type``) holds each text attribute's observed allowed values.

    Attributes are counted over up to *property_sample_limit* documents
    (:func:`_attribute_profile`, PRD §3.4): ``fields`` / ``field_counts`` / ``sampled``,
    or ``by_type`` / ``field_counts_by_type`` / ``sampled_by_type``. ``list_fields``
    names the top-level attributes held as a list of scalars (:mod:`.list_values`),
    written only when there is one.

    With ``nested_field_depth`` > 0 (issue #33) the first documents of the collection
    (or of each type value; under random sampling, of its draw or in seeded order)
    are also read whole and walked into nested objects, adding
    ``nested_paths`` (or ``nested_paths_by_type``), ``nested_conflicts`` (dotted names
    held in two shapes, collection-wide) and ``nested_arrays_skipped``.
    """
    exclude = set(SYSTEM_FIELDS)
    if type_field:
        exclude.add(type_field)
        exclude.add("labels")
    try:
        out = _attribute_profile(
            db,
            collection_name,
            exclude,
            type_field=type_field,
            type_values=type_values,
            limit=property_sample_limit,
            allowed_value_limit=allowed_value_limit,
            documents=documents,
            type_counts=type_counts,
            sampler=sampler,
            reads=reads,
        )
    except Exception as exc:
        logger.warning("could not count the attributes of %s: %s", collection_name, reads.describe(exc))
        return {}
    if nested_field_depth > 0:
        _add_nested_fields(
            db,
            collection_name,
            exclude,
            out,
            type_field=type_field,
            type_values=type_values,
            depth=nested_field_depth,
            sampler=sampler,
            reads=reads,
        )
    return out


def _add_nested_fields(
    db: StandardDatabase,
    collection_name: str,
    exclude: set[str],
    out: dict[str, Any],
    *,
    type_field: str | None,
    type_values: list[str] | None,
    depth: int,
    sampler: Sampler | None = None,
    reads: _Reads = _NO_READS,
) -> None:
    """Add nested paths, conflicts and skipped lists to *out* from a whole-document sample.

    A top-level name the walk finds that the counting pass did not (a document past
    its limit) is added to the field list, without a count. Under random sampling the
    sample is the first ``_NESTED_SAMPLE_LIMIT`` keys of the collection's draw, or each
    type value's first documents in seeded order.
    """
    keys = sampler.keys(db, collection_name, _NESTED_SAMPLE_LIMIT) if sampler is not None else None
    seed = sampler.seed if sampler is not None and keys is not None else None
    all_docs: list[Any] = []
    if type_field and type_values:
        paths_by_type: dict[str, list[list[str]]] = {}
        by_type = out.setdefault("by_type", {})
        for tv in type_values:
            bind: dict[str, Any] = {"@c": collection_name, "field": type_field, "val": tv}
            where = "FILTER " + _PRIMARY.format(x="d[@field]") + " == @val "
            src = _source(bind, limit=_NESTED_SAMPLE_LIMIT, where=where, seed=seed, reads=reads)
            try:
                docs = list(aql_execute(db, src + "RETURN d", bind_vars=bind))
            except Exception:
                continue
            bucket = summarize_documents(docs, depth, exclude=exclude)
            by_type[str(tv)] = sorted(set(by_type.get(str(tv)) or []) | set(bucket["fields"]))
            if bucket["paths"]:
                paths_by_type[str(tv)] = bucket["paths"]
            all_docs.extend(docs)
        if paths_by_type:
            out["nested_paths_by_type"] = paths_by_type
    else:
        whole_bind: dict[str, Any] = {"@c": collection_name}
        whole_src = _source(whole_bind, limit=_NESTED_SAMPLE_LIMIT, keys=keys, reads=reads)
        try:
            all_docs = list(aql_execute(db, whole_src + "RETURN d", bind_vars=whole_bind))
        except Exception:
            return
    # Conflicts and skipped lists are judged over the whole collection's sample: one
    # collection holding both shapes under a name is what a person has to settle.
    whole = summarize_documents(all_docs, depth, exclude=exclude)
    if not (type_field and type_values):
        out["fields"] = sorted(set(out.get("fields") or []) | set(whole["fields"]))
        if whole["paths"]:
            out["nested_paths"] = whole["paths"]
    if whole["conflicts"]:
        out["nested_conflicts"] = whole["conflicts"]
    if whole["arrays_skipped"]:
        out["nested_arrays_skipped"] = whole["arrays_skipped"]


def _detect_edge_endpoint_type_fields(
    db: StandardDatabase,
    edge_collection_name: str,
    *,
    sample: int = 50,
    reads: _Reads = _NO_READS,
) -> tuple[str, str] | None:
    """Return ``(from_field, to_field)`` when sampled edges carry endpoint types directly.

    Both fields must be present on the sample (preference order in
    ``EDGE_FROM_TYPE_FIELDS`` / ``EDGE_TO_TYPE_FIELDS``); otherwise ``None`` and the
    caller falls back to ``DOCUMENT()`` or collection-name resolution.
    """
    try:
        cursor = aql_execute(
            db,
            reads.head("e", "@@c") + "LIMIT @n RETURN ATTRIBUTES(e, true)",
            bind_vars={"@c": edge_collection_name, "n": int(sample), **reads.binds},
        )
        present: set[str] = set()
        for attrs in cursor:
            if isinstance(attrs, list):
                present.update(str(a) for a in attrs)
    except Exception as exc:
        logger.debug("could not sample %s for endpoint type fields: %s", edge_collection_name, reads.describe(exc))
        return None
    from_field = next((f for f in EDGE_FROM_TYPE_FIELDS if f in present), None)
    to_field = next((f for f in EDGE_TO_TYPE_FIELDS if f in present), None)
    if from_field and to_field:
        return from_field, to_field
    return None


def _fold_by_relation(rows: Iterable[Any], from_key: str, to_key: str, kind: str) -> dict[str, dict[str, list[str]]]:
    """Fold ``{relType, <from_key>, <to_key>}`` rows into ``{rel: {from_<kind>, to_<kind>}}``.

    Rows without a relation type are skipped, as are empty endpoint values; both lists
    and the relations are sorted.
    """
    folded: dict[str, tuple[set[str], set[str]]] = {}
    for item in rows:
        if not isinstance(item, dict) or not item.get("relType"):
            continue
        froms, tos = folded.setdefault(str(item["relType"]), (set(), set()))
        if item.get(from_key):
            froms.add(str(item[from_key]))
        if item.get(to_key):
            tos.add(str(item[to_key]))
    return {rt: {f"from_{kind}": sorted(f), f"to_{kind}": sorted(t)} for rt, (f, t) in sorted(folded.items())}


def _detect_edge_endpoint_collections(
    db: StandardDatabase,
    edge_collection_name: str,
    *,
    reads: _Reads = _NO_READS,
) -> dict[str, list[str]] | None:
    """The collections an edge collection's ``_from`` / ``_to`` point into, or
    ``None`` when the query fails. ``reads`` (:class:`_Reads`) applies a consent policy."""
    try:
        cursor = aql_execute(
            db,
            reads.head("e", "@@c") + "COLLECT fromCol = PARSE_IDENTIFIER(e._from).collection, "
            "toCol = PARSE_IDENTIFIER(e._to).collection "
            "RETURN {fromCollection: fromCol, toCollection: toCol}",
            bind_vars={"@c": edge_collection_name, **reads.binds},
        )
        all_from_cols: set[str] = set()
        all_to_cols: set[str] = set()
        for item in cursor:
            if isinstance(item, dict):
                fc = item.get("fromCollection")
                tc = item.get("toCollection")
                if fc:
                    all_from_cols.add(fc)
                if tc:
                    all_to_cols.add(tc)
    except Exception:
        return None
    return {"from_collections": sorted(all_from_cols), "to_collections": sorted(all_to_cols)}


def _detect_edge_endpoints(
    db: StandardDatabase,
    edge_collection_name: str,
    *,
    rel_type_field: str | None = None,
    doc_type_info: dict[str, tuple[str, set[str]]],
    collections: dict[str, list[str]] | None = None,
    reads: _Reads = _NO_READS,
) -> dict[str, Any]:
    """
    Detect _from/_to endpoint collections and resolve entity types.

    ``collections`` is :func:`_detect_edge_endpoint_collections`' result when the
    caller already has it; otherwise it is queried here. ``{}`` when that query fails.

    Three resolution strategies depending on what's available:
    1. LPG endpoints (doc collections have type discriminators): DOCUMENT()
       lookups resolve per-relation entity types.
    2. Hybrid/PG endpoints with generic edge collection: COLLECT by relation
       type + from/to collection, then map collection → entity type.
    3. No relation type field: just report from/to collections.

    ``reads`` (:class:`_Reads`) restricts every query to edges between offered
    collections and to offered attributes.
    """
    if collections is None:
        collections = _detect_edge_endpoint_collections(db, edge_collection_name, reads=reads)
        if collections is None:
            return {}
    all_from_cols = set(collections["from_collections"])
    all_to_cols = set(collections["to_collections"])
    result: dict[str, Any] = {
        "from_collections": sorted(all_from_cols),
        "to_collections": sorted(all_to_cols),
    }

    if not rel_type_field:
        return result

    # Strategy 0 (converged from arango-ontoextract, 2026-09-14): edges that carry
    # their endpoint types directly (``_fromType`` / ``_toType`` …) resolve per-relation
    # entity types with one COLLECT and no ``DOCUMENT()`` lookups — and they work even
    # when the vertex collections have no detectable discriminator of their own.
    endpoint_fields = _detect_edge_endpoint_type_fields(db, edge_collection_name, reads=reads)
    if endpoint_fields is not None:
        from_field, to_field = endpoint_fields
        try:
            cursor = aql_execute(
                db,
                reads.head("e", "@@ec") + "COLLECT relType = " + _PRIMARY.format(x="e[@relField]") + ", "
                "fromType = " + _PRIMARY.format(x="e[@fromField]") + ", "
                "toType = " + _PRIMARY.format(x="e[@toField]") + " "
                "RETURN {relType: relType, fromType: fromType, toType: toType}",
                bind_vars={
                    "@ec": edge_collection_name,
                    "relField": rel_type_field,
                    "fromField": from_field,
                    "toField": to_field,
                    **reads.binds,
                },
            )
            direct = _fold_by_relation(cursor, "fromType", "toType", "entity_types")
            if direct:
                result["entity_types_by_relation"] = direct
                result["endpoint_type_fields"] = {"from": from_field, "to": to_field}
                return result
        except Exception as exc:
            logger.debug("Endpoint-type-field resolution failed for %s: %s", edge_collection_name, reads.describe(exc))

    any_lpg_endpoint = any(c in doc_type_info for c in all_from_cols | all_to_cols)
    if any_lpg_endpoint and reads.consent is not None:
        # DOCUMENT() reads endpoint vertices unprojected: only when the type field it
        # reads is offered in every endpoint collection and holds nothing withheld, since
        # a vertex's stored value comes back whole (a sample's strings do not rule out an
        # object elsewhere). Otherwise the collection-name resolution below answers.
        fields = {doc_type_info[c][0] for c in all_from_cols | all_to_cols if c in doc_type_info}
        any_lpg_endpoint = not any(
            reads.consent.serves_withheld(c, f) for c in all_from_cols | all_to_cols for f in fields
        )

    if any_lpg_endpoint:
        # Strategy 1: LPG — resolve entity types via DOCUMENT() lookups
        node_type_field = None
        for col_name in sorted(all_from_cols | all_to_cols):
            if col_name in doc_type_info:
                node_type_field = doc_type_info[col_name][0]
                break

        if node_type_field:
            try:
                cursor = aql_execute(
                    db,
                    reads.head("e", "@@ec") + "LET fromDoc = DOCUMENT(e._from) "
                    "LET toDoc = DOCUMENT(e._to) "
                    "COLLECT relType = " + _PRIMARY.format(x="e[@relField]") + ", "
                    "fromType = " + _PRIMARY.format(x="fromDoc[@nodeTypeField]") + ", "
                    "toType = " + _PRIMARY.format(x="toDoc[@nodeTypeField]") + " "
                    "RETURN {relType: relType, fromType: fromType, toType: toType}",
                    bind_vars={
                        "@ec": edge_collection_name,
                        "relField": rel_type_field,
                        "nodeTypeField": node_type_field,
                        **reads.binds,
                    },
                )
                result["entity_types_by_relation"] = _fold_by_relation(cursor, "fromType", "toType", "entity_types")
                return result
            except Exception as exc:
                logger.debug("LPG endpoint resolution failed for %s: %s", edge_collection_name, reads.describe(exc))

    # Strategy 2: Hybrid/PG — resolve per-relation endpoints by collection
    # name (no DOCUMENT() needed, just PARSE_IDENTIFIER).
    try:
        cursor = aql_execute(
            db,
            reads.head("e", "@@ec") + "COLLECT relType = " + _PRIMARY.format(x="e[@relField]") + ", "
            "fromCol = PARSE_IDENTIFIER(e._from).collection, "
            "toCol = PARSE_IDENTIFIER(e._to).collection "
            "RETURN {relType: relType, fromCol: fromCol, toCol: toCol}",
            bind_vars={
                "@ec": edge_collection_name,
                "relField": rel_type_field,
                **reads.binds,
            },
        )
        result["collections_by_relation"] = _fold_by_relation(cursor, "fromCol", "toCol", "collections")
    except Exception as exc:
        logger.debug("Per-relation collection resolution failed for %s: %s", edge_collection_name, reads.describe(exc))

    return result


def _omit_samples(snapshot: dict[str, Any]) -> dict[str, Any]:
    clone = {**snapshot}
    cols = []
    for c in clone.get("collections", []) or []:
        if not isinstance(c, dict):
            continue
        c2 = dict(c)
        c2.pop("sample_documents", None)
        c2.pop("sample_edges", None)
        cols.append(c2)
    clone["collections"] = cols
    return clone


def fingerprint_physical_schema(snapshot: dict[str, Any], *, include_samples: bool = False) -> str:
    # generated_at is time-varying, not part of the physical schema: keep it out of the
    # fingerprint (and so the cache key), with or without samples.
    data = dict(snapshot) if isinstance(snapshot, dict) else {"raw": snapshot}
    if "generated_at" in data:
        data["generated_at"] = None
    if not include_samples:
        data = _omit_samples(data)
    return sha256_hex(stable_dumps(data))


# ──────────────────────────────────────────────────────────────────────────
# Cheap db-keyed fingerprint probes (issue #7)
#
# These helpers answer "has the physical schema changed?" without running a
# full snapshot. They read only python-arango primitives (``db.collections()``,
# ``col.indexes()``, ``col.count()``) — no AQL, no samples, no analyzer logic.
# ──────────────────────────────────────────────────────────────────────────


def _stable_index_digest(idx: dict[str, Any]) -> str:
    """Identity-only digest of an index.

    Intentionally insensitive to the auto-generated ``name`` and ``id`` that
    ArangoDB can re-assign to semantically-equivalent indexes across restarts
    and rebuilds. Primary indexes contribute no bytes because every collection
    has exactly one and their content is not user-controlled.
    """
    if not isinstance(idx, dict):
        return ""
    if idx.get("type") == "primary":
        return ""
    fields = idx.get("fields")
    fields_part = ",".join(str(f) for f in fields) if isinstance(fields, list) else ""
    return "|".join(
        [
            str(idx.get("type") or ""),
            fields_part,
            "u" if idx.get("unique") else "",
            "s" if idx.get("sparse") else "",
            "v" if idx.get("vci") else "",
            # ``deduplicate`` defaults to True on persistent indexes; only the
            # explicit opt-out (``False``) perturbs the digest.
            "d" if idx.get("deduplicate") is False else "",
        ]
    )


def _iter_user_collections(
    db: StandardDatabase,
    *,
    exclude_collections: Iterable[str] | None = None,
    consent: ConsentPolicy | None = None,
) -> list[dict[str, Any]]:
    """Return user (non-system) collection descriptors sorted by name.

    Tolerates a ``db.collections()`` call that raises or returns a non-list.
    Each entry is the raw descriptor dict from python-arango (keys such as
    ``name``, ``type``, ``status``); callers should only rely on ``name`` and
    ``type``. A collection ``consent`` does not offer is left out like one in
    ``exclude_collections``.
    """
    exclude = set(exclude_collections or ())
    try:
        raw = db.collections()
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    if consent is not None:
        exclude |= consent_excluded_names(raw, consent)
    out: list[dict[str, Any]] = []
    for c in raw:
        if not isinstance(c, dict):
            continue
        name = c.get("name", "")
        if not isinstance(name, str) or not name or name.startswith("_"):
            continue
        if name in exclude:
            continue
        out.append(c)
    out.sort(key=lambda x: str(x.get("name", "")))
    return out


def consent_excluded_names(listing: Any, consent: ConsentPolicy) -> set[str]:
    """The names in a ``db.collections()`` listing that ``consent`` does not offer.

    Raises ``ConsentError`` when the listing makes the declaration ambiguous (two
    collections differing only in case, in ``allow`` mode; provisional U8).
    """
    names = [n for n in (_listed_name(c) for c in (listing if isinstance(listing, list) else listing or ())) if n]
    return set(names) - set(consent.allowed_collections(names))


def _listed_name(item: Any) -> str | None:
    name = item.get("name") if isinstance(item, dict) else item
    return name if isinstance(name, str) and name else None


def fingerprint_physical_shape(
    db: StandardDatabase,
    *,
    exclude_collections: Iterable[str] | None = None,
    consent: ConsentPolicy | None = None,
) -> str:
    """Cheap shape-only fingerprint of the physical schema.

    Hashes only the user-collection set, each collection's type
    (``document`` vs ``edge``), and each collection's sorted set of index
    digests (``type``, ``fields``, ``unique``, ``sparse``, ``vci``,
    ``deduplicate``). Auto-generated index ``name`` / ``id`` are excluded.

    **Stable** under ordinary writes (INSERT / UPDATE / REMOVE).

    **Changes** when:

    * a user collection is created or dropped,
    * a collection changes type between document and edge,
    * an index is added, dropped, or any identity-carrying property of an
      existing index changes.

    Individual-collection failures (e.g. ``indexes()`` raises) are absorbed
    as a sentinel contribution rather than propagated — callers comparing
    two fingerprints against each other still get a useful boolean.
    """
    parts: list[str] = []
    for c in _iter_user_collections(db, exclude_collections=exclude_collections, consent=consent):
        name = str(c.get("name", ""))
        col_type = "edge" if is_edge_type(c.get("type")) else "doc"
        try:
            idxs = collection_indexes(db.collection(name))
        except Exception:
            idxs = []
        digests = sorted(d for d in (_stable_index_digest(i) for i in idxs) if d)
        parts.append(f"{name}:{col_type}:" + ";".join(digests))
    raw = f"{getattr(db, 'name', '')}|" + "|".join(parts)
    return sha256_hex(raw)


def fingerprint_physical_counts(
    db: StandardDatabase,
    *,
    exclude_collections: Iterable[str] | None = None,
    consent: ConsentPolicy | None = None,
) -> str:
    """Shape fingerprint combined with per-collection row counts.

    Changes whenever :func:`fingerprint_physical_shape` changes **or** any
    included collection's ``count()`` changes. Intended for consumers that
    want to refresh derived *statistics* (cf. issue #3) when only data volume
    drifts, while the conceptual schema and physical mapping themselves
    remain valid.

    A ``count()`` failure on any individual collection contributes ``-1`` so
    the fingerprint stays well-defined under transient errors.
    """
    shape = fingerprint_physical_shape(db, exclude_collections=exclude_collections, consent=consent)
    parts: list[str] = []
    for c in _iter_user_collections(db, exclude_collections=exclude_collections, consent=consent):
        name = str(c.get("name", ""))
        try:
            count = collection_count(db.collection(name))
        except Exception:
            count = -1
        parts.append(f"{name}:{count}")
    raw = f"{shape}|" + "|".join(parts)
    return sha256_hex(raw)


def _normalize_index(idx: Any) -> dict[str, Any]:
    if not isinstance(idx, dict):
        return {"raw": idx}
    # Keep a stable subset; preserve remaining keys for forward compatibility.
    normalized = dict(idx)
    # Normalize fields ordering if present
    fields = normalized.get("fields")
    if isinstance(fields, list):
        normalized["fields"] = list(fields)
    return normalized


def _sort_indexes(indexes: list[Any]) -> list[Any]:
    def key(idx: Any):
        if not isinstance(idx, dict):
            return ("", "", "")
        return (
            str(idx.get("type") or ""),
            ",".join([str(x) for x in (idx.get("fields") or [])]) if isinstance(idx.get("fields"), list) else "",
            str(idx.get("name") or idx.get("id") or ""),
        )

    return sorted([_normalize_index(i) for i in indexes], key=key)


def _summarize_graph_props(props: Any) -> dict[str, Any]:
    """
    Extract stable, high-signal graph details:
    - edgeDefinitions (collection, from[], to[])
    - orphanCollections
    - SmartGraph topology flags needed by sharding-profile
      classification: isSmart, isDisjoint, smartGraphAttribute,
      isSatellite (only when present on the source — older ArangoDB
      versions omit them).
    """
    if not isinstance(props, dict):
        return {"raw": props}
    out: dict[str, Any] = {}
    if "name" in props:
        out["name"] = props.get("name")

    # Accept both python-arango's normalized snake_case shape
    # (``edge_definitions`` with ``edge_collection`` / ``from_vertex_collections``
    # / ``to_vertex_collections``) and the raw HTTP camelCase shape
    # (``edgeDefinitions`` with ``collection`` / ``from`` / ``to``), normalizing
    # to the internal ``{collection, from, to}`` records the rest of the
    # codebase (utils.iter_edge_definitions, sharding_profile, membership) reads.
    raw_defs = props.get("edge_definitions")
    if not isinstance(raw_defs, list):
        raw_defs = props.get("edgeDefinitions")
    if isinstance(raw_defs, list):
        defs = []
        for d in raw_defs:
            if not isinstance(d, dict):
                continue
            collection = d.get("collection") or d.get("edge_collection")
            frm = d.get("from")
            if not isinstance(frm, list):
                frm = d.get("from_vertex_collections")
            to = d.get("to")
            if not isinstance(to, list):
                to = d.get("to_vertex_collections")
            defs.append(
                {
                    "collection": collection,
                    "from": sorted(list(frm or [])),
                    "to": sorted(list(to or [])),
                }
            )
        out["edge_definitions"] = sorted(defs, key=lambda x: str(x.get("collection") or ""))

    orphans = props.get("orphan_collections")
    if not isinstance(orphans, list):
        orphans = props.get("orphanCollections")
    if isinstance(orphans, list):
        out["orphan_collections"] = sorted(orphans)

    # Smart/Satellite topology flags — accept snake_case (python-arango) and
    # camelCase (raw), emit the camelCase keys sharding-profile consumes.
    flag_aliases = {
        "isSmart": ("isSmart", "is_smart", "smart"),
        "isDisjoint": ("isDisjoint", "is_disjoint", "disjoint"),
        "smartGraphAttribute": ("smartGraphAttribute", "smart_graph_attribute", "smart_field"),
        "isSatellite": ("isSatellite", "is_satellite", "satellite"),
    }
    for out_key, sources in flag_aliases.items():
        for src in sources:
            if src in props:
                out[out_key] = props[src]
                break
    return out


def _collect_database_properties(db: Any) -> dict[str, Any]:
    """Capture the database-level properties needed by the
    sharding-profile classifier. Best-effort: any probe that throws
    is silently skipped and the missing keys degrade the classifier
    to ``Sharded`` / ``degraded`` at classification time.

    Returns a dict with whichever of ``name``, ``sharding``,
    ``replicationFactor``, ``writeConcern`` could be retrieved.
    """
    out: dict[str, Any] = {}
    try:
        name = getattr(db, "name", None)
        if isinstance(name, str) and name:
            out["name"] = name
    except Exception:  # pragma: no cover — defensive
        pass
    try:
        props = db.properties() if hasattr(db, "properties") else None
    except Exception:
        props = None
    if isinstance(props, dict):
        # python-arango's name second, where it renames the server's.
        for key, renamed in (
            ("sharding", "sharding"),
            ("replicationFactor", "replication_factor"),
            ("writeConcern", "write_concern"),
        ):
            value = props.get(key, props.get(renamed))
            if value is not None:
                out[key] = value
    return out


def _graph_scope_collections(db: StandardDatabase, graph_name: str) -> set[str]:
    """Collections belonging to a named graph: edge-definition collections +
    their ``from``/``to`` vertices + orphan collections. Raises
    ``INVALID_ARGUMENT`` when the graph cannot be read (missing / no access)."""
    try:
        props = graph_properties(db, graph_name)
    except Exception as e:
        raise SchemaAnalyzerError(
            f"Named graph not found or unreadable: {graph_name}",
            code="INVALID_ARGUMENT",
            cause=e,
        ) from e
    vertices, edges = graph_collections(_summarize_graph_props(props))
    return vertices | edges


def snapshot_physical_schema(
    db: StandardDatabase,
    *,
    sample_limit_per_collection: int = 0,
    include_samples_in_snapshot: bool = False,
    graph_scope: str | None = None,
    sample_value_top_k: int | None = None,
    min_type_value_count: int = 0,
    nested_field_depth: int = 0,
    consent: ConsentPolicy | None = None,
    property_sample_limit: int | None = None,
    allowed_value_limit: int | None = None,
    sampling: str = "auto",
    sampling_seed: str | None = None,
    _sampler: Sampler | None = None,
) -> dict[str, Any]:
    """
    Deterministic physical schema snapshot using python-arango Database.

    Always detects type discriminator fields (via AQL COLLECT) and edge endpoint
    collections regardless of sample_limit_per_collection, so the baseline can
    correctly classify PG vs LPG physical model styles.

    When ``graph_scope`` names an existing named graph, analysis is restricted
    to that graph's collections (edge collections + their from/to vertices +
    orphan collections); all other user collections are excluded. Useful to
    bound cost / LLM egress / focus on a single subsystem. Raises
    ``INVALID_ARGUMENT`` if the named graph does not exist.

    ``sample_value_top_k`` raises (or lowers) the per-field distinct-value cap
    kept in ``sample_field_value_counts`` — and thereby the maximum number of
    entity/relationship types derivable from one discriminated collection.
    Default ``None`` keeps ``SAMPLE_VALUE_TOP_K``. When raised past
    ``MAX_TYPE_FIELD_DISTINCT_VALUES``, the discriminator acceptance bound
    scales with it so the extra observed values don't disqualify the field.

    ``nested_field_depth`` (0-5, default 0 = off; issue #33) also walks the sampled
    documents into nested objects, so each collection's ``observed_fields`` gains the
    nested paths, the dotted names held in two shapes, and the lists of objects not
    walked. The depth is recorded on the snapshot, so it is part of the fingerprint
    and a cached analysis made without it is never reused.

    ``consent`` (issue #70) withholds collections, document and edge alike, before
    anything touches them: a withheld collection is dropped from the listing before
    its handle is taken, so it is never counted, sampled or described. It narrows
    ``graph_scope`` and never widens it (provisional U11). Edges into a withheld
    collection are filtered out inside every edge query, and named graphs lose the
    withheld collections from their definitions. The policy's identity is recorded on
    the snapshot (``consent``), so it is part of the fingerprint.

    ``property_sample_limit`` is how many documents per collection the attribute
    counting pass reads (PRD §3.4; default ``PROPERTY_SAMPLE_LIMIT``). It is recorded
    on the snapshot, so it is part of the fingerprint.

    ``allowed_value_limit`` (1 to 1,000; default ``None`` = off; PRD §3.2, issue #93)
    also lists each text attribute's observed values when it has at most that many
    distinct ones and they repeat. The lists are real data values: off unless asked,
    never sent to a model, and recorded with the limit on the snapshot, so they are
    part of the fingerprint.

    ``sampling`` chooses which documents the sampled reads take (PRD §3.4, "Which
    documents are read"): ``"auto"`` (default) a seeded random sample where the server
    has ``COLLECTION_SAMPLE`` (ArangoDB 4.0) and the first documents elsewhere;
    ``"first"`` the first documents on any server. ``sampling_seed`` (decimal digits,
    an unsigned 64-bit integer; default ``DEFAULT_SAMPLING_SEED``) picks the sample. A
    random snapshot records ``sampling`` (method, seed, collections that fell back), so
    it is part of the fingerprint; a first-documents snapshot is unchanged. Type
    detection's value counts and edge endpoints still read every document.
    """
    sampler = _sampler if _sampler is not None else Sampler(sampling, sampling_seed)
    depth = nested_depth(nested_field_depth)
    allowed_limit = valid_limit(allowed_value_limit)
    sample_limit = (
        property_sample_limit
        if isinstance(property_sample_limit, int)
        and not isinstance(property_sample_limit, bool)
        and property_sample_limit > 0
        else PROPERTY_SAMPLE_LIMIT
    )
    top_k = sample_value_top_k if isinstance(sample_value_top_k, int) and sample_value_top_k > 0 else SAMPLE_VALUE_TOP_K
    floor = min_type_value_count if isinstance(min_type_value_count, int) and min_type_value_count > 0 else 0
    max_distinct = type_field_max_distinct(top_k, floor)
    collections_info = db.collections()
    # Collections the owner withheld are dropped here, before any handle or query.
    withheld = consent_excluded_names(collections_info, consent) if consent is not None else set()
    if isinstance(collections_info, dict):
        collections = {n: c for n, c in collections_info.items() if n not in withheld}
    elif isinstance(collections_info, list):
        collections = {}
        for item in collections_info:
            if isinstance(item, dict):
                name = item.get("name")
                if isinstance(name, str) and name and name not in withheld:
                    try:
                        collections[name] = db.collection(name)
                    except Exception:
                        continue
    else:
        collections = {}

    # Every listed collection the owner did not withhold, in or out of graph scope: an
    # edge may point at any of them, but at nothing else.
    offered = {n for n in (_listed_name(c) for c in _as_list(collections_info)) if n and n not in withheld}
    reads_by_name: dict[str, _Reads] = {}
    # Under a policy that withholds attributes, check first that the server folds names
    # as the declaration means them (U8); names it cannot fold so are never offered.
    unsafe = _unsafe_fold_characters(db) if consent is not None and consent.columns else ()
    # The listing's own type, so an edge collection whose properties cannot be read is
    # still read as one (with the endpoint filter) under consent.
    listed_edges = {
        c.get("name") for c in _as_list(collections_info) if isinstance(c, dict) and c.get("type") in (3, "edge")
    }

    def reads_of(entry: dict[str, Any]) -> _Reads:
        return reads_by_name.get(entry["name"], _NO_READS)

    def describe(exc: BaseException) -> str:
        return safe_error(exc, consent)

    if graph_scope:
        scope_cols = _graph_scope_collections(db, graph_scope)
        collections = {n: c for n, c in collections.items() if n in scope_cols}
    snapshot: dict[str, Any] = {
        "version": SNAPSHOT_FORMAT_VERSION,
        "generated_at": None,
        "sample_value_top_k": top_k,
        "property_sample_limit": sample_limit,
        "collections": [],
        "graphs": [],
        "database": _collect_database_properties(db),
    }
    if floor:
        snapshot["min_type_value_count"] = floor
    if depth:
        snapshot["nested_field_depth"] = depth
    if consent is not None:
        snapshot["consent"] = consent.provenance()
    if unsafe:
        # A count only: the characters, never a name.
        snapshot["consent_unsafe_characters"] = len(unsafe)
    if allowed_limit:
        snapshot["allowed_value_limit"] = allowed_limit

    # ── Phase 1: Collect metadata for every collection ──────────────────
    entries: list[dict[str, Any]] = []
    for name in sorted(collections.keys()):
        col = collections[name]
        if name.startswith("_"):
            continue

        try:
            props = collection_properties(col)
        except Exception as e:
            props = {"error": describe(e)}

        is_edge = bool(props.get("type") == 3) if isinstance(props, dict) else False
        reads = reads_by_name[name] = _reads_for(consent, name, is_edge or name in listed_edges, offered, unsafe)

        try:
            # Under consent an edge collection counts only its edges between offered
            # collections (provisional U3); a count that cannot be taken is left out.
            count = _offered_edge_count(db, name, reads) if reads.endpoints is not None else collection_count(col)
        except Exception:
            count = None

        try:
            indexes = _sort_indexes(collection_indexes(col))
        except Exception:
            indexes = []

        if consent is not None:
            props, indexes = _withhold_from_metadata(name, props, indexes, consent)
        is_edge = isinstance(props, dict) and is_edge_type(props.get("type"))

        entry: dict[str, Any] = {
            "name": name,
            "type": "edge" if is_edge else "document",
            "count": count,
            "properties": props,
            "indexes": indexes,
            "candidate_type_fields": [],
        }
        if is_edge:
            entry["inferred_relationship_type"] = infer_relationship_type_from_collection_name(name)
        else:
            entry["inferred_entity_type"] = infer_entity_type_from_collection_name(name)

        entries.append(entry)

    # Before anything is sampled: refuse what allow mode cannot read unambiguously.
    if consent is not None:
        for entry in entries:
            _refuse_if_ambiguous(db, entry["name"], consent, reads_of(entry))

    # One probe for COLLECTION_SAMPLE, then each collection is drawn once, as large as
    # its largest sampled read.
    kept_samples = int(sample_limit_per_collection or 0) if include_samples_in_snapshot else 0
    sampler.quiet = consent is not None
    sampler.start(
        db,
        entries[0]["name"] if entries else None,
        draw_size=max(TYPE_FIELD_PROBE_DOCS, sample_limit, _NESTED_SAMPLE_LIMIT, kept_samples),
    )

    # ── Phase 2: Detect type discriminators for ALL collections (COLLECT) ──
    for entry in entries:
        candidates, value_counts, distinct_counts, overflow, present = _detect_type_fields_via_collect(
            db, entry["name"], top_k=top_k, floor=floor, sampler=sampler, reads=reads_of(entry)
        )
        entry["candidate_type_fields"] = candidates
        entry["sample_field_value_counts"] = value_counts
        entry["sample_field_distinct_counts"] = distinct_counts
        if present:
            entry["sample_field_present_counts"] = present
        if overflow:
            entry["sample_field_value_overflow"] = overflow
        # Every candidate, not the picked one alone: a model may choose another.
        list_fields = [f for f in value_counts if _holds_lists(db, entry["name"], f, reads_of(entry))]
        if list_fields:
            entry["list_type_fields"] = sorted(list_fields)

    # ── Phase 3: Build doc type field map for edge endpoint resolution ──
    doc_type_info: dict[str, tuple[str, set[str]]] = {}
    # Phase 4 reuses these picks: a document's pick reads only its phase-2 stats.
    doc_type_fields: dict[str, str | None] = {}
    for entry in entries:
        if entry["type"] != "document":
            continue
        best_field = _pick_best_type_field(entry, is_edge=False, max_distinct_values=max_distinct)
        doc_type_fields[entry["name"]] = best_field
        if best_field:
            values = set(_type_values_for_field(entry, best_field))
            if values:
                doc_type_info[entry["name"]] = (best_field, values)

    # ── Phase 4: Detect edge endpoints and property fields ──────────────
    for entry in entries:
        is_edge = entry["type"] == "edge"
        endpoint_collections: dict[str, list[str]] | None = None
        if is_edge:
            # The endpoint collections come first: the picker drops a field that only
            # repeats them (``ENDPOINT_MIRROR_FRACTION``), as the baseline's pick does.
            endpoint_collections = _detect_edge_endpoint_collections(db, entry["name"], reads=reads_of(entry))
            entry["edge_endpoints"] = dict(endpoint_collections or {})
            best_field = _pick_best_type_field(entry, is_edge=True, max_distinct_values=max_distinct)
        else:
            best_field = doc_type_fields[entry["name"]]
        type_values = _type_values_for_field(entry, best_field) if best_field else None

        if not is_edge and best_field and best_field in entry.get("list_type_fields", ()):
            cooccurrence = _detect_label_cooccurrence(db, entry["name"], best_field, reads=reads_of(entry))
            if cooccurrence:
                entry["label_cooccurrence"] = {best_field: cooccurrence}

        if is_edge and endpoint_collections is not None:
            entry["edge_endpoints"] = _detect_edge_endpoints(
                db,
                entry["name"],
                rel_type_field=best_field,
                doc_type_info=doc_type_info,
                collections=endpoint_collections,
                reads=reads_of(entry),
            )

        entry["observed_fields"] = _detect_observed_fields(
            db,
            entry["name"],
            type_field=best_field,
            type_values=type_values,
            nested_field_depth=depth,
            property_sample_limit=sample_limit,
            allowed_value_limit=allowed_limit,
            documents=entry.get("count"),
            type_counts=_value_counts(entry, best_field),
            sampler=sampler,
            reads=reads_of(entry),
        )

    # ── Phase 5: Full document sampling (optional) ──────────────────────
    # Only when the samples are kept: nothing else reads them.
    if kept_samples > 0:
        for entry in entries:
            cname = entry["name"]
            reads = reads_of(entry)
            bind: dict[str, Any] = {"@c": cname}
            kept_keys = sampler.keys(db, cname, kept_samples)
            src = _source(bind, limit=kept_samples, keys=kept_keys, lim="limit", reads=reads)
            try:
                cursor = aql_execute(db, src + "RETURN d", bind_vars=bind)
                entry["sample_edges" if entry["type"] == "edge" else "sample_documents"] = list(cursor)
            except Exception as e:
                entry["sample_error"] = describe(e)

    snapshot["collections"] = entries
    sampling_block = sampler.snapshot_block()
    if sampling_block is not None:
        snapshot["sampling"] = sampling_block

    # ── Named graphs (best-effort) ──────────────────────────────────────
    try:
        graphs = database_graphs(db)
        snapshot["graphs"] = graphs
        detailed = []
        if isinstance(graphs, list):
            for g in graphs:
                name = None
                if isinstance(g, str):
                    name = g
                elif isinstance(g, dict):
                    name = g.get("name") or g.get("_key") or g.get("id")
                if not name:
                    continue
                try:
                    gp = graph_properties(db, name)
                    detailed.append(_summarize_graph_props(gp))
                except Exception as e:
                    detailed.append({"name": name, "error": describe(e)})
        snapshot["graphs_detailed"] = sorted(detailed, key=lambda x: str(x.get("name") or ""))
        if consent is not None:
            _withhold_from_graphs(snapshot, withheld, consent)
    except Exception as e:
        snapshot["graphs_error"] = describe(e)

    return snapshot


def _as_list(collections_info: Any) -> list[Any]:
    if isinstance(collections_info, dict):
        return list(collections_info)
    return collections_info if isinstance(collections_info, list) else []


def _withhold_from_graphs(snapshot: dict[str, Any], withheld: set[str], consent: ConsentPolicy) -> None:
    """Remove withheld collections from the snapshot's named graphs (issue #70).

    Edge definitions over a withheld edge collection are dropped, withheld vertex
    collections leave ``from`` / ``to`` and the orphans, and a definition left with no
    endpoint on either side is dropped. A graph whose collections were all withheld is
    dropped, rather than left as an empty shell that shows something was removed
    (provisional U9). The raw ``graphs`` listing keeps only the surviving names: it
    carries edge definitions too, and its only readers want the names.
    """
    kept: list[dict[str, Any]] = []
    for g in snapshot.get("graphs_detailed") or []:
        if not isinstance(g, dict) or "edge_definitions" not in g and "orphan_collections" not in g:
            kept.append(g)
            continue
        defs = []
        for d in g.get("edge_definitions") or []:
            frm = [c for c in d.get("from") or [] if c not in withheld]
            to = [c for c in d.get("to") or [] if c not in withheld]
            if d.get("collection") not in withheld and frm and to:
                defs.append({**d, "from": frm, "to": to})
        orphans = [c for c in g.get("orphan_collections") or [] if c not in withheld]
        had_any = bool(g.get("edge_definitions") or g.get("orphan_collections"))
        if had_any and not defs and not orphans:
            continue
        out = dict(g)
        if "edge_definitions" in g:
            out["edge_definitions"] = defs
        if "orphan_collections" in g:
            out["orphan_collections"] = orphans
        smart = out.get("smartGraphAttribute")
        vertices = {c for d in defs for c in (*d["from"], *d["to"])} | set(orphans)
        if isinstance(smart, str) and not all(consent.allows_attribute(c, smart) for c in vertices):
            del out["smartGraphAttribute"]
        kept.append(out)
    snapshot["graphs_detailed"] = kept
    names = {g.get("name") for g in kept if isinstance(g, dict)}
    snapshot["graphs"] = [{"name": n} for n in sorted(n for n in names if isinstance(n, str))]


def _offered_edge_count(db: StandardDatabase, name: str, reads: _Reads) -> int | None:
    """How many edges of ``name`` run between offered collections (``reads`` filters)."""
    cursor = aql_execute(db, "RETURN LENGTH(" + reads.head("e") + "RETURN 1)", bind_vars={"@c": name, **reads.binds})
    rows = list(cursor)
    return int(rows[0]) if rows and isinstance(rows[0], (int, float)) else None


def _refuse_if_ambiguous(db: StandardDatabase, name: str, consent: ConsentPolicy, reads: _Reads) -> None:
    """Refuse (``AMBIGUOUS``) when an ``allow`` rule cannot tell what the owner meant.

    Each condition of :meth:`ConsentPolicy.ambiguity_rules` is checked with a yes/no
    query over the offered documents. A check that cannot run counts as ambiguous: the
    analysis fails closed rather than guess.
    """
    for rule in consent.ambiguity_rules(name):
        held = True
        for condition, binds in rule:
            try:
                rows = list(
                    aql_execute(
                        db,
                        "RETURN LENGTH(" + reads.head("d") + f"FILTER {condition} LIMIT 1 RETURN 1) > 0",
                        bind_vars={"@c": name, **reads.binds, **binds},
                    )
                )
            except Exception:
                raise ConsentError(AMBIGUOUS) from None
            if not (rows and rows[0] is True):
                held = False
                break
        if held:
            raise ConsentError(AMBIGUOUS)


#: Collection properties naming attributes, in python-arango's and the HTTP API's spelling.
_ATTRIBUTE_LIST_PROPERTIES = ("shard_fields", "shardKeys")
_ATTRIBUTE_PROPERTIES = ("smart_join_attribute", "smartJoinAttribute", "smart_graph_attribute", "smartGraphAttribute")
#: Properties that can describe any attribute; withheld whole when the policy withholds
#: any attribute of the collection (provisional U9).
_RULE_PROPERTIES = ("schema", "computed_values", "computedValues")


def _withhold_from_metadata(name: str, props: Any, indexes: list[Any], consent: ConsentPolicy) -> tuple[Any, list[Any]]:
    """Remove withheld attribute names from a collection's properties and indexes.

    Shard keys lose their withheld entries (an emptied list is dropped); a withheld smart
    attribute is dropped; a validation rule or computed values are dropped whole when the
    policy withholds any attribute of the collection, since they can name any of them;
    an index over a withheld attribute is dropped (provisional U9).
    """
    allowed = lambda path: consent.allows_attribute(name, path)  # noqa: E731
    if isinstance(props, dict):
        props = dict(props)
        for key in _ATTRIBUTE_LIST_PROPERTIES:
            if isinstance(props.get(key), list):
                kept = [f for f in props[key] if isinstance(f, str) and (f in SYSTEM_FIELDS or allowed(f))]
                if kept:
                    props[key] = kept
                else:
                    del props[key]
        for key in _ATTRIBUTE_PROPERTIES:
            if isinstance(props.get(key), str) and not allowed(props[key]):
                del props[key]
        if consent.projection(name) is not None:
            for key in _RULE_PROPERTIES:
                props.pop(key, None)
    kept_indexes = [idx for idx in indexes if all(f in SYSTEM_FIELDS or allowed(f) for f in _index_attributes(idx))]
    return props, kept_indexes


def _index_attributes(idx: Any) -> list[str]:
    """The attribute paths an index names: ``fields``, stored values and primary sort,
    with array expansions (``tags[*]``) reduced to their attribute."""
    if not isinstance(idx, dict):
        return []
    raw: list[Any] = []
    for key in ("fields", "storedValues", "stored_values"):
        if isinstance(idx.get(key), list):
            raw.extend(idx[key])
    for key in ("primarySort", "primary_sort"):
        sort = idx.get(key)
        if isinstance(sort, dict) and isinstance(sort.get("fields"), list):
            raw.extend(sort["fields"])
    out: list[str] = []
    for item in raw:
        # An entry is a path, an object naming one (``name`` / ``field``), or a group of
        # paths (an inverted index's stored values: ``{"fields": [...]}``).
        names: list[Any] = item["fields"] if isinstance(item, dict) and isinstance(item.get("fields"), list) else [item]
        for name in names:
            if isinstance(name, dict):
                name = name.get("name") or name.get("field")
            if isinstance(name, str) and name:
                out.append(name.replace("[*]", ""))
    return out


#: Builds each character of ``@blocks`` from its code point (``JSON_PARSE`` of a ``\\u``
#: escape, a surrogate pair above U+FFFF) as ``c``.
_EACH_CHARACTER = """
FOR cp IN blk[0]..blk[1]
  FILTER cp < 55296 OR cp > 57343
  LET hi = cp < 65536 ? cp : 55296 + FLOOR((cp - 65536) / 1024)
  LET lo = 56320 + (cp - 65536) % 1024
  LET esc = CONCAT(
    "\\\\u", SUBSTRING(hx, FLOOR(hi / 4096) % 16, 1), SUBSTRING(hx, FLOOR(hi / 256) % 16, 1),
    SUBSTRING(hx, FLOOR(hi / 16) % 16, 1), SUBSTRING(hx, hi % 16, 1),
    cp < 65536 ? "" : CONCAT(
      "\\\\u", SUBSTRING(hx, FLOOR(lo / 4096) % 16, 1), SUBSTRING(hx, FLOOR(lo / 256) % 16, 1),
      SUBSTRING(hx, FLOOR(lo / 16) % 16, 1), SUBSTRING(hx, lo % 16, 1)))
  LET c = JSON_PARSE(CONCAT('"', esc, '"'))
"""

#: The server's ``LOWER`` of every character of ``@blocks`` that it changes.
_FOLD_DETAIL_AQL = (
    'LET hx = "0123456789ABCDEF" FOR blk IN @blocks ' + _EACH_CHARACTER + " FILTER LOWER(c) != c RETURN [cp, LOWER(c)]"
)


def _unsafe_fold_characters(db: StandardDatabase) -> tuple[str, ...]:
    """The characters this server folds differently from the published table (issue #70, U8).

    A consent declaration's names are folded with the published case-folding table
    (contextual-data-fabric admission folds with the same table); inside the queries,
    names are folded by the server's ``LOWER`` and that table. The two agree wherever
    the server lower-cases by Unicode's mappings, which this checks character by
    character over every block the table folds in: one query returns each character the
    server lower-cases. The characters that disagree are returned: a name holding one is
    never offered. A check that cannot run refuses the analysis (fail closed).
    """
    spans = fold_parity_blocks()
    try:
        detail = aql_execute(db, _FOLD_DETAIL_AQL, bind_vars={"blocks": [list(s) for s in spans]})
        lowered = {int(r[0]): str(r[1]) for r in detail}
    except Exception:
        raise ConsentError(FOLD_UNVERIFIED) from None
    return unsafe_characters(lowered, spans)
