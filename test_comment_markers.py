import unittest
from unittest.mock import Mock, patch

from misp_case_assistant import normalize_discussion_posts
import telegram_bot as bot


class CommentMarkersTests(unittest.TestCase):
    def test_wrapped_post_keeps_author_and_acceptance_comment(self):
        raw = {'response': {'Thread': {'Post': [{
            'Post': {'contents': 'принято в работу'},
            'User': {'Org': {'name': 'ОЦИБ ТОО «Inova Tech»'}},
        }]}}}
        self.assertIs(bot.comment_presence(normalize_discussion_posts(raw)), True)

    def test_flat_snapshot_shape(self):
        raw = {'Thread': {'Post': [{'contents': 'принято в работу',
                                  'org_name': 'ОЦИБ ТОО «Inova Tech»'}]}}
        self.assertIs(bot.comment_presence(normalize_discussion_posts(raw)), True)

    def test_missing_author_is_unknown_not_red(self):
        self.assertIsNone(bot.comment_presence([{'contents': 'текст'}]))

    def test_other_author_and_explicit_empty_are_red(self):
        self.assertIs(bot.comment_presence([{'contents': 'текст', 'org_name': 'Other'}]), False)
        self.assertIs(bot.comment_presence(normalize_discussion_posts({'Thread': {'Post': []}})), False)

    def test_invalid_response_is_not_empty_discussion(self):
        for raw in ({}, {'errors': ['denied']}, {'Thread': {'post_count': 2}}, 'html'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                normalize_discussion_posts(raw)

    def test_rate_limit_retries_then_continues_batch(self):
        client = Mock()
        client.page_delay = 5
        client.discussion_retry_after = 45
        client.discussion_posts.side_effect = [RuntimeError('HTTP 429')] * 3 + [[]]
        events = [{'id': '344188'}, {'id': '2'}]
        progress = Mock()
        with patch.object(bot, 'MispClient', return_value=client), patch.object(bot.clock_time, 'sleep') as sleep:
            bot.annotate_available_case_comments(events, progress)
        self.assertEqual(client.discussion_posts.call_count, 4)
        self.assertIsNone(events[0]['_has_ociib_comment'])
        self.assertIs(events[1]['_has_ociib_comment'], False)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [45, 60, 120, 5])
        self.assertEqual(progress.call_count, 2)
        self.assertTrue(bot.render_cases(events).splitlines()[2].startswith('⚪'))
        client.close.assert_called_once()

    def test_retry_success_updates_green(self):
        client = Mock(page_delay=5, discussion_retry_after=0)
        client.discussion_posts.side_effect = [RuntimeError('HTTP 429'),
            [{'contents': 'принято в работу', 'org_name': 'ОЦИБ ТОО «Inova Tech»'}]]
        events = [{'id': '344188'}]
        with patch.object(bot, 'MispClient', return_value=client), patch.object(bot.clock_time, 'sleep'):
            bot.annotate_available_case_comments(events)
        self.assertIs(events[0]['_has_ociib_comment'], True)

    def test_forbidden_does_not_retry_or_stop_other_cases(self):
        client = Mock(page_delay=5)
        client.discussion_posts.side_effect = [RuntimeError('HTTP 403'), []]
        events = [{'id': '1'}, {'id': '2'}]
        with patch.object(bot, 'MispClient', return_value=client), patch.object(bot.clock_time, 'sleep'):
            bot.annotate_available_case_comments(events)
        self.assertEqual(client.discussion_posts.call_count, 2)
        self.assertIsNone(events[0]['_has_ociib_comment'])
        self.assertIs(events[1]['_has_ociib_comment'], False)
