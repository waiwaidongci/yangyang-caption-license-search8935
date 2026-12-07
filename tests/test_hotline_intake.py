from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import intake, workflow
from service.errors import ServiceError
from tests.caption_fixture import CaptionCase, permission


class HotlineCase(CaptionCase):
    """Films are separated by the subtitle languages that may be delivered."""

    def film(self, name, languages, revision=1, quality=90, grant=True):
        for language in languages:
            asset = f"{name}-{language}"
            record = workflow.stage(self.db, {
                "asset": asset, "film": name, "language": language, "script": "latin",
                "source": "archive", "cue_count": 40, "quality": quality,
                "checksum": chr(96 + revision) * 64,
            })
            workflow.publish(self.db, {"asset": asset, "revision": record["revision"]})
            workflow.labels(self.db, {"asset": asset, "titles": [
                {"locale": "en", "title": f"Reef {language}"},
            ]})
            if grant:
                workflow.record_permission(self.db, permission(
                    grant_id=f"{asset}-grant", asset=asset, revision=record["revision"],
                ))
        return self

    def call(self, **kwargs):
        return {"query": "reef", "locale": "en", "region": "CA", "purpose": "screening",
                "start": "2027-02-04", "end": "2027-02-06", "call_id": "call-1", **kwargs}


class HotlinePlanTests(HotlineCase):
    def test_plan_order_is_kept_when_it_neither_recognizes_more_nor_transfers_less(self):
        self.film("film1", ["fr"]).film("film2", ["es"])
        opened = intake.open_call(self.db, self.call())
        self.assertEqual(opened["questions"], ["fr", "es"])
        self.assertFalse(opened["plan_evidence"]["replaced"])

    def test_dominating_plan_replaces_connection_search_order(self):
        self.film("film1", ["fr"]).film("film2", ["fr", "es"]).film("film3", ["fr", "es", "de"])
        opened = intake.open_call(self.db, self.call())
        evidence = opened["plan_evidence"]
        self.assertTrue(evidence["replaced"])
        self.assertEqual(evidence["chosen"], ["de", "es"])
        self.assertEqual(evidence["baseline_outcome"]["recognized"], 1)
        self.assertEqual(evidence["chosen_outcome"]["recognized"], 3)
        self.assertEqual(evidence["chosen_outcome"]["transfers"], 0)

    def test_never_more_than_two_questions(self):
        self.film("film1", ["fr", "es", "de"]).film("film2", ["fr", "es", "de"])
        opened = intake.open_call(self.db, self.call(max_questions=2))
        self.assertLessEqual(len(opened["questions"]), 2)


