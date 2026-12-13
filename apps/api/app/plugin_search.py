"""Backend multi-field weighted BM25 search index for public marketplace plugins."""

from __future__ import annotations

import bisect
import hashlib
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .plugin_ranking import ranking_search_multiplier
from .seo_render import LEGACY_PLUGIN_CATEGORY_LABELS, PLUGIN_CATEGORY_LABELS

MAX_QUERY_LENGTH = 128
MAX_QUERY_CLAUSES = 12
MAX_CLAUSE_TERMS = 24
MAX_PREFIX_EXPANSIONS = 20

_BM25_K1 = 1.2
_DIRECT_TERM_WEIGHT = 1.0
_SYNONYM_TERM_WEIGHT = 0.45
_PREFIX_DISCOUNT = 0.75

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]+")
_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")
_PURE_CJK_RE = re.compile(r"^[\u3400-\u9fff]+$")
_ASCII_PREFIX_CANDIDATE_RE = re.compile(r"^[a-z0-9]{2,}$")

_LEGACY_CATEGORY_MAP: dict[str, str] = {
    "ai_tools": "ai_context",
    "integrations": "integration",
    "utilities": "utility",
}

PLUGIN_SEARCH_SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("ai", "llm", "大模型", "人工智能", "对话", "聊天"),
    ("画图", "绘图", "生图", "绘画", "图像生成", "文生图", "sd", "flux"),
    ("表情包", "表情", "斗图", "梗图", "meme", "sticker"),
    ("群管", "群管理", "禁言", "踢人", "入群", "欢迎", "防撤回"),
    ("音乐", "点歌", "听歌", "网易云", "歌曲", "音频"),
    ("视频", "番剧", "bilibili", "b站", "哔哩哔哩", "抖音", "youtube"),
    ("天气", "气象", "预报"),
    ("翻译", "译文", "translate"),
    ("搜索", "联网", "检索", "search", "web"),
    ("记忆", "长期记忆", "知识库", "rag", "memory"),
    ("语音", "tts", "asr", "转语音", "语音合成", "配音"),
    ("签到", "打卡", "积分", "好感度", "经济"),
    ("定时", "提醒", "日程", "闹钟", "cron", "推送"),
    ("游戏", "小游戏", "抽卡", "塔罗", "占卜", "rpg"),
    ("适配器", "adapter", "平台", "协议", "qq", "telegram", "discord", "微信"),
)


@dataclass(frozen=True)
class _FieldSpec:
    key: str
    weight: float
    b: float
    max_chars: int


_SEARCH_FIELDS: tuple[_FieldSpec, ...] = (
    _FieldSpec("display_name", 4.0, 0.75, 160),
    _FieldSpec("name", 3.5, 0.75, 200),
    _FieldSpec("tags", 3.0, 0.5, 240),
    _FieldSpec("short_desc", 2.2, 0.75, 300),
    _FieldSpec("author", 2.0, 0.5, 200),
    _FieldSpec("category", 1.8, 0.5, 100),
    _FieldSpec("desc", 1.2, 0.75, 1000),
)

_FIELD_LIMITS: dict[str, int] = {spec.key: spec.max_chars for spec in _SEARCH_FIELDS}


@dataclass(frozen=True)
class _IndexedField:
    tf: dict[str, int]
    length: int


@dataclass(frozen=True)
class _IndexedDoc:
    doc_index: int
    plugin_id: str
    category: str
    fields: dict[str, _IndexedField]
    display_name_lower: str
    name_lower: str
    id_lower: str
    tags_lower: tuple[str, ...]
    public_texts_lower: tuple[str, ...]


def normalize_search_category(raw: Any) -> str:
    text = str(raw or "").strip().lower().replace(" ", "_").replace("-", "_")
    if not text:
        return "other"
    resolved = _LEGACY_CATEGORY_MAP.get(text, text)
    if resolved in PLUGIN_CATEGORY_LABELS:
        return resolved
    return "other"


