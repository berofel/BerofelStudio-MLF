"""Centralidade LexRank, LSA truncada e vizinhança de redundância."""

from collections import Counter, defaultdict
from math import log, sqrt
from random import Random


def _normalized(vector):
    norm = sqrt(sum(value * value for value in vector.values()))
    return {key: value / norm for key, value in vector.items()} if norm else {}


def _dot(left, right):
    return sum(value * right.get(key, 0.0) for key, value in left.items())


def _tfidf(documents):
    df = Counter()
    for words in documents:
        df.update(set(words))
    count = len(documents)
    idf = {word: 1 + log((1 + count) / (1 + frequency)) for word, frequency in df.items()}
    return [_normalized({word: (1 + log(freq)) * idf[word] for word, freq in Counter(words).items()})
            for words in documents], df


def _neighbors(vectors, df, check_cancel):
    postings = defaultdict(list)
    for index, vector in enumerate(vectors):
        if index % 128 == 0:
            check_cancel()
        for word in vector:
            if df[word] > 1:
                postings[word].append(index)
    for word, indices in postings.items():
        if len(indices) > 64:
            postings[word] = [indices[point * (len(indices) - 1) // 15] for point in range(16)]
    graph = [dict() for _ in vectors]
    for index, vector in enumerate(vectors):
        if index % 64 == 0:
            check_cancel()
        candidates = set(range(max(0, index - 3), min(len(vectors), index + 4)))
        candidates.discard(index)
        terms = sorted(vector, key=lambda word: (-vector[word], word))[:12]
        for word in terms:
            candidates.update(postings.get(word, ()))
        candidates.discard(index)
        hits = [(_dot(vector, vectors[other]), other) for other in sorted(candidates)]
        for similarity, other in sorted(hits, key=lambda item: (-item[0], item[1]))[:10]:
            if similarity >= .10:
                graph[index][other] = similarity
                graph[other][index] = similarity
    return graph


def _lexrank(graph, check_cancel):
    count = len(graph)
    if not count:
        return []
    ranks = [1 / count] * count
    totals = [sum(edges.values()) for edges in graph]
    for _ in range(32):
        check_cancel()
        dangling = sum(rank for rank, total in zip(ranks, totals) if not total)
        next_ranks = [(0.15 + 0.85 * dangling) / count] * count
        for index, links in enumerate(graph):
            if totals[index]:
                scale = .85 * ranks[index] / totals[index]
                for other, weight in links.items():
                    next_ranks[other] += scale * weight
        delta = sum(abs(left - right) for left, right in zip(ranks, next_ranks))
        ranks = next_ranks
        if delta < 1e-7:
            break
    top = max(ranks)
    return [value / top for value in ranks]


def _unit(values):
    norm = sqrt(sum(value * value for value in values))
    return [value / norm for value in values] if norm > 1e-12 else []


def _orthogonal(vector, basis):
    for axis in basis:
        dot = sum(value * coefficient for value, coefficient in zip(vector, axis))
        vector = [value - dot * coefficient for value, coefficient in zip(vector, axis)]
    return _unit(vector)


def _lsa(vectors, df, rank, check_cancel):
    # Iteração de potência em AᵀA sem materializar a matriz densa.
    terms = sorted((word for word in df if df[word] > 1), key=lambda word: (-df[word], word))[:256]
    if not rank or len(terms) < 2 or len(vectors) < 3:
        return [()] * len(vectors), [0.0] * len(vectors)
    index_by_term = {word: index for index, word in enumerate(terms)}
    rows = [tuple((index_by_term[word], weight) for word, weight in vector.items() if word in index_by_term)
            for vector in vectors]
    rng = Random(435)
    basis, coordinates = [], []
    for _ in range(min(rank, len(terms), len(vectors))):
        axis = _orthogonal([rng.uniform(-1, 1) for _ in terms], basis)
        for _ in range(10):
            check_cancel()
            if not axis:
                break
            projection = [sum(axis[index] * weight for index, weight in row) for row in rows]
            next_axis = [0.0] * len(terms)
            for row, projected in zip(rows, projection):
                for index, weight in row:
                    next_axis[index] += projected * weight
            axis = _orthogonal(next_axis, basis)
        if not axis:
            break
        basis.append(axis)
        coordinates.append([sum(axis[index] * weight for index, weight in row) for row in rows])
    if not coordinates:
        return [()] * len(vectors), [0.0] * len(vectors)
    projections = list(zip(*coordinates))
    return ([tuple(_unit(row)) for row in projections],
            [min(1.0, sqrt(sum(value * value for value in row))) for row in projections])


def metrics(documents, lsa_rank, check_cancel):
    vectors, frequencies = _tfidf(documents)
    graph = _neighbors(vectors, frequencies, check_cancel)
    rank = _lexrank(graph, check_cancel)
    latent, energy = _lsa(vectors, frequencies, lsa_rank, check_cancel)
    # A LSA também compara trechos próximos ou pares curtos sem token idêntico.
    links = [dict(edges) for edges in graph]
    if any(latent):
        size = len(vectors)
        for index, row in enumerate(latent):
            if index % 64 == 0:
                check_cancel()
            if not row:
                continue
            if size <= 128:
                candidates = set(range(index + 1, size))
            else:
                candidates = set(links[index]) | set(range(index + 1, min(index + 9, size)))
            for other in sorted(item for item in candidates if item > index):
                other_row = latent[other]
                lexical = links[index].get(other, 0.0)
                semantic = max(0.0, sum(a * b for a, b in zip(row, other_row)))
                # Sem lastro lexical, aproximação latente tem influência limitada.
                similarity = max(lexical, .66 * lexical + .34 * semantic)
                if similarity >= .16:
                    links[index][other] = similarity
                    links[other][index] = similarity
    return rank, energy, links, max((len(vector) for vector in latent), default=0)
