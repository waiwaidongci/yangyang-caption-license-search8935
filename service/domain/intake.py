"""Telephone film-ordering: title lookup, language questions, and readback.

A call is opened with a title search.  The matching films and the subtitle
languages that are authorized *when the call connects* are snapshotted.  The
operator asks about one language at a time (at most two questions), listens to
the answer, and then asks the next.  A film is only named to the caller when a
single candidate remains; every other outcome is transferred to a human.

The question order is chosen so that a plan which recognizes more films
without costing more transfers, or costs fewer transfers without recognizing
fewer films, replaces the connection-time search order.  Recognition always
uses the connection snapshot: a permission withdrawn in the middle of the
call cannot erase an answer already heard.  Readback names the recognized
film and separately reports whether its subtitles can still be claimed now.
"""
from dataclasses import dataclass
from itertools import permutations
import json

from ..errors import ServiceError
from . import catalog, retrieval, rights

DDL = (
    """CREATE TABLE IF NOT EXISTS intake_call(
        call_id TEXT PRIMARY KEY,
        query TEXT NOT NULL,
        locale TEXT NOT NULL,
        fallback_locale TEXT,
        region TEXT NOT NULL,
        purpose TEXT NOT NULL,
        start TEXT NOT NULL,
        end TEXT NOT NULL,
        max_questions INTEGER NOT NULL,
        plan TEXT NOT NULL,
        plan_evidence TEXT NOT NULL,
        status TEXT NOT NULL,
        reason TEXT,
        identified_film TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS intake_candidate(
        call_id TEXT NOT NULL REFERENCES intake_call(call_id),
        position INTEGER NOT NULL,
        film TEXT NOT NULL,
        title TEXT NOT NULL,
        languages TEXT NOT NULL,
        assets TEXT NOT NULL,
        PRIMARY KEY(call_id,position),
        UNIQUE(call_id,film)
    )""",
    """CREATE TABLE IF NOT EXISTS intake_answer(
        call_id TEXT NOT NULL REFERENCES intake_call(call_id),
        question INTEGER NOT NULL,
        language TEXT NOT NULL,
        answer TEXT NOT NULL,
        seat TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(call_id,question)
    )""",
)


@dataclass(frozen=True)
class Candidate:
    film: str
    title: str
    languages: tuple[str, ...]
    assets: tuple[dict, ...]


@dataclass(frozen=True)
class Outcome:
    recognized: frozenset
    transfers: int
    leaves: int


def answer_text(value):
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, str):
        label = value.strip().casefold()
        if label in {"yes", "是"}:
            return "yes"
        if label in {"no", "否"}:
            return "no"
    raise ValueError("Answer must be yes or no")


def _candidates(db, search_data):
    matches = retrieval.search(db, search_data)["matches"]
    grouped = {}
    order = []
    for match in matches:
        film = match["film"]
        if film not in grouped:
            grouped[film] = {"film": film, "title": match["evidence"]["title"],
                             "languages": [], "assets": []}
            order.append(film)
        group = grouped[film]
        language = match["subtitle_language"]
        if language not in group["languages"]:
            group["languages"].append(language)
        group["assets"].append({"asset": match["asset"], "language": language,
                                "revision": match["revision"], "title": match["evidence"]["title"]})
    return [Candidate(grouped[film]["film"], grouped[film]["title"],
                      tuple(grouped[film]["languages"]), tuple(grouped[film]["assets"]))
            for film in order], matches


def _walk(candidates, plan, index=0):
    if len(candidates) == 1:
        return frozenset({candidates[0].film}), 0, 1
    if not candidates or index >= len(plan):
        return frozenset(), 1, 1
    language = plan[index]
    yes = [candidate for candidate in candidates if language in candidate.languages]
    no = [candidate for candidate in candidates if language not in candidate.languages]
    yes_recognized, yes_transfers, yes_leaves = _walk(yes, plan, index + 1)
    no_recognized, no_transfers, no_leaves = _walk(no, plan, index + 1)
    return (yes_recognized | no_recognized, yes_transfers + no_transfers,
            yes_leaves + no_leaves)


def measure(candidates, plan):
    recognized, transfers, leaves = _walk(list(candidates), tuple(plan))
    return Outcome(recognized, transfers, leaves)


def _dominates(challenger, baseline):
    more = len(challenger.recognized) > len(baseline.recognized)
    fewer = challenger.transfers < baseline.transfers
    return ((more and challenger.transfers <= baseline.transfers)
            or (fewer and len(challenger.recognized) >= len(baseline.recognized)))


def choose_plan(candidates, baseline, max_questions):
    """Return a plan and its evidence, keeping the baseline unless dominated."""
    pool = sorted({language for candidate in candidates for language in candidate.languages})
    baseline = tuple(language for language in baseline if language in pool)[:max_questions]
    base = measure(candidates, baseline)
    best = None
    for length in range(1, min(max_questions, len(pool)) + 1):
        for plan in permutations(pool, length):
            outcome = measure(candidates, plan)
            if not _dominates(outcome, base):
                continue
            key = (-len(outcome.recognized), outcome.transfers, length, plan)
            if best is None or key < best[0]:
                best = (key, plan, outcome)
    chosen, outcome = (baseline, base) if best is None else (best[1], best[2])

    def describe(result):
        return {"recognized": len(result.recognized),
                "recognized_films": sorted(result.recognized),
                "transfers": result.transfers, "answer_paths": result.leaves}

    evidence = {"baseline": list(baseline), "baseline_outcome": describe(base),
                "chosen": list(chosen), "chosen_outcome": describe(outcome),
                "replaced": chosen != baseline}
    return list(chosen), evidence