def _normalize_tags(raw: Any) -> list[str]:
    if isinstance(raw, (list, tuple)):
        items = raw
    elif isinstance(raw, str):
        items = re.split(r"[,，、;\n]+", raw)
    else:
        return []
    seen: set[str] = set()
    tags: list[str] = []
    for item in items:
        if not isinstance(item, (str, int, float, bool)):
            continue
        text = str(item).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        tags.append(text)
    return tags


def tokenize_document_text(text: str, max_chars: int = 1000) -> tuple[dict[str, int], int]:
    clipped = str(text or "")[:max_chars].lower()
    if not clipped:
        return {}, 0

    tf: dict[str, int] = {}
    ascii_tokens = _ASCII_TOKEN_RE.findall(clipped)
    for token in ascii_tokens:
        tf[token] = tf.get(token, 0) + 1

    cjk_runs = _CJK_RUN_RE.findall(clipped)
    length = len(ascii_tokens) + sum(max(1, len(run) - 1) for run in cjk_runs)

    for run in cjk_runs:
        run_terms: set[str] = set()
        run_len = len(run)
        for idx, ch in enumerate(run):
            run_terms.add(ch)
            if idx + 1 < run_len:
                run_terms.add(run[idx : idx + 2])
        if 2 <= run_len <= 6:
            run_terms.add(run)
        for term in run_terms:
            tf[term] = tf.get(term, 0) + 1

    return tf, length


def tokenize_query_clause(clause: str) -> list[str]:
    normalized = str(clause or "").strip().lower()
    if not normalized:
        return []

    terms: list[str] = []
    seen: set[str] = set()

    def _add(term: str) -> None:
        if term and term not in seen and len(terms) < MAX_CLAUSE_TERMS:
            seen.add(term)
            terms.append(term)

    for token in _ASCII_TOKEN_RE.findall(normalized):
        _add(token)

    for run in _CJK_RUN_RE.findall(normalized):
        run_len = len(run)
        if run_len == 1:
            _add(run)
            continue
        if 2 <= run_len <= 6:
            _add(run)
        for idx in range(run_len - 1):
            _add(run[idx : idx + 2])

    return terms


def _build_synonym_lookup() -> dict[str, tuple[str, ...]]:
    peers_by_entry: dict[str, set[str]] = {}
    for group in PLUGIN_SEARCH_SYNONYM_GROUPS:
        normalized_group = [entry.strip().lower() for entry in group if entry.strip()]
        for entry in normalized_group:
            peers = peers_by_entry.setdefault(entry, set())
            for peer in normalized_group:
                if peer != entry:
                    peers.add(peer)

    expanded: dict[str, tuple[str, ...]] = {}
    for entry, peers in peers_by_entry.items():
        peer_tokens: list[str] = []
        seen: set[str] = set()
        for peer in sorted(peers):
            if _PURE_CJK_RE.match(peer) and len(peer) >= 2:
                tokens = tokenize_query_clause(peer)
            else:
                tokens = [peer]
            for token in tokens:
                if token != entry and token not in seen:
                    seen.add(token)
                    peer_tokens.append(token)
        expanded[entry] = tuple(peer_tokens)
    return expanded


_SYNONYM_LOOKUP = _build_synonym_lookup()


