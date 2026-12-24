"""An answer the server accepts must be in the score, whatever overlaps with End Test."""

from unittest.mock import patch

import routers.session_answers as session_answers_router
import routers.sessions as sessions_router

from .base import SessionsBaseTestCase


class EndQuizRaceTest(SessionsBaseTestCase):
    def setUp(self):
        super().setUp()
        self.session_id = self.timed_quiz_session["_id"]
        self._event("start-quiz")

    def _event(self, event, **extra):
        return self.client.patch(
            f"/sessions/{self.session_id}", json={"event": event, **extra}
        )

    def _stored(self):
        return self.db.sessions.find_one({"_id": self.session_id})

    def _set(self, **fields):
        self.db.sessions.update_one({"_id": self.session_id}, {"$set": fields})

    def test_answer_landing_while_end_quiz_scores_is_counted(self):
        real, calls = sessions_router.compute_session_metrics, []

        def answer_lands_during_scoring(session, quiz):
            metrics = real(session, quiz)
            if not calls:
                self._set(**{"session_answers.1.answer": [0, 2]})  # graded, correct
            calls.append(1)
            return metrics

        with patch.object(
            sessions_router, "compute_session_metrics", answer_lands_during_scoring
        ):
            response = self._event("end-quiz")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(calls), 2)
        self.assertEqual(response.json()["metrics"]["total_answered"], 1)
        self.assertEqual(self._stored()["metrics"]["total_answered"], 1)

    def test_end_quiz_still_ends_if_writes_never_stop(self):
        real, calls = sessions_router.compute_session_metrics, []

        def always_racing(session, quiz):
            calls.append(1)
            self._set(**{"session_answers.0.time_spent": len(calls)})
            return real(session, quiz)

        with patch.object(sessions_router, "compute_session_metrics", always_racing):
            response = self._event("end-quiz")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(calls), sessions_router._END_QUIZ_ATTEMPTS)
        self.assertTrue(self._stored()["has_quiz_ended"])

    def _end_during(self, module):
        """Mark the attempt ended between the endpoint's read and its write."""
        real = module.validate_answer_update_bounds

        def ends_here(*args, **kwargs):
            self._set(has_quiz_ended=True)
            return real(*args, **kwargs)

        return patch.object(module, "validate_answer_update_bounds", ends_here)

    def test_batch_answers_refused_if_quiz_ends_before_the_write(self):
        with self._end_during(session_answers_router):
            response = self.client.patch(
                f"/session_answers/{self.session_id}/update-multiple-answers",
                json=[[0, {"answer": [0]}]],
            )
        self.assertEqual(response.status_code, 409)
        self.assertIsNone(self._stored()["session_answers"][0]["answer"])

    def test_heartbeat_answers_refused_if_quiz_ends_before_the_write(self):
        with self._end_during(sessions_router):
            response = self._event("dummy-event", answer_updates=[[0, {"answer": [0]}]])
        self.assertEqual(response.status_code, 409)
        self.assertIsNone(self._stored()["session_answers"][0]["answer"])

    def test_bare_heartbeat_after_end_is_still_accepted(self):
        self._event("end-quiz")
        self.assertEqual(self._event("dummy-event").status_code, 200)