def _load_candidates(db, call_id):
    rows = db.execute(
        "SELECT * FROM intake_candidate WHERE call_id=? ORDER BY position", (call_id,)
    ).fetchall()
    return [Candidate(row["film"], row["title"], tuple(json.loads(row["languages"])),
                      tuple(json.loads(row["assets"]))) for row in rows]


def _answers(db, call_id):
    return [dict(row) for row in db.execute(
        "SELECT question,language,answer,seat FROM intake_answer WHERE call_id=? ORDER BY question",
        (call_id,))]


def remaining(candidates, answers):
    current = list(candidates)
    for record in answers:
        language = record["language"]
        if record["answer"] == "yes":
            current = [candidate for candidate in current if language in candidate.languages]
        else:
            current = [candidate for candidate in current if language not in candidate.languages]
    return current


def _settle(candidates, plan, answers):
    current = remaining(candidates, answers)
    if len(current) == 1:
        return "identified", None, current[0]
    if not current:
        return "transfer", "no_matching_film", None
    if len(answers) >= len(plan):
        return "transfer", "multiple_films_remain", None
    return "open", None, None


def _parse(data):
    identifier = catalog.text(data["call_id"])
    max_questions = data.get("max_questions", 2)
    if type(max_questions) is not int or not 1 <= max_questions <= 2:
        raise ValueError("At most two language questions can be asked")
    if data.get("distinct_films"):
        raise ValueError("Film calls list every matching caption asset")
    request = retrieval.Request.parse({**data, "limit": data.get("limit", 50)})
    return identifier, max_questions, request


def _search_data(data, request):
    search_data = {"query": request.query, "locale": data.get("locale", "en"),
                   "fallback_locale": data.get("fallback_locale"),
                   "region": request.region, "purpose": request.purpose,
                   "start": str(request.start), "end": str(request.end),
                   "limit": request.limit}
    if request.subtitle is not None:
        search_data["subtitle"] = request.subtitle
    return search_data


def _snapshot(db, search_data, max_questions):
    candidates, matches = _candidates(db, search_data)
    baseline = list(dict.fromkeys(match["subtitle_language"] for match in matches))
    return candidates, *choose_plan(candidates, baseline, max_questions)


def _state(call_id, status, reason, film, next_question, candidates, plan, answers,
           evidence):
    return {"call_id": call_id, "status": status, "reason": reason,
            "identified_film": film, "next_question": next_question,
            "questions": list(plan), "candidate_count": len(candidates),
            "answers": [{"question": index + 1, "language": row["language"],
                         "answer": row["answer"], "seat": row["seat"]}
                        for index, row in enumerate(answers)],
            "plan_evidence": evidence}


def _load_call(db, identifier):
    row = db.execute("SELECT * FROM intake_call WHERE call_id=?", (identifier,)).fetchone()
    if row is None:
        raise ValueError("Call reference is unknown")
    return row