def _extract_plugin_field_texts(plugin: Mapping[str, Any]) -> dict[str, Any]:
    raw_id = str(plugin.get("id") or "").strip()
    raw_name = str(plugin.get("name") or "").strip()
    name_parts = [part for part in (raw_name, raw_id) if part]
    if len(name_parts) == 2 and name_parts[0].lower() == name_parts[1].lower():
        name_parts = [name_parts[0]]

    tags = _normalize_tags(plugin.get("tags"))
    raw_category = str(plugin.get("category") or "").strip()
    category = normalize_search_category(raw_category)
    category_label = (
        PLUGIN_CATEGORY_LABELS.get(category)
        or LEGACY_PLUGIN_CATEGORY_LABELS.get(raw_category.lower())
        or PLUGIN_CATEGORY_LABELS["other"]
    )
    author_parts = [
        str(plugin.get(key) or "").strip()
        for key in ("author", "owner_username", "owner_github_login")
        if str(plugin.get(key) or "").strip()
    ]
    category_parts = [part for part in (raw_category, category, category_label) if part]

    return {
        "plugin_id": raw_id or raw_name,
        "raw_id": raw_id,
        "raw_name": raw_name,
        "category": category,
        "tags": tags,
        "display_name": str(plugin.get("display_name") or "").strip()[
            : _FIELD_LIMITS["display_name"]
        ],
        "name": " ".join(name_parts)[: _FIELD_LIMITS["name"]],
        "tags_text": " ".join(tags)[: _FIELD_LIMITS["tags"]],
        "short_desc": str(plugin.get("short_desc") or "").strip()[: _FIELD_LIMITS["short_desc"]],
        "author": " ".join(author_parts)[: _FIELD_LIMITS["author"]],
        "category_text": " ".join(dict.fromkeys(category_parts))[: _FIELD_LIMITS["category"]],
        "desc": str(plugin.get("desc") or "").strip()[: _FIELD_LIMITS["desc"]],
    }


def compute_plugins_search_fingerprint(plugins: Iterable[Mapping[str, Any]]) -> str:
    hasher = hashlib.blake2b(digest_size=16)
    for plugin in plugins:
        extracted = _extract_plugin_field_texts(plugin)
        parts = (
            extracted["plugin_id"],
            extracted["display_name"],
            extracted["name"],
            extracted["tags_text"],
            extracted["short_desc"],
            extracted["author"],
            extracted["category_text"],
            extracted["desc"],
        )
        hasher.update("\x1f".join(parts).encode("utf-8", errors="ignore"))
        hasher.update(b"\x1e")
    return hasher.hexdigest()


def _bm25_term_score(tf: int, dl: int, avgdl: float, idf: float, b: float) -> float:
    if tf <= 0 or idf <= 0.0:
        return 0.0
    safe_avgdl = avgdl if avgdl > 0.0 else 1.0
    norm = 1.0 - b + b * (dl / safe_avgdl)
    return idf * ((tf * (_BM25_K1 + 1.0)) / (tf + _BM25_K1 * norm))


