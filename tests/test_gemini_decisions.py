"""Gemini Decisions hybrid classifier (opt-in), with every HTTP call mocked."""
import tests
import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

SOURCE = Path(__file__).resolve().parents[1] / 'Canvas Module Downloader'
if str(SOURCE) not in sys.path:
    sys.path.insert(0, str(SOURCE))
import llm_client
import organizer
import decisions_classifier as dc
from llm_client import ProviderError


def answers(role, confidence=0.95, answer_key=0.05, exam_paper=0.05):
    return {
        "role": {"type": "choice", "choice": role, "confidence": confidence, "probabilities": {role: confidence}},
        "answer_key": {"type": "noul", "noul": answer_key, "confidence": 0.9},
        "exam_paper": {"type": "noul", "noul": exam_paper, "confidence": 0.9},
    }


def ok_response(payload):
    response = Mock(status_code=200)
    response.json.return_value = {"answers": payload, "usage": {"total_output_tokens": 0}}
    return response


class QueryDecisionsTests(unittest.TestCase):
    def setUp(self):
        for target, value in (('get_gemini_api_key', 'synthetic-provider-key'), ('_wait_decisions_slot', None)):
            p = patch.object(llm_client, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def test_posts_decisions_request_and_redacts(self):
        with patch.object(llm_client._session, 'post', return_value=ok_response(answers('lecture'))) as post:
            result = llm_client.query_gemini_decisions(
                'Lecture 4\nContact student@example.invalid synthetic-provider-key', dc.QUESTIONS, {})
        self.assertEqual(result['role']['choice'], 'lecture')
        self.assertEqual(post.call_args.args[0], llm_client.GEMINI_DECISIONS_URL)
        body = post.call_args.kwargs['json']
        self.assertEqual(body['model'], 'gemini-decision-1')
        self.assertEqual(set(body['questions']), {'role', 'answer_key', 'exam_paper'})
        self.assertNotIn('student@example.invalid', body['input'])
        self.assertNotIn('synthetic-provider-key', body['input'])
        self.assertEqual(post.call_args.kwargs['headers']['x-goog-api-key'], 'synthetic-provider-key')

    def test_missing_answer_is_a_failure(self):
        partial = answers('lecture')
        del partial['exam_paper']
        with patch.object(llm_client._session, 'post', return_value=ok_response(partial)), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(ProviderError):
                llm_client.query_gemini_decisions('x', dc.QUESTIONS, {})

    def test_rejected_request_does_not_retry(self):
        response = Mock(status_code=400)
        response.json.return_value = {"error": {"code": "safety"}}
        with patch.object(llm_client._session, 'post', return_value=response) as post, \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(ProviderError):
                llm_client.query_gemini_decisions('x', dc.QUESTIONS, {})
        self.assertEqual(post.call_count, 1)

    def test_missing_key_fails_without_request(self):
        with patch.object(llm_client, 'get_gemini_api_key', return_value=''), \
                patch.object(llm_client._session, 'post') as post:
            with self.assertRaises(ProviderError):
                llm_client.query_gemini_decisions('x', dc.QUESTIONS, {})
        post.assert_not_called()


class DecideTests(unittest.TestCase):
    folders = organizer.DEFAULT_FOLDERS

    def test_confident_answer_maps_role_to_folder(self):
        result = dc.decide(answers('homework_solution', answer_key=0.9), self.folders, {}, 'hw3_key.pdf')
        self.assertIsNone(result['escalate'])
        self.assertEqual(result['folder'], 'Homework Solutions')

    def test_low_confidence_escalates(self):
        result = dc.decide(answers('lecture', confidence=0.5), self.folders, {}, 'notes.pdf')
        self.assertIn('low confidence', result['escalate'])

    def test_threshold_is_configurable(self):
        result = dc.decide(answers('lecture', confidence=0.5), self.folders,
                           {'gemini_decisions_threshold': 0.4}, 'notes.pdf')
        self.assertIsNone(result['escalate'])

    def test_answer_key_disagreement_escalates(self):
        self.assertTrue(dc.decide(answers('homework_solution', answer_key=0.1), self.folders, {}, 'x')['escalate'])
        self.assertTrue(dc.decide(answers('homework', answer_key=0.9), self.folders, {}, 'x')['escalate'])

    def test_exam_role_needs_exam_paper(self):
        self.assertTrue(dc.decide(answers('current_exam', exam_paper=0.2), self.folders, {}, 'x')['escalate'])
        self.assertIsNone(dc.decide(answers('current_exam', exam_paper=0.9), self.folders, {}, 'x')['escalate'])

    def test_earlier_term_exam_becomes_practice_in_code(self):
        config = {'course_term': 'Fall 2026'}
        result = dc.decide(answers('current_exam', exam_paper=0.9), self.folders, config, 'Midterm Spring 2025.pdf')
        self.assertEqual(result['role'], 'practice_exam')
        self.assertEqual(result['folder'], 'Exams And Quizzes/Practice Exams')
        same = dc.decide(answers('current_exam', exam_paper=0.9), self.folders, config, 'Midterm Fall 2026.pdf')
        self.assertEqual(same['role'], 'current_exam')

    def test_unknown_role_escalates(self):
        self.assertEqual(dc.decide(answers('poetry'), self.folders, {}, 'x')['escalate'], 'unknown role')


class OrganizerIntegrationTests(unittest.TestCase):
    def setUp(self):
        p = patch('llm_client.get_gemini_api_key', return_value='synthetic-provider-key')
        p.start()
        self.addCleanup(p.stop)

    def run_ai(self, config):
        with contextlib.redirect_stdout(io.StringIO()):
            return organizer.categorize_with_ai('lecture_04.pdf', '', '/nonexistent', config, 'TEST', [],
                                                'Week 4', extracted_content='Lecture 4 slides\nEnzymes.')

    def test_confident_decision_skips_flash_lite(self):
        with patch.object(dc, 'query_gemini_decisions', return_value=answers('lecture')), \
                patch.object(organizer, 'query_llm') as flash:
            folder = self.run_ai({'llm_provider': 'gemini', 'gemini_classifier': 'decisions'})
        self.assertEqual(folder, 'Lecture Slides')
        flash.assert_not_called()

    def test_uncertain_decision_asks_flash_lite(self):
        number = next(n for n, name in organizer.build_category_map(organizer.DEFAULT_FOLDERS).items()
                      if name == 'Homework Assignments')
        with patch.object(dc, 'query_gemini_decisions', return_value=answers('lecture', confidence=0.3)), \
                patch.object(organizer, 'query_llm', return_value=str(number)) as flash:
            folder = self.run_ai({'llm_provider': 'gemini', 'gemini_classifier': 'decisions'})
        self.assertEqual(folder, 'Homework Assignments')
        flash.assert_called_once()

    def test_decisions_failure_is_not_hidden(self):
        with patch.object(dc, 'query_gemini_decisions', side_effect=ProviderError('down')), \
                patch.object(organizer, 'query_llm') as flash:
            with self.assertRaises(ProviderError):
                self.run_ai({'llm_provider': 'gemini', 'gemini_classifier': 'decisions'})
        flash.assert_not_called()

    def test_custom_keyword_rule_goes_to_flash_lite(self):
        config = {'llm_provider': 'gemini', 'gemini_classifier': 'decisions',
                  'category_rules': [{'folder': 'Lecture Slides', 'keywords': ['lecture_']}]}
        number = next(n for n, name in organizer.build_category_map(organizer.DEFAULT_FOLDERS).items()
                      if name == 'Lecture Slides')
        with patch.object(dc, 'query_gemini_decisions') as decisions, \
                patch.object(organizer, 'query_llm', return_value=str(number)):
            self.assertEqual(self.run_ai(config), 'Lecture Slides')
        decisions.assert_not_called()

    def test_flash_lite_mode_never_calls_decisions(self):
        number = next(n for n, name in organizer.build_category_map(organizer.DEFAULT_FOLDERS).items()
                      if name == 'Lecture Slides')
        with patch.object(dc, 'query_gemini_decisions') as decisions, \
                patch.object(organizer, 'query_llm', return_value=str(number)):
            self.assertEqual(self.run_ai({'llm_provider': 'gemini', 'gemini_classifier': 'flash-lite'}), 'Lecture Slides')
        decisions.assert_not_called()

    def test_default_gemini_mode_stays_flash_lite(self):
        number = next(n for n, name in organizer.build_category_map(organizer.DEFAULT_FOLDERS).items()
                      if name == 'Lecture Slides')
        with patch.object(dc, 'query_gemini_decisions') as decisions, \
                patch.object(organizer, 'query_llm', return_value=str(number)):
            self.assertEqual(self.run_ai({'llm_provider': 'gemini'}), 'Lecture Slides')
        decisions.assert_not_called()

    def test_ollama_and_rules_never_call_decisions(self):
        with patch.object(dc, 'query_gemini_decisions') as decisions:
            self.assertEqual(self.run_ai({'llm_provider': 'rules', 'use_rule_engine': True}), 'Lecture Slides')
        decisions.assert_not_called()

if __name__ == '__main__':
    unittest.main()