def open_call(db, data):
    identifier, max_questions, request = _parse(data)
    previous = db.execute("SELECT * FROM intake_call WHERE call_id=?", (identifier,)).fetchone()
    if previous:
        stored = (previous["query"], previous["locale"], previous["fallback_locale"],
                  previous["region"], previous["purpose"], previous["start"], previous["end"],
                  previous["max_questions"])
        fallback = data.get("fallback_locale")
        requested = (request.query, catalog.locale(data.get("locale", "en")),
                     catalog.locale(fallback) if fallback else None,
                     request.region, request.purpose, str(request.start), str(request.end),
                     max_questions)
        if stored != requested:
            raise ValueError("Call reference was opened for another search")
        # Reuse the connection-time snapshot; a later withdrawal must not shrink it.
        candidates = _load_candidates(db, identifier)
        plan = json.loads(previous["plan"])
        answers = _answers(db, identifier)
        status, reason, film = _settle(candidates, plan, answers)
        next_question = plan[len(answers)] if status == "open" else None
        return _state(identifier, status, reason, film.film if film else None, next_question,
                      candidates, plan, answers, json.loads(previous["plan_evidence"]))
    candidates, plan, evidence = _snapshot(db, _search_data(data, request), max_questions)
    db.execute(
        """INSERT INTO intake_call(call_id,query,locale,fallback_locale,region,purpose,
               start,end,max_questions,plan,plan_evidence,status,reason,identified_film)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (identifier, request.query, catalog.locale(data.get("locale", "en")),
         catalog.locale(data["fallback_locale"]) if data.get("fallback_locale") else None,
         request.region, request.purpose, str(request.start), str(request.end),
         max_questions, json.dumps(plan, sort_keys=True),
         json.dumps(evidence, sort_keys=True), "open", None, None),
    )
    for position, candidate in enumerate(candidates):
        db.execute("INSERT INTO intake_candidate VALUES(?,?,?,?,?,?)",
                   (identifier, position, candidate.film, candidate.title,
                    json.dumps(list(candidate.languages)), json.dumps(list(candidate.assets),
                                                                    sort_keys=True)))
    status, reason, film = _settle(candidates, plan, [])
    db.execute("UPDATE intake_call SET status=?,reason=?,identified_film=? WHERE call_id=?",
               (status, reason, film.film if film else None, identifier))
    next_question = plan[0] if status == "open" else None
    return _state(identifier, status, reason, film.film if film else None, next_question,
                  candidates, plan, [], evidence)


def _existing_answer(db, identifier, question):
    return db.execute("SELECT * FROM intake_answer WHERE call_id=? AND question=?",
                      (identifier, question)).fetchone()


def answer_call(db, data):
    identifier = catalog.text(data["call_id"])
    question = data["question"]
    if type(question) is not int or question < 1:
        raise ValueError("Question number must be a positive integer")
    answer = answer_text(data["answer"])
    seat = catalog.text(data["seat"], 32) if data.get("seat") is not None else None
    call = _load_call(db, identifier)
    plan = json.loads(call["plan"])
    if question > len(plan):
        raise ValueError("No question is planned at that position")
    language = plan[question - 1]
    if data.get("language") is not None and catalog.locale(data["language"]) != language:
        raise ValueError("Answer language does not match the planned question")
    candidates = _load_candidates(db, identifier)
    answers = _answers(db, identifier)
    existing = _existing_answer(db, identifier, question)
    if existing is not None:
        if existing["answer"] == answer:
            status, reason, film = _settle(candidates, plan, answers)
            next_question = plan[len(answers)] if status == "open" else None
            return {**_state(identifier, status, reason, film.film if film else None,
                             next_question, candidates, plan, answers,
                             json.loads(call["plan_evidence"])),
                    "recorded": False}
        raise ServiceError(409, "question_answered", "Question already answered differently")
    if question != len(answers) + 1:
        raise ValueError("Questions must be asked and answered in order")
    status, reason, film = _settle(candidates, plan, answers)
    if status != "open":
        raise ValueError("The call no longer takes another answer")
    db.execute("INSERT INTO intake_answer(call_id,question,language,answer,seat) VALUES(?,?,?,?,?)",
               (identifier, question, language, answer, seat))
    answers = _answers(db, identifier)
    status, reason, film = _settle(candidates, plan, answers)
    db.execute("UPDATE intake_call SET status=?,reason=?,identified_film=? WHERE call_id=?",
               (status, reason, film.film if film else None, identifier))
    next_question = plan[len(answers)] if status == "open" else None
    return {**_state(identifier, status, reason, film.film if film else None,
                     next_question, candidates, plan, answers, json.loads(call["plan_evidence"])),
            "recorded": True}


def _claimability(db, call, candidate):
    claims, reasons = [], []
    for asset in candidate.assets:
        current = catalog.revision_record(db, asset["asset"])
        if current is None or current.revision != asset["revision"]:
            reasons.append("revision_changed")
            continue
        decision = rights.decision(db, asset["asset"], asset["revision"],
                                   rights.region(call["region"]), rights.purpose(call["purpose"]),
                                   rights.day(call["start"]), rights.day(call["end"]))
        if decision["allowed"]:
            claims.append({"language": asset["language"], "asset": asset["asset"],
                           "revision": asset["revision"], "permission": decision["permission"]})
        else:
            reasons.append(decision["reason"])
    return claims, reasons


def readback_call(db, data):
    identifier = catalog.text(data["call_id"])
    call = _load_call(db, identifier)
    candidates = _load_candidates(db, identifier)
    answers = _answers(db, identifier)
    plan = json.loads(call["plan"])
    # Recognition is settled from the connection snapshot only, so a permission
    # withdrawn mid-call cannot erase the film the caller already described.
    status, reason, film = _settle(candidates, plan, answers)
    value = {"call_id": identifier, "status": status, "reason": reason,
             "recognized": film is not None,
             "identified_film": film.film if film else None,
             "matched_title": film.title if film else None,
             "answers": [{"question": index + 1, "language": row["language"],
                          "answer": row["answer"], "seat": row["seat"]}
                         for index, row in enumerate(answers)]}
    if film is not None:
        claims, reasons = _claimability(db, call, film)
        value["subtitle_languages"] = list(film.languages)
        value["claimable"] = bool(claims)
        value["claimable_languages"] = sorted({claim["language"] for claim in claims})
        value["permission"] = claims[0]["permission"] if claims else None
        value["claim_reason"] = "authorized" if claims else (reasons[0] if reasons else
                                                            "no_active_grant_for_window")
    else:
        value["subtitle_languages"] = []
        value["claimable"] = False
        value["claimable_languages"] = []
        value["permission"] = None
        value["claim_reason"] = "film_not_identified"
    return value