class PluginSearchIndex:
    """In-memory multi-field BM25 inverted index for public plugins."""

    def __init__(self, plugins: Iterable[Mapping[str, Any]]) -> None:
        self._docs: list[_IndexedDoc] = []
        self._postings: dict[str, set[int]] = {}
        self._doc_freq: dict[str, int] = {}
        ascii_vocab: set[str] = set()
        length_sums: dict[str, int] = {spec.key: 0 for spec in _SEARCH_FIELDS}

        for doc_index, plugin in enumerate(plugins):
            extracted = _extract_plugin_field_texts(plugin)
            raw_texts = {
                "display_name": extracted["display_name"],
                "name": extracted["name"],
                "tags": extracted["tags_text"],
                "short_desc": extracted["short_desc"],
                "author": extracted["author"],
                "category": extracted["category_text"],
                "desc": extracted["desc"],
            }

            fields: dict[str, _IndexedField] = {}
            doc_terms: set[str] = set()
            for spec in _SEARCH_FIELDS:
                tf, length = tokenize_document_text(raw_texts[spec.key], spec.max_chars)
                fields[spec.key] = _IndexedField(tf=tf, length=length)
                length_sums[spec.key] += length
                for term in tf:
                    doc_terms.add(term)
                    if _ASCII_PREFIX_CANDIDATE_RE.match(term):
                        ascii_vocab.add(term)

            for term in doc_terms:
                self._doc_freq[term] = self._doc_freq.get(term, 0) + 1
                self._postings.setdefault(term, set()).add(doc_index)

            tags_lower = tuple(tag.lower() for tag in extracted["tags"])
            public_texts_lower = tuple(text.lower() for text in raw_texts.values() if text)

            self._docs.append(
                _IndexedDoc(
                    doc_index=doc_index,
                    plugin_id=extracted["plugin_id"],
                    category=extracted["category"],
                    fields=fields,
                    display_name_lower=extracted["display_name"].lower(),
                    name_lower=extracted["raw_name"].lower(),
                    id_lower=extracted["raw_id"].lower(),
                    tags_lower=tags_lower,
                    public_texts_lower=public_texts_lower,
                )
            )

        self._total_docs = len(self._docs)
        self._avg_lengths: dict[str, float] = {
            spec.key: (length_sums[spec.key] / self._total_docs if self._total_docs else 1.0)
            for spec in _SEARCH_FIELDS
        }
        self._ascii_vocab = tuple(sorted(ascii_vocab))

    def _term_idf(self, term: str) -> float:
        df = self._doc_freq.get(term, 0)
        if df <= 0:
            return 0.0
        return math.log(1.0 + (self._total_docs - df + 0.5) / (df + 0.5))

    def _prefix_candidates(self, prefix: str) -> tuple[str, ...]:
        if not _ASCII_PREFIX_CANDIDATE_RE.match(prefix):
            return ()
        idx = bisect.bisect_left(self._ascii_vocab, prefix)
        candidates: list[str] = []
        vocab_len = len(self._ascii_vocab)
        while idx < vocab_len and len(candidates) < MAX_PREFIX_EXPANSIONS:
            word = self._ascii_vocab[idx]
            if not word.startswith(prefix):
                break
            if word != prefix:
                candidates.append(word)
            idx += 1
        return tuple(candidates)

    def _score_term(
        self,
        doc: _IndexedDoc,
        term: str,
        term_weight: float,
        prefix_candidates: tuple[str, ...],
    ) -> float:
        total = 0.0
        exact_idf = self._term_idf(term)
        for spec in _SEARCH_FIELDS:
            field = doc.fields[spec.key]
            avgdl = self._avg_lengths[spec.key]
            exact_tf = field.tf.get(term, 0)
            if exact_tf > 0 and exact_idf > 0.0:
                total += (
                    spec.weight
                    * term_weight
                    * _bm25_term_score(exact_tf, field.length, avgdl, exact_idf, spec.b)
                )
                continue

            if prefix_candidates:
                best_prefix = 0.0
                for candidate in prefix_candidates:
                    prefix_tf = field.tf.get(candidate, 0)
                    if prefix_tf <= 0:
                        continue
                    score = _bm25_term_score(
                        prefix_tf, field.length, avgdl, self._term_idf(candidate), spec.b
                    )
                    if score > best_prefix:
                        best_prefix = score
                if best_prefix > 0.0:
                    total += spec.weight * term_weight * _PREFIX_DISCOUNT * best_prefix
        return total

    def search(
        self,
        raw_query: str,
        *,
        category: str = "",
        ranking_scores: Mapping[str, float] | None = None,
    ) -> list[dict[str, Any]]:
        normalized_query = str(raw_query or "").strip()[:MAX_QUERY_LENGTH].lower()
        if not normalized_query or self._total_docs == 0:
            return []

        raw_category = str(category or "").strip()
        filter_category = (
            normalize_search_category(raw_category)
            if raw_category and raw_category.lower() != "all"
            else ""
        )

        raw_clauses = [part for part in normalized_query.split() if part][:MAX_QUERY_CLAUSES]
        clause_direct_terms = [tokenize_query_clause(clause) for clause in raw_clauses]

        all_direct_terms: set[str] = set()
        for terms in clause_direct_terms:
            all_direct_terms.update(terms)

        if not all_direct_terms:
            fallback_scored: list[tuple[float, int, str]] = []
            for doc in self._docs:
                if filter_category and doc.category != filter_category:
                    continue
                if doc.plugin_id and any(
                    normalized_query in text for text in doc.public_texts_lower
                ):
                    score = 1.0
                    if ranking_scores is not None:
                        score *= ranking_search_multiplier(ranking_scores.get(doc.plugin_id, 0.0))
                    fallback_scored.append((score, doc.doc_index, doc.plugin_id))
            fallback_scored.sort(key=lambda item: (-item[0], item[1]))
            return [
                {"id": plugin_id, "score": round(score, 4)}
                for score, _, plugin_id in fallback_scored
            ]

        prefix_lookup: dict[str, tuple[str, ...]] = {}
        clause_specs: list[tuple[list[str], list[str]]] = []
        candidate_indices: set[int] = set()

        for clause, direct_terms in zip(raw_clauses, clause_direct_terms, strict=True):
            synonyms: list[str] = []
            seen_syn: set[str] = set()
            for term in direct_terms:
                if term not in prefix_lookup:
                    candidates = self._prefix_candidates(term)
                    prefix_lookup[term] = candidates
                    for cand in candidates:
                        candidate_indices.update(self._postings.get(cand, ()))
                candidate_indices.update(self._postings.get(term, ()))
                for peer in _SYNONYM_LOOKUP.get(term, ()):
                    if peer not in all_direct_terms and peer not in seen_syn:
                        seen_syn.add(peer)
                        synonyms.append(peer)
                        candidate_indices.update(self._postings.get(peer, ()))
            for peer in _SYNONYM_LOOKUP.get(clause, ()):
                if peer not in all_direct_terms and peer not in seen_syn:
                    seen_syn.add(peer)
                    synonyms.append(peer)
                    candidate_indices.update(self._postings.get(peer, ()))
            if direct_terms or synonyms:
                clause_specs.append((direct_terms, synonyms))

        if not candidate_indices or not clause_specs:
            return []

        scored: list[tuple[float, int, str]] = []
        clause_count = len(clause_specs)

        for doc_index in candidate_indices:
            doc = self._docs[doc_index]
            if not doc.plugin_id:
                continue
            if filter_category and doc.category != filter_category:
                continue

            total_score = 0.0
            matched_clauses = 0
            direct_matched_clauses = 0

            for direct_terms, synonym_terms in clause_specs:
                clause_direct = 0.0
                for term in direct_terms:
                    clause_direct += self._score_term(
                        doc, term, _DIRECT_TERM_WEIGHT, prefix_lookup.get(term, ())
                    )

                clause_synonym = 0.0
                for term in synonym_terms:
                    clause_synonym += self._score_term(doc, term, _SYNONYM_TERM_WEIGHT, ())

                if clause_direct > 0.0 or clause_synonym > 0.0:
                    matched_clauses += 1
                if clause_direct > 0.0:
                    direct_matched_clauses += 1
                total_score += clause_direct + clause_synonym

            if total_score <= 0.0:
                continue

            if clause_count > 1:
                total_score *= 1.0 + 0.5 * (matched_clauses / clause_count)
            if direct_matched_clauses == clause_count:
                total_score *= 1.25

            if len(normalized_query) >= 2:
                if doc.display_name_lower == normalized_query:
                    total_score += 5.0
                elif normalized_query in doc.display_name_lower:
                    total_score += 3.0

                if normalized_query == doc.name_lower or normalized_query == doc.id_lower:
                    total_score += 4.5
                elif normalized_query in doc.name_lower or normalized_query in doc.id_lower:
                    total_score += 2.5

                if any(tag == normalized_query for tag in doc.tags_lower):
                    total_score += 2.0
                elif any(normalized_query in tag for tag in doc.tags_lower):
                    total_score += 1.0

            if ranking_scores is not None:
                total_score *= ranking_search_multiplier(ranking_scores.get(doc.plugin_id, 0.0))

            scored.append((total_score, doc.doc_index, doc.plugin_id))

        scored.sort(key=lambda item: (-item[0], item[1]))
        return [{"id": plugin_id, "score": round(score, 4)} for score, _, plugin_id in scored]