class HotlineConversationTests(HotlineCase):
    def test_single_candidate_is_named_without_a_question(self):
        self.film("film1", ["fr"])
        opened = intake.open_call(self.db, self.call())
        self.assertEqual(opened["status"], "identified")
        self.assertEqual(opened["identified_film"], "film1")
        self.assertIsNone(opened["next_question"])

    def test_answers_are_asked_one_at_a_time_and_only_one_film_is_named(self):
        self.film("film1", ["fr"]).film("film2", ["es"]).film("film3", ["fr", "es"])
        opened = intake.open_call(self.db, self.call())
        self.assertEqual(opened["status"], "open")
        self.assertEqual(opened["next_question"], "fr")
        first = intake.answer_call(self.db, {**self.call(), "question": 1, "answer": "yes",
                                             "seat": "desk-1"})
        self.assertEqual(first["questions"], ["fr", "es"])
        self.assertEqual(first["next_question"], "es")
        self.assertEqual(first["status"], "open")
        last = intake.answer_call(self.db, {**self.call(), "question": 2, "answer": "yes",
                                            "seat": "desk-1"})
        self.assertEqual(last["status"], "identified")
        self.assertEqual(last["identified_film"], "film3")
        self.assertIsNone(last["next_question"])

    def test_retry_does_not_consume_the_second_question(self):
        self.film("film1", ["fr"]).film("film2", ["es"]).film("film3", ["fr", "es"])
        intake.open_call(self.db, self.call())
        first = intake.answer_call(self.db, {**self.call(), "question": 1, "answer": "yes"})
        self.assertEqual(first["next_question"], "es")
        retry = intake.answer_call(self.db, {**self.call(), "question": 1, "answer": "yes"})
        self.assertFalse(retry["recorded"])
        second = intake.answer_call(self.db, {**self.call(), "question": 2, "answer": "yes"})
        self.assertEqual(second["status"], "identified")
        self.assertEqual(len(second["answers"]), 2)

    def test_more_than_one_remaining_film_is_transferred(self):
        self.film("film1", ["fr"]).film("film2", ["fr"])
        opened = intake.open_call(self.db, self.call(max_questions=1))
        self.assertEqual(opened["questions"], ["fr"])
        finished = intake.answer_call(self.db, {**self.call(), "question": 1, "answer": "yes"})
        self.assertEqual(finished["status"], "transfer")
        self.assertEqual(finished["reason"], "multiple_films_remain")
        self.assertIsNone(finished["identified_film"])

    def test_no_language_answer_that_matches_no_film_transfers(self):
        self.film("film1", ["fr"]).film("film2", ["fr"])
        intake.open_call(self.db, self.call())
        finished = intake.answer_call(self.db, {**self.call(), "question": 1, "answer": "no"})
        self.assertEqual((finished["status"], finished["reason"]),
                         ("transfer", "no_matching_film"))

    def test_answers_must_follow_the_planned_language(self):
        self.film("film1", ["fr"]).film("film2", ["es"])
        intake.open_call(self.db, self.call())
        with self.assertRaisesRegex(ValueError, "language"):
            intake.answer_call(self.db, {**self.call(), "question": 1, "answer": "yes",
                                         "language": "es"})
        with self.assertRaisesRegex(ValueError, "order"):
            intake.answer_call(self.db, {**self.call(), "question": 2, "answer": "yes"})

    def test_answers_can_be_spoken_yes_or_no_in_chinese(self):
        self.film("film1", ["fr"]).film("film2", ["es"])
        intake.open_call(self.db, self.call())
        answered = intake.answer_call(self.db, {**self.call(), "question": 1, "answer": "是"})
        self.assertEqual(answered["answers"][0]["answer"], "yes")
        self.assertEqual(answered["status"], "identified")

    def test_bad_answers_are_rejected(self):
        self.film("film1", ["fr"]).film("film2", ["es"])
        intake.open_call(self.db, self.call())
        for value in ("maybe", 1, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                intake.answer_call(self.db, {**self.call(), "question": 1, "answer": value})


class HotlineWithdrawalTests(HotlineCase):
    def test_withdrawal_after_connection_still_recognizes_by_original_languages(self):
        self.film("film1", ["fr"]).film("film2", ["es"])
        opened = intake.open_call(self.db, self.call())
        self.assertEqual(opened["questions"], ["fr", "es"])
        workflow.revoke_permission(self.db, {"grant_id": "film1-fr-grant", "expected_version": 1,
                                             "reference": "withdrawn mid-call"})
        answered = intake.answer_call(self.db, {**self.call(), "question": 1, "answer": "yes"})
        self.assertEqual(answered["status"], "identified")
        self.assertEqual(answered["identified_film"], "film1")

    def test_readback_names_the_film_and_reports_current_claimability(self):
        self.film("film1", ["fr"]).film("film2", ["es"])
        intake.open_call(self.db, self.call())
        intake.answer_call(self.db, {**self.call(), "question": 1, "answer": "yes"})
        before = intake.readback_call(self.db, {"call_id": "call-1"})
        self.assertEqual(before["identified_film"], "film1")
        self.assertTrue(before["claimable"])
        self.assertEqual(before["claimable_languages"], ["fr"])
        workflow.revoke_permission(self.db, {"grant_id": "film1-fr-grant", "expected_version": 1,
                                             "reference": "withdrawn mid-call"})
        after = intake.readback_call(self.db, {"call_id": "call-1"})
        self.assertTrue(after["recognized"])
        self.assertEqual(after["identified_film"], "film1")
        self.assertEqual(after["subtitle_languages"], ["fr"])
        self.assertFalse(after["claimable"])
        self.assertEqual(after["claim_reason"], "no_active_grant_for_window")

    def test_readback_does_not_claim_a_film_whose_revision_was_replaced(self):
        self.film("film1", ["fr"]).film("film2", ["es"])
        intake.open_call(self.db, self.call())
        intake.answer_call(self.db, {**self.call(), "question": 1, "answer": "yes"})
        workflow.stage(self.db, {
            "asset": "film1-fr", "film": "film1", "language": "fr", "script": "latin",
            "source": "archive", "cue_count": 41, "quality": 91, "checksum": "b" * 64,
            "base_revision": 1,
        })
        workflow.publish(self.db, {"asset": "film1-fr", "revision": 2, "expected_active": 1})
        readback = intake.readback_call(self.db, {"call_id": "call-1"})
        self.assertEqual(readback["identified_film"], "film1")
        self.assertEqual(readback["claim_reason"], "revision_changed")

    def test_readback_of_transfer_does_not_claim_a_film(self):
        self.film("film1", ["fr"]).film("film2", ["fr"])
        intake.open_call(self.db, self.call(max_questions=1))
        intake.answer_call(self.db, {**self.call(), "question": 1, "answer": "yes"})
        readback = intake.readback_call(self.db, {"call_id": "call-1"})
        self.assertEqual(readback["status"], "transfer")
        self.assertFalse(readback["recognized"])
        self.assertIsNone(readback["identified_film"])


class HotlineReplayTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "hotline.sqlite"
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS, ())

    def data(self, **kwargs):
        return {"query": "reef", "locale": "en", "region": "CA", "purpose": "screening",
                "start": "2027-02-04", "end": "2027-02-06", "call_id": "call-1", **kwargs}

    def prepare(self):
        self.app.dispatch("stage-caption", {
            "asset": "film1-fr", "film": "film1", "language": "fr", "script": "latin",
            "source": "archive", "cue_count": 40, "quality": 90, "checksum": "a" * 64})
        self.app.dispatch("publish-caption", {"asset": "film1-fr", "revision": 1})
        self.app.dispatch("add-titles", {"asset": "film1-fr", "titles": [
            {"locale": "en", "title": "Reef fr"}]})
        self.app.dispatch("stage-caption", {
            "asset": "film2-es", "film": "film2", "language": "es", "script": "latin",
            "source": "archive", "cue_count": 40, "quality": 90, "checksum": "b" * 64})
        self.app.dispatch("publish-caption", {"asset": "film2-es", "revision": 1})
        self.app.dispatch("add-titles", {"asset": "film2-es", "titles": [
            {"locale": "en", "title": "Reef es"}]})
        for asset in ("film1-fr", "film2-es"):
            self.app.dispatch("record-permission", permission(grant_id=f"{asset}-grant", asset=asset))
        self.app.dispatch("hotline-open", self.data())

    def test_retried_same_answer_is_not_asked_twice(self):
        self.prepare()
        first, _ = self.app.dispatch("hotline-answer", self.data(
            question=1, answer="yes", seat="desk-1"), "retry-1")
        retry, replayed = self.app.dispatch("hotline-answer", self.data(
            question=1, answer="yes", seat="desk-1"), "retry-1")
        self.assertEqual((first.pop("recorded"), retry.pop("recorded")), (True, False))
        self.assertEqual(first, retry)
        self.assertEqual(replayed, False)
        self.assertEqual(len(self.app.dispatch("hotline-readback", {"call_id": "call-1"})[0]
                             ["answers"]), 1)

    def test_same_answer_from_both_seats_counts_once(self):
        self.prepare()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                lambda seat: self.app.dispatch("hotline-answer", self.data(
                    question=1, answer="yes", seat=seat), f"seat-{seat}"),
                ("desk-1", "desk-2"),
            ))
        recorded = [body["recorded"] for body, _ in results]
        self.assertEqual(sorted(recorded), [False, True])
        readback = self.app.dispatch("hotline-readback", {"call_id": "call-1"})[0]
        self.assertEqual(len(readback["answers"]), 1)
        self.assertIn(readback["answers"][0]["seat"], {"desk-1", "desk-2"})

    def test_reopening_a_call_returns_the_snapshot_it_started_with(self):
        self.prepare()
        again = self.app.dispatch("hotline-open", self.data())[0]
        self.assertEqual(again["questions"], ["fr", "es"])
        self.assertEqual(again["candidate_count"], 2)
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("hotline-open", self.data(region="US"))
        self.assertEqual(caught.exception.status, 422)

    def test_reopening_reuses_the_connection_snapshot_after_a_withdrawal(self):
        self.prepare()
        self.app.dispatch("revoke-permission", {"grant_id": "film2-es-grant", "expected_version": 1,
                                                "reference": "withdrawn"})
        again = self.app.dispatch("hotline-open", self.data())[0]
        self.assertEqual(again["candidate_count"], 2)
        self.assertEqual(again["questions"], ["fr", "es"])


    def test_more_than_two_questions_are_refused(self):
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("hotline-open", self.data(max_questions=3))
        self.assertEqual(caught.exception.status, 422)

    def test_conflicting_answers_from_two_seats_are_rejected(self):
        self.prepare()
        self.app.dispatch("hotline-answer", self.data(question=1, answer="yes"), "desk-1")
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("hotline-answer", self.data(question=1, answer="no"), "desk-2")
        self.assertEqual(caught.exception.status, 409)


if __name__ == "__main__":
    unittest.main()
